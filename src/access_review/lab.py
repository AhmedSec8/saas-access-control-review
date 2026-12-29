"""Starts the orders desk on this computer, with a database of its own that is deleted afterwards."""

from __future__ import annotations

import atexit
import hashlib
import locale
import logging
import os
import secrets
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import TracebackType
from typing import Any

import psycopg
import uvicorn
from psycopg import sql
from psycopg.conninfo import make_conninfo

from orders_desk import db
from orders_desk.api import COOKIE, create_app
from orders_desk.demo import COMPANIES, PEOPLE, DemoData

ONLY_THERE = {"cedar": "omar", "palm": "rami"}


def new_folder() -> Path:
    """Only for this user, and with a short path: the name of a socket may only have about 100 characters."""
    if os.name == "posix":
        usual = Path(tempfile.gettempdir()).resolve()
        short = "/tmp" if len(str(usual)) > 60 and Path("/tmp").is_dir() else None  # noqa: S108 - mkdtemp makes it private
        return Path(tempfile.mkdtemp(prefix="orders-desk-", dir=short))
    # On Windows PostgreSQL gives up its administrator rights first, and then cannot enter a folder that mkdtemp has locked.
    # The temporary folder belongs to the user alone there.
    folder = Path(tempfile.gettempdir()) / f"orders-desk-{secrets.token_hex(4)}"
    folder.mkdir()
    return folder


@contextmanager
def known_language() -> Iterator[None]:
    """
    PostgreSQL does not start if the environment names a language that this computer does not have. That is common on
    servers, in containers and after signing in from another computer. Then it gets the one that is always there.
    """
    before = locale.setlocale(locale.LC_ALL)
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        had = os.environ.get("LC_ALL")
        os.environ["LC_ALL"] = "C"
        try:
            yield
        finally:
            if had is None:
                del os.environ["LC_ALL"]
            else:
                os.environ["LC_ALL"] = had
        return
    finally:
        locale.setlocale(locale.LC_ALL, before)
    yield


class LastWords(logging.Handler):
    """What a PostgreSQL program said before it gave up. The package only passes it on to its log."""

    def __init__(self, told: list[str]) -> None:
        super().__init__(logging.ERROR)
        self._told = told

    def emit(self, record: logging.LogRecord) -> None:
        self._told += [line for line in record.getMessage().splitlines() if ": error:" in line or "FATAL:" in line]


def bundled_postgres(folder: Path, told: list[str]) -> Any:
    """
    The PostgreSQL that comes along, with everything it needs in [folder].

    Left to itself it keeps a lock file for all programs in the common temporary folder, and one that belongs to somebody
    else would keep it from starting.
    """
    before = os.environ.get("XDG_RUNTIME_DIR")
    os.environ["XDG_RUNTIME_DIR"] = str(folder)
    try:
        import fasteners
        from pixeltable_pgserver.postgres_server import PostgresServer
    finally:
        if before is None:
            del os.environ["XDG_RUNTIME_DIR"]
        else:
            os.environ["XDG_RUNTIME_DIR"] = before
    log = logging.getLogger("pixeltable_pgserver")
    log.propagate = False
    log.handlers = [LastWords(told)]
    data = folder / "data"
    data.mkdir()
    server = PostgresServer(data.resolve(), cleanup_mode="stop")
    server.runtime_path = folder
    server._lock = fasteners.InterProcessLock(folder / "lock")
    return server


def lock_up(uri: str, folder: Path) -> str:
    """
    The package lets everybody in who can reach the server. Under Linux and macOS that is nobody else, because of the
    folder. Under Windows it is every program on the computer. So from here on everybody needs a password.
    """
    password = secrets.token_urlsafe(24)
    with psycopg.connect(uri, autocommit=True) as connection:
        connection.execute(sql.SQL("ALTER USER CURRENT_USER PASSWORD {}").format(sql.Literal(password)))
        rules = ("local all all", "host all all 127.0.0.1/32", "host all all ::1/128")
        (folder / "data" / "pg_hba.conf").write_text("".join(f"{rule} scram-sha-256\n" for rule in rules), "ascii")
        connection.execute("SELECT pg_reload_conf()")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with suppress(psycopg.OperationalError):
            psycopg.connect(uri, passfile=str(folder / "none")).close()
            time.sleep(0.05)
            continue
        return make_conninfo(uri, password=password)
    raise LabError("The PostgreSQL that comes along still lets everybody in")


class LabError(Exception):
    """The lab could not start. The message says what to do about it."""


class OrdersDesk:
    """
    A running orders desk with made-up data.

    [database_url] uses a PostgreSQL that you already have. It must point to an empty database, as an administrator.
    Without it, PostgreSQL comes with this program and needs no installation.
    """

    def __init__(self, database_url: str | None = None, port: int = 0) -> None:
        self._folder: Path | None = None
        self._postgres: Any = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._borrowed = False
        self.data = DemoData()
        listener = self._listen(port)
        try:
            self.access = self._install(database_url or self._start_postgres())
            self._borrowed = database_url is not None
            self.data.add_people(self.access.admin)
            self.reset()
            self.base_url = self._serve(listener)
        except BaseException:
            listener.close()
            self.stop()
            raise

    # --- What the review needs ----------------------------------------------------------------------------------------

    @property
    def objects(self) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for name, identifier in self.data.companies.items():
            found[name] = {"company": str(identifier)}
            # A text that belongs to nobody else: the name of the company, and the address of somebody who only works there.
            found[name]["mark"] = COMPANIES[name]
            found[f"{name}.members"] = {"company": str(identifier), "mark": self.data.email(ONLY_THERE[name])}
        for name, order in self.data.orders.items():
            company = str(self.data.companies[name.partition(".")[0]])
            found[name] = {"company": company, "id": str(order), "version": 1, "mark": self.data.marks[name]}
        return found

    @property
    def people(self) -> dict[str, str]:
        return {name: str(identifier) for name, identifier in self.data.people.items()}

    @property
    def sign_in_values(self) -> dict[str, dict[str, str]]:
        return {name: {"email": self.data.email(name), "password": self.data.passwords[name]} for name in PEOPLE}

    def reset(self) -> None:
        self.data.reset(self.access.admin)

    def do(self, what: str) -> None:
        """Things that no user can do and a test has to, such as letting time pass."""
        action, _, person = what.partition(" ")
        if action != "expire_session" or person not in self.data.people:
            raise LabError(f'The orders desk cannot "{what}"')
        with psycopg.connect(self.access.admin) as connection:
            connection.execute(
                "UPDATE app.sessions SET expires_at = clock_timestamp() - interval '1 second' WHERE user_id = %s", [self.data.people[person]]
            )

    @staticmethod
    def session_of(cookies: Any) -> str:
        return hashlib.sha256((cookies.get(COOKIE) or "").encode()).hexdigest()

    @property
    def demo_people(self) -> list[dict[str, Any]]:
        return [
            {
                "name": name,
                "email": self.data.email(key),
                "password": self.data.passwords[key],
                "roles": [{"role": role, "company": COMPANIES[company]} for company, role in roles.items()],
            }
            for key, (name, roles) in PEOPLE.items()
        ]

    # --- Starting and stopping ----------------------------------------------------------------------------------------

    def _start_postgres(self) -> str:
        self._folder = new_folder()
        told: list[str] = []
        try:
            self._postgres = bundled_postgres(self._folder, told)
            with known_language():
                self._postgres.start()
        except Exception as problem:
            reason = told[-1] if told else f"{type(problem).__name__}: {problem}"
            raise LabError(
                f"The PostgreSQL that comes along did not start in {self._folder}\n{reason}\n"
                "If this computer has another one, give the lab an empty database, in ACCESS_REVIEW_DATABASE_URL"
            ) from problem
        return lock_up(str(self._postgres.get_uri()), self._folder)

    @staticmethod
    def _install(url: str) -> db.Access:
        try:
            return db.install(url)
        except db.NotEmpty:
            raise LabError("The database is not empty: it already has a schema called app. Give the lab a new database") from None
        except psycopg.errors.InsufficientPrivilege as problem:
            raise LabError(f"The lab needs a database administrator to set up its roles: {problem.diag.message_primary}") from None
        except psycopg.OperationalError as problem:
            raise LabError(f"Cannot connect to the database: {str(problem).splitlines()[0]}") from None
        except psycopg.ProgrammingError:
            # Without what was given: it may contain a password.
            raise LabError("This is not the address of a PostgreSQL database. It looks like postgresql://name@127.0.0.1:5432/database") from None

    @staticmethod
    def _listen(port: int) -> socket.socket:
        """Takes the port before anything else starts, so that no other program comes in between and a mistake shows at once."""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name == "posix":  # otherwise a port stays taken for a minute after the last browser has left
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", port))
        except PermissionError:
            listener.close()
            raise LabError(f"This computer does not let you use port {port}. Choose one above 1023") from None
        except OSError:
            listener.close()
            raise LabError(f"Port {port} is in use. Choose another one with --port") from None
        return listener

    def _serve(self, listener: socket.socket) -> str:
        app = create_app(db.Database(self.access.app), demo_people=self.demo_people)
        # There is no proxy in front of it, so nobody may say with a header that they come from somewhere else.
        self._server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False, proxy_headers=False))
        self._thread = threading.Thread(target=self._server.run, args=([listener],), name="orders-desk", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 30
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise LabError("The orders desk did not start")
            time.sleep(0.02)
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    def stop(self) -> None:
        if self._server is not None and self._thread is not None:
            self._server.should_exit = True
            self._thread.join(timeout=15)
        if self._borrowed:
            db.uninstall(self.access)
            self._borrowed = False
        if self._postgres is not None:
            self._postgres.cleanup()
            atexit.unregister(self._postgres._cleanup)  # it would make its lock file once more, in a folder that is gone
            self._postgres = None
        if self._folder is not None:
            shutil.rmtree(self._folder, ignore_errors=True)
            self._folder = None

    def __enter__(self) -> OrdersDesk:
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, trace: TracebackType | None) -> None:
        self.stop()


LABS = {"orders-desk": OrdersDesk}

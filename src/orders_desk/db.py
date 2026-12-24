"""The database: installing it, and the one way in which the server talks to it."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib import resources

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import DictRow, dict_row
from psycopg_pool import ConnectionPool

Connection = psycopg.Connection[DictRow]


@dataclass(frozen=True)
class Access:
    """How to connect. The server only ever gets [app]."""

    admin: str
    app: str
    auditor: str
    roles: dict[str, str]
    """The real name of each role in schema.sql."""
    restore: list[sql.Composed] = field(default_factory=list)
    """What uninstall() has to give back to everybody, because install() took it away."""


ROLES = {
    "orders_guard": "NOLOGIN BYPASSRLS",
    "orders_app": "LOGIN NOBYPASSRLS",
    "orders_auditor": "LOGIN BYPASSRLS",
}


class NotEmpty(Exception):
    """The database already has a schema called app."""


def install(admin: str) -> Access:
    """
    Creates the roles and the schema in an empty database. Needs an administrator, once.

    All or nothing: if anything goes wrong, the database is as it was.
    """
    suffix = secrets.token_hex(4)
    roles = {name: f"{name}_{suffix}" for name in ROLES}
    passwords = {name: secrets.token_urlsafe(24) for name in ROLES}
    schema = resources.files(__package__).joinpath("schema.sql").read_text("utf-8")
    for name, real in roles.items():
        schema = schema.replace(name, real)

    with psycopg.connect(admin) as connection:
        if connection.execute("SELECT FROM pg_namespace WHERE nspname = 'app'").rowcount:
            raise NotEmpty(connection.info.dbname)
        database = sql.Identifier(connection.info.dbname)
        for name, attributes in ROLES.items():
            statement = sql.SQL("CREATE ROLE {} NOSUPERUSER NOCREATEDB NOCREATEROLE " + attributes + " PASSWORD {}")
            connection.execute(statement.format(sql.Identifier(roles[name]), sql.Literal(passwords[name])))
        connection.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(sql.Identifier(roles["orders_auditor"])))
        open_now = {
            "SELECT has_database_privilege('public', current_database(), 'CONNECT')": sql.SQL("GRANT CONNECT ON DATABASE {} TO PUBLIC").format(
                database
            ),
            "SELECT has_schema_privilege('public', 'public', 'USAGE')": sql.SQL("GRANT USAGE ON SCHEMA public TO PUBLIC").format(),
            "SELECT has_schema_privilege('public', 'public', 'CREATE')": sql.SQL("GRANT CREATE ON SCHEMA public TO PUBLIC").format(),
        }
        restore = [statement for question, statement in open_now.items() if connection.execute(question).fetchone() == (True,)]
        connection.execute(schema)
        connection.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(database))
        logins = sql.SQL(", ").join(sql.Identifier(roles[name]) for name in ("orders_app", "orders_auditor"))
        connection.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(database, logins))

    def login(name: str) -> str:
        return make_conninfo(admin, user=roles[name], password=passwords[name])

    return Access(admin, login("orders_app"), login("orders_auditor"), roles, restore)


def uninstall(access: Access) -> None:
    """Takes everything out again that install() has put into a database, and gives back what it took away."""
    with psycopg.connect(access.admin) as connection:
        connection.execute("DROP SCHEMA IF EXISTS app CASCADE")
        for name in access.roles.values():
            connection.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
            connection.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))
        for statement in access.restore:
            connection.execute(statement)


class Database:
    """Connections of the server. Every unit of work names the session it is done for."""

    def __init__(self, conninfo: str, size: int = 12) -> None:
        self._pool: ConnectionPool[Connection] = ConnectionPool(
            conninfo, min_size=1, max_size=size, open=True, kwargs={"row_factory": dict_row}, name="orders-desk"
        )

    @contextmanager
    def work(self, session_hash: bytes | None = None) -> Iterator[Connection]:
        """One transaction. The session is set for it alone and is gone when the connection returns to the pool."""
        with self._pool.connection() as connection, connection.transaction():
            connection.execute("SELECT set_config('app.session', %s, true)", [session_hash.hex() if session_hash else ""])
            yield connection

    def close(self) -> None:
        self._pool.close()

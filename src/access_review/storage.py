"""Reads the app's data with a connection of its own, which cannot write. The app is not asked what it did."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from typing import Any

import psycopg
from psycopg import errors

from .connector import Objects
from .policy import DatabaseCheck, PolicyError, Storage
from .record import SHARED, Changes

# table → key → company and hash. The company is None for a row that belongs to none.
Picture = dict[str, dict[str, tuple[str | None, str]]]


class Store:
    def __init__(self, url: str, storage: Storage) -> None:
        self._storage = storage
        self._seen: set[str] = set()
        self._companies: set[str] = set()
        try:
            self._connection = psycopg.connect(url, autocommit=True)
        except psycopg.Error as problem:
            # Not the whole message: it may repeat the address, and with it a password.
            kind = "is not a valid address" if isinstance(problem, psycopg.ProgrammingError) else "does not let the review in"
            raise PolicyError(f'storage: the database under "url" {kind}') from None
        self._connection.execute("SET default_transaction_read_only = on")
        self.start: Picture = {}

    @property
    def product(self) -> str:
        row = self._connection.execute("SELECT split_part(version(), ' ', 1) || ' ' || current_setting('server_version')").fetchone()
        return str(row[0]) if row else "PostgreSQL"

    def silent(self, companies: dict[str, str]) -> list[str]:
        """Tables without a single row in the whole run, and companies without one: empty, or hidden from this login."""
        tables = [table for table in self._storage.tables if table not in self._seen]
        return tables + sorted({name for company, name in companies.items() if company not in self._companies})

    def picture(self) -> Picture:
        """Every row as key, company and hash, all from the same moment."""
        with self._connection.transaction():
            self._connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            return {table: self._rows(table, query) for table, query in self._storage.tables.items()}

    def _rows(self, table: str, query: str) -> dict[str, tuple[str | None, str]]:
        found: dict[str, tuple[str | None, str]] = {}
        try:
            rows = self._connection.execute(query).fetchall()
        except psycopg.OperationalError:
            raise  # the connection, and not the query
        except psycopg.Error as problem:
            raise PolicyError(f"storage.tables.{table}: {problem.diag.message_primary or type(problem).__name__}") from None
        for row in rows:
            if len(row) != 3:
                raise PolicyError(f"storage.tables.{table}: the query has to return three columns: a key, the company and the content")
            key, company, content = row
            if str(key) in found:
                raise PolicyError(f'storage.tables.{table}: two rows have the key "{key}", so a change in one of them could be missed')
            found[str(key)] = (None if company is None else str(company), hashlib.sha256(str(content).encode()).hexdigest())
        if found:
            self._seen.add(table)
        self._companies |= {company for company, _ in found.values() if company is not None}
        return found

    def is_at_the_start(self, picture: Picture) -> bool:
        """Whether every row of a company is as it was before the first check."""
        now = _of_companies(picture)
        if not self.start:
            self.start = now
        return now == self.start

    def number(self, query: str, names: dict[str, str]) -> int:
        row = self._connection.execute(query, names).fetchone()
        if row is None or row[0] is None:
            raise LookupError("the query returned nothing")
        return int(row[0])

    def close(self) -> None:
        self._connection.close()


def _of_companies(picture: Picture) -> Picture:
    return {table: {key: row for key, row in rows.items() if row[0] is not None} for table, rows in picture.items()}


def difference(before: Picture, after: Picture, objects: Objects) -> Changes:
    changes: defaultdict[str, defaultdict[str, int]] = defaultdict(lambda: defaultdict(int))
    for table in before.keys() | after.keys():
        old, new = before.get(table, {}), after.get(table, {})
        for key in old.keys() | new.keys():
            if old.get(key) != new.get(key):
                for company in {row[0] for row in (old.get(key), new.get(key)) if row}:
                    changes[SHARED if company is None else objects.companies.get(company, "?")][table] += 1
    return {company: dict(tables) for company, tables in changes.items()}


def shows(picture: Picture, identifier: str) -> bool:
    """Whether some row has this identifier as its key."""
    return any(identifier in rows for rows in picture.values())


def knows(url: str, session: str) -> bool:
    """Whether the database accepts this session. A stranger finds nothing either, and is refused as well."""
    with psycopg.connect(url) as connection:
        connection.execute("SELECT set_config('app.session', %s, true)", [session])
        return connection.execute("SELECT app.current_user_id() IS NOT NULL").fetchone() == (True,)


def ask_as_server(url: str, check: DatabaseCheck, session: str | None, names: dict[str, str], own: set[str]) -> str | int:
    """
    Runs one statement with the server's own login, for the session of [check.who], and undoes it.

    Returns the number of rows, or "refused", or "own_company" if there are rows and all of them belong to [own].
    """
    with psycopg.connect(url) as connection:
        try:
            connection.execute("SELECT set_config('app.session', %s, true)", [session or ""])
            cursor = connection.execute(check.sql, names)
            rows: list[tuple[Any, ...]] = cursor.fetchall() if cursor.description else []
            count = len(rows) if cursor.description else cursor.rowcount
        except (errors.InsufficientPrivilege, errors.CheckViolation):
            return "refused"
        finally:
            connection.rollback()
    if check.expect == "own_company":
        return "own_company" if rows and {str(row[0]) for row in rows} <= own else count
    return "nothing" if count == 0 and check.expect == "nothing" else count

"""Reads the app's data with a connection of its own, which cannot write. The app is not asked what it did."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

import psycopg
from psycopg import errors

from .connector import Objects
from .policy import DatabaseCheck, PolicyError, Storage
from .record import SHARED, Answer, Changes

# table → key → company and hash. The company is None for a row that belongs to none.
Picture = dict[str, dict[str, tuple[str | None, str]]]
SQLITE = "sqlite:///"


class Unreadable(Exception):
    """The database could not be read just now. That is not the same as no change."""


class QueryFailed(Exception):
    """The database did not understand a query of the policy, or had a reason not to answer it."""


class Source(Protocol):
    product: str

    def rows(self, queries: Mapping[str, str]) -> dict[str, list[tuple[Any, ...]]]:
        """The result of every query, all from the same moment."""

    def value(self, query: str, names: dict[str, str]) -> Any:
        """The first column of the first row. None if there is no row."""

    def close(self) -> None: ...


class PostgreSQL:
    def __init__(self, url: str) -> None:
        try:
            self._connection = psycopg.connect(url, autocommit=True)
        except psycopg.Error as problem:
            # Not the whole message: it may repeat the address, and with it a password.
            kind = "is not a valid address" if isinstance(problem, psycopg.ProgrammingError) else "does not let the review in"
            raise PolicyError(f'storage: the database under "url" {kind}') from None
        self._connection.execute("SET default_transaction_read_only = on")
        row = self._connection.execute("SELECT split_part(version(), ' ', 1) || ' ' || current_setting('server_version')").fetchone()
        self.product = str(row[0]) if row else "PostgreSQL"

    def rows(self, queries: Mapping[str, str]) -> dict[str, list[tuple[Any, ...]]]:
        found = {}
        try:
            with self._connection.transaction():
                self._connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                for table, query in queries.items():
                    try:
                        found[table] = self._connection.execute(query).fetchall()
                    except psycopg.OperationalError:
                        raise  # the connection or a time limit, and not the query
                    except psycopg.Error as problem:
                        raise PolicyError(f"storage.tables.{table}: {problem.diag.message_primary or type(problem).__name__}") from None
        except psycopg.OperationalError as problem:
            raise Unreadable(type(problem).__name__) from None
        return found

    def value(self, query: str, names: dict[str, str]) -> Any:
        try:
            row = self._connection.execute(query, names).fetchone()
        except psycopg.Error as problem:
            raise QueryFailed(problem.diag.message_primary or type(problem).__name__) from None
        return row[0] if row else None

    def close(self) -> None:
        self._connection.close()


class SQLite:
    """A file that the app writes. Opened read only, so that not even a query of the policy could change it."""

    def __init__(self, url: str) -> None:
        file = Path(url.removeprefix(SQLITE))
        if not file.is_file():
            raise PolicyError(f"storage: there is no SQLite file {file}")
        self._connection = sqlite3.connect(f"{file.resolve().as_uri()}?mode=ro", uri=True, timeout=5, isolation_level=None)
        self.product = f"SQLite {sqlite3.sqlite_version}"

    def rows(self, queries: Mapping[str, str]) -> dict[str, list[tuple[Any, ...]]]:
        found = {}
        try:
            self._connection.execute("BEGIN")
            try:
                for table, query in queries.items():
                    try:
                        found[table] = self._connection.execute(query).fetchall()
                    except (sqlite3.Error, sqlite3.Warning) as problem:
                        if _is_busy(problem):
                            raise
                        raise PolicyError(f"storage.tables.{table}: {problem}") from None
            finally:
                self._connection.execute("ROLLBACK")
        except sqlite3.Error as problem:
            raise Unreadable(str(problem)) from None
        return found

    def value(self, query: str, names: dict[str, str]) -> Any:
        try:
            row = self._connection.execute(re.sub(r"%\((\w+)\)s", r":\1", query), names).fetchone()
        except (sqlite3.Error, sqlite3.Warning) as problem:
            raise QueryFailed(str(problem)) from None
        return row[0] if row else None

    def close(self) -> None:
        self._connection.close()


def _is_busy(problem: Exception) -> bool:
    return isinstance(problem, sqlite3.OperationalError) and any(word in str(problem) for word in ("locked", "busy", "disk I/O"))


class Store:
    def __init__(self, url: str, storage: Storage) -> None:
        self._storage = storage
        self._seen: set[str] = set()
        self._companies: set[str] = set()
        self._source: Source = SQLite(url) if url.startswith(SQLITE) else PostgreSQL(url)
        self.product = self._source.product
        self.start: Picture = {}

    def silent(self, companies: dict[str, str]) -> list[str]:
        """Tables without a single row in the whole run, and companies without one: empty, or hidden from this login."""
        tables = [table for table in self._storage.tables if table not in self._seen]
        return tables + sorted({name for company, name in companies.items() if company not in self._companies})

    def picture(self) -> Picture:
        """Every row as key, company and hash, all from the same moment."""
        return {table: self._table(table, rows) for table, rows in self._source.rows(self._storage.tables).items()}

    def _table(self, table: str, rows: list[tuple[Any, ...]]) -> dict[str, tuple[str | None, str]]:
        found: dict[str, tuple[str | None, str]] = {}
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

    def left_over(self, picture: Picture) -> list[str]:
        """The tables that are not as they were before the first check. Also those that belong to no company, such as roles."""
        now = {table: rows for table, rows in picture.items() if table not in self._storage.not_reset}
        if not self.start:
            self.start = now
        return sorted(table for table, rows in now.items() if rows != self.start[table])

    def number(self, query: str, names: dict[str, str]) -> int:
        found = self._source.value(query, names)
        if found is None:
            raise QueryFailed("the query returned nothing")
        try:
            return int(found)
        except (TypeError, ValueError):
            raise QueryFailed("the query did not return a number") from None

    def close(self) -> None:
        self._source.close()


def without_sessions(picture: Picture, not_reset: list[str]) -> Picture:
    """Without the rows that come and go by themselves: those of no company in a table that the reset leaves alone."""
    return {table: {key: row for key, row in rows.items() if row[0] is not None or table not in not_reset} for table, rows in picture.items()}


def difference(before: Picture, after: Picture, objects: Objects) -> Changes:
    changes: defaultdict[str, defaultdict[str, int]] = defaultdict(lambda: defaultdict(int))
    for table in before.keys() | after.keys():
        old, new = before.get(table, {}), after.get(table, {})
        for key in old.keys() | new.keys():
            if old.get(key) != new.get(key):
                for company in {row[0] for row in (old.get(key), new.get(key)) if row}:
                    changes[SHARED if company is None else objects.companies.get(company, "?")][table] += 1
    return {company: dict(tables) for company, tables in changes.items()}


def home(picture: Picture, objects: Objects, target: str) -> str | None:
    """
    The table in which the store has this record. None if it is not there, or if several tables of the company have a row
    with this key and the policy does not say which one is meant: another record's row must not be taken for it.
    """
    company, named = objects.where(target)
    identifier = objects.identifier(target)
    tables = [table for table, rows in picture.items() if identifier in rows and rows[identifier][0] in (company, None) and named in (None, table)]
    return tables[0] if len(tables) == 1 else None


def was_hit(before: Picture, after: Picture, objects: Objects, answer: Answer, expected: Changes) -> bool | None:
    """Whether a change that was expected in the table of this record was a change of this record."""
    company = answer.target.partition(".")[0]
    table = home(before, objects, answer.target)
    if table is None or not expected.get(company, {}).get(table):
        return None
    identifier = objects.identifier(answer.target)
    return before[table].get(identifier) != after.get(table, {}).get(identifier)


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

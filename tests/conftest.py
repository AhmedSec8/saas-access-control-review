from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from access_review import policy as policies
from access_review.lab import OrdersDesk
from access_review.record import Run
from access_review.runner import review

POLICY = Path(str(files("access_review").joinpath("policies/orders-desk.yaml")))
EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "notes-app" / "policy.yaml"


def pytest_configure(config: pytest.Config) -> None:
    if sys.platform == "win32":
        # Python's event loop there leaves connections to the garbage collector when a server stops.
        config.addinivalue_line("filterwarnings", "ignore::pytest.PytestUnraisableExceptionWarning")


@pytest.fixture(scope="session")
def desk() -> Iterator[OrdersDesk]:
    with OrdersDesk() as lab:
        yield lab


@pytest.fixture
def lab(desk: OrdersDesk) -> OrdersDesk:
    desk.reset()
    return desk


@pytest.fixture(scope="session")
def run() -> Run:
    """One whole review of the orders desk. Tests must not change it."""
    policy, sha256 = policies.load(POLICY)
    return review(policy, sha256)


class Person:
    """Somebody with a browser of their own, working in one company."""

    def __init__(self, lab: OrdersDesk, name: str | None, company: str = "cedar") -> None:
        self.lab = lab
        self.http = httpx.Client(base_url=lab.base_url, trust_env=False, timeout=20)
        self.company = str(lab.data.companies[company])
        if name:
            answer = self.http.post("/api/session", json=lab.sign_in_values[name])
            assert answer.status_code == 201, answer.text

    def path(self, rest: str = "", company: str | None = None) -> str:
        return f"/api/companies/{self.lab.data.companies[company] if company else self.company}{rest}"

    def order(self, name: str) -> str:
        return self.path(f"/orders/{self.lab.data.orders[name]}")

    def member(self, name: str) -> str:
        return self.path(f"/members/{self.lab.data.people[name]}")

    def ask(self, method: str, path: str, **body: Any) -> tuple[int, str | None]:
        """The status and the reason, which is all that most tests are about."""
        answer = self.http.request(method, path, json=body or None)
        try:
            data = answer.json()
        except json.JSONDecodeError:
            data = None
        return answer.status_code, data.get("code") if isinstance(data, dict) else None


def member_change(role: str, version: int = 1, active: bool = True, extra: list[str] | None = None) -> dict[str, Any]:
    return {"version": version, "role": role, "active": active, "extra_permissions": extra or []}


@pytest.fixture
def sign_in(lab: OrdersDesk) -> Iterator[Any]:
    people: list[Person] = []

    def one(name: str | None, company: str = "cedar") -> Person:
        people.append(Person(lab, name, company))
        return people[-1]

    yield one
    for person in people:
        person.http.close()


@pytest.fixture
def store(lab: OrdersDesk) -> Iterator[psycopg.Connection[Any]]:
    """The database as the auditor sees it: everything, but read only."""
    with psycopg.connect(lab.access.auditor, autocommit=True) as connection:
        yield connection


class Wire(httpx.MockTransport):
    """An app that is only a function. Its answers arrive as they do over a network: in pieces that nobody has read yet."""

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        answer = super().handle_request(request)
        if answer.is_stream_consumed:
            return httpx.Response(answer.status_code, headers=answer.headers, content=iter([answer.content]))
        return answer

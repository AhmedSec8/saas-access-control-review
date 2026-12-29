"""Apps with a login page: forms instead of JSON, a CSRF token, and answers that lead on to another page."""

from __future__ import annotations

import secrets
import threading
from collections.abc import Iterator
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

import pytest

from access_review.connector import _fields
from access_review.lab import OrdersDesk
from access_review.policy import Policy, PolicyError
from access_review.record import Verdict
from access_review.runner import review

EN = {"en": "x"}
PEOPLE = {"ana": ("red", True), "ben": ("red", False), "eva": ("blue", True)}


class Site(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Page)
        self.notes = {"1": ("red", "Red plan 7f3a"), "2": ("blue", "Blue plan c91e")}
        self.sessions: dict[str, str] = {}


class Page(BaseHTTPRequestHandler):
    server: Site

    def log_message(self, *_: Any) -> None:
        pass

    def answer(self, status: int, text: str = "", to: str = "", *cookies: str) -> None:
        self.send_response(status)
        for cookie in cookies:
            self.send_header("Set-Cookie", f"{cookie}; Path=/")
        if to:
            self.send_header("Location", to)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())

    def cookie(self, name: str) -> str:
        found = SimpleCookie(self.headers.get("Cookie", "")).get(name)
        return found.value if found else ""

    def do_GET(self) -> None:
        if self.path == "/login":
            # As Laravel does it: the value in the cookie is encoded, the one in the header is not.
            return self.answer(200, "<form>", "", f"csrf={secrets.token_hex(8)}%3D")
        return self.note(change=None)

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        if self.path == "/start-again":
            self.server.notes = {"1": ("red", "Red plan 7f3a"), "2": ("blue", "Blue plan c91e")}
            return self.answer(302, "", "/")
        token = self.cookie("csrf").replace("%3D", "=")
        if not token or self.headers.get("X-Csrf") != token:
            return self.answer(419, "Page expired")
        if self.headers.get("Content-Type") != "application/x-www-form-urlencoded":
            return self.answer(415, "Not a form")
        fields = {name: values[0] for name, values in parse_qs(body).items()}
        if self.path == "/login":
            if fields.get("name") in PEOPLE and fields.get("password") == "right":
                session = secrets.token_hex(8)
                self.server.sessions[session] = fields["name"]
                return self.answer(302, "", "/", f"session={session}", f"csrf={secrets.token_hex(8)}%3D")
            return self.answer(302, "", "/login?wrong")
        return self.note(change=fields.get("text"))

    def note(self, change: str | None) -> None:
        who = self.server.sessions.get(self.cookie("session"))
        if who is None:
            return self.answer(302, "", "/login")
        number = self.path.rpartition("/")[2]
        team, text = self.server.notes.get(number, ("", ""))
        if team != PEOPLE[who][0]:
            return self.answer(404, "Nothing here")
        if change is None:
            return self.answer(200, text)
        if not PEOPLE[who][1]:
            return self.answer(403, "Only to read")
        self.server.notes[number] = (team, change)
        return self.answer(302, "", self.path)


@pytest.fixture
def site() -> Iterator[Any]:
    server = Site()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def policy(of_ben: str = "right", **change: Any) -> Policy:
        expect = {"editor": "allowed", "reader": "refused", "outsider": "hidden", "nobody": "signed_out"}
        write = {"method": "POST", "path": "/notes/{id}", "form": True, "body": {"text": "{text}"}}
        data: dict[str, Any] = {
            "format": 1,
            "name": "site",
            "version": "1",
            "title": EN,
            "base_url": f"http://127.0.0.1:{server.server_port}",
            "outcomes": {
                "allowed": [200, 302],
                "refused": [403],
                "hidden": [404],
                "conflict": [409],
                "rejected": [400],
                "signed_out": [{"status": 302, "text": "/login"}],
            },
            "csrf": {"cookie": "csrf", "header": "X-Csrf", "path": "/login"},
            "sign_in": {"method": "POST", "path": "/login", "form": True, "body": {"name": "{name}", "password": "{password}"}},
            "reset": {"method": "POST", "path": "/start-again"},
            "people": {
                name: {"name": name.title(), "companies": [team], "values": {"name": name, "password": of_ben if name == "ben" else "right"}}
                for name, (team, _) in PEOPLE.items()
            },
            "objects": {
                "red": {"company": "red"},
                "red.note": {"company": "red", "id": "1", "mark": "Red plan 7f3a"},
                "blue": {"company": "blue"},
                "blue.note": {"company": "blue", "id": "2", "mark": "Blue plan c91e"},
            },
            "operations": {
                "read": {"title": EN, "request": {"method": "GET", "path": "/notes/{id}"}, "shows": ["self"]},
                "write": {"title": EN, "request": write},
            },
            "matrix": {
                "title": EN,
                "actors": [{"id": name, "title": EN} for name in expect],
                "companies": {"red": {"editor": "ana", "reader": "ben", "outsider": "eva", "nobody": None}},
                "rows": {
                    "read": {"do": "read", "on": "note", "expect": {**expect, "reader": "allowed"}},
                    "write": {"do": "write", "on": "note", "expect": expect},
                },
            },
            "scenarios": {
                "own": {"title": EN, "question": EN, "steps": [{"as": "eva", "do": "read", "on": "blue.note", "expect": "allowed", "note": EN}]}
            },
            **change,
        }
        return Policy.model_validate({name: value for name, value in data.items() if value is not None})

    yield policy
    server.shutdown()
    server.server_close()


def verdicts(policy: Policy) -> dict[str, Verdict]:
    return {case.id: case.verdict for case in review(policy, "").cases}


def test_an_app_with_a_login_page_can_be_reviewed(site: Any) -> None:
    assert set(verdicts(site()).values()) == {Verdict.PASS}


def test_a_wrong_password_that_only_leads_back_is_no_session(site: Any) -> None:
    found = verdicts(site(of_ben="wrong"))
    assert {name for name, verdict in found.items() if verdict is not Verdict.PASS} == {"read/red/reader", "write/red/reader"}


def test_without_the_token_nothing_is_taken_for_a_refusal(site: Any) -> None:
    with pytest.raises(PolicyError, match="cannot sign in: HTTP 419"):
        review(site(csrf=None), "")


def test_a_page_that_gives_no_token_is_named(site: Any) -> None:
    with pytest.raises(PolicyError, match='csrf: /start gives no cookie "csrf"'):
        review(site(csrf={"cookie": "csrf", "header": "X-Csrf", "path": "/start"}), "")


def test_the_page_with_the_token_is_on_the_app(site: Any) -> None:
    with pytest.raises(ValueError, match='a path starts with one "/"'):
        site(csrf={"cookie": "csrf", "header": "X-Csrf", "path": "https://elsewhere.example/"})


def test_what_a_form_sends() -> None:
    body = {"text": "a", "number": 3, "yes": True, "no": False, "none": None, "several": [1, "b"]}
    assert _fields(body) == {"text": "a", "number": "3", "yes": "on", "several": ["1", "b"]}


@pytest.mark.parametrize("name", ["LANG", "LC_ALL", "LC_CTYPE"])
def test_the_lab_starts_with_a_language_that_the_computer_does_not_have(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """As on many servers and after signing in with ssh: initdb gave up with "invalid locale settings"."""
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.setenv(name, "xx_XX.UTF-8")
    desk = OrdersDesk()
    desk.stop()

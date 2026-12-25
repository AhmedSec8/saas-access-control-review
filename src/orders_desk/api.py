"""The server. It decides nothing from what the browser claims: permissions are read from the database for every request."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import secrets
import threading
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from importlib import resources
from typing import Annotated, Any
from uuid import UUID

import argon2
import psycopg
from fastapi import Body, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .db import Connection, Database

COOKIE = "orders_session"
SESSION_MINUTES = 60
PASSWORDS = argon2.PasswordHasher()
# Checked when the address is unknown, so that an unknown address takes as long as a wrong password.
NOBODY = PASSWORDS.hash(secrets.token_urlsafe(16))
# Each check takes a lot of memory on purpose, so only a few run at the same time.
CHECKING = threading.BoundedSemaphore(4)
BODY_BYTES = 64 * 1024
LISTED = 500


class Refusal(Exception):
    """An answer other than success. The code is for programs; the page words it in the language of its reader."""

    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code


NOT_SIGNED_IN = (401, "not_signed_in")
NOT_FOUND = (404, "not_found")
NOT_ALLOWED = (403, "not_allowed")
TOO_MANY_ATTEMPTS = (429, "too_many_attempts")

# What the database refuses by itself, and what that means for the caller.
RULES = {
    "refund_within_amount": (409, "refund_exceeds_amount"),
    "refund_needs_sent_order": (409, "refund_needs_sent_order"),
    "order_closed": (409, "order_closed"),
    "amount_is_fixed": (409, "amount_is_fixed"),
    "last_owner": (409, "last_owner"),
    "not_grantable": (422, "not_grantable"),
}


class Input(BaseModel):
    """Only the fields named here are accepted. Anything else, such as company_id, is an error and not ignored."""

    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("*")
    @classmethod
    def printable(cls, value: Any) -> Any:
        """Characters that no person types, and some that PostgreSQL cannot store at all."""
        for text in value if isinstance(value, list) else [value]:
            if isinstance(text, str) and any((char < " " and char not in "\t\n\r") or "\ud800" <= char <= "\udfff" for char in text):
                raise ValueError("control characters are not accepted")
        return value


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Cents = Annotated[int, Field(ge=1, le=100_000_000)]


class SignIn(Input):
    email: Annotated[str, StringConstraints(max_length=200)]
    password: Annotated[str, StringConstraints(max_length=200)]


class NewOrder(Input):
    customer: Text
    note: Note = ""
    amount_cents: Cents


class OrderChange(Input):
    version: int
    customer: Text | None = None
    note: Note | None = None
    amount_cents: Cents | None = None

    @model_validator(mode="after")
    def changes_something(self) -> OrderChange:
        sent = self.model_fields_set - {"version"}
        if not sent or any(getattr(self, name) is None for name in sent):
            raise ValueError("name at least one field, with a value")
        return self


class Sending(Input):
    version: int


class NewRefund(Input):
    amount_cents: Cents
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    request_key: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,64}$")]


class MemberChange(Input):
    version: int
    role: str
    active: bool
    extra_permissions: Annotated[list[str], Field(max_length=20)] = []


class Attempts:
    """
    Sign-ins of the last minutes that failed or are still being checked: for an address from one computer, and for that
    computer with all the addresses it has tried.

    An address that nobody has is counted like any other, so the limit tells nothing about who has an account. Kept in
    memory: there is one server, and a restart forgets them.
    """

    def __init__(self, limit: int = 10, of_a_computer: int = 100, seconds: float = 600, remembered: int = 10_000) -> None:
        self._limit, self._of_a_computer, self._seconds, self._remembered = limit, of_a_computer, seconds, remembered
        self._times: OrderedDict[tuple[str | None, str], deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def begin(self, address: str, computer: str) -> bool:
        """
        Whether one more may be tried. It is counted before the password is checked: otherwise many that arrive at the same
        moment would all be let through.
        """
        now = time.monotonic()
        with self._lock:
            for who, limit in (((None, computer), self._of_a_computer), ((address, computer), self._limit)):
                times = self._times.get(who, deque())
                while times and times[0] < now - self._seconds:
                    times.popleft()
                if len(times) >= limit:
                    return False
            for who in ((None, computer), (address, computer)):
                self._times.setdefault(who, deque()).append(now)
                self._times.move_to_end(who)
            while len(self._times) > self._remembered:  # takes more than a hundred computers
                self._times.popitem(last=False)
            return True

    def succeeded(self, address: str, computer: str) -> None:
        with self._lock:
            mine = self._times.pop((address, computer), deque())
            everything = self._times.get((None, computer), deque())
            for moment in mine:
                if moment in everything:
                    everything.remove(moment)


class SmallBodies:
    """Reads a request before the app does, and no further than the largest one that makes sense here."""

    def __init__(self, app: ASGIApp, limit: int = BODY_BYTES) -> None:
        self._app, self._limit = app, limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        messages: deque[Message] = deque()
        size, more = 0, True
        while more:
            messages.append(await receive())
            size += len(messages[-1].get("body", b""))
            if size > self._limit:
                await JSONResponse({"code": "too_large"}, 413)(scope, receive, send)
                return
            more = messages[-1].get("more_body", False)

        async def again() -> Message:
            return messages.popleft() if messages else await receive()

        await self._app(scope, again, send)


ORDER_FIELDS = "id, company_id, number, customer, note, amount_cents, refunded_cents, status, version, updated_at"


def create_app(database: Database, *, demo_people: list[dict[str, Any]] | None = None, hosts: list[str] | None = None) -> FastAPI:
    """[demo_people] is for a local demonstration only: it puts made-up accounts and their passwords on the sign-in page."""

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        database.close()

    app = FastAPI(title="Orders desk", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url="/api/openapi.json")
    attempts = Attempts()
    app.add_middleware(SmallBodies)
    # Without this, a page on another site could reach the local server under a name of its own.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts or ["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        origin = request.headers.get("origin")
        changes = request.method not in ("GET", "HEAD", "OPTIONS")
        same_site = request.headers.get("sec-fetch-site") in (None, "same-origin", "none")
        if changes and (not same_site or (origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}")):
            return JSONResponse({"code": "other_site"}, 403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(Refusal)
    async def refused(_: Request, refusal: Refusal) -> JSONResponse:
        return JSONResponse({"code": refusal.code}, refusal.status)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, error: RequestValidationError) -> JSONResponse:
        # Names the fields, and does not repeat what was sent.
        fields = sorted({part for item in error.errors() for part in item["loc"][1:2] if isinstance(part, str)})
        return JSONResponse({"code": "invalid_input", "fields": fields}, 422)

    # --- Every request asks the database who is asking and what they may do ------------------------------------------

    @contextmanager
    def signed_in(request: Request) -> Iterator[Connection]:
        """A transaction for a valid session."""
        token = request.cookies.get(COOKIE, "")
        with rules(), database.work(hashlib.sha256(token.encode()).digest()) as connection:
            if one(connection, "SELECT app.current_user_id() AS id")["id"] is None:
                raise Refusal(*NOT_SIGNED_IN)
            yield connection

    @contextmanager
    def member(request: Request, company: UUID) -> Iterator[Connection]:
        """The same for one company. For anybody who is not a member, it does not exist."""
        with signed_in(request) as connection:
            if not allowed(connection, company, "orders.read"):
                raise Refusal(*NOT_FOUND)
            yield connection

    # --- Session -----------------------------------------------------------------------------------------------------

    @app.post("/api/session", status_code=201)
    def sign_in(body: SignIn, request: Request, response: Response) -> dict[str, str]:
        address, computer = body.email.strip().lower(), request.client.host if request.client else ""
        with database.work() as connection:
            known = connection.execute("SELECT * FROM app.login_record(%s)", [address]).fetchone()
        if not attempts.begin(address, computer):
            raise Refusal(*TOO_MANY_ATTEMPTS)
        try:
            with CHECKING:
                PASSWORDS.verify(known["password_hash"] if known else NOBODY, body.password)
        except argon2.exceptions.VerificationError:
            known = None
        if known is None:
            raise Refusal(401, "wrong_sign_in")
        attempts.succeeded(address, computer)
        token = secrets.token_urlsafe(32)
        with database.work() as connection:
            connection.execute("SELECT app.start_session(%s, %s, %s)", [known["user_id"], hashlib.sha256(token.encode()).digest(), SESSION_MINUTES])
        response.set_cookie(
            COOKIE, token, max_age=SESSION_MINUTES * 60, httponly=True, samesite="strict", secure=request.url.scheme == "https", path="/"
        )
        return {"status": "signed_in"}

    @app.delete("/api/session", status_code=204)
    def sign_out(request: Request, response: Response) -> None:
        with signed_in(request) as connection:
            connection.execute("SELECT app.end_session()")
        response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")

    @app.get("/api/me")
    def me(request: Request) -> dict[str, Any]:
        with signed_in(request) as connection:
            person = one(connection, "SELECT id, name, email FROM app.users WHERE id = app.current_user_id()")
            companies = connection.execute(
                "SELECT c.id, c.name, m.role, ARRAY(SELECT p.name FROM app.permissions p"
                " WHERE c.id IN (SELECT app.companies_with(p.name)) ORDER BY p.name) AS permissions"
                " FROM app.companies c JOIN app.memberships m ON m.company_id = c.id AND m.user_id = app.current_user_id() ORDER BY c.name"
            ).fetchall()
        return {**person, "companies": companies}

    # --- Orders ------------------------------------------------------------------------------------------------------

    @app.get("/api/companies/{company}/orders")
    def list_orders(request: Request, company: UUID) -> list[dict[str, Any]]:
        """The latest ones. The file has all of them."""
        with member(request, company) as connection:
            latest = f"SELECT {ORDER_FIELDS} FROM app.orders WHERE company_id = %s ORDER BY number DESC LIMIT {LISTED}"
            return connection.execute(f"SELECT * FROM ({latest}) AS latest ORDER BY number", [company]).fetchall()

    @app.get("/api/companies/{company}/orders.csv")
    def export_orders(request: Request, company: UUID) -> Response:
        with member(request, company) as connection:
            rows = connection.execute(
                "SELECT number, customer, note, status, amount_cents, refunded_cents FROM app.orders WHERE company_id = %s ORDER BY number",
                [company],
            ).fetchall()
        text = io.StringIO()
        table = csv.writer(text, quoting=csv.QUOTE_ALL)
        table.writerow(["number", "customer", "note", "status", "amount_cents", "refunded_cents"])
        for row in rows:
            table.writerow([harmless(value) for value in row.values()])
        return Response(
            "\ufeff" + text.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="orders.csv"'}
        )

    @app.get("/api/companies/{company}/orders/{order}")
    def read_order(request: Request, company: UUID, order: UUID) -> dict[str, Any]:
        with member(request, company) as connection:
            found = find(connection, company, order)
            found["refunds"] = connection.execute(
                "SELECT amount_cents, reason, created_at FROM app.refunds WHERE company_id = %s AND order_id = %s ORDER BY created_at",
                [company, order],
            ).fetchall()
            found["history"] = connection.execute(
                "SELECT kind, at FROM app.events WHERE company_id = %s AND order_id = %s ORDER BY id", [company, order]
            ).fetchall()
        return found

    @app.post("/api/companies/{company}/orders", status_code=201)
    def create_order(request: Request, company: UUID, body: NewOrder) -> dict[str, Any]:
        with member(request, company) as connection:
            require(connection, company, "orders.edit_draft")
            return one(
                connection,
                f"INSERT INTO app.orders (company_id, customer, note, amount_cents) VALUES (%s, %s, %s, %s) RETURNING {ORDER_FIELDS}",
                [company, body.customer, body.note, body.amount_cents],
            )

    @app.patch("/api/companies/{company}/orders/{order}")
    def edit_order(request: Request, company: UUID, order: UUID, body: OrderChange) -> dict[str, Any]:
        with member(request, company) as connection:
            current = find(connection, company, order)
            if current["status"] == "closed":
                raise Refusal(409, "order_closed")
            require(connection, company, f"orders.edit_{current['status']}")
            # The status is part of the condition: the order may have been sent since it was read above.
            return changed(
                connection.execute(
                    "UPDATE app.orders SET customer = coalesce(%s, customer), note = coalesce(%s, note), amount_cents = coalesce(%s, amount_cents)"
                    f" WHERE company_id = %s AND id = %s AND version = %s AND status = %s RETURNING {ORDER_FIELDS}",
                    [body.customer, body.note, body.amount_cents, company, order, body.version, current["status"]],
                ).fetchone()
            )

    @app.post("/api/companies/{company}/orders/{order}/send")
    def send_order(request: Request, company: UUID, order: UUID, body: Sending) -> dict[str, Any]:
        with member(request, company) as connection:
            if find(connection, company, order)["status"] != "draft":
                raise Refusal(409, "already_sent")
            require(connection, company, "orders.send")
            return changed(
                connection.execute(
                    "UPDATE app.orders SET status = 'sent' WHERE company_id = %s AND id = %s AND version = %s AND status = 'draft'"
                    f" RETURNING {ORDER_FIELDS}",
                    [company, order, body.version],
                ).fetchone()
            )

    @app.post("/api/companies/{company}/orders/{order}/refunds", status_code=201)
    def refund(request: Request, response: Response, company: UUID, order: UUID, body: NewRefund) -> dict[str, Any]:
        """The same request key means the same refund. Sending it again returns the first result and pays nothing more."""
        with member(request, company) as connection:
            find(connection, company, order)
            require(connection, company, "orders.refund")
            made = connection.execute(
                "INSERT INTO app.refunds (company_id, order_id, amount_cents, reason, request_key) VALUES (%s, %s, %s, %s, %s)"
                " ON CONFLICT (company_id, order_id, request_key) DO NOTHING RETURNING id, amount_cents, reason, created_at",
                [company, order, body.amount_cents, body.reason, body.request_key],
            ).fetchone()
            if made is None:
                made = one(
                    connection,
                    "SELECT id, amount_cents, reason, created_at, created_by = app.current_user_id() AS mine FROM app.refunds"
                    " WHERE company_id = %s AND order_id = %s AND request_key = %s",
                    [company, order, body.request_key],
                )
                if not made.pop("mine") or (made["amount_cents"], made["reason"]) != (body.amount_cents, body.reason):
                    raise Refusal(409, "request_key_used")
                response.status_code = 200
            return made

    # --- Members -----------------------------------------------------------------------------------------------------

    @app.get("/api/companies/{company}/members")
    def list_members(request: Request, company: UUID) -> list[dict[str, Any]]:
        with member(request, company) as connection:
            require(connection, company, "members.read")
            return connection.execute(MEMBERS + " ORDER BY u.name", [company]).fetchall()

    @app.put("/api/companies/{company}/members/{person}")
    def change_member(request: Request, company: UUID, person: UUID, body: Annotated[MemberChange, Body()]) -> dict[str, Any]:
        """Takes effect with this answer: whatever the person sends afterwards is judged by the new permissions."""
        with member(request, company) as connection:
            if not one(connection, "SELECT app.may_manage(%s) AS yes", [company])["yes"]:
                raise Refusal(*NOT_ALLOWED)
            if not connection.execute("SELECT FROM app.roles WHERE name = %s", [body.role]).rowcount:
                raise Refusal(422, "unknown_role")
            wanted = sorted(set(body.extra_permissions))
            if connection.execute("SELECT FROM app.permissions WHERE name = ANY(%s)", [wanted]).rowcount != len(wanted):
                raise Refusal(422, "unknown_permission")
            target = [company, person]
            if not connection.execute("SELECT FROM app.memberships WHERE company_id = %s AND user_id = %s", target).rowcount:
                raise Refusal(*NOT_FOUND)
            # The permissions of an owner who steps down come first: afterwards they may not change any more.
            connection.execute(
                "DELETE FROM app.membership_grants WHERE company_id = %s AND user_id = %s AND permission <> ALL(%s)", [*target, wanted]
            )
            connection.execute(
                "INSERT INTO app.membership_grants (company_id, user_id, permission) SELECT %s, %s, unnest(%s::text[]) ON CONFLICT DO NOTHING",
                [*target, wanted],
            )
            changed(
                connection.execute(
                    "UPDATE app.memberships SET role = %s, active = %s WHERE company_id = %s AND user_id = %s AND version = %s RETURNING version",
                    [body.role, body.active, *target, body.version],
                ).fetchone()
            )
            return one(connection, MEMBERS + " AND u.id = %s", target)

    @app.get("/api/demo")
    def demo() -> dict[str, Any]:
        return {"people": demo_people or []}

    app.mount("/", StaticFiles(directory=str(resources.files(__package__).joinpath("web")), html=True), name="web")
    return app


MEMBERS = (
    "SELECT u.id, u.name, u.email, m.role, m.active, m.version, ARRAY(SELECT g.permission FROM app.membership_grants g"
    " WHERE g.company_id = m.company_id AND g.user_id = m.user_id ORDER BY 1) AS extra_permissions"
    " FROM app.memberships m JOIN app.users u ON u.id = m.user_id WHERE m.company_id = %s"
)


def one(connection: Connection, query: str, values: list[Any] | None = None) -> dict[str, Any]:
    row = connection.execute(query, values).fetchone()
    if row is None:
        raise LookupError("a query that always returns a row returned none")
    return dict(row)


def allowed(connection: Connection, company: UUID, permission: str) -> bool:
    return bool(one(connection, "SELECT %s IN (SELECT app.companies_with(%s)) AS yes", [company, permission])["yes"])


def require(connection: Connection, company: UUID, permission: str) -> None:
    """For writes, and for what not every member may see. Holds the permission until the transaction ends."""
    if not one(connection, "SELECT app.may_write(%s, %s) AS yes", [company, permission])["yes"]:
        raise Refusal(*NOT_ALLOWED)


def find(connection: Connection, company: UUID, order: UUID) -> dict[str, Any]:
    row = connection.execute(f"SELECT {ORDER_FIELDS} FROM app.orders WHERE company_id = %s AND id = %s", [company, order]).fetchone()
    if row is None:
        raise Refusal(*NOT_FOUND)
    return dict(row)


def changed(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        raise Refusal(409, "changed_by_someone_else")
    return row


def harmless(value: object) -> object:
    """
    A spreadsheet runs a cell that starts like a formula. Where it separates cells with a semicolon, as in many countries, a
    new cell can also start in the middle of a text, with or without a quotation mark.
    """
    return re.sub(r"(^|[;\t\r\n])(?=[\s\"]*[=+\-@])", r"\1'", value) if isinstance(value, str) else value


@contextmanager
def rules() -> Iterator[None]:
    """Turns a refusal by the database into an answer. Outside the transaction, so that everything in it is undone."""
    try:
        yield
    except psycopg.errors.CheckViolation as violation:
        rule = violation.diag.constraint_name or violation.diag.message_primary or ""
        if rule not in RULES:
            raise
        raise Refusal(*RULES[rule]) from None
    except psycopg.errors.InsufficientPrivilege:
        raise Refusal(*NOT_ALLOWED) from None

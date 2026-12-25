"""The app itself: rules that the review does not cover, and the parts of the server that are not about companies."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from access_review.lab import OrdersDesk
from conftest import Person, member_change
from orders_desk.api import Attempts, create_app, harmless
from orders_desk.db import Database


def test_sign_in_does_not_say_what_was_wrong(lab: OrdersDesk) -> None:
    known = {"email": lab.data.email("omar"), "password": "not the password"}
    unknown = {"email": "nobody@example.com", "password": "not the password"}
    with httpx.Client(base_url=lab.base_url, trust_env=False) as http:
        answers = [http.post("/api/session", json=body) for body in (known, unknown)]
    assert [answer.status_code for answer in answers] == [401, 401]
    assert answers[0].content == answers[1].content


def test_the_session_cookie_is_out_of_reach(lab: OrdersDesk) -> None:
    answer = httpx.post(lab.base_url + "/api/session", json=lab.sign_in_values["omar"], trust_env=False)
    cookie = answer.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert answer.cookies["orders_session"] not in answer.text


def test_only_a_hash_of_the_session_is_stored(sign_in, store: psycopg.Connection) -> None:
    token = sign_in("omar").http.cookies["orders_session"]
    stored = store.execute("SELECT string_agg(to_jsonb(s)::text, ' ') FROM app.sessions s").fetchone()
    assert stored is not None
    assert token not in stored[0]


@pytest.mark.parametrize(
    "headers",
    [{"Origin": "https://elsewhere.example"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "null"}],
)
def test_another_site_cannot_send_requests_for_a_person(sign_in, headers: dict[str, str]) -> None:
    omar = sign_in("omar")
    answer = omar.http.post(omar.path("/orders"), json={"customer": "x", "amount_cents": 100}, headers=headers)
    assert (answer.status_code, answer.json()["code"]) == (403, "other_site")


def test_an_unknown_host_name_is_refused(lab: OrdersDesk) -> None:
    assert httpx.get(lab.base_url + "/api/me", headers={"Host": "elsewhere.example"}, trust_env=False).status_code == 400


def test_answers_with_data_are_not_kept(sign_in) -> None:
    omar = sign_in("omar")
    answer = omar.http.get(omar.path("/orders"))
    assert answer.headers["cache-control"] == "no-store"
    policy = omar.http.get("/").headers["content-security-policy"]
    assert "default-src 'self'" in policy
    assert "unsafe" not in policy


@pytest.mark.parametrize("extra", ["company_id", "status", "refunded_cents", "number", "id", "created_by"])
def test_unknown_and_protected_fields_are_not_accepted(sign_in, extra: str) -> None:
    omar = sign_in("omar")
    assert omar.ask("PATCH", omar.order("cedar.draft"), version=1, note="x", **{extra: "1"}) == (422, "invalid_input")
    assert omar.ask("POST", omar.path("/orders"), customer="x", amount_cents=1, **{extra: "1"}) == (422, "invalid_input")


@pytest.mark.parametrize("amount", [0, -1, 1.5, "100", True, 10**12, None])
def test_amounts_are_whole_and_positive(sign_in, amount: object) -> None:
    omar = sign_in("omar")
    assert omar.ask("POST", omar.path("/orders"), customer="x", amount_cents=amount)[0] == 422


def test_a_refund_never_exceeds_the_order(sign_in) -> None:
    omar = sign_in("omar")
    refunds = omar.order("cedar.sent") + "/refunds"
    assert omar.ask("POST", refunds, amount_cents=40000, reason="x", request_key="first-request")[0] == 201
    assert omar.ask("POST", refunds, amount_cents=8001, reason="x", request_key="second-request") == (409, "refund_exceeds_amount")
    assert omar.ask("POST", refunds, amount_cents=8000, reason="x", request_key="second-request")[0] == 201
    assert omar.ask("PATCH", omar.order("cedar.sent"), version=3, amount_cents=48001) == (409, "amount_is_fixed")


def test_a_request_key_belongs_to_one_refund(sign_in) -> None:
    omar = sign_in("omar")
    refunds = omar.order("cedar.sent") + "/refunds"
    first = omar.http.post(refunds, json={"amount_cents": 100, "reason": "x", "request_key": "same-request"})
    again = omar.http.post(refunds, json={"amount_cents": 100, "reason": "x", "request_key": "same-request"})
    assert first.json()["id"] == again.json()["id"]
    assert omar.ask("POST", refunds, amount_cents=200, reason="x", request_key="same-request") == (409, "request_key_used")


def test_only_a_sent_order_is_refunded(sign_in) -> None:
    omar = sign_in("omar")
    assert omar.ask("POST", omar.order("cedar.draft") + "/refunds", amount_cents=1, reason="x", request_key="some-request")[0] == 409


def test_an_old_version_does_not_overwrite(sign_in) -> None:
    omar = sign_in("omar")
    assert omar.ask("PATCH", omar.order("cedar.draft"), version=1, note="first")[0] == 200
    assert omar.ask("PATCH", omar.order("cedar.draft"), version=1, note="second") == (409, "changed_by_someone_else")
    assert omar.http.get(omar.order("cedar.draft")).json()["note"] == "first"


def test_every_change_names_who_did_it(sign_in, lab: OrdersDesk, store: psycopg.Connection) -> None:
    omar = sign_in("omar")
    omar.ask("PATCH", omar.order("cedar.draft"), version=1, note="x")
    actor, company = store.execute("SELECT actor_id, company_id FROM app.events ORDER BY id DESC LIMIT 1").fetchone() or (None, None)
    assert actor == lab.data.people["omar"]
    assert company == lab.data.companies["cedar"]


def test_two_owners_cannot_both_step_down(sign_in, store: psycopg.Connection) -> None:
    layla = sign_in("layla")
    assert layla.ask("PUT", layla.member("omar"), **member_change("owner"))[0] == 200
    omar = sign_in("omar")
    with ThreadPoolExecutor(2) as pool:
        answers = list(
            pool.map(
                lambda pair: pair[0].ask("PUT", pair[0].member(pair[1]), **member_change("staff", version=2 if pair[1] == "omar" else 1)),
                [(layla, "layla"), (omar, "omar")],
            )
        )
    assert sorted(status for status, _ in answers) == [200, 409], answers
    owners = store.execute("SELECT count(*) FROM app.memberships WHERE company_id = %s AND role = 'owner' AND active", [layla.company]).fetchone()
    assert owners == (1,)


def test_orders_are_numbered_without_gaps_or_doubles(sign_in) -> None:
    omar = sign_in("omar")
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda n: omar.http.post(omar.path("/orders"), json={"customer": f"c{n}", "amount_cents": 100}), range(16)))
    assert sorted(answer.json()["number"] for answer in answers) == list(range(104, 120))


@pytest.mark.parametrize("text", ["=1+1", "+1", "-1", "@SUM(A1)", "\t=1", "\r=1"])
def test_a_spreadsheet_does_not_run_what_somebody_typed(sign_in, text: str) -> None:
    omar = sign_in("omar")
    status, _ = omar.ask("PATCH", omar.order("cedar.draft"), version=1, note=text, customer="Customer")
    if status == 422:
        return  # not accepted in the first place
    rows = list(csv.reader(io.StringIO(omar.http.get(omar.path("/orders.csv")).text.removeprefix("\ufeff"))))
    assert all(not cell.startswith(("=", "+", "-", "@", "\t", "\r")) for row in rows for cell in row)


def test_a_person_sees_only_their_own_companies(sign_in, lab: OrdersDesk) -> None:
    for name, companies in {"nour": {"cedar", "palm"}, "dina": {"palm"}}.items():
        listed = {company["id"] for company in sign_in(name).http.get("/api/me").json()["companies"]}
        assert listed == {str(lab.data.companies[key]) for key in companies}


def test_a_suspended_member_leaves_no_list_behind(sign_in, lab: OrdersDesk) -> None:
    nour, layla = sign_in("nour"), sign_in("layla")
    layla.ask("PUT", layla.member("nour"), **member_change("manager", active=False))
    assert [company["id"] for company in nour.http.get("/api/me").json()["companies"]] == [str(lab.data.companies["palm"])]


def test_an_owner_who_steps_down_keeps_nothing_that_was_taken(sign_in) -> None:
    layla, omar = sign_in("layla"), sign_in("omar")
    refunds = omar.order("cedar.sent") + "/refunds"
    assert layla.ask("PUT", layla.member("omar"), **member_change("owner", extra=["orders.refund"]))[0] == 200
    assert omar.ask("PUT", omar.member("omar"), **member_change("staff", version=2))[0] == 200
    assert omar.ask("POST", refunds, amount_cents=1, reason="x", request_key="some-request") == (403, "not_allowed")


def test_an_owner_who_steps_down_can_keep_one_permission(sign_in) -> None:
    layla, omar = sign_in("layla"), sign_in("omar")
    refunds = omar.order("cedar.sent") + "/refunds"
    assert layla.ask("PUT", layla.member("omar"), **member_change("owner"))[0] == 200
    assert omar.ask("PUT", omar.member("omar"), **member_change("staff", version=2, extra=["orders.refund"]))[0] == 200
    assert omar.ask("POST", refunds, amount_cents=1, reason="x", request_key="some-request")[0] == 201


def test_a_request_key_of_somebody_else_is_not_ones_own(sign_in) -> None:
    omar, nour = sign_in("omar"), sign_in("nour")
    body = {"amount_cents": 100, "reason": "x", "request_key": "same-request"}
    assert omar.ask("POST", omar.order("cedar.sent") + "/refunds", **body)[0] == 201
    assert nour.ask("POST", nour.order("cedar.sent") + "/refunds", **body) == (409, "request_key_used")


def test_a_borrowed_database_is_given_back_as_it_was(lab: OrdersDesk) -> None:
    """Two desks on one server do not meet, and nothing of the second one stays."""
    about = "SELECT has_database_privilege('public', current_database(), 'CONNECT'), has_schema_privilege('public', 'public', 'USAGE')"
    with psycopg.connect(lab.access.admin, autocommit=True) as admin:
        admin.execute("CREATE DATABASE second")
        admin.execute("REVOKE CONNECT ON DATABASE second FROM PUBLIC")
        roles = admin.execute("SELECT count(*) FROM pg_roles").fetchone()
        try:
            address = make_conninfo(lab.access.admin, dbname="second")
            with psycopg.connect(address) as second:
                before = second.execute(about).fetchone()
            with OrdersDesk(address) as other:
                assert httpx.get(other.base_url + "/api/demo", trust_env=False).status_code == 200
                assert httpx.post(lab.base_url + "/api/session", json=lab.sign_in_values["omar"], trust_env=False).status_code == 201
            with psycopg.connect(address) as second:
                after = second.execute(about).fetchone()
                assert second.execute("SELECT count(*) FROM pg_namespace WHERE nspname = 'app'").fetchone() == (0,)
        finally:
            admin.execute("DROP DATABASE second WITH (FORCE)")
        assert admin.execute("SELECT count(*) FROM pg_roles").fetchone() == roles
        assert before == after == (False, True)


def test_the_auditor_cannot_write(lab: OrdersDesk) -> None:
    with psycopg.connect(lab.access.auditor, autocommit=True) as connection:
        connection.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("UPDATE app.orders SET note = 'x'")


@pytest.mark.parametrize(
    "statement",
    [
        "SET ROLE {guard}",
        "ALTER TABLE app.orders DISABLE ROW LEVEL SECURITY",
        "DELETE FROM app.events",
        "UPDATE app.events SET actor_id = NULL",
        "DELETE FROM app.orders",
        "TRUNCATE app.orders",
        "CREATE TABLE app.mine (id int)",
        "CREATE TABLE public.mine (id int)",
        "UPDATE app.role_permissions SET role = 'staff'",
    ],
)
def test_the_servers_login_cannot_change_its_own_limits(lab: OrdersDesk, statement: str) -> None:
    with psycopg.connect(lab.access.app) as connection, pytest.raises(psycopg.errors.InsufficientPrivilege):
        connection.execute(statement.format(guard=lab.access.roles["orders_guard"]))


def test_owners_who_change_each_other_do_not_block_each_other(sign_in, lab: OrdersDesk) -> None:
    layla, omar = sign_in("layla"), sign_in("omar")
    for _ in range(15):
        lab.reset()
        assert layla.ask("PUT", layla.member("omar"), **member_change("owner"))[0] == 200
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(layla.ask, "PUT", layla.member("omar"), **member_change("staff", version=2))
            second = pool.submit(omar.ask, "PUT", omar.member("layla"), **member_change("staff"))
            statuses = sorted((first.result()[0], second.result()[0]))
        assert statuses == [200, 403], statuses


def test_work_and_changes_of_permission_do_not_block_each_other(sign_in, lab: OrdersDesk) -> None:
    layla, nour, omar = sign_in("layla"), sign_in("nour"), sign_in("omar")

    def create(person: Person) -> set[int]:
        return {person.ask("POST", person.path("/orders"), customer="x", amount_cents=1)[0] for _ in range(25)}

    def change() -> set[int]:
        roles = enumerate(["staff", "manager"] * 12, start=1)
        return {layla.ask("PUT", layla.member("nour"), **member_change(role, version=version))[0] for version, role in roles}

    with ThreadPoolExecutor(3) as pool:
        created, others, changes = pool.submit(create, nour), pool.submit(create, omar), pool.submit(change)
        assert (created.result(), others.result(), changes.result()) == ({201}, {201}, {200})


@pytest.mark.parametrize("text", ["a\x00b", "\x00", "a\x07b", "a\x1bb"])
def test_characters_that_nobody_types_are_refused_and_not_an_error(sign_in, lab: OrdersDesk, text: str) -> None:
    omar = sign_in("omar")
    assert omar.ask("PATCH", omar.order("cedar.draft"), version=1, note=text) == (422, "invalid_input")
    assert omar.ask("POST", omar.path("/orders"), customer=text, amount_cents=1) == (422, "invalid_input")
    assert omar.ask("POST", omar.order("cedar.sent") + "/refunds", amount_cents=1, reason=text, request_key="some-request")[0] == 422
    layla = sign_in("layla")
    assert layla.ask("PUT", layla.member("nour"), **member_change(text)) == (422, "invalid_input")
    assert layla.ask("PUT", layla.member("nour"), **member_change("staff", extra=[text])) == (422, "invalid_input")
    assert sign_in(None).ask("POST", "/api/session", email=text, password="x") == (422, "invalid_input")


def test_half_a_character_is_refused_and_not_an_error(sign_in) -> None:
    """Valid in JSON, but no text that could be stored."""
    layla = sign_in("layla")
    body = json.dumps(member_change("a\ud800b"))
    answer = layla.http.put(layla.member("nour"), content=body, headers={"content-type": "application/json"})
    assert (answer.status_code, answer.json()["code"]) == (422, "invalid_input")


@pytest.mark.parametrize("change", [{}, {"note": None}, {"note": "x", "customer": None}])
def test_an_edit_names_what_it_changes(sign_in, store: psycopg.Connection, change: dict[str, object]) -> None:
    omar = sign_in("omar")
    assert omar.ask("PATCH", omar.order("cedar.draft"), version=1, **change) == (422, "invalid_input")
    assert store.execute("SELECT count(*) FROM app.events").fetchone() == (0,)


def test_sending_needs_its_own_permission_in_the_database_too(sign_in, lab: OrdersDesk) -> None:
    session = lab.session_of(sign_in("sara").http.cookies)
    taken = ("staff", "orders.send")
    with psycopg.connect(lab.access.admin, autocommit=True) as admin:
        admin.execute("DELETE FROM app.role_permissions WHERE (role, permission) = (%s, %s)", taken)
        try:
            with psycopg.connect(lab.access.app) as server:
                server.execute("SELECT set_config('app.session', %s, true)", [session])
                order = [lab.data.orders["cedar.draft"]]
                assert server.execute("UPDATE app.orders SET note = 'x' WHERE id = %s", order).rowcount == 1
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    server.execute("UPDATE app.orders SET status = 'sent' WHERE id = %s", order)
        finally:
            admin.execute("INSERT INTO app.role_permissions (role, permission) VALUES (%s, %s)", taken)


# --- What an audit of this repository found, so that it does not come back ---------------------------------------------


def test_the_amount_is_fixed_once_an_order_is_sent(sign_in, store: psycopg.Connection, lab: OrdersDesk) -> None:
    """Otherwise a manager could raise it first and then pay out more than was ever charged."""
    nour = sign_in("nour")
    assert nour.ask("PATCH", nour.order("cedar.sent"), version=1, amount_cents=48001) == (409, "amount_is_fixed")
    assert nour.ask("PATCH", nour.order("cedar.sent"), version=1, note="Second delivery", amount_cents=48000)[0] == 200
    assert nour.ask("PATCH", nour.order("cedar.draft"), version=1, amount_cents=5)[0] == 200
    told = store.execute("SELECT detail->>'amount_cents' FROM app.events ORDER BY id").fetchall()
    assert told == [("48000",), ("5",)]


def test_signing_out_waits_for_a_write_that_has_begun(sign_in, lab: OrdersDesk, store: psycopg.Connection) -> None:
    omar = sign_in("omar")
    session = lab.session_of(omar.http.cookies)
    with psycopg.connect(lab.access.app) as server, ThreadPoolExecutor(1) as pool:
        server.execute("SELECT set_config('app.session', %s, true)", [session])
        assert server.execute("SELECT app.may_write(%s, 'orders.edit_draft')", [omar.company]).fetchone() == (True,)
        leaving = pool.submit(omar.ask, "DELETE", "/api/session")
        time.sleep(0.3)
        assert not leaving.done()
        server.execute("UPDATE app.orders SET note = 'x' WHERE id = %s", [lab.data.orders["cedar.draft"]])
        server.commit()
        assert leaving.result(timeout=10)[0] == 204
    assert store.execute("SELECT actor_id FROM app.events").fetchall() == [(lab.data.people["omar"],)]


def test_nothing_is_written_with_a_session_that_has_ended(sign_in, lab: OrdersDesk) -> None:
    omar = sign_in("omar")
    session = lab.session_of(omar.http.cookies)
    assert omar.ask("DELETE", "/api/session")[0] == 204
    with psycopg.connect(lab.access.app) as server:
        server.execute("SELECT set_config('app.session', %s, true)", [session])
        assert server.execute("SELECT app.may_write(%s, 'orders.edit_draft')", [omar.company]).fetchone() == (False,)


def test_guessing_a_password_ends_after_a_few_tries(desk: OrdersDesk) -> None:
    database = Database(desk.access.app)

    async def guess() -> None:
        # A server of its own: the other tests still have to sign in.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(create_app(database)), base_url="http://127.0.0.1") as browser:

            async def sign_in(email: str, password: str) -> httpx.Response:
                return await browser.post("/api/session", json={"email": email, "password": password})

            for address in (desk.data.email("omar"), "nobody@example.com"):
                tries = [(await sign_in(address, "wrong")).status_code for _ in range(12)]
                assert tries == [401] * 10 + [429] * 2
            # Not even the right one is tried now, and in capitals it is the same address. Somebody else can still sign in.
            right = desk.sign_in_values["omar"]
            assert (await sign_in(right["email"].upper(), right["password"])).json() == {"code": "too_many_attempts"}
            assert (await sign_in(**desk.sign_in_values["layla"])).status_code == 201

    try:
        asyncio.run(guess())
    finally:
        database.close()


def test_failed_tries_are_forgotten_in_time_and_after_success() -> None:
    attempts = Attempts(limit=2, seconds=0.2, remembered=3)
    who = ("omar@example.com", "127.0.0.1")
    assert attempts.begin(*who)
    attempts.succeeded(*who)
    assert [attempts.begin(*who) for _ in range(3)] == [True, True, False]
    time.sleep(0.25)
    assert attempts.begin(*who)
    for number in range(10):
        attempts.begin("", str(number))
    assert len(attempts._times) == 3


def test_one_computer_cannot_try_address_after_address() -> None:
    """Otherwise it could go on until the failures of the first one are forgotten."""
    attempts = Attempts(limit=2, of_a_computer=6)
    assert [attempts.begin("omar", "here") for _ in range(3)] == [True, True, False]
    assert sum(attempts.begin(str(number), "here") for number in range(100)) == 4
    assert attempts.begin("omar", "elsewhere")
    attempts.succeeded("3", "here")  # what succeeds is taken back, and frees one more
    assert [attempts.begin(who, "here") for who in ("omar", "layla", "nour")] == [False, True, False]


def test_nobody_gets_new_tries_with_a_header_or_by_asking_all_at_once() -> None:
    with OrdersDesk() as desk, httpx.Client(base_url=desk.base_url, trust_env=False, timeout=60) as http:

        def guess(number: int) -> int:
            body = {"email": desk.data.email("omar"), "password": "wrong"}
            return http.post("/api/session", json=body, headers={"X-Forwarded-For": f"192.0.2.{number}"}).status_code

        with ThreadPoolExecutor(30) as together:
            answers = Counter(together.map(guess, range(60)))
    assert answers == {401: 10, 429: 50}


def test_a_huge_request_is_not_read(lab: OrdersDesk) -> None:
    big = b'{"email": "' + b"x" * 200_000 + b'", "password": "x"}'

    def in_pieces():
        yield from (big[at : at + 10_000] for at in range(0, len(big), 10_000))

    for content in (big, in_pieces()):  # with a length in front, and without
        answer = httpx.post(f"{lab.base_url}/api/session", content=content, headers={"Content-Type": "application/json"}, trust_env=False)
        assert (answer.status_code, answer.json()) == (413, {"code": "too_large"})
        assert "content-security-policy" in answer.headers


@pytest.mark.parametrize("text", ["=1+1", "a;=1+1", "a; =1+1", "a\n=1+1", "a\t@x", "-1", "x;+1;-2", 'a;"=1+1', 'a; " "@x'])
def test_no_cell_of_the_file_starts_like_a_formula(text: str) -> None:
    safe = str(harmless(text))
    assert not re.search(r"(^|[;\t\r\n])[\s\"]*[=+\-@]", safe)
    assert safe.replace("'", "") == text


def test_text_that_is_no_formula_stays_as_it_is() -> None:
    assert [harmless(text) for text in ("a-b", "1 + 1 = 2", "ref 7f; door 3", 5)] == ["a-b", "1 + 1 = 2", "ref 7f; door 3", 5]


def test_a_long_list_shows_the_latest_and_the_file_all(sign_in, lab: OrdersDesk) -> None:
    omar = sign_in("omar")
    with psycopg.connect(lab.access.admin) as admin:
        admin.execute("SET session_replication_role = replica")
        admin.execute(
            "INSERT INTO app.orders (company_id, number, customer, amount_cents, created_by)"
            " SELECT %s, n, 'c', 1, %s FROM generate_series(1000, 1599) n",
            [omar.company, lab.data.people["omar"]],
        )
    listed = [order["number"] for order in omar.http.get(omar.path("/orders")).json()]
    assert listed == list(range(1100, 1600))
    assert omar.http.get(omar.path("/orders.csv")).text.count("\n") > 600

"""The whole way: a real app, a policy, a verdict. A policy that asks for something else than the app does must fail."""

from __future__ import annotations

import json
import runpy
import secrets
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from psycopg import sql

from access_review import policy as policies
from access_review.connector import Connector, Objects, contains, fill, like
from access_review.evaluate import judge
from access_review.policy import Outcome, Policy, PolicyError
from access_review.record import Verdict
from access_review.report import access_verdict, render, work_verdict
from access_review.runner import Runner, review
from conftest import EXAMPLE, POLICY, Wire


@pytest.fixture(scope="module")
def notes() -> Iterator[Policy]:
    """The notes service from the examples, on a free port, with its policy."""
    server = runpy.run_path(str(EXAMPLE.with_name("app.py")))["serve"](0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    policy, _ = policies.load(EXAMPLE)
    yield policy.model_copy(update={"base_url": f"http://127.0.0.1:{server.server_port}"})
    server.shutdown()
    server.server_close()
    thread.join()


def changed(policy: Policy, change: Any) -> Policy:
    data = policy.model_dump(by_alias=True, mode="json")
    change(data)
    return Policy.model_validate(data)


def test_an_app_that_has_nothing_in_common_with_the_orders_desk(notes: Policy) -> None:
    run = review(notes, "")
    assert {case.verdict for case in run.cases} == {Verdict.PASS}
    assert len(run.cases) == 13


def test_a_report_does_not_claim_to_have_read_a_database(notes: Policy) -> None:
    page = render(review(notes, ""), ("en",))
    assert "The database was not read in this review" in page
    assert "nothing in the database changed" not in page


@pytest.mark.parametrize("row", ["read", "write"])
@pytest.mark.parametrize("actor", ["reader", "outsider", "nobody"])
def test_a_stricter_or_wider_rule_fails(notes: Policy, row: str, actor: str) -> None:
    def other(data: dict[str, Any]) -> None:
        expected = data["matrix"]["rows"][row]["expect"]
        expected[actor] = "refused" if expected[actor] == "allowed" else "allowed"

    run = review(changed(notes, other), "")
    assert [case.id for case in run.cases if case.verdict is Verdict.FAIL] == [f"{row}/red/{actor}"]


def test_refused_in_another_way_is_not_called_a_breach(notes: Policy) -> None:
    """The policy expects 403 for the other team, the app answers 404. That is a difference, but nobody got anything."""
    run = review(changed(notes, lambda d: d["matrix"]["rows"]["read"]["expect"].update(outsider="refused")), "")
    page = render(run, ("en",))
    assert access_verdict(run) is Verdict.FAIL
    assert "nothing outside a person’s permissions succeeded" in page
    assert "Something succeeded that should have been refused" not in page


def test_text_of_the_other_team_is_a_leak(notes: Policy) -> None:
    """The policy says that Eva belongs to neither team. What she gets from her own list then counts as leaked."""
    run = review(changed(notes, lambda d: d["people"]["eva"].update(companies=[])), "")
    problems = [problem.code for case in run.cases for step in case.steps for problem in step.problems]
    assert problems == ["leaked"]
    assert access_verdict(run) is Verdict.FAIL


def test_an_app_that_is_not_there_is_not_a_pass(notes: Policy) -> None:
    gone = notes.model_copy(update={"base_url": "http://127.0.0.1:9", "reset": None})
    run = review(gone, "")
    assert {case.verdict for case in run.cases} == {Verdict.INCONCLUSIVE}
    assert access_verdict(run) is work_verdict(run) is Verdict.INCONCLUSIVE


def test_the_stored_data_decides_and_not_only_the_answer() -> None:
    """The app does what it should. The policy says that an edit changes a membership as well, and only the store can tell."""
    policy, _ = policies.load(POLICY)
    data = policy.model_dump(by_alias=True, mode="json")
    data["operations"]["edit_order"]["changes"] = {"orders": 1, "events": 1, "memberships": 1}
    data.update(scenarios={}, database={}, screen=None, investigated={}, requirements={})
    data["matrix"]["rows"] = {name: data["matrix"]["rows"][name] for name in ("edit_draft", "list_orders")}
    data["operations"] = {name: data["operations"][name] for name in ("edit_order", "list_orders")}
    data["storage"]["tables"] = {name: data["storage"]["tables"][name] for name in ("orders", "events", "memberships")}
    data["storage"]["not_reset"] = []
    run = review(Policy.model_validate(data), "")
    failed = {case.actor for case in run.cases if case.verdict is Verdict.FAIL}
    assert failed == {"owner", "manager", "staff"}
    assert {problem.code for case in run.cases for step in case.steps for problem in step.problems} == {"store"}


def test_a_person_who_cannot_sign_in_stops_the_review(lab: Any) -> None:
    policy, _ = policies.load(POLICY)
    runner = Runner(policy, lab)
    lab_values = lab.sign_in_values
    runner.connector._people = {**lab_values, "omar": {**lab_values["omar"], "password": "wrong"}}
    try:
        with pytest.raises(PolicyError, match="Omar cannot sign in: HTTP 401"):
            runner.connector.client("omar")
    finally:
        runner.close()


# --- What would not be a review ---------------------------------------------------------------------------------------


def verdicts(policy: Policy) -> dict[str, str]:
    return {case.id: case.verdict.value for case in review(policy, "").cases}


def test_somebody_who_was_never_signed_in_is_not_evidence(notes: Policy) -> None:
    """Eva's token is wrong. That she is refused everywhere says nothing about permissions."""

    def wrong(data: dict[str, Any]) -> None:
        data["people"]["eva"]["headers"]["Authorization"] = "Bearer expired"
        data["outcomes"].update(signed_out=[402], hidden=[404, 401])
        for row in data["matrix"]["rows"].values():
            row["expect"]["nobody"] = "hidden"
        data["scenarios"]["own-list"]["steps"].pop()

    found = verdicts(changed(notes, wrong))
    assert found["read/red/outsider"] == "INCONCLUSIVE"
    assert found["read/red/editor"] == "PASS"


def test_a_page_that_is_open_to_everybody_proves_no_session(notes: Policy) -> None:
    """Eva's token has expired. That she still gets a page which nobody has to sign in for must not make up for it."""

    def wrong(data: dict[str, Any]) -> None:
        data["people"]["eva"]["headers"]["Authorization"] = "Bearer expired"
        data["outcomes"].update(signed_out=[402], refused=[403, 401], hidden=[404])
        data["operations"]["start"] = {"title": {"en": "x"}, "request": {"method": "POST", "path": "/start-again"}}
        data["matrix"]["actors"] = [actor for actor in data["matrix"]["actors"] if actor["id"] in ("editor", "outsider")]
        data["matrix"]["companies"] = {"red": {"editor": "ana", "outsider": "eva"}}
        data["matrix"]["rows"] = {
            "read": {"do": "read", "on": "note", "expect": {"editor": "allowed", "outsider": "refused"}},
            "start": {"do": "start", "expect": {"editor": "allowed", "outsider": "allowed"}},
        }
        data["operations"] = {name: data["operations"][name] for name in ("read", "start", "list")}
        data["scenarios"]["own-list"]["steps"].pop()

    found = verdicts(changed(notes, wrong))
    assert found["start/red/outsider"] == "PASS"
    assert found["read/red/outsider"] == "INCONCLUSIVE"


@pytest.mark.parametrize("identifier", ["999", "@blue.note"])
def test_a_scenario_also_needs_a_record_that_is_there(notes: Policy, identifier: str) -> None:
    """Another record under one's own address. Nobody else in this policy opens the note of the blue team."""

    def ask(data: dict[str, Any]) -> None:
        step = {"as": "ana", "do": "read", "on": "red.note", "with": {"id": identifier}, "expect": "hidden", "note": {"en": "x"}}
        data["scenarios"]["other"] = {"title": {"en": "x"}, "question": {"en": "x"}, "steps": [step]}

    def and_a_witness(data: dict[str, Any]) -> None:
        ask(data)
        data["scenarios"]["other"]["steps"].append({"as": "eva", "do": "read", "on": "blue.note", "expect": "allowed", "note": {"en": "x"}})

    assert verdicts(changed(notes, ask))["other"] == "INCONCLUSIVE"
    assert verdicts(changed(notes, and_a_witness))["other"] == ("PASS" if identifier == "@blue.note" else "INCONCLUSIVE")


def test_a_record_that_was_deleted_in_between_is_not_evidence(notes: Policy) -> None:
    """The other team gets "not found" in a scenario, and nobody opens the note there. That it can be opened elsewhere is no help."""

    def ask(data: dict[str, Any]) -> None:
        step = {"as": "eva", "do": "write", "on": "red.note", "expect": "hidden", "note": {"en": "x"}}
        data["scenarios"]["other"] = {"title": {"en": "x"}, "question": {"en": "x"}, "steps": [step]}
        data["operations"]["read"]["request"]["method"] = "POST"  # so that no witness can be asked
        data["outcomes"]["hidden"] = [404]
        data["matrix"]["rows"] = {"write": data["matrix"]["rows"]["write"]}
        data["operations"] = {name: data["operations"][name] for name in ("write", "list")}

    found = verdicts(changed(notes, ask))
    assert found["write/red/outsider"] == "PASS"  # an editor changed the note afterwards, on the same data
    assert found["other"] == "INCONCLUSIVE"


def test_signing_out_in_the_table_does_not_disturb_the_others(lab: Any) -> None:
    policy, _ = policies.load(POLICY)
    data = policy.model_dump(by_alias=True, mode="json")
    everybody = dict.fromkeys(["owner", "manager", "staff", "outsider"], "allowed") | {"nobody": "signed_out"}
    data["matrix"]["rows"] = {"sign_out": {"do": "sign_out", "expect": everybody}, "edit_sent": data["matrix"]["rows"]["edit_sent"]}
    data["operations"] = {name: data["operations"][name] for name in ("sign_out", "edit_order")}
    data.update(scenarios={}, database={}, screen=None, investigated={}, requirements={})
    runner = Runner(Policy.model_validate(data), lab)
    try:
        found = {case.id: case.steps[0].answers[0].status for case in runner.run()}
    finally:
        runner.close()
    assert found["edit_sent/cedar/owner"] == 200
    assert 401 not in {status for name, status in found.items() if not name.endswith("nobody")}


def test_a_database_check_needs_a_valid_session(lab: Any) -> None:
    """A stranger finds nothing either."""
    policy, _ = policies.load(POLICY)
    runner = Runner(policy, lab)
    try:
        runner.connector.sign_in_everybody()
        lab.do("expire_session layla")
        cases = judge([runner._database_case("change-order")], policy, [], [])
    finally:
        runner.close()
    assert next(case.verdict for case in cases if case.id == "change-order") is Verdict.INCONCLUSIVE


def test_a_record_that_is_not_there_is_not_evidence(notes: Policy) -> None:
    def gone(data: dict[str, Any]) -> None:
        data["objects"]["red.old"] = {"company": "red", "id": "77"}
        data["matrix"]["rows"] = {
            "old": {"do": "read", "on": "old", "expect": dict.fromkeys(["editor", "reader", "outsider"], "hidden") | {"nobody": "signed_out"}}
        }
        data["operations"] = {name: data["operations"][name] for name in ("read", "list")}
        data["operations"]["read"]["shows"] = []

    found = verdicts(changed(notes, gone))
    assert found["old/red/outsider"] == "INCONCLUSIVE"


@pytest.mark.parametrize(
    ("mark", "text"),
    [
        ("خطة الفريق 7f3a", json.dumps({"hint": "خطة الفريق 7f3a"})),  # JSON that escapes every Arabic letter
        ('Plan "A" 7f3a', json.dumps({"hint": 'Plan "A" 7f3a'})),
        ("Fish & Chips 7f3a", "<p>Fish &amp; Chips 7f3a</p>"),
        ("خطة الفريق 7f3a", "<!-- " + json.dumps("خطة الفريق 7f3a") + " -->"),  # and JSON that does not call itself JSON
    ],
)
def test_a_leak_is_found_however_the_text_is_written(mark: str, text: str) -> None:
    kind = "application/json" if text.startswith("{") else "text/html"
    assert contains(httpx.Response(403, headers={"content-type": kind}, text=text), mark)
    assert not contains(httpx.Response(403, headers={"content-type": kind}, text=text), "something else")


def test_a_leak_in_a_header_is_found() -> None:
    answer = httpx.Response(403, headers={"content-disposition": "attachment; filename*=UTF-8''Red%20plan%207f3a.pdf"})
    assert contains(answer, "Red plan 7f3a")


def test_after_signing_out_the_old_session_is_really_used(monkeypatch: pytest.MonkeyPatch, lab: Any) -> None:
    """The server's answer tells the browser to forget the cookie. The review sends it all the same."""
    policy, _ = policies.load(POLICY)
    runner = Runner(policy, lab)
    sent: list[str | None] = []
    send = httpx.Client.send

    def listen(self: httpx.Client, request: httpx.Request, **more: Any) -> httpx.Response:
        if request.url.path.endswith("/orders"):
            sent.append(request.headers.get("cookie"))
        return send(self, request, **more)

    monkeypatch.setattr(httpx.Client, "send", listen)
    try:
        before = runner.connector.call("sara", "list_orders", "cedar", {}, 0)
        assert runner.connector.call("sara", "sign_out", "cedar", {}, 0).outcome is Outcome.ALLOWED
        after = runner.connector.call("sara", "list_orders", "cedar", {}, 0)
    finally:
        runner.close()
    assert (before.outcome, after.outcome) == (Outcome.ALLOWED, Outcome.SIGNED_OUT)
    assert sent[0] is not None
    assert sent[0] == sent[1]


# --- Every row level policy matters -------------------------------------------------------------------------------------


def test_the_database_checks_would_notice_each_missing_policy(desk: Any) -> None:
    """Each policy of the database is opened in turn, in the temporary database of this test. At least one check has to fail."""
    said_twice = [
        "memberships.manage WITH CHECK",  # the server may not write company_id, so a row that may be changed stays where it is
        "orders.change WITH CHECK",  # a trigger checks the change of status as well
    ]
    policy, _ = policies.load(POLICY)
    runner = Runner(policy, desk)
    unnoticed = []
    with psycopg.connect(desk.access.admin, autocommit=True) as admin:
        query = "SELECT tablename, policyname, qual, with_check FROM pg_policies WHERE schemaname = 'app' ORDER BY 1, 2"
        found = admin.execute(query).fetchall()
        assert len(found) == 13
        try:
            for table, name, using, check in found:
                change = sql.SQL("ALTER POLICY {} ON app.{}").format(sql.Identifier(name), sql.Identifier(table))
                for part, value in (("USING", using), ("WITH CHECK", check)):
                    if value is None:
                        continue
                    admin.execute(change + sql.SQL(f" {part} (true)"))
                    cases = [runner._database_case(one) for one in policy.database]
                    failed = [case for case in judge(cases, policy, [], []) if case.kind == "database" and case.verdict is Verdict.FAIL]
                    if not failed:
                        unnoticed.append(f"{table}.{name} {part}")
                    admin.execute(change + sql.SQL(f" {part} ({value})"))
        finally:
            runner.close()
    assert unnoticed == said_twice


# --- The connector alone ----------------------------------------------------------------------------------------------


def connector(notes: Policy, answer: Any) -> Connector:
    made = Connector(notes, "http://127.0.0.1", Objects(notes.objects, {}), {})
    made._clients["ana"] = httpx.Client(base_url="http://127.0.0.1", transport=Wire(answer))
    return made


@pytest.mark.parametrize(
    ("body", "same"),
    [
        (lambda number: {"code": "not_found"}, True),
        (lambda number: {"code": "not_found", "asked": number}, True),  # repeating the question is no difference
        (lambda number: {"code": "E202"}, True),  # neither is a 2 that has nothing to do with note 2
        (lambda number: {"code": "not_found", "request": secrets.token_hex(8)}, True),  # nor what is different every time
        (lambda number: {"code": "not_found", "hint": "wrong team" if number == "2" else "no such note"}, False),
        (lambda number: {"code": "not_found", "request": secrets.token_hex(8), "team": "blue" if number == "2" else "none"}, False),
    ],
)
def test_a_hidden_record_is_compared_with_one_that_does_not_exist(notes: Policy, body: Any, same: bool) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json=body(request.url.path.rpartition("/")[2]))

    made = connector(notes, answer)
    seen = made.call("ana", "read", "blue.note", {}, 0)
    made.close()
    assert seen.outcome is Outcome.HIDDEN
    assert (seen.compared, seen.like_unknown) == (True, same)


def test_a_short_identifier_that_also_stands_in_an_address_is_no_difference(notes: Policy) -> None:
    """Gitea names its own address in every refusal, and there the 1 of 127.0.0.1 is no answer to a question for issue 1."""
    notes = notes.model_copy(update={"objects": {**notes.objects, "blue.note": {**notes.objects["blue.note"], "id": "1"}}})
    made = connector(notes, lambda request: httpx.Response(404, json={"message": "Not Found", "url": "http://127.0.0.1:3000/api"}))
    assert made.call("ana", "read", "blue.note", {}, 0).like_unknown is True
    made.close()


def test_a_header_can_give_a_hidden_record_away(notes: Policy) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        headers = {"X-Reason": "other-team"} if request.url.path.endswith("/2") else {}
        return httpx.Response(404, headers=headers, json={"code": "not_found"})

    made = connector(notes, answer)
    assert made.call("ana", "read", "blue.note", {}, 0).like_unknown is False
    made.close()


@pytest.mark.parametrize(
    "header",
    [
        lambda: {"X-Response-Time": f"{secrets.randbelow(3000) / 1000}ms"},
        lambda: {"X-Served-By": f"web-{secrets.randbelow(2)}"},
        lambda: {"X-Nonce": secrets.token_urlsafe(9)},
        lambda: {"Server-Timing": f"app;dur={secrets.randbelow(4)}"},
    ],
)
def test_harmless_differences_never_look_like_a_leak(notes: Policy, header: Callable[[], dict[str, str]]) -> None:
    made = connector(notes, lambda request: httpx.Response(404, headers=header(), json={"code": "not_found", "id": secrets.token_urlsafe(9)}))
    assert {made.call("ana", "read", "blue.note", {}, 0).like_unknown for _ in range(150)} == {True}
    made.close()


def test_a_comparison_that_breaks_off_is_no_result(notes: Policy) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/2"):
            raise httpx.ReadTimeout("slow")
        return httpx.Response(404, json={"code": "not_found"})

    made = connector(notes, answer)
    seen = made.call("ana", "read", "blue.note", {}, 0)
    made.close()
    assert (seen.compared, seen.like_unknown) == (True, None)


def test_no_request_leaves_the_app(notes: Policy) -> None:
    """The policy refuses such a path already. This is the last look before the person's token would be sent."""
    made = connector(notes, lambda request: pytest.fail("sent"))
    away = policies.Request.model_construct(method="GET", path="http://elsewhere.example/x", body=None)
    with pytest.raises(PolicyError, match="would have left"):
        made._request(made.client("ana"), away, {})
    made.close()


def test_an_answer_that_the_policy_does_not_know_is_not_judged(notes: Policy) -> None:
    made = connector(notes, lambda request: httpx.Response(302, headers={"Location": "/sign-in"}))
    seen = made.call("ana", "read", "red.note", {}, 0)
    made.close()
    assert (seen.status, seen.outcome) == (302, None)


def test_values_keep_their_type() -> None:
    assert fill({"version": "{version}", "text": "v{version}"}, {"version": 3}) == {"version": 3, "text": "v3"}
    with pytest.raises(PolicyError, match="missing"):
        fill("{missing}", {})


@pytest.mark.parametrize("identifier", ["17", "8f14e45f-ceea-467f-ab12-0123456789ab", "ORD-7f3a", "s1"])
def test_an_unknown_identifier_looks_like_a_real_one(identifier: str) -> None:
    other = like(identifier)
    assert len(other) >= 9
    assert other != identifier
    assert other.isdecimal() == identifier.isdecimal()
    assert other.count("-") == identifier.count("-")


def test_requests_do_not_leave_through_a_proxy(notes: Policy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    assert {case.verdict for case in review(notes, "").cases} == {Verdict.PASS}


def test_the_record_can_be_read_by_other_programs(run: Any, tmp_path: Path) -> None:
    data = json.loads(run.text())
    assert data["format"] == 1
    assert {case["verdict"] for case in data["cases"]} == {"PASS"}

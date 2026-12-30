"""
What an audit of this repository found in the review itself. Each of these could have let something pass without proof, or
shown what should stay private. The tests keep them from coming back.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import threading
import time
import tracemalloc
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import httpx
import psycopg
import pytest

from access_review import connector as connectors
from access_review.cli import DATABASE, main, printable
from access_review.connector import Connector, Objects
from access_review.evaluate import Context, judge_step, open_run
from access_review.policy import Outcome, Policy, PolicyError, Request, from_environment
from access_review.record import Answer, Run, StepResult, Verdict
from access_review.report import access_verdict, render
from access_review.runner import Runner, review
from access_review.storage import Store, Unreadable, home, was_hit
from conftest import Wire

EN = {"en": "x"}


class Shelf(ThreadingHTTPServer):
    """
    A tiny app for these tests: two teams, their notes in an SQLite file, and one odd habit at a time. All of it is made up
    and only listens on this computer.
    """

    daemon_threads = True

    def __init__(self, file: Path, habit: str) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.file, self.habit, self.resets, self.last = file, habit, 0, ""
        self.write(
            ("CREATE TABLE notes (id INTEGER PRIMARY KEY, team TEXT, text TEXT)", ()),
            ("CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT)", ()),
        )
        self.start_again()

    def write(self, *statements: tuple[str, tuple[Any, ...]]) -> None:
        base = sqlite3.connect(self.file, timeout=10)
        with base:
            for statement, values in statements:
                base.execute(statement, values)
        base.close()

    def start_again(self) -> None:
        settings = [] if self.habit == "forgets a setting" else [("DELETE FROM settings", ()), ("INSERT INTO settings VALUES ('sharing', 'off')", ())]
        if self.resets == 0:
            settings = [("INSERT INTO settings VALUES ('sharing', 'off')", ())]
        notes = [(1, "red", "Red plan 7f3a"), (2, "blue", "Blue plan c91e"), (3, "red", "Second red note")]
        self.write(("DELETE FROM notes", ()), *settings, *(("INSERT INTO notes VALUES (?, ?, ?)", note) for note in notes))
        self.resets += 1


class Handler(BaseHTTPRequestHandler):
    server: Shelf
    TEAMS: ClassVar = {"token-of-ana": "red", "token-of-eva": "blue"}

    def log_message(self, *_: object) -> None:
        pass

    def answer(self, status: int, **body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> dict[str, Any]:
        return dict(json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}"))

    def do_POST(self) -> None:
        body, habit = self.body(), self.server.habit
        if self.path == "/start-again":
            if habit == "stumbles" and self.server.resets % 2 == 1 and self.server.last != "stumbled":
                self.server.last = "stumbled"
                return self.answer(500)
            self.server.last = ""
            self.server.start_again()
            return self.answer(200)
        if self.path == "/open":  # names the note in the body
            return self.show(int(body["note"]))
        self.server.write(("UPDATE settings SET value = 'on'", ()))
        return self.answer(200)

    def team(self) -> str | None:
        return self.TEAMS.get((self.headers.get("Authorization") or "").removeprefix("Bearer "))

    def show(self, number: int) -> None:
        base = sqlite3.connect(self.server.file)
        row = base.execute("SELECT team, text FROM notes WHERE id = ?", (number,)).fetchone()
        base.close()
        habit, team = self.server.habit, self.team()
        if row and habit == "one is public" and number == 2:
            return self.answer(200, text=row[1])
        if row and habit == "open to everybody":
            return self.answer(200, text=row[1])
        if team is None:
            return self.answer(404 if habit == "one is public" else 401)
        if row is None or row[0] != team:
            return self.answer(404, hint="other team" if row and habit == "talks" else "unknown")
        return self.answer(200, text=row[1])

    def do_GET(self) -> None:
        self.show(int(self.path.rpartition("/")[2]))

    def do_PUT(self) -> None:
        text, number, habit = self.body()["text"], int(self.path.rpartition("/")[2]), self.server.habit
        if self.team() != "red" or number == 2:
            if habit == "does it later":
                threading.Timer(0.15, self.server.write, [("UPDATE notes SET text = ? WHERE id = ?", (text, number))]).start()
            self.answer(404 if self.team() else 401, hint="unknown")
            return None
        self.server.write(("UPDATE notes SET text = ? WHERE id = ?", (text, 3 if habit == "takes the wrong one" else number)))
        return self.answer(200)


@pytest.fixture
def shelf(tmp_path: Path) -> Iterator[Any]:
    servers: list[Shelf] = []

    def one(habit: str = "", **more: Any) -> Policy:
        server = Shelf(tmp_path / f"{len(servers)}.db", habit)
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        everybody = {"owner": "allowed", "outsider": "hidden", "nobody": "signed_out"}
        data: dict[str, Any] = {
            "format": 1,
            "name": "shelf",
            "version": "1",
            "title": EN,
            "base_url": f"http://127.0.0.1:{server.server_port}",
            "outcomes": {"allowed": [200], "refused": [403], "hidden": [404], "conflict": [409], "rejected": [400], "signed_out": [401]},
            "reset": {"method": "POST", "path": "/start-again"},
            "people": {
                "ana": {"name": "Ana", "companies": ["red"], "headers": {"Authorization": "Bearer token-of-ana"}},
                "eva": {"name": "Eva", "companies": ["blue"], "headers": {"Authorization": "Bearer token-of-eva"}},
            },
            "objects": {
                "red": {"company": "red"},
                "red.note": {"company": "red", "id": "1", "mark": "Red plan 7f3a"},
                "blue": {"company": "blue"},
                "blue.note": {"company": "blue", "id": "2", "mark": "Blue plan c91e"},
            },
            "operations": {
                "read": {"title": EN, "request": {"method": "GET", "path": "/notes/{id}"}, "shows": ["self"]},
                "write": {"title": EN, "request": {"method": "PUT", "path": "/notes/{id}", "body": {"text": "{text}"}}, "changes": {"notes": 1}},
            },
            "matrix": {
                "title": EN,
                "actors": [{"id": name, "title": EN} for name in everybody],
                "companies": {"red": {"owner": "ana", "outsider": "eva", "nobody": None}},
                "rows": {"read": {"do": "read", "on": "note", "expect": everybody}, "write": {"do": "write", "on": "note", "expect": everybody}},
            },
            "scenarios": {
                "own": {"title": EN, "question": EN, "steps": [{"as": "eva", "do": "read", "on": "blue.note", "expect": "allowed", "note": EN}]}
            },
            "storage": {
                "url": f"sqlite:///{(tmp_path / f'{len(servers) - 1}.db').as_posix()}",
                "tables": {"notes": "SELECT id, team, text FROM notes", "settings": "SELECT name, NULL, value FROM settings"},
            },
        }
        change = more.pop("change", None)
        if change:
            change(data)
        return Policy.model_validate(data)

    yield one
    for server in servers:
        server.shutdown()
        server.server_close()


def found(policy: Policy) -> dict[str, tuple[str, list[str]]]:
    """Every check that did not pass, with its verdict and the reasons."""
    return {
        case.id: (case.verdict.value, [problem.code for step in case.steps for problem in step.problems])
        for case in review(policy, "").cases
        if case.verdict is not Verdict.PASS
    }


def test_an_app_with_an_sqlite_file_can_be_reviewed_too(shelf: Any) -> None:
    run = review(shelf(), "")
    assert {case.verdict for case in run.cases} == {Verdict.PASS}
    assert (run.database or "").startswith("SQLite 3.")
    write = next(case for case in run.cases if case.id == "write/red/owner").steps[0]
    assert (write.changes, write.answers[0].hit) == ({"red": {"notes": 1}}, True)


def test_the_review_cannot_change_the_file(shelf: Any) -> None:
    def spoil(data: dict[str, Any]) -> None:
        data["storage"]["tables"]["notes"] = "DELETE FROM notes RETURNING id, team, text"

    with pytest.raises(PolicyError, match=r"storage\.tables\.notes: attempt to write a readonly database"):
        review(shelf(change=spoil), "")


# --- Evidence that was not evidence -----------------------------------------------------------------------------------


def test_a_success_that_changed_another_record_fails(shelf: Any) -> None:
    """One row of the right company changed, as expected. Only it is not the one that was asked for."""
    assert found(shelf("takes the wrong one")) == {"write/red/owner": ("FAIL", ["other_record"])}


def test_a_refusal_that_is_carried_out_later_fails(shelf: Any) -> None:
    def ask_once(data: dict[str, Any]) -> None:
        step = {"as": "eva", "do": "write", "on": "red.note", "expect": "hidden", "note": EN}
        data["scenarios"]["later"] = {"title": EN, "question": EN, "steps": [step]}

    policy = shelf("does it later", change=ask_once)
    runner = Runner(policy, None)
    look_again = runner._look_again

    def after_a_moment(*now: Any) -> None:
        time.sleep(0.4)
        look_again(*now)

    runner._look_again = after_a_moment  # type: ignore[method-assign]
    try:
        case = runner._scenario("later", policy.scenarios["later"])
    finally:
        runner.close()
    assert (case.steps[0].changes, case.steps[0].later) == ({}, {"red": {"notes": 1}})


def test_the_second_look_counts_every_table_that_the_reset_brings_back(shelf: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def leave(data: dict[str, Any]) -> None:
        data["storage"]["not_reset"] = ["settings"]

    for change, noticed in ((None, {"shared": {"settings": 1}}), (leave, {})):
        runner = Runner(shelf(change=change), None)
        assert runner.store
        step, then = StepResult(number=1), runner.store.picture()
        runner._watched = (step, then)
        runner._look_again({**then, "settings": {}})
        assert step.later == noticed
        # And if there is nothing to look at, that is not the same as no change.
        runner._watched = (step, then)
        with monkeypatch.context() as patch:
            patch.setattr(runner, "picture", lambda: None)
            runner._look_again()
        assert step.later is None
        runner.close()


def test_what_changes_later_is_wrong_after_a_refusal_and_unclear_after_a_success() -> None:
    good = Context({("omar", 1): [0.5, 2]}, {"cedar.sent": 2})
    base: dict[str, Any] = {"who": "omar", "do": "edit", "on": "cedar.sent", "target": "cedar.sent", "method": "PUT", "path": "/", "started": 1}
    for outcome, later, verdict, code in (
        (Outcome.REFUSED, {"cedar": {"orders": 1}}, "FAIL", "later"),
        (Outcome.ALLOWED, {"cedar": {"orders": 1}}, "INCONCLUSIVE", "still_at_work"),
        (Outcome.REFUSED, {"shared": {"users": 1}}, "INCONCLUSIVE", "still_at_work"),
        (Outcome.REFUSED, None, "INCONCLUSIVE", "store_not_read"),
    ):
        step = StepResult(number=1, companies=["cedar"], expected=outcome, answers=[Answer(**base, outcome=outcome)], changes={}, later=later)
        result, problems = judge_step(step, good)
        assert (result.value, [problem.code for problem in problems]) == (verdict, [code])


def test_a_new_session_proves_nothing_about_the_old_one() -> None:
    answer = Answer(who="omar", do="x", on="cedar.sent", target="cedar.sent", method="GET", path="/", outcome=Outcome.REFUSED, started=1)
    step = StepResult(number=1, companies=["cedar"], expected=Outcome.REFUSED, answers=[answer], changes={})
    verdict, problems = judge_step(step, Context({("omar", 2): [2]}, {"cedar.sent": 2}))
    assert (verdict, [problem.code for problem in problems]) == (Verdict.INCONCLUSIVE, ["never_worked"])


def test_a_public_record_proves_no_session(shelf: Any) -> None:
    """Eva's token has expired. She opens a public note with the same operation that nobody may use for the private one."""

    def expired(data: dict[str, Any]) -> None:
        data["people"]["eva"]["headers"]["Authorization"] = "Bearer expired"
        data["matrix"]["rows"] = {"read": {"do": "read", "on": "note", "expect": {"owner": "allowed", "outsider": "hidden", "nobody": "hidden"}}}
        data["operations"].pop("write")

    assert found(shelf("one is public", change=expired))["read/red/outsider"] == ("INCONCLUSIVE", ["never_worked"])


def test_what_the_review_learns_by_the_way_counts(shelf: Any) -> None:
    """No row of this policy asks what somebody without a session gets. The review asks for its own purposes, and gets the text."""

    def nobody_asks(data: dict[str, Any]) -> None:
        data["matrix"]["actors"].pop()
        data["matrix"]["companies"]["red"].pop("nobody")
        data["operations"]["see"] = {"title": EN, "request": {"method": "GET", "path": "/notes/{id}"}}
        data["matrix"]["rows"] = {"write": {"do": "write", "on": "note", "expect": {"owner": "allowed", "outsider": "hidden"}}}
        data["scenarios"]["own"]["steps"] += [{"as": "ana", "do": "see", "on": "red.note", "expect": "allowed", "note": EN}]

    run = review(shelf("open to everybody", change=nobody_asks), "")
    leaks = [case for case in run.cases if case.kind == "control"]
    assert {case.verdict for case in leaks} == {Verdict.FAIL}
    assert access_verdict(run) is Verdict.FAIL
    assert "without signing in" in render(run, ("en",))
    again = open_run(run.text())
    assert [case.id for case in again.cases] == [case.id for case in run.cases]


def test_a_record_that_the_body_names_is_compared_as_well(shelf: Any) -> None:
    def in_the_body(data: dict[str, Any]) -> None:
        data["operations"]["read"]["request"] = {"method": "POST", "path": "/open", "body": {"note": "{id}"}}
        data["matrix"]["companies"]["blue"] = {"owner": "eva", "outsider": "ana", "nobody": None}
        data["matrix"]["rows"].pop("write")
        data["operations"].pop("write")

    assert found(shelf(change=in_the_body)) == {}
    talks = found(shelf("talks", change=in_the_body))
    assert talks == {f"read/{team}/outsider": ("FAIL", ["reveals_existence"]) for team in ("red", "blue")}


def test_somebody_who_has_left_may_not_see_the_company_any_more(shelf: Any) -> None:
    def leaves(data: dict[str, Any]) -> None:
        read = {"as": "ana", "do": "read", "on": "red.note", "expect": "allowed", "note": EN}
        steps = [{**read, "leaves": {"ana": "red"}}, read, {**read, "returns": {"ana": "red"}}, read]
        data["scenarios"]["left"] = {"title": EN, "question": EN, "steps": steps}

    run = review(shelf(change=leaves), "")
    left = next(case for case in run.cases if case.id == "left")
    assert [step.verdict.value for step in left.steps] == ["PASS", "FAIL", "FAIL", "PASS"]
    assert next(case for case in run.cases if case.id == "read/red/owner").verdict is Verdict.PASS


def test_a_setting_that_the_reset_forgets_is_noticed(shelf: Any) -> None:
    """It belongs to no company, and still decides what the next requests may do."""

    def share(data: dict[str, Any]) -> None:
        data["operations"]["share"] = {"title": EN, "request": {"method": "POST", "path": "/share"}, "shared_changes": {"settings": 1}}
        step = {"as": "ana", "do": "share", "on": "red", "expect": "allowed", "note": EN}
        data["scenarios"] = {"share": {"title": EN, "question": EN, "steps": [step]}, "then": data["scenarios"]["own"]}

    policy = shelf("forgets a setting", change=share)
    assert found(policy)["then"] == ("INCONCLUSIVE", ["not_reset"])
    assert "settings" in render(review(shelf("forgets a setting", change=share), ""), ("en",))

    def and_say_so(data: dict[str, Any]) -> None:
        share(data)
        data["storage"]["not_reset"] = ["settings"]

    assert "then" not in found(shelf("forgets a setting", change=and_say_so))


def test_an_app_without_a_reset_can_be_reviewed(shelf: Any) -> None:
    """Hardly any app that others have written has one. Each check then compares with what it found."""

    def leave_out(data: dict[str, Any]) -> None:
        del data["reset"]

    policy = shelf(change=leave_out)
    run = review(policy, "")
    assert {case.verdict for case in run.cases} == {Verdict.PASS}
    assert "was not put back between the checks" in render(run, ("en",))
    assert "was put back to its start" in render(review(shelf(), ""), ("en",))
    # And what must not happen is still seen.
    assert found(shelf("takes the wrong one", change=leave_out)) == {"write/red/owner": ("FAIL", ["other_record"])}


def test_identifiers_can_come_from_the_environment(shelf: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def from_outside(data: dict[str, Any]) -> None:
        data["objects"]["red.note"]["id"] = "${RED_NOTE}"

    monkeypatch.setenv("RED_NOTE", "1")
    assert found(shelf(change=from_outside)) == {}
    monkeypatch.delenv("RED_NOTE")
    with pytest.raises(PolicyError, match=r"objects\.red\.note: The environment has no RED_NOTE"):
        review(shelf(change=from_outside), "")


def test_a_record_that_the_store_keeps_under_another_key(shelf: Any) -> None:
    """As with an issue that is number 1 of its project, and has some other number in the table of all issues."""

    def under(row: str | None) -> Any:
        def change(data: dict[str, Any]) -> None:
            data["storage"]["tables"]["notes"] = "SELECT team || '/' || id, team, text FROM notes"
            if row:
                data["objects"]["red.note"]["row"] = row

        return change

    def write(policy: Policy) -> Any:
        case = next(case for case in review(policy, "").cases if case.id == "write/red/owner")
        return case.verdict, case.steps[0].answers[0].hit

    assert write(shelf(change=under("red/1"))) == (Verdict.PASS, True)
    assert write(shelf("takes the wrong one", change=under("red/1"))) == (Verdict.FAIL, False)
    assert write(shelf("takes the wrong one", change=under(None)))[1] is None  # nothing says which row it is


PROJECTS = {
    "red": {"company": "red", "repo": "plans"},
    "red.issue": {"company": "red", "id": "1", "repo": "plans"},
    "blue": {"company": "blue", "repo": "drafts"},
    "blue.home": {"company": "blue", "id": "drafts"},
    "blue.issue": {"company": "blue", "id": "1", "repo": "drafts"},
}


@pytest.mark.parametrize(
    ("path", "on", "extra", "target"),
    [
        ("/{company}/{repo}/issues/{id}", "red.issue", {}, "red.issue"),
        ("/{company}/{repo}/issues/{id}", "blue.issue", {}, "blue.issue"),
        # Issue 1 of the other project, under one's own address: the other project is what this step is after.
        ("/{company}/{repo}/issues/{id}", "red.issue", {"repo": "@blue.home"}, "blue.issue"),
        # Nothing says of which project. Then it is neither, and what was seen of one is no evidence for the other.
        ("/issues/{id}", "red.issue", {}, "1"),
        # A new record has an identifier that nobody has seen. What has to be there is the place that it goes into.
        ("/{company}/{repo}/files/{key}", "blue", {}, "blue.home"),
        ("/{company}/files/{key}", "red", {}, "red"),
    ],
)
def test_which_record_a_request_is_after(path: str, on: str, extra: dict[str, Any], target: str) -> None:
    objects = Objects(PROJECTS, {})
    values = {"key": "new", "text": "", **objects.values(on, extra)}
    assert objects.target(Request(method="GET", path=path), values, extra) == target


def test_a_database_that_could_not_be_read_is_not_back_at_its_start(shelf: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = Runner(shelf(), None)
    try:
        assert runner.reset() == []

        def busy(self: Store) -> Any:
            raise Unreadable("busy")

        monkeypatch.setattr(Store, "picture", busy)
        assert runner.reset() == ["?"]
    finally:
        runner.close()


def test_a_key_in_another_table_or_company_is_not_the_record() -> None:
    objects = Objects(
        {"red": {"company": "r"}, "red.note": {"company": "r", "id": "7"}, "red.bill": {"company": "r", "id": "7", "table": "bills"}}, {}
    )
    mine, other = ("r", "x"), ("b", "x")
    assert home({"notes": {"7": mine}}, objects, "red.note") == "notes"
    assert home({"notes": {"7": other}}, objects, "red.note") is None
    assert home({"notes": {"7": mine}, "bills": {"7": mine}}, objects, "red.note") is None
    assert home({"notes": {"7": mine}, "bills": {"7": mine}}, objects, "red.bill") == "bills"
    answer = Answer(who="ana", do="x", on="red.note", target="red.note", method="PUT", path="/")
    before = {"notes": {"7": mine, "8": mine}}
    assert was_hit(before, {"notes": {"7": ("r", "y"), "8": mine}}, objects, answer, {"red": {"notes": 1}}) is True
    assert was_hit(before, {"notes": {"7": mine, "8": ("r", "y")}}, objects, answer, {"red": {"notes": 1}}) is False
    assert was_hit(before, {"notes": {"8": mine}}, objects, answer, {"red": {"notes": 1}}) is True  # deleted
    assert was_hit(before, before, objects, answer, {"red": {"log": 1}}) is None


def test_the_headline_waits_for_every_value(run: Run) -> None:
    changed = run.model_copy(deep=True)
    case = next(case for case in changed.cases if case.id == "withdrawn-under-load")
    case.facts.pop()
    again = open_run(changed.text())
    assert access_verdict(again) is Verdict.INCONCLUSIVE
    assert "A value that the policy asks for was not read" in render(again, ("en",))


# --- Settings that silently weaken a review ---------------------------------------------------------------------------


def test_an_empty_secret_is_a_missing_one(shelf: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEW_DATABASE_URL", " ")
    with pytest.raises(PolicyError, match="The environment has no REVIEW_DATABASE_URL"):
        from_environment("${REVIEW_DATABASE_URL}")
    with pytest.raises(PolicyError, match="REVIEW_DATABASE_URL"):
        review(shelf(change=lambda data: data["storage"].update(url="${REVIEW_DATABASE_URL}")), "")
    with pytest.raises(PolicyError, match="there is no SQLite file"):
        review(shelf(change=lambda data: data["storage"].update(url="sqlite:///nothing.db")), "")


def test_a_reset_is_tried_again_and_can_need_a_person(shelf: Any) -> None:
    assert found(shelf("stumbles")) == {}
    assert found(shelf(change=lambda data: data["reset"].update({"as": "ana"}))) == {}


# --- An app that answers in its own way ---------------------------------------------------------------------------------


def test_one_status_code_can_mean_two_things_if_the_text_tells(shelf: Any) -> None:
    policy = shelf(change=lambda data: data["outcomes"].update(refused=[{"status": 401, "text": "Only admins"}, 403]))
    assert policy.outcome_of(401, '{"message": "Only admins may do this"}') is Outcome.REFUSED
    assert policy.outcome_of(401, '{"message": "Please log in"}') is Outcome.SIGNED_OUT
    assert policy.outcome_of(500, "") is None
    with pytest.raises(ValueError, match='status 401 with "Only admins" means two things'):
        shelf(
            change=lambda data: data["outcomes"].update(
                refused=[{"status": 401, "text": "Only admins"}], hidden=[{"status": 401, "text": "Only admins"}]
            )
        )


def answering(policy: Policy, handler: Any) -> Connector:
    made = Connector(policy, "http://127.0.0.1", Objects(policy.objects, {}), {})
    made._clients["ana"] = httpx.Client(base_url="http://127.0.0.1", transport=Wire(handler))
    return made


def test_an_answer_without_an_end_does_not_stop_the_review(shelf: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    packed = gzip.compress(b"x" * 400 * 1024 * 1024)
    for headers, error in (({"content-encoding": "gzip"}, "AnswerTooLong"), ({"content-encoding": "gzip, gzip"}, "AnswerNotReadable")):
        made = answering(shelf(), lambda request, headers=headers: httpx.Response(200, headers=headers, content=iter([packed])))
        tracemalloc.start()
        assert made.call("ana", "read", "red.note", {}, 0).error == error
        assert tracemalloc.get_traced_memory()[1] < 60 * 1024 * 1024
        tracemalloc.stop()
        made.close()

    def drops() -> Iterator[bytes]:
        while True:
            time.sleep(0.01)
            yield b"x"

    monkeypatch.setattr(connectors, "ANSWER_SECONDS", 0.05)
    made = answering(shelf(), lambda request: httpx.Response(200, content=drops()))
    assert made.call("ana", "read", "red.note", {}, 0).error == "AnswerTooSlow"
    made.close()


def test_a_packed_answer_is_read_like_any_other(shelf: Any) -> None:
    packed = gzip.compress(json.dumps({"text": "Red plan 7f3a"}).encode())
    headers = {"content-encoding": "gzip", "content-type": "application/json"}
    made = answering(shelf(), lambda request: httpx.Response(200, headers=headers, content=iter([packed[:9], packed[9:]])))
    assert made.call("ana", "read", "red.note", {}, 0).marks == ["red.note"]
    made.close()
    for wrong in (packed[:-9], packed + packed, b"not packed"):  # nothing of it may go unread
        made = answering(shelf(), lambda request, wrong=wrong: httpx.Response(200, headers=headers, content=iter([wrong])))
        assert made.call("ana", "read", "red.note", {}, 0).error == "AnswerNotReadable"
        made.close()


def test_a_token_can_lie_deeper_in_the_answer() -> None:
    answer = httpx.Response(200, json={"data": {"token": "t"}, "token": 5})
    assert connectors._inside(answer, "data.token") == "t"
    assert connectors._inside(answer, "data.other") is None
    assert connectors._inside(answer, "token.data") is None
    assert connectors._inside(httpx.Response(200, text="<html>"), "token") is None


# --- What others could see or change ------------------------------------------------------------------------------------


def test_the_terminal_shows_text_and_obeys_nothing(tmp_path: Path, run: Run, capsys: pytest.CaptureFixture[str]) -> None:
    assert printable("passed\x1b[1A\x1b[2K\rnot\u202e") == "passed\\x1b[1A\\x1b[2K\\rnot\\u202e"
    assert printable("سحب الصلاحية\nخطوة") == "سحب الصلاحية\nخطوة"
    data = json.loads(run.text())
    name = "older\x1b[2J"
    data["policy"]["scenarios"][name] = data["policy"]["scenarios"].pop("older-page")
    data["policy"]["scenarios"][name]["title"].pop("en")
    text = json.dumps(data).replace('"older-page"', json.dumps(name))
    (tmp_path / "results.json").write_text(text, "utf-8")
    main(["render", str(tmp_path / "results.json")])
    told = capsys.readouterr()
    assert "older" in told.err
    assert "\x1b" not in told.out + told.err


def test_the_bundled_database_asks_everybody_for_a_password(desk: Any, tmp_path: Path) -> None:
    """Without one, any program on a Windows computer could have become its administrator."""
    parts = psycopg.conninfo.conninfo_to_dict(desk.access.admin)
    assert parts.pop("password")
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(**parts, passfile=str(tmp_path / "none"))
    with psycopg.connect(desk.access.admin) as admin:
        found = admin.execute("SELECT DISTINCT auth_method FROM pg_hba_file_rules").fetchall()
    assert found == [("scram-sha-256",)]


def test_the_address_of_a_database_can_stay_out_of_the_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any) -> None:
    monkeypatch.setenv(DATABASE, "postgresql://admin@127.0.0.1:9/one")
    assert main(["run", "--output", str(tmp_path / "out")]) == 2
    assert "Cannot connect to the database" in capsys.readouterr().err

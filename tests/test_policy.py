"""Mistakes in a policy are found before anything runs, and the message says where."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from access_review import policy as policies
from access_review.policy import PlainLoader, PolicyError, is_local
from access_review.report import languages_of
from access_review.runner import Runner
from conftest import EXAMPLE, POLICY


@pytest.fixture
def write(tmp_path: Path) -> Callable[..., Path]:
    """The policy of the notes service with one thing changed."""

    def one(change: Callable[[dict[str, Any]], None]) -> Path:
        data = yaml.load(EXAMPLE.read_text("utf-8"), PlainLoader)
        change(data)
        path = tmp_path / "policy.yaml"
        path.write_text(yaml.safe_dump(data, allow_unicode=True), "utf-8")
        return path

    return one


@pytest.mark.parametrize("path", [POLICY, EXAMPLE])
def test_the_policies_that_come_along_are_valid(path: Path) -> None:
    policy, sha256 = policies.load(path)
    assert policy.format == 1
    assert len(sha256) == 64


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["matrix"]["rows"]["read"].update(do="raed"), 'there is no operation "raed"'),
        (lambda d: d["matrix"]["companies"]["red"].update(reader="bne"), 'nobody is called "bne"'),
        (lambda d: d["matrix"]["rows"]["read"]["expect"].pop("nobody"), "say what to expect for each of"),
        (lambda d: d["matrix"]["rows"]["read"]["expect"].update(nobody="perhaps"), "matrix.rows.read.expect.nobody"),
        (lambda d: d["outcomes"].update(hidden=[403]), "status 403 means two things"),
        (lambda d: d["outcomes"].pop("hidden"), "say which status codes mean hidden"),
        (lambda d: d["requirements"]["8.2.2"].update(checked_by=["matrx"]), 'there is no check "matrx"'),
        (lambda d: d["scenarios"]["own-list"]["steps"][0].pop("expect"), 'also needs "as", "on" and "expect"'),
        (lambda d: d.update(title="Notes"), "title: write a text as {ar: ..., en: ...}"),
        (lambda d: d.update(title={}), 'title: a text needs "ar", "en" or both'),
        (lambda d: d["operations"]["read"]["request"].update(path="http://elsewhere.example/x"), 'a path starts with one "/"'),
        (lambda d: d["operations"]["read"]["request"].update(path="//elsewhere.example/x"), 'a path starts with one "/"'),
        (lambda d: d["operations"].update(never=d["operations"]["read"]), "operations.never: defined, but nothing checks it"),
        (lambda d: d["matrix"].update(companies={}), "matrix.companies"),
        (lambda d: d["people"]["eva"].pop("headers"), "people.eva: nothing says how Eva signs in"),
        (lambda d: d.update(storage={"url": "x", "tables": {}}), "storage.tables"),
        (lambda d: d.update(base_url="http://ana:secret@127.0.0.1:1"), "base_url contains a name or password"),
        (lambda d: d["scenarios"]["own-list"].update(facts=[{"title": {"en": "x"}, "sql": "SELECT 1"}]), '"facts" need a "storage"'),
        (lambda d: d["scenarios"]["own-list"]["steps"].append({"lab": "expire_session ana", "note": {"en": "x"}}), '"lab" is only there'),
        (lambda d: d.update(database={"x": {"title": {"en": "x"}, "sql": "SELECT 1", "expect": "refused"}}), "database: only the orders desk"),
        (lambda d: d.update(colour="red"), "colour"),
        (lambda d: d.update(base_url="https://app.example.com"), 'Say in "authorization" who allowed the review'),
        (lambda d: d.update(lab="orders-desk"), 'either a "lab"'),
    ],
)
def test_a_mistake_is_named(write: Any, change: Callable[[dict[str, Any]], None], message: str) -> None:
    with pytest.raises(PolicyError) as problem:
        policies.load(write(change))
    assert message in str(problem.value)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["matrix"]["rows"]["read"].update(on="nothing"), 'matrix.rows.read: there is no object "red.nothing"'),
        (lambda d: d["operations"]["read"]["request"].update(path="/notes/{noteId}"), 'matrix.rows.read: nothing says what "{noteId}" is'),
        (
            lambda d: d["scenarios"]["own-list"]["steps"][0].update({"with": {"id": "@green.note"}}),
            'scenarios.own-list, step 1: "@green.note" is neither',
        ),
        (lambda d: d["people"]["ana"]["headers"].update(Authorization="Bearer ${NOT_THERE}"), "people.ana: The environment has no NOT_THERE"),
        (lambda d: d["objects"]["blue.note"].update(mark="Red plan 7f3a and more"), "contain each other, so a leak could not be told apart"),
        (lambda d: d["scenarios"]["own-list"]["steps"][0].update({"with": {"number": 7}}), '"with" gives "number", and the request does not use it'),
        (lambda d: d["people"]["ana"].update(companies=["green"]), 'people.ana: there is no company "green"'),
        (lambda d: d["operations"]["write"].update(changes={"notes": 1}), 'operations.write: "storage" has no table "notes"'),
    ],
)
def test_a_request_that_cannot_be_made_is_named_before_anything_is_sent(write: Any, change: Callable[[dict[str, Any]], None], message: str) -> None:
    policy, _ = policies.load(write(change))
    with pytest.raises(PolicyError) as problem:
        Runner(policy, None)  # nothing listens at the address of the example, so a request would raise something else
    assert message in str(problem.value)


def test_a_line_that_is_there_twice_is_a_mistake(tmp_path: Path) -> None:
    (tmp_path / "p.yaml").write_text("format: 1\nname: x\nname: y\n", "utf-8")
    with pytest.raises(PolicyError, match='"name" is there twice'):
        policies.load(tmp_path / "p.yaml")


def test_one_language_is_enough(write: Any) -> None:
    def only_english(data: Any) -> None:
        for value in data.values() if isinstance(data, dict) else data if isinstance(data, list) else []:
            if isinstance(value, dict) and "en" in value:
                value.pop("ar", None)
            only_english(value)

    policy, _ = policies.load(write(only_english))
    assert languages_of(policy, None) == (("en",), "")
    for choice in ("ar", "both"):
        with pytest.raises(PolicyError, match="No report in Arabic: it has no text for title"):
            languages_of(policy, choice)
    policy, _ = policies.load(EXAMPLE)
    assert languages_of(policy, None) == (("en", "ar"), "")


def test_a_forgotten_text_does_not_silently_cost_a_language(write: Any) -> None:
    policy, _ = policies.load(write(lambda d: d["operations"]["read"]["title"].pop("ar")))
    languages, told = languages_of(policy, None)
    assert languages == ("en",)
    assert told == "No report in Arabic: it has no text for operations.read.title"


def test_another_host_needs_a_named_permission(write: Any) -> None:
    allowed = {"ar": "إذن مكتوب", "en": "Written permission"}
    policy, _ = policies.load(write(lambda d: d.update(base_url="https://staging.example.com", authorization=allowed)))
    assert policy.authorization is not None


@pytest.mark.parametrize(
    ("url", "local"),
    [
        ("http://127.0.0.1:8000", True),
        ("http://localhost:3000", True),
        ("http://[::1]:8000", True),
        ("http://app.localhost", True),
        ("http://127.0.0.1.example.com", False),
        ("http://localhost.example.com", False),
        ("http://127.0.0.1@example.com", False),
        ("http://10.0.0.5", False),
        ("https://example.com", False),
    ],
)
def test_what_counts_as_this_computer(url: str, local: bool) -> None:
    assert is_local(url) is local


def test_on_and_off_stay_words(tmp_path: Path) -> None:
    assert yaml.load("{on: yes, off: true, no: false}", PlainLoader) == {"on": "yes", "off": True, "no": False}


def test_secrets_stay_out_of_the_record(write: Any) -> None:
    def add(data: dict[str, Any]) -> None:
        data["people"]["ana"]["values"] = {"password": "very-secret-1"}
        data["people"]["ana"]["headers"] = {"Authorization": "Bearer very-secret-2"}
        data["storage"] = {"url": "postgresql://reader:very-secret-3@127.0.0.1/app", "tables": {"notes": "SELECT 1"}}
        data["sign_in"] = {"method": "POST", "path": "/x", "body": {"name": "{name}", "password": "very-secret-4"}}
        data["reset"].update(path="/start-again?key=very-secret-6", body={"key": "very-secret-5"})

    policy, _ = policies.load(write(add))
    assert "very-secret" in policy.model_dump_json()
    recorded = policy.without_secrets().model_dump_json(by_alias=True)
    assert "very-secret" not in recorded
    assert policies.Policy.model_validate_json(recorded)  # and it can still be read


def test_passwords_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANA_TOKEN", "abc")
    assert policies.from_environment("Bearer ${ANA_TOKEN}") == "Bearer abc"
    with pytest.raises(PolicyError, match="BEN_TOKEN"):
        policies.from_environment("Bearer ${BEN_TOKEN}")


def test_a_missing_or_broken_file_is_explained(tmp_path: Path) -> None:
    with pytest.raises(PolicyError, match="Cannot read"):
        policies.load(tmp_path / "nothing.yaml")
    (tmp_path / "other.yaml").write_bytes("title: é".encode("latin-1"))
    with pytest.raises(PolicyError, match="not a UTF-8 text file"):
        policies.load(tmp_path / "other.yaml")
    (tmp_path / "broken.yaml").write_text("a: [1", "utf-8")
    with pytest.raises(PolicyError, match="not valid YAML"):
        policies.load(tmp_path / "broken.yaml")

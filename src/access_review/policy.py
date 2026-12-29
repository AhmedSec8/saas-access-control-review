"""The contract: what is expected, written down before anything runs and apart from the app's own code."""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
from collections.abc import Iterator
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class Outcome(str, Enum):
    ALLOWED = "allowed"
    REFUSED = "refused"  # known to exist, not permitted
    HIDDEN = "hidden"  # answered like something that does not exist
    CONFLICT = "conflict"  # permitted, but the state of the record does not allow it
    REJECTED = "rejected"  # the request itself is not acceptable
    SIGNED_OUT = "signed_out"


HIDDEN = "…"


class PlainLoader(yaml.SafeLoader):
    """YAML in which only true and false are true and false, and in which no line silently replaces an earlier one."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen = set()
        for key, _ in node.value:
            if key.value in seen:
                raise yaml.constructor.ConstructorError(None, None, f'"{key.value}" is there twice', key.start_mark)
            seen.add(key.value)
        return super().construct_mapping(node, deep)


PlainLoader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:bool"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
PlainLoader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf"))


class PolicyError(Exception):
    """The policy file has a mistake. The message says where, for whoever wrote it."""


class Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Words(Part):
    """One text in the languages of the report. A person writes each of them; nothing is translated by the program."""

    ar: Annotated[str, Field(min_length=1)] | None = None
    en: Annotated[str, Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def any_language(self) -> Words:
        if self.ar is None and self.en is None:
            raise ValueError('a text needs "ar", "en" or both')
        return self


class Request(Part):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str
    body: dict[str, Any] | None = None
    form: bool = False
    """Sends the body as a web form does, and not as JSON."""

    @field_validator("path")
    @classmethod
    def on_the_app(cls, path: str) -> str:
        """Never a whole address: it would lead away from base_url, and with it from what somebody has allowed."""
        if not path.startswith("/") or path.startswith("//") or "\\" in path:
            raise ValueError('a path starts with one "/", such as /notes/{id}')
        return path


class Csrf(Part):
    """
    The token that an app gives in a cookie and wants back in a header, such as Django and Laravel. Without it they
    refuse every change, no matter who asks, and that would look like a refusal for lack of permission.
    """

    cookie: Annotated[str, Field(min_length=1)]
    header: Annotated[str, Field(min_length=1)]
    path: str = "/"
    """A page that hands out the cookie."""

    @field_validator("path")
    @classmethod
    def on_the_app(cls, path: str) -> str:
        return Request.on_the_app(path)


class SignIn(Request):
    token: str | None = None
    """Name of the field of the answer that holds a bearer token, such as token or data.token. Without it, cookies are used."""


class Reset(Request):
    who: str | None = Field(None, alias="as")
    """Whoever is permitted to do it. Without it, the request is sent without a session."""


class Reply(Part):
    """A status code that means something of its own when the answer, or the address it leads on to, also contains this text."""

    status: int
    text: Annotated[str, Field(min_length=1)]


class Person(Part):
    name: str
    id: str | None = None
    """The person's identifier in the app, if a request or a query needs it: @nour."""
    about: Words | None = None
    """Who this is, for the reader of the report."""
    companies: list[str] = []
    """The companies this person belongs to at the start. Data of any other company must never reach them."""
    values: dict[str, str] = {}
    """What the sign-in request needs, such as email and password. ${NAME} is read from the environment."""
    headers: dict[str, str] = {}


class Operation(Part):
    title: Words
    request: Request
    changes: dict[str, int] = {}
    """How many rows of the company a success adds, changes or removes, by table. Everything else must stay as it was."""
    shared_changes: dict[str, int] = {}
    """The same for rows that belong to no company, such as sessions."""
    ends_session: bool = False
    """After this, the old session is used once more on purpose, even if the app has told the browser to forget it."""
    shows: list[str] = []
    """Whose marks a success has to contain: "self", or states such as "draft". Proves that an answer is not empty."""


class Row(Part):
    """One line of the matrix: an operation on a kind of object, and what each actor may expect."""

    do: str
    on: str | None = None
    title: Words | None = None
    values: dict[str, Any] = Field({}, alias="with")
    expect: dict[str, Outcome]


class Actor(Part):
    id: str
    title: Words


class Matrix(Part):
    title: Words
    actors: Annotated[list[Actor], Field(min_length=1)]
    companies: Annotated[dict[str, dict[str, str | None]], Field(min_length=1)]
    """For each company: which person plays which actor. null is somebody without a session."""
    rows: Annotated[dict[str, Row], Field(min_length=1)]


class Call(Part):
    who: str = Field(alias="as")
    do: str
    on: str
    values: dict[str, Any] = Field({}, alias="with")
    repeat: Annotated[int, Field(ge=1, le=200)] = 1


class Step(Part):
    """Either one call, several at the same time, or something the test environment does."""

    who: str | None = Field(None, alias="as")
    do: str | None = None
    on: str | None = None
    values: dict[str, Any] = Field({}, alias="with")
    together: list[Call] = []
    lab: str | None = None
    expect: Outcome | None = None
    counts: dict[Outcome, int] = {}
    outcomes: list[Outcome] = []
    changes: dict[str, int] | None = None
    leaves: dict[str, str] = {}
    """Who no longer belongs to which company once this step is done: {nour: cedar}. Its data may not reach them any more."""
    returns: dict[str, str] = {}
    """The other way round."""
    note: Words

    @model_validator(mode="after")
    def one_kind(self) -> Step:
        kinds = [self.do is not None, bool(self.together), self.lab is not None]
        if sum(kinds) != 1:
            raise ValueError('a step has exactly one of "do", "together" and "lab"')
        if self.do is not None and (self.who is None or self.on is None or self.expect is None):
            raise ValueError('a step with "do" also needs "as", "on" and "expect"')
        if self.together and not (self.counts or self.outcomes):
            raise ValueError('a step with "together" also needs "counts" or "outcomes"')
        return self

    @property
    def calls(self) -> list[Call]:
        if self.do is None or self.who is None or self.on is None:
            return self.together
        return [Call.model_validate({"as": self.who, "do": self.do, "on": self.on, "with": self.values})]


class Fact(Part):
    """
    Something read from the store afterwards.

    With [equals] another number is a failure. With [at_least] a smaller one means that the situation did not arise, so
    that nothing is proven. Without either it is only told.
    """

    title: Words
    sql: str
    equals: int | None = None
    at_least: int | None = None


class Scenario(Part):
    title: Words
    question: Words
    about: Literal["access", "work"] = "access"
    """Whether it asks who may do something, or whether permitted work comes out right."""
    steps: Annotated[list[Step], Field(min_length=1)]
    facts: list[Fact] = []


class ScreenStep(Part):
    title: Words
    expect: str
    picture: bool = False


class Screen(Part):
    """Two people with a browser window each. What they do is written in browser.py, what has to be seen is here."""

    title: Words
    question: Words
    steps: dict[str, ScreenStep]


class DatabaseCheck(Part):
    """What the database itself permits to the server's own login, without the server in between."""

    title: Words
    who: str | None = Field(None, alias="as")
    prepare: list[Call] = []
    """What people do in the app before, so that there is something to find."""
    given: str | None = None
    """A query of the auditor that has to count at least one row. Finding nothing proves little where nothing is."""
    sql: str
    expect: Literal["refused", "nothing", "own_company"] | int

    @model_validator(mode="after")
    def something_to_find(self) -> DatabaseCheck:
        if self.expect == "nothing" and self.given is None:
            raise ValueError('"nothing" needs "given": a query that shows that there was something to find')
        return self


class Investigated(Part):
    """Something that looks like a finding and is not. It is only dismissed while every check it rests on passes."""

    seemed: Words
    because: Words
    checked_by: Annotated[list[str], Field(min_length=1)]


class Requirement(Part):
    level: Literal[1, 2, 3]
    title: Words
    checked_by: Annotated[list[str], Field(min_length=1)]


class Storage(Part):
    """How to read the app's data without the app: PostgreSQL or an SQLite file. Each query returns key, company and content."""

    url: str | None = None
    tables: Annotated[dict[str, str], Field(min_length=1)]
    not_reset: list[str] = []
    """Tables that a reset leaves as they are, such as sessions."""


class Policy(Part):
    format: Literal[1]
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
    version: str
    title: Words
    lab: str | None = None
    base_url: str | None = None
    authorization: Words | None = None
    """Who allowed this review, for what and until when. Needed for anything that is not on this computer."""
    outcomes: dict[Outcome, list[int | Reply]]
    sign_in: SignIn | None = None
    csrf: Csrf | None = None
    reset: Reset | None = None
    people: dict[str, Person]
    objects: dict[str, dict[str, Any]] = {}
    operations: dict[str, Operation]
    matrix: Matrix | None = None
    scenarios: dict[str, Scenario] = {}
    storage: Storage | None = None
    database: dict[str, DatabaseCheck] = {}
    screen: Screen | None = None
    investigated: dict[str, Investigated] = {}
    requirements: dict[str, Requirement] = {}
    scope: list[Words] = []

    def without_secrets(self) -> Policy:
        """For the record of a run: who signed in stays, with what does not."""
        people = {
            name: person.model_copy(update={"values": dict.fromkeys(person.values, HIDDEN), "headers": dict.fromkeys(person.headers, HIDDEN)})
            for name, person in self.people.items()
        }
        return self.model_copy(
            update={
                "people": people,
                "storage": self.storage.model_copy(update={"url": HIDDEN if self.storage.url else None}) if self.storage else None,
                "sign_in": self.sign_in.model_copy(update=_bare(self.sign_in)) if self.sign_in else None,
                "reset": self.reset.model_copy(update=_bare(self.reset)) if self.reset else None,
            }
        )

    def outcome_of(self, status: int, text: str) -> Outcome | None:
        """What an answer means. None if the policy does not say, or says two things."""
        rules = [(outcome, rule) for outcome, listed in self.outcomes.items() for rule in listed]
        told = {outcome for outcome, rule in rules if isinstance(rule, Reply) and rule.status == status and rule.text in text}
        told = told or {outcome for outcome, rule in rules if rule == status}
        return told.pop() if len(told) == 1 else None

    @model_validator(mode="after")
    def consistent(self) -> Policy:
        problems = list(self._problems())
        if problems:
            raise ValueError("\n".join(problems))
        return self

    def _problems(self) -> list[str]:
        found: list[str] = []
        rules = [rule for listed in self.outcomes.values() for rule in listed]
        twice = {str(rule) if isinstance(rule, int) else f'{rule.status} with "{rule.text}"' for rule in rules if rules.count(rule) > 1}
        found += [f"outcomes: status {rule} means two things" for rule in sorted(twice)]
        found += [f"outcomes: say which status codes mean {outcome.value}" for outcome in Outcome if outcome not in self.outcomes]
        if (self.lab is None) == (self.base_url is None):
            found.append('name either a "lab" that comes with this program or the "base_url" of your app')
        if self.base_url and "@" in urlsplit(self.base_url).netloc:
            found.append('base_url contains a name or password. Put it into the "headers" of a person, as ${NAME}')
        elif self.base_url and not is_local(self.base_url) and self.authorization is None:
            found.append(f'{self.base_url} is not on this computer. Say in "authorization" who allowed the review')

        def known(where: str, person: str | None, operation: str | None) -> None:
            if person is not None and person not in self.people:
                found.append(f'{where}: nobody is called "{person}"')
            if operation is not None and operation not in self.operations:
                found.append(f'{where}: there is no operation "{operation}"')

        found += [
            f"people.{name}: nothing says how {person.name} signs in"
            for name, person in self.people.items()
            if not self.lab and not person.headers and not (self.sign_in and person.values)
        ]
        if self.reset:
            known("reset", self.reset.who, None)
        if not self.lab:
            found += [f"{part}: only the orders desk that comes along has this" for part in ("database", "screen") if getattr(self, part)]
        if not self.matrix and not self.scenarios:
            found.append("there is nothing to check: neither a matrix nor scenarios")
        used = {row.do for row in self.matrix.rows.values()} if self.matrix else set()
        if self.matrix:
            actors = [actor.id for actor in self.matrix.actors]
            for company, cast in self.matrix.companies.items():
                if sorted(cast) != sorted(actors):
                    found.append(f"matrix.companies.{company}: name one person for each of {', '.join(actors)}")
                for person in cast.values():
                    known(f"matrix.companies.{company}", person, None)
            for name, row in self.matrix.rows.items():
                known(f"matrix.rows.{name}", None, row.do)
                if sorted(row.expect) != sorted(actors):
                    found.append(f"matrix.rows.{name}: say what to expect for each of {', '.join(actors)}")
        for name, scenario in self.scenarios.items():
            for number, step in enumerate(scenario.steps, start=1):
                used |= {call.do for call in step.calls}
                for call in step.calls:
                    known(f"scenarios.{name}, step {number}", call.who, call.do)
                for person, company in (*step.leaves.items(), *step.returns.items()):
                    known(f"scenarios.{name}, step {number}", person, None)
                    if person in self.people and company not in self.people[person].companies:
                        found.append(f"scenarios.{name}, step {number}: {person} does not belong to {company}")
                if step.lab and not self.lab:
                    found.append(f'scenarios.{name}, step {number}: "lab" is only there for the orders desk that comes along')
                elif step.lab:
                    known(f"scenarios.{name}, step {number}", step.lab.partition(" ")[2] or None, None)
            if scenario.facts and not self.lab and not (self.storage and self.storage.url):
                found.append(f'scenarios.{name}: "facts" need a "storage" with a "url"')
        for name, check in self.database.items():
            for who, do in [(check.who, None), *((call.who, call.do) for call in check.prepare)]:
                known(f"database.{name}", who, do)
        found += [f"operations.{name}: defined, but nothing checks it" for name in self.operations if name not in used]
        if self.storage and not self.lab and not self.storage.url:
            found.append('storage: "url" is missing')
        if self.storage:
            found += [f'storage.not_reset: there is no table "{table}"' for table in self.storage.not_reset if table not in self.storage.tables]
        cases = {
            "matrix",
            *self.scenarios,
            *self.database,
            *(["screen"] if self.screen else []),
            *(f"matrix.{row}" for row in (self.matrix.rows if self.matrix else {})),
        }
        for group, items in (("investigated", self.investigated), ("requirements", self.requirements)):
            for name, item in items.items():
                found += [f'{group}.{name}: there is no check "{case}"' for case in item.checked_by if case not in cases]
        return found


def _bare(request: Request) -> dict[str, Any]:
    return {"path": request.path.partition("?")[0], "body": None}


def missing_text(part: BaseModel, language: str | None, where: str = "") -> Iterator[str]:
    """The places at which there is no text in this language. Without a language, all places for texts."""
    for name in type(part).model_fields:
        value = getattr(part, name)
        children = value.items() if isinstance(value, dict) else enumerate(value, start=1) if isinstance(value, list) else [(None, value)]
        for key, child in children:
            place = ".".join(str(piece) for piece in (where, name, key) if piece not in ("", None))
            if isinstance(child, Words) and (language is None or getattr(child, language) is None):
                yield place
            elif isinstance(child, BaseModel) and not isinstance(child, Words):
                yield from missing_text(child, language, place)


def is_local(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def read_text(path: Path) -> str:
    try:
        return path.read_text("utf-8")
    except OSError as problem:
        raise PolicyError(f"Cannot read {path}: {problem.strerror}") from None
    except UnicodeDecodeError:
        raise PolicyError(f"{path} is not a UTF-8 text file") from None


def load(path: Path) -> tuple[Policy, str]:
    """The policy, and the SHA-256 of the file, so that a report can name exactly the rules it was made with."""
    text = read_text(path)
    try:
        data = yaml.load(text, PlainLoader)  # noqa: S506 - a safe loader, see above
        return Policy.model_validate(data), hashlib.sha256(text.encode()).hexdigest()
    except yaml.YAMLError as problem:
        raise PolicyError(f"{path.name} is not valid YAML: {problem}") from None
    except ValidationError as problem:
        raise PolicyError(f"{path.name}:\n" + "\n".join(_lines(problem))) from None


def _lines(problem: ValidationError) -> list[str]:
    lines = []
    for error in problem.errors():
        where = ".".join(str(part) for part in error["loc"])
        told = "write a text as {ar: ..., en: ...}" if error["type"] == "model_type" and "Words" in error["msg"] else error["msg"]
        for text in told.removeprefix("Value error, ").splitlines():
            lines.append(f"- {where}: {text}" if where else f"- {text}")
    return lines


def from_environment(text: str) -> str:
    """
    Replaces ${NAME}. Passwords belong in the environment and not in a policy file. A pipeline that has no right to a secret
    often gets an empty one, which must not count as given.
    """

    def value(match: re.Match[str]) -> str:
        name = match.group(1)
        found = os.environ.get(name, "")
        if not found.strip():
            raise PolicyError(f"The environment has no {name}, and the policy needs it")
        return found

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", value, text)

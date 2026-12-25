"""What happened, in no language at all. Reports are written from this file and from nothing else."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from .policy import Outcome, Policy


class Verdict(str, Enum):
    PASS = "PASS"  # noqa: S105
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_RUN = "NOT_RUN"


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Answer(Entry):
    """One request and what came back."""

    who: str | None
    do: str
    on: str
    target: str
    """The record that was asked for: its name in the policy, or its identifier if the policy has no name for it."""
    session: int = 1
    """Which of the person's sessions it was sent with. Another one proves nothing about this one."""
    present: bool = False
    """Whether the store showed this record right before."""
    hit: bool | None = None
    """Whether this very record changed, where the store has a row for it and a change was expected there."""
    method: str
    path: str
    body: dict[str, Any] | None = None
    status: int | None = None
    outcome: Outcome | None = None
    code: str | None = None
    """The app's own reason, if the answer has a field "code"."""
    error: str | None = None
    may_see: list[str] = []
    """Objects whose private text this person may get, by the policy."""
    marks: list[str] = []
    """Objects whose private text was in the answer, such as cedar.sent."""
    compared: bool = False
    """Whether the request names something, so that a "not found" can be compared with one for something that does not exist."""
    like_unknown: bool | None = None
    """The result of that comparison. null if there was none."""
    started: float = 0
    ended: float = 0


# Rows added, changed or removed, by company and table. Rows that belong to no company are under SHARED.
Changes = dict[str, dict[str, int]]
SHARED = "shared"


class Problem(Entry):
    """[code] is a key of the report's texts, [values] fills it in."""

    code: str
    values: dict[str, Any] = {}


class StepResult(Entry):
    """[changes] is null if the store could not be read, which is not the same as no change."""

    number: int
    companies: list[str] = []
    """The companies that the requests were about. Nothing may change in any other."""
    expected: Outcome | None = None
    counts: dict[Outcome, int] = {}
    outcomes: list[Outcome] = []
    expected_changes: Changes = {}
    must_show: list[str] = []
    answers: list[Answer] = []
    witness: Answer | None = None
    """Somebody permitted who opened the same record right after a refusal, if the store could not tell that it was there."""
    changes: Changes | None = None
    later: Changes | None = {}
    """What else changed until the next step or the end of the test, although nobody asked for anything. [null] as above."""
    read_store: bool = True
    from_the_start: bool = True
    """Whether the stored data was back at its start before this step, where that is known."""
    left_over: list[str] = []
    """The tables that were not."""
    verdict: Verdict = Verdict.NOT_RUN
    problems: list[Problem] = []


class FactResult(Entry):
    number: int
    equals: int | None = None
    at_least: int | None = None
    value: int | None = None
    error: str | None = None
    verdict: Verdict = Verdict.NOT_RUN


class Case(Entry):
    id: str
    kind: Literal["matrix", "scenario", "database", "screen", "control"]
    """"control" is only there if something went wrong where nobody had asked: private data without a session."""
    company: str | None = None
    actor: str | None = None
    row: str | None = None
    steps: list[StepResult] = []
    facts: list[FactResult] = []
    observed: str | int | None = None
    given: int | None = None
    """How many rows there were to find."""
    signed_in: bool = True
    """Whether the database knew the session."""
    screen: dict[str, str] = {}
    verdict: Verdict = Verdict.NOT_RUN

    def answers_to(self, name: str) -> bool:
        """ "matrix.edit_sent" names one line of the matrix, "matrix" all of them, anything else a single check."""
        return name in ("matrix", f"matrix.{self.row}") if self.kind == "matrix" else name == self.id


class Controls(Entry):
    """How often a false expectation or a false recording was noticed. About this program, not about the app."""

    rules_changed: int = 0
    rules_noticed: int = 0
    recordings_changed: int = 0
    recordings_noticed: int = 0


class Shot(Entry):
    """What a window showed at a step, once for each language of the page."""

    step: str
    language: str
    png: str


class Run(Entry):
    format: Literal[1] = 1
    id: str
    started_at: str
    seconds: float
    tool: str
    system: str
    database: str | None = None
    target: str
    policy: Policy
    policy_sha256: str
    cases: list[Case]
    controls: Controls
    silent: list[str] = []
    """Tables that never returned a row, and companies without one. Seeing no change there proves nothing."""
    controls_sent: list[Answer] = []
    """Requests that are no checks: whether a page is open to everybody, and whether a person is still signed in."""
    shots: list[Shot] = []

    def text(self) -> str:
        return self.model_dump_json(by_alias=True, indent=1) + "\n"

    def verdict_of(self, names: list[str]) -> Verdict:
        """The worst of the named checks. A name without a check counts as not run, and does not get lost among the others."""
        return worst([worst([case.verdict for case in self.cases if case.answers_to(name)]) for name in names])


SEVERITY = [Verdict.PASS, Verdict.NOT_RUN, Verdict.INCONCLUSIVE, Verdict.FAIL]


def worst(verdicts: list[Verdict]) -> Verdict:
    return max(verdicts, key=SEVERITY.index, default=Verdict.NOT_RUN)

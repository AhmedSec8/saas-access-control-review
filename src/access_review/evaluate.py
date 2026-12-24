"""
Compares what was observed with what was expected. Knows no app and no language.

A false "passed" is the worst this program can do. So everything a verdict rests on has to have been observed: what is
missing makes it INCONCLUSIVE, and only what is proven to be wrong makes it FAIL.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .policy import Outcome, Policy
from .record import SHARED, Answer, Case, Changes, Controls, FactResult, Problem, Run, StepResult, Verdict, worst


@dataclass(frozen=True)
class Context:
    """What the rest of the run says about a single step."""

    worked: frozenset[str] = frozenset()
    """People who got something done at least once. Others may never have been signed in, and are refused for that."""
    reached: dict[str, float] = field(default_factory=dict)
    """Records that somebody reached, and when last. Others may not have been there at all."""
    silent_tables: tuple[str, ...] = ()
    in_order: bool = False
    """Whether a record has to be reached after a refusal, and not at any time."""


def judge_step(step: StepResult, context: Context) -> tuple[Verdict, list[Problem]]:
    wrong: list[Problem] = []
    missing: list[Problem] = []
    for answer in step.answers:
        _judge_answer(answer, step, context, wrong, missing)
    _judge_outcomes(step, wrong)
    if step.read_store:
        _judge_store(step, context, wrong, missing)
    if not step.answers and (step.expected is not None or step.counts or step.outcomes):
        missing.append(Problem(code="no_answer", values={"reason": ""}))
    verdict = Verdict.FAIL if wrong else Verdict.INCONCLUSIVE if missing else Verdict.PASS
    problems = wrong + missing
    return verdict, [problem for index, problem in enumerate(problems) if problem not in problems[:index]]


def _judge_answer(answer: Answer, step: StepResult, context: Context, wrong: list[Problem], missing: list[Problem]) -> None:
    if answer.outcome is None:
        missing.append(Problem(code="no_answer", values={"reason": answer.error or f"HTTP {answer.status}"}))
    # Private text may only go to people who belong there, and never with a refusal.
    foreign = [mark for mark in answer.marks if mark not in answer.may_see or answer.outcome is not Outcome.ALLOWED]
    if foreign:
        wrong.append(Problem(code="leaked", values={"objects": foreign}))
    if answer.outcome is Outcome.HIDDEN and answer.like_unknown is False:
        wrong.append(Problem(code="reveals_existence"))
    if answer.outcome is Outcome.HIDDEN and answer.compared and answer.like_unknown is None:
        missing.append(Problem(code="not_compared"))
    if answer.outcome in (None, Outcome.ALLOWED):
        return
    # A refusal says something about permissions only if the person was signed in and the record was there.
    if answer.who is not None and answer.who not in context.worked:
        missing.append(Problem(code="never_worked", values={"who": answer.who}))
    if answer.outcome in (Outcome.REFUSED, Outcome.HIDDEN):
        last = context.reached.get(answer.target)
        if last is None or (context.in_order and last < answer.started):
            missing.append(Problem(code="never_reached", values={"objects": [answer.target]}))


def _judge_outcomes(step: StepResult, wrong: list[Problem]) -> None:
    seen = [answer.outcome for answer in step.answers if answer.outcome is not None]
    if step.expected is not None:
        wrong += [Problem(code="outcome", values={"expected": step.expected.value, "actual": o.value}) for o in seen if o is not step.expected]
        for answer in step.answers:
            absent = [mark for mark in step.must_show if mark not in answer.marks]
            if answer.outcome is Outcome.ALLOWED and step.expected is Outcome.ALLOWED and absent:
                wrong.append(Problem(code="not_shown", values={"objects": absent}))
    if step.counts and len(seen) == len(step.answers) and Counter(seen) != Counter(step.counts):
        expected, actual = ({outcome.value: n for outcome, n in counts.items()} for counts in (step.counts, Counter(seen)))
        wrong.append(Problem(code="counts", values={"expected": expected, "actual": actual}))
    if step.outcomes:
        wrong += [Problem(code="unexpected", values={"actual": o.value}) for o in sorted(set(seen) - set(step.outcomes))]


def _judge_store(step: StepResult, context: Context, wrong: list[Problem], missing: list[Problem]) -> None:
    if not step.from_the_start:
        missing.append(Problem(code="not_reset"))
    if context.silent_tables:
        missing.append(Problem(code="silent_tables", values={"tables": list(context.silent_tables)}))
    if step.changes is None:
        missing.append(Problem(code="store_not_read"))
        return
    actual, expected = plain(step.changes), plain(step.expected_changes)
    foreign = {company: rows for company, rows in actual.items() if company not in (*step.companies, SHARED)}
    if foreign:
        wrong.append(Problem(code="other_company", values={"actual": foreign}))
    own = {company: rows for company, rows in actual.items() if company not in foreign}
    if step.outcomes:  # how much changes in the company itself depends on who was first
        own, expected = ({SHARED: rows[SHARED]} if SHARED in rows else {} for rows in (own, expected))
    if own != expected:
        wrong.append(Problem(code="store", values={"expected": expected, "actual": own}))


def plain(changes: Changes) -> Changes:
    """Without the zeros, so that "no entry" and "nothing changed" are equal."""
    return {company: rows for company, tables in changes.items() if (rows := {name: count for name, count in sorted(tables.items()) if count})}


def judge_fact(fact: FactResult) -> Verdict:
    if fact.value is None or (fact.at_least is not None and fact.value < fact.at_least):
        return Verdict.INCONCLUSIVE
    return Verdict.PASS if fact.equals is None or fact.value == fact.equals else Verdict.FAIL


def judge_case(case: Case, policy: Policy, context: Context) -> None:
    """A step or fact of the policy that was not observed must not go unnoticed."""
    for step in case.steps:
        step.verdict, step.problems = judge_step(step, context)
    for fact in case.facts:
        fact.verdict = judge_fact(fact)
    verdicts = [step.verdict for step in case.steps] + [fact.verdict for fact in case.facts]
    steps, facts = 1, 0
    if case.kind == "scenario":
        steps, facts = len(policy.scenarios[case.id].steps), len(policy.scenarios[case.id].facts)
    if case.kind == "database":
        verdicts.append(_judge_database(case, policy))
    if case.kind == "screen":
        steps = 0
        verdicts.append(_judge_screen(case, policy))
    if len(case.steps) < steps or len(case.facts) < facts:
        verdicts.append(Verdict.INCONCLUSIVE)
    case.verdict = worst(verdicts)


def _judge_database(case: Case, policy: Policy) -> Verdict:
    check = policy.database[case.id]
    if case.observed is None or str(case.observed).startswith("error") or (check.given is not None and not case.given):
        return Verdict.INCONCLUSIVE
    return Verdict.PASS if case.observed == check.expect else Verdict.FAIL


def _judge_screen(case: Case, policy: Policy) -> Verdict:
    wanted = {name: step.expect for name, step in policy.screen.steps.items()} if policy.screen else {}
    if any(case.screen[name] != expected for name, expected in wanted.items() if name in case.screen):
        return Verdict.FAIL
    return Verdict.PASS if case.screen.keys() >= wanted.keys() else Verdict.INCONCLUSIVE


def expected_cases(policy: Policy) -> list[Case]:
    """Every check that the policy asks for, in its order. The browser windows are extra."""
    cases = []
    if policy.matrix:
        for row in policy.matrix.rows:
            for company, cast in policy.matrix.companies.items():
                cases += [Case(id=f"{row}/{company}/{actor}", kind="matrix", company=company, actor=actor, row=row) for actor in cast]
    cases += [Case(id=name, kind="scenario") for name in policy.scenarios]
    cases += [Case(id=name, kind="database", actor=check.who) for name, check in policy.database.items()]
    return cases


def judge(cases: list[Case], policy: Policy, silent_tables: list[str]) -> list[Case]:
    """All cases in the order of the policy, each with its verdict. One that is missing is there without observations."""
    observed = {case.id: case for case in cases}
    complete = [observed.pop(case.id, case) for case in expected_cases(policy)] + [case for case in observed.values() if case.kind == "screen"]
    context = _context(complete, tuple(silent_tables))
    in_order = Context(context.worked, context.reached, context.silent_tables, in_order=True)
    for case in complete:
        judge_case(case, policy, in_order if case.kind == "matrix" else context)
    return complete


def _context(cases: list[Case], silent_tables: tuple[str, ...]) -> Context:
    answers = [answer for case in cases for step in case.steps for answer in step.answers]
    worked = frozenset(answer.who for answer in answers if answer.who is not None and answer.outcome is Outcome.ALLOWED)
    reached: dict[str, float] = {}
    for answer in answers:
        if answer.outcome in (Outcome.ALLOWED, Outcome.CONFLICT):
            reached[answer.target] = max(answer.started, reached.get(answer.target, 0))
    return Context(worked, reached, silent_tables)


def open_run(text: str) -> Run:
    """A saved run. The verdicts in the file are not believed: they are worked out again from the observations."""
    run = Run.model_validate_json(text)
    run.cases = judge(run.cases, run.policy, run.silent_tables)
    run.controls = try_the_judge(run)
    return run


def try_the_judge(run: Run) -> Controls:
    """
    Would a mistake be noticed? Each passed step is judged again with a false expectation, then with a false recording:
    one more row changed in a company that has nothing to do with it. Both must fail. The app is not run again.
    """
    controls = Controls()
    context = _context(run.cases, tuple(run.silent_tables))
    for case in run.cases:
        for step in case.steps:
            if step.verdict is not Verdict.PASS or not step.answers:
                continue
            controls.rules_changed += 1
            controls.rules_noticed += judge_step(step.model_copy(update=_another_expectation(step)), context)[0] is Verdict.FAIL
            if step.changes is not None:
                touched = {**step.changes, "?": {"rows": 1}}
                controls.recordings_changed += 1
                controls.recordings_noticed += judge_step(step.model_copy(update={"changes": touched}), context)[0] is Verdict.FAIL
    return controls


def _another_expectation(step: StepResult) -> dict[str, object]:
    if step.expected is not None:
        return {"expected": Outcome.REFUSED if step.expected is Outcome.ALLOWED else Outcome.ALLOWED}
    if step.counts:
        return {"counts": {Outcome.HIDDEN: len(step.answers)}}
    return {"outcomes": [Outcome.HIDDEN]}

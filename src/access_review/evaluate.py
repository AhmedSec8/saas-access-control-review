"""
Compares what was observed with what was expected. Knows no app and no language.

A false "passed" is the worst this program can do. So everything a verdict rests on has to have been observed: what is
missing makes it INCONCLUSIVE, and only what is proven to be wrong makes it FAIL.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace

from .policy import Outcome, Policy
from .record import SHARED, Answer, Case, Changes, Controls, FactResult, Problem, Run, StepResult, Verdict, worst

DENIED = {Outcome.REFUSED, Outcome.HIDDEN, Outcome.SIGNED_OUT}


@dataclass(frozen=True)
class Context:
    """What the rest of the run says about a single step."""

    signed_in: dict[tuple[str, int], list[float]] = field(default_factory=dict)
    """When a session got something done that is not open to everybody. Without that, a refusal may have another reason."""
    reached: dict[str, float] = field(default_factory=dict)
    """When somebody last reached a record. Without that, it may not have been there."""
    silent: tuple[str, ...] = ()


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


def foreign_marks(answer: Answer) -> list[str]:
    """Private text may only go to people who belong there, and never with a refusal."""
    return [mark for mark in answer.marks if mark not in answer.may_see or answer.outcome is not Outcome.ALLOWED]


def _judge_answer(answer: Answer, step: StepResult, context: Context, wrong: list[Problem], missing: list[Problem]) -> None:
    if answer.outcome is None:
        missing.append(Problem(code="no_answer", values={"reason": answer.error or f"HTTP {answer.status}"}))
    foreign = foreign_marks(answer) + (foreign_marks(step.witness) if step.witness else [])
    if foreign:
        wrong.append(Problem(code="leaked", values={"objects": foreign}))
    if answer.outcome is Outcome.HIDDEN and answer.like_unknown is False:
        wrong.append(Problem(code="reveals_existence"))
    if answer.outcome is Outcome.HIDDEN and answer.compared and answer.like_unknown is None:
        missing.append(Problem(code="not_compared"))
    if answer.outcome in (None, Outcome.ALLOWED):
        return
    # A refusal says something about permissions only if the person was signed in and the record was there.
    if answer.who is not None:
        before = answer.outcome is Outcome.SIGNED_OUT  # the session has to have been good, and otherwise still be good
        if not any((time < answer.started) is before for time in context.signed_in.get((answer.who, answer.session), [])):
            missing.append(Problem(code="never_worked", values={"who": answer.who}))
    if answer.outcome in (Outcome.REFUSED, Outcome.HIDDEN):
        seen = step.witness is not None and step.witness.outcome is Outcome.ALLOWED and step.witness.target == answer.target
        if not (answer.present or seen or context.reached.get(answer.target, -1) > answer.started):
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
        missing.append(Problem(code="not_reset", values={"objects": step.left_over or ["?"]}))
    if context.silent:
        missing.append(Problem(code="silent", values={"objects": list(context.silent)}))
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
    elsewhere = sorted({answer.target for answer in step.answers if answer.outcome is Outcome.ALLOWED and answer.hit is False})
    if elsewhere:
        wrong.append(Problem(code="other_record", values={"objects": elsewhere}))
    if step.later is None:
        missing.append(Problem(code="store_not_read"))
    elif step.later and (step.later.keys() == {SHARED} or any(answer.outcome is Outcome.ALLOWED for answer in step.answers)):
        # What belongs to no company may also have changed for a reason of its own.
        missing.append(Problem(code="still_at_work", values={"actual": step.later}))
    elif step.later:  # a refusal that is carried out all the same, only later
        wrong.append(Problem(code="later", values={"actual": step.later}))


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
    if case.observed is None or str(case.observed).startswith("error") or not case.signed_in or (check.given is not None and not case.given):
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


def judge(cases: list[Case], policy: Policy, silent: list[str], controls: list[Answer]) -> list[Case]:
    """All cases in the order of the policy, each with its verdict. One that is missing is there without observations."""
    observed = {case.id: case for case in cases}
    complete = [observed.pop(case.id, case) for case in expected_cases(policy)] + [case for case in observed.values() if case.kind == "screen"]
    context = _context(complete, policy, silent, controls)
    for case in complete:
        # Every row of the table starts on the same data, so a record that is reached later was there. In a scenario it may
        # have been deleted in between, and only what happens in the same scenario counts.
        ours = context if case.kind == "matrix" else replace(context, reached=_reached([case]))
        judge_case(case, policy, ours)
    return complete + _by_the_way(controls, complete)


def _by_the_way(controls: list[Answer], cases: list[Case]) -> list[Case]:
    """The last requests are only there to test the review. If one of them gets private data that no check has seen, that counts."""
    known = {(answer.who, answer.do, answer.target) for answer in _answers(cases) if foreign_marks(answer)}
    found = []
    for answer in controls:
        if (foreign := foreign_marks(answer)) and (answer.who, answer.do, answer.target) not in known:
            problem = Problem(code="leaked", values={"objects": foreign})
            step = StepResult(number=1, expected=Outcome.SIGNED_OUT, answers=[answer], read_store=False, verdict=Verdict.FAIL, problems=[problem])
            found.append(Case(id=f"{answer.do}/{answer.target}/{answer.who or 'nobody'}", kind="control", steps=[step], verdict=Verdict.FAIL))
    return found


def _answers(cases: list[Case]) -> list[Answer]:
    steps = [step for case in cases for step in case.steps]
    return [answer for step in steps for answer in (*step.answers, *([step.witness] if step.witness else []))]


def _reached(cases: list[Case]) -> dict[str, float]:
    reached: defaultdict[str, float] = defaultdict(lambda: -1)
    for answer in _answers(cases):
        if answer.outcome in (Outcome.ALLOWED, Outcome.CONFLICT):
            reached[answer.target] = max(answer.started, reached[answer.target])
    return dict(reached)


def _context(cases: list[Case], policy: Policy, silent: list[str], controls: list[Answer]) -> Context:
    answers = _answers(cases) + controls
    # Somebody without a session was turned away from this very record, so whoever gets through has one.
    nobody = [answer for answer in answers if answer.who is None]
    closed = {(answer.do, answer.target) for answer in nobody if answer.outcome not in (None, Outcome.ALLOWED)}
    closed -= {(answer.do, answer.target) for answer in nobody if answer.outcome in (None, Outcome.ALLOWED)}
    signed_in: defaultdict[tuple[str, int], list[float]] = defaultdict(list)
    for answer in answers:
        if (
            answer.outcome is Outcome.ALLOWED
            and answer.who
            and (answer.do, answer.target) in closed
            and not policy.operations[answer.do].ends_session
        ):
            signed_in[answer.who, answer.session].append(answer.started)
    return Context(dict(signed_in), _reached([case for case in cases if case.kind == "matrix"]), tuple(silent))


def open_run(text: str) -> Run:
    """A saved run. The verdicts in the file are not believed: they are worked out again from the observations."""
    run = Run.model_validate_json(text)
    run.cases = judge(run.cases, run.policy, run.silent, run.controls_sent)
    run.controls = try_the_judge(run)
    return run


def try_the_judge(run: Run) -> Controls:
    """
    Would a mistake be noticed? Each passed step is judged again with a false expectation, then with a false recording:
    one more row changed in a company that has nothing to do with it. Both must fail. The app is not run again.
    """
    controls = Controls()
    context = _context(run.cases, run.policy, run.silent, run.controls_sent)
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

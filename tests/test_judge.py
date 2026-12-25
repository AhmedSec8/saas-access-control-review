"""The judge without an app: what makes a step pass, fail or stay open."""

from __future__ import annotations

from typing import Any

import pytest

from access_review.evaluate import Context, judge_fact, judge_step, open_run, plain, try_the_judge
from access_review.policy import Outcome
from access_review.record import Answer, FactResult, Run, StepResult, Verdict
from access_review.report import access_verdict, render, work_verdict


def answer(outcome: Outcome | None = Outcome.ALLOWED, **more: Any) -> Answer:
    values = {"who": "omar", "do": "edit", "on": "cedar.sent", "target": "cedar.sent", "method": "PATCH", "path": "/", "status": 200}
    return Answer(**{**values, "outcome": outcome, "may_see": ["cedar.sent"], "started": 1, **more})


def step(**more: Any) -> StepResult:
    values: dict[str, Any] = {"number": 1, "companies": ["cedar"], "expected": Outcome.ALLOWED, "answers": [answer()], "changes": {}}
    return StepResult(**{**values, **more})


def refused(**more: Any) -> StepResult:
    return step(**{"expected": Outcome.REFUSED, "answers": [answer(Outcome.REFUSED)], **more})


# Omar got something done before and after, and somebody reached the order after him.
GOOD = Context({("omar", 1): [0.5, 2]}, {"cedar.sent": 2})


def codes(result: StepResult, context: Context = GOOD) -> tuple[str, list[str]]:
    verdict, problems = judge_step(result, context)
    return verdict.value, [problem.code for problem in problems]


def test_as_expected() -> None:
    assert codes(step()) == ("PASS", [])
    assert codes(refused()) == ("PASS", [])


@pytest.mark.parametrize("actual", [outcome for outcome in Outcome if outcome is not Outcome.REFUSED])
def test_any_other_outcome_fails(actual: Outcome) -> None:
    assert codes(refused(answers=[answer(actual)])) == ("FAIL", ["outcome"])


def test_a_refusal_that_still_changed_something_fails() -> None:
    assert codes(refused(changes={"cedar": {"orders": 1}})) == ("FAIL", ["store"])
    assert codes(refused(changes={"shared": {"users": 1}})) == ("FAIL", ["store"])


def test_a_success_that_changed_nothing_or_too_much_fails() -> None:
    expected = {"cedar": {"orders": 1}}
    assert codes(step(expected_changes=expected)) == ("FAIL", ["store"])
    assert codes(step(expected_changes=expected, changes={"cedar": {"orders": 1}, "palm": {"orders": 1}})) == ("FAIL", ["other_company"])
    assert codes(step(expected_changes=expected, changes={"cedar": {"orders": 1, "refunds": 0}})) == ("PASS", [])


def test_private_text_in_the_wrong_answer_fails() -> None:
    assert codes(step(answers=[answer(marks=["palm.sent"])])) == ("FAIL", ["leaked"])
    assert codes(refused(answers=[answer(Outcome.REFUSED, marks=["cedar.sent"])])) == ("FAIL", ["leaked"])


def test_what_one_person_may_see_does_not_count_for_another() -> None:
    both = [answer(may_see=["cedar.sent", "palm.sent"]), answer(Outcome.ALLOWED, marks=["palm.sent"])]
    assert codes(step(expected=None, counts={Outcome.ALLOWED: 2}, answers=both)) == ("FAIL", ["leaked"])


def test_a_different_answer_for_a_hidden_record_fails() -> None:
    hidden = {"expected": Outcome.HIDDEN}
    assert codes(step(**hidden, answers=[answer(Outcome.HIDDEN, compared=True, like_unknown=True)])) == ("PASS", [])
    assert codes(step(**hidden, answers=[answer(Outcome.HIDDEN, compared=True, like_unknown=False)])) == ("FAIL", ["reveals_existence"])
    assert codes(step(**hidden, answers=[answer(Outcome.HIDDEN, compared=True)])) == ("INCONCLUSIVE", ["not_compared"])


def test_an_empty_answer_is_not_a_success() -> None:
    assert codes(step(must_show=["cedar.sent"])) == ("FAIL", ["not_shown"])


@pytest.mark.parametrize(
    ("result", "problem"),
    [
        (step(changes=None), "store_not_read"),
        (step(from_the_start=False, left_over=["roles"]), "not_reset"),
        (step(answers=[answer(None, error="ReadTimeout")]), "no_answer"),
        (step(answers=[]), "no_answer"),
    ],
)
def test_missing_evidence_is_never_a_pass(result: StepResult, problem: str) -> None:
    assert codes(result) == ("INCONCLUSIVE", [problem])


@pytest.mark.parametrize(
    ("context", "problem"),
    [
        (Context({}, {"cedar.sent": 2}), "never_worked"),  # perhaps he was never signed in
        (Context({("omar", 1): [0.5]}, {"cedar.sent": 2}), "never_worked"),  # perhaps not any more
        (Context({("omar", 1): [2]}, {}), "never_reached"),  # perhaps the order was not there
        (Context({("omar", 1): [2]}, {"cedar.sent": 0.5}), "never_reached"),  # perhaps not any more
        (Context({("omar", 1): [2]}, {"cedar.sent": 2}, ("refunds",)), "silent"),  # perhaps the login sees no refunds
    ],
)
def test_a_refusal_proves_nothing_by_itself(context: Context, problem: str) -> None:
    assert codes(refused(), context) == ("INCONCLUSIVE", [problem])


def test_a_record_was_there_if_the_store_or_a_witness_says_so() -> None:
    nobody_later = Context({("omar", 1): [2]}, {})
    assert codes(refused(answers=[answer(Outcome.REFUSED, present=True)]), nobody_later) == ("PASS", [])
    assert codes(refused(witness=answer(who="layla")), nobody_later) == ("PASS", [])
    assert codes(refused(witness=answer(Outcome.HIDDEN, who="layla")), nobody_later)[0] == "INCONCLUSIVE"
    assert codes(refused(witness=answer(who="layla", target="palm.sent")), nobody_later)[0] == "INCONCLUSIVE"


def test_an_ended_session_must_have_been_good_before() -> None:
    ended = step(expected=Outcome.SIGNED_OUT, answers=[answer(Outcome.SIGNED_OUT)])
    assert codes(ended) == ("PASS", [])
    assert codes(ended, Context({("omar", 1): [2]}, {}))[0] == "INCONCLUSIVE"


def test_a_proven_problem_outweighs_missing_evidence() -> None:
    assert codes(refused(answers=[answer()], changes=None))[0] == "FAIL"


def test_simultaneous_requests_are_counted() -> None:
    two: dict[str, Any] = {"expected": None, "counts": {Outcome.ALLOWED: 1, Outcome.CONFLICT: 1}}
    assert codes(step(**two, answers=[answer(), answer(Outcome.CONFLICT)])) == ("PASS", [])
    assert codes(step(**two, answers=[answer(), answer()])) == ("FAIL", ["counts"])


def test_simultaneous_requests_may_not_touch_another_company() -> None:
    open_end: dict[str, Any] = {"expected": None, "outcomes": [Outcome.ALLOWED]}
    assert codes(step(**open_end, changes={"cedar": {"refunds": 7}})) == ("PASS", [])
    assert codes(step(**open_end, changes={"cedar": {"refunds": 7}, "palm": {"refunds": 1}})) == ("FAIL", ["other_company"])


def test_a_situation_that_did_not_arise_proves_nothing() -> None:
    assert judge_fact(FactResult(number=1, at_least=1, value=0)) is Verdict.INCONCLUSIVE
    assert judge_fact(FactResult(number=1, at_least=1, value=3)) is Verdict.PASS
    assert judge_fact(FactResult(number=1, equals=0, value=1)) is Verdict.FAIL
    assert judge_fact(FactResult(number=1, equals=0)) is Verdict.INCONCLUSIVE


def test_no_change_and_no_entry_are_equal() -> None:
    assert plain({"cedar": {"orders": 0}, "palm": {}}) == {}


def test_every_check_of_the_orders_desk_passes(run: Run) -> None:
    assert {case.id: case.verdict for case in run.cases if case.verdict is not Verdict.PASS} == {}
    assert len(run.cases) == 140
    assert access_verdict(run) is work_verdict(run) is Verdict.PASS


def test_every_false_rule_and_every_foreign_change_is_noticed(run: Run) -> None:
    controls = try_the_judge(run)
    assert controls.rules_noticed == controls.rules_changed > 150
    assert controls.recordings_noticed == controls.recordings_changed > 150


def test_a_saved_run_is_judged_again(run: Run) -> None:
    changed = run.model_copy(deep=True)
    case = next(case for case in changed.cases if case.id == "edit_sent/cedar/staff")
    case.steps[0].answers[0].outcome = Outcome.ALLOWED  # what happened is changed, the verdict still says PASS
    again = open_run(changed.text())
    assert again.verdict_of(["matrix.edit_sent"]) is Verdict.FAIL
    assert access_verdict(again) is Verdict.FAIL
    assert work_verdict(again) is Verdict.PASS


def test_a_step_that_disappeared_is_noticed(run: Run) -> None:
    changed = run.model_copy(deep=True)
    case = next(case for case in changed.cases if case.id == "withdrawn-in-one-company")
    case.steps.pop()
    assert open_run(changed.text()).verdict_of([case.id]) is Verdict.INCONCLUSIVE


def test_a_check_that_disappeared_is_noticed(run: Run) -> None:
    changed = run.model_copy(deep=True)
    changed.cases = [case for case in changed.cases if case.id != "read-refunds" and case.row != "refund"]
    again = open_run(changed.text())
    assert len(again.cases) == len(run.cases)
    assert again.verdict_of(["matrix"]) is again.verdict_of(["read-refunds"]) is Verdict.INCONCLUSIVE
    assert access_verdict(again) is Verdict.INCONCLUSIVE


def test_nothing_is_claimed_about_a_check_that_did_not_run(run: Run) -> None:
    """The browser windows are extra. What rests on them is left out, and not counted as passed."""
    assert run.verdict_of(["screen", "withdrawn-in-one-company"]) is Verdict.NOT_RUN
    page = render(run, ("en",))
    assert "The save button stayed on Nour" not in page
    assert "Order 102 exists in both companies" in page


def test_a_write_into_another_company_is_a_matter_of_access(run: Run) -> None:
    """Also if it came with an edit that was permitted."""
    changed = run.model_copy(deep=True)
    case = next(case for case in changed.cases if case.id == "edit_draft/cedar/owner")
    case.steps[0].changes = {**(case.steps[0].changes or {}), "palm": {"orders": 1}}
    again = open_run(changed.text())
    assert access_verdict(again) is Verdict.FAIL
    assert "Something succeeded that should have been refused, or data reached somebody" in render(again, ("en",))


def test_money_paid_twice_is_not_called_a_breach(run: Run) -> None:
    changed = run.model_copy(deep=True)
    case = next(case for case in changed.cases if case.id == "refund-twice")
    for answer_ in case.steps[0].answers:
        answer_.outcome = Outcome.ALLOWED
    again = open_run(changed.text())
    assert access_verdict(again) is Verdict.PASS
    assert work_verdict(again) is Verdict.FAIL


def test_a_breach_in_the_middle_of_work_reaches_the_first_headline(run: Run) -> None:
    changed = run.model_copy(deep=True)
    case = next(case for case in changed.cases if case.id == "refund-twice")
    case.steps[0].changes = {**(case.steps[0].changes or {}), "palm": {"orders": 1}}
    page = render(open_run(changed.text()), ("en",))
    assert "Something succeeded that should have been refused, or data reached somebody" in page
    assert "Nothing outside a person’s permissions was carried out" not in page


def test_nothing_is_dismissed_without_its_evidence(run: Run) -> None:
    reason = run.policy.investigated["same-number"].because.en
    changed = run.model_copy(deep=True)
    case = next(case for case in changed.cases if case.id == "mixed-identifiers")
    case.steps[0].answers[0].outcome = Outcome.ALLOWED
    before, after = render(run, ("en",)), render(open_run(changed.text()), ("en",))
    sentence = reason.partition(",")[0]
    assert sentence in before
    assert sentence not in after
    assert "Not dismissed yet" in after

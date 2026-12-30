"""Goes through the policy step by step. The app is put back to its starting point before every case."""

from __future__ import annotations

import platform
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime
from typing import Any

import psycopg

from . import VERSION
from .connector import MADE_UP, Connector, Objects, fill, shown_object
from .evaluate import judge, plain, try_the_judge
from .lab import LABS, OrdersDesk
from .policy import Call, Operation, Outcome, Policy, PolicyError, Scenario, Step, from_environment
from .record import SHARED, Answer, Case, Changes, Controls, FactResult, Run, Shot, StepResult
from .storage import Picture, QueryFailed, Store, Unreadable, ask_as_server, difference, home, knows, was_hit, without_sessions

DENIED = {Outcome.REFUSED, Outcome.HIDDEN, Outcome.SIGNED_OUT}


def review(policy: Policy, sha256: str, *, database_url: str | None = None, browser: bool = False) -> Run:
    begun, clock = datetime.now().astimezone(), time.perf_counter()
    if policy.lab and policy.lab not in LABS:
        raise PolicyError(f'lab: there is none called "{policy.lab}"')
    lab = LABS[policy.lab](database_url) if policy.lab else None
    runner = None
    try:
        runner = Runner(policy, lab)
        cases = runner.run()
        shots: list[Shot] = []
        if browser and lab is not None and policy.screen:
            from .browser import withdraw_in_two_windows

            runner.reset()
            screen, shots = withdraw_in_two_windows(lab, runner)
            cases.append(screen)
        silent = runner.store.silent(runner.objects.companies) if runner.store else []
        controls = runner.controls(cases)
        run = Run(
            id=begun.strftime("run-%Y%m%d-%H%M%S"),
            started_at=begun.isoformat(timespec="seconds"),
            seconds=round(time.perf_counter() - clock, 1),
            tool=VERSION,
            system=f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
            database=runner.store.product if runner.store else None,
            target=policy.base_url or "local",
            policy=policy.without_secrets(),
            policy_sha256=sha256,
            cases=judge(cases, policy, silent, controls),
            controls=Controls(),
            silent=silent,
            controls_sent=controls,
            shots=shots,
        )
        run.controls = try_the_judge(run)
        return run
    finally:
        if runner is not None:
            runner.close()
        if lab is not None:
            lab.stop()


class Runner:
    def __init__(self, policy: Policy, lab: OrdersDesk | None) -> None:
        self.policy = policy
        self.lab = lab
        self.start = time.perf_counter()
        people = lab.people if lab else {name: person.id for name, person in policy.people.items() if person.id}
        self.objects = Objects(lab.objects if lab else policy.objects, people)
        self._check_requests()
        self.connector = Connector(policy, lab.base_url if lab else policy.base_url or "", self.objects, lab.sign_in_values if lab else {})
        url = lab.access.auditor if lab else from_environment(policy.storage.url or "") if policy.storage else None
        if policy.storage and not (url or "").strip():
            raise PolicyError('storage: "url" is empty. Without it nobody would see what a refused request changed')
        self.store = Store(url, policy.storage) if policy.storage and url else None
        self._watched: tuple[StepResult, Picture] | None = None
        """The last step and what the store held right after it."""

    def close(self) -> None:
        self.connector.close()
        if self.store:
            self.store.close()

    def reset(self) -> list[str]:
        """Names the tables that are not at their start again."""
        self._look_again()
        if self.lab:
            self.lab.reset()
        self.connector.reset()
        picture = self.picture()
        if self.store is None:
            return []
        if picture is None:
            return ["?"]
        # Without a reset there is no start to go back to. Every check then compares with what it found.
        return self.store.left_over(picture) if self.lab or self.policy.reset else []

    def picture(self) -> Picture | None:
        if self.store is None:
            return None
        try:
            return self.store.picture()
        except Unreadable:
            return None

    def _look_again(self, now: Picture | None = None) -> None:
        """What has changed since the last step although nobody asked for anything."""
        if self._watched is not None and self.policy.storage is not None:
            step, then = self._watched
            self._watched = None
            now = now or self.picture()
            if now is None:
                step.later = None
            else:
                then, now = (without_sessions(picture, self.policy.storage.not_reset) for picture in (then, now))
                step.later = plain(difference(then, now, self.objects))

    def run(self) -> list[Case]:
        self.connector.sign_in_everybody()
        cases = self._matrix()
        cases += [self._scenario(name, scenario) for name, scenario in self.policy.scenarios.items()]
        cases += [self._database_case(name) for name in self.policy.database]
        return cases

    # --- What a refusal needs to mean something ------------------------------------------------------------------------

    def _permitted(self, by: str | None = None, target: str | None = None) -> list[tuple[str, str, str, dict[str, Any]]]:
        """Requests that only read and that the policy permits to this person or for this record."""
        found = []
        if self.policy.matrix:
            for row in self.policy.matrix.rows.values():
                for company, cast in self.policy.matrix.companies.items():
                    found += [(cast[actor], row.do, _object(company, row.on), row.values) for actor, o in row.expect.items() if o is Outcome.ALLOWED]
        for scenario in self.policy.scenarios.values():
            found += [(c.who, c.do, c.on, c.values) for step in scenario.steps if step.expect is Outcome.ALLOWED for c in step.calls]
        reading = {name for name, operation in self.policy.operations.items() if operation.request.method == "GET"}
        return [
            (who, do, on, extra)
            for who, do, on, extra in found
            if who and do in reading and by in (None, who) and target in (None, self._target(do, on, extra))
        ]

    def _target(self, do: str, on: str, extra: dict[str, Any]) -> str:
        values = {**dict.fromkeys(MADE_UP, ""), **self.objects.values(on, extra)}
        return self.objects.target(self.policy.operations[do].request, values, extra)

    def _ask_a_witness(self, step: StepResult) -> None:
        """If the store cannot tell whether a hidden record is there, somebody who may open it does so at once."""
        for answer in step.answers:
            if answer.outcome in (Outcome.REFUSED, Outcome.HIDDEN) and not answer.present:
                for who, do, on, extra in self._permitted(target=answer.target)[:3]:
                    step.witness = self.connector.call(who, do, on, extra, self.start)
                    if step.witness.outcome is Outcome.ALLOWED:
                        return

    def controls(self, cases: list[Case]) -> list[Answer]:
        """
        After everything else. Is a page that somebody used as proof open to everybody? And is each person still signed in,
        after the last time they were refused?
        """
        answers = [answer for case in cases for step in case.steps for answer in step.answers]
        known = {(answer.do, answer.target) for answer in answers if answer.who is None}
        self.reset()
        sent = []
        for who in self.policy.people:
            mine = [answer for answer in answers if answer.who == who]
            for _, do, on, extra in self._permitted(by=who) if mine else []:
                asked = (do, self._target(do, on, extra))
                if asked not in known:
                    known.add(asked)
                    sent.append(self.connector.call(None, do, on, extra, self.start))
                sent.append(self.connector.call(who, do, on, extra, self.start))
                if sent[-1].outcome is Outcome.ALLOWED:
                    break
        return sent

    # --- Before anything is sent --------------------------------------------------------------------------------------

    def _check_requests(self) -> None:
        """Every request that the policy leads to can be made. What is wrong is named with its place, all at once."""
        wrong = []
        for where, do, on, extra in self._all_requests():
            try:
                self.objects.check(self.policy.operations[do], on, extra)
            except PolicyError as problem:
                wrong.append(f"- {where}: {problem}")
        companies = set(self.objects.companies.values())
        for name, person in self.policy.people.items():
            try:
                for value in (*person.values.values(), *person.headers.values()):
                    from_environment(value)
                if self.policy.sign_in and person.values:
                    fill([self.policy.sign_in.path, self.policy.sign_in.body], person.values)
            except PolicyError as problem:
                wrong.append(f"- people.{name}: {problem}")
            wrong += [
                f'- people.{name}: there is no company "{company}" among the objects' for company in person.companies if company not in companies
            ]
        tables = self.policy.storage.tables if self.policy.storage else {}
        for name, operation in self.policy.operations.items():
            unknown = [table for table in (*operation.changes, *operation.shared_changes) if table not in tables]
            wrong += [f'- operations.{name}: "storage" has no table "{table}"' for table in unknown]
        if wrong:
            raise PolicyError("\n".join(dict.fromkeys(wrong)))

    def _all_requests(self) -> list[tuple[str, str, str, dict[str, Any]]]:
        found = []
        if self.policy.matrix:
            for name, row in self.policy.matrix.rows.items():
                for company in self.policy.matrix.companies:
                    found.append((f"matrix.rows.{name}", row.do, _object(company, row.on), row.values))
        for name, scenario in self.policy.scenarios.items():
            for number, step in enumerate(scenario.steps, start=1):
                found += [(f"scenarios.{name}, step {number}", call.do, call.on, call.values) for call in step.calls]
        for name, check in self.policy.database.items():
            found += [(f"database.{name}", call.do, call.on, call.values) for call in check.prepare]
        return found

    # --- One request for each cell of the matrix -----------------------------------------------------------------------

    def _matrix(self) -> list[Case]:
        """
        First everybody who has to be refused, then everybody else. A record that a permitted person still reaches afterwards
        was there when the others asked for it, even if the app cannot be put back to its start in between.
        """
        matrix = self.policy.matrix
        if matrix is None:
            return []
        cells = [(name, row, company, actor) for name, row in matrix.rows.items() for company, cast in matrix.companies.items() for actor in cast]
        return [self._cell(*cell) for denied in (True, False) for cell in cells if (cell[1].expect[cell[3]] in DENIED) is denied]

    def _cell(self, name: str, row: Any, company: str, actor: str) -> Case:
        assert self.policy.matrix
        person = self.policy.matrix.companies[company][actor]
        on, operation, expected = _object(company, row.on), self.policy.operations[row.do], row.expect[actor]
        step = StepResult(number=1, companies=[company], expected=expected)
        self._reset_before(step)
        if expected is Outcome.ALLOWED:
            step.expected_changes = _changes(company, operation, None)
            step.must_show = [shown_object(shown, on) for shown in operation.shows]
        self._observe(step, {person}, lambda: [self.connector.call(person, row.do, on, row.values, self.start)])
        if person and operation.ends_session:
            self.connector.forget(person)
        return Case(id=f"{name}/{company}/{actor}", kind="matrix", company=company, actor=actor, row=name, steps=[step])

    # --- Several steps on the same data --------------------------------------------------------------------------------

    def _scenario(self, name: str, scenario: Scenario) -> Case:
        case = Case(id=name, kind="scenario")
        left_over = self.reset()
        ended: set[str] = set()
        for number, step in enumerate(scenario.steps, start=1):
            if step.lab:
                assert self.lab is not None
                self.lab.do(step.lab)
                ended.add(step.lab.partition(" ")[2])
                case.steps.append(StepResult(number=number, read_store=False))
                continue
            result = self._expectation(number, step)
            result.from_the_start, result.left_over = not left_over, left_over
            self._observe(result, {call.who for call in step.calls}, self._sender(step))
            self.connector.left |= set(step.leaves.items())
            self.connector.left -= set(step.returns.items())
            ended |= {call.who for call in step.calls if self.policy.operations[call.do].ends_session}
            case.steps.append(result)
        self._look_again()
        if self.store:
            for number, fact in enumerate(scenario.facts, start=1):
                result_of_fact = FactResult(number=number, equals=fact.equals, at_least=fact.at_least)
                try:
                    result_of_fact.value = self.store.number(fact.sql, self.objects.names())
                except QueryFailed as problem:
                    result_of_fact.error = str(problem)
                case.facts.append(result_of_fact)
        self.connector.left.clear()
        for person in ended:  # who has signed out here signs in again for the next one
            self.connector.forget(person)
        return case

    def _reset_before(self, step: StepResult) -> None:
        step.left_over = self.reset()
        step.from_the_start = not step.left_over

    def _sender(self, step: Step) -> Callable[[], list[Any]]:
        if step.together:
            return lambda: self.connector.call_together(step.together, self.start)
        call: Call = step.calls[0]
        return lambda: [self.connector.call(call.who, call.do, call.on, call.values, self.start)]

    def _expectation(self, number: int, step: Step) -> StepResult:
        companies = sorted({call.on.partition(".")[0] for call in step.calls})
        result = StepResult(number=number, companies=companies, expected=step.expect, counts=step.counts, outcomes=step.outcomes)
        if step.do is not None and step.on is not None:
            operation = self.policy.operations[step.do]
            if step.changes is not None or step.expect is Outcome.ALLOWED:
                result.expected_changes = _changes(companies[0], operation, step.changes)
            result.must_show = [shown_object(shown, step.on) for shown in operation.shows]
        elif step.changes:
            result.expected_changes = {companies[0]: step.changes}
        return result

    def _observe(self, step: StepResult, people: set[str | None], send: Callable[[], list[Any]]) -> None:
        if not all(self.connector.is_signed_in(person) for person in people):
            self._look_again()  # signing in writes as well, and is not what the last step was about, nor this one
            for person in people:
                self.connector.client(person)
        step.read_store = self.store is not None
        before = self.picture()
        self._look_again(before)
        step.answers = send()
        after = self.picture()
        for answer in step.answers:
            answer.present = before is not None and home(before, self.objects, answer.target) is not None
        if before is not None and after is not None:
            step.changes = plain(difference(before, after, self.objects))
            for answer in step.answers:
                answer.hit = was_hit(before, after, self.objects, answer, step.expected_changes)
            self._watched = (step, after)
        self._ask_a_witness(step)

    # --- The database without the server -------------------------------------------------------------------------------

    def _database_case(self, name: str) -> Case:
        assert self.lab is not None
        check = self.policy.database[name]
        step = StepResult(number=1)
        self._reset_before(step)
        names = self.objects.names()
        for call in check.prepare:
            self.connector.call(call.who, call.do, call.on, call.values, self.start)
            if self.policy.operations[call.do].ends_session:
                self.connector.forget(call.who)
        case = Case(id=name, kind="database", actor=check.who, steps=[step])
        if check.given and self.store:
            with suppress(QueryFailed):
                case.given = self.store.number(check.given, names)
        session = self.lab.session_of(self.connector.client(check.who).cookies) if check.who else None
        case.signed_in = session is None or knows(self.lab.access.app, session)
        own = {company for company, label in self.objects.companies.items() if check.who and label in self.policy.people[check.who].companies}
        before = self.picture()
        try:
            case.observed = ask_as_server(self.lab.access.app, check, session, names, own)
        except psycopg.Error as problem:
            case.observed = f"error {problem.sqlstate}"
        after = self.picture()
        if before is not None and after is not None:
            step.changes = plain(difference(before, after, self.objects))
        return case


def _object(company: str, state: str | None) -> str:
    return f"{company}.{state}" if state else company


def _changes(company: str, operation: Operation, other: dict[str, int] | None) -> Changes:
    return plain({company: operation.changes if other is None else other, SHARED: operation.shared_changes})

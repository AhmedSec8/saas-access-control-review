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
from .connector import Connector, Objects, shown_object
from .evaluate import judge, plain, try_the_judge
from .lab import LABS, OrdersDesk
from .policy import Call, Operation, Outcome, Policy, PolicyError, Scenario, Step, from_environment
from .record import SHARED, Case, Changes, Controls, FactResult, Run, Shot, StepResult
from .storage import Picture, Store, ask_as_server, difference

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
        silent = runner.store.silent_tables if runner.store else []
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
            cases=judge(cases, policy, silent),
            controls=Controls(),
            silent_tables=silent,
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
        url = lab.access.auditor if lab else from_environment(policy.storage.url) if policy.storage and policy.storage.url else None
        self.store = Store(url, policy.storage) if policy.storage and url else None

    def close(self) -> None:
        self.connector.close()
        if self.store:
            self.store.close()

    def reset(self) -> bool:
        """Whether the stored data is at its start again, as far as that is known."""
        if self.lab:
            self.lab.reset()
        self.connector.reset()
        picture = self.picture()
        return picture is None or self.store is None or self.store.is_at_the_start(picture)

    def picture(self) -> Picture | None:
        if self.store is None:
            return None
        try:
            return self.store.picture()
        except psycopg.OperationalError:
            return None

    def run(self) -> list[Case]:
        cases = self._matrix()
        cases += [self._scenario(name, scenario) for name, scenario in self.policy.scenarios.items()]
        cases += [self._database_case(name) for name in self.policy.database]
        return cases

    # --- Before anything is sent --------------------------------------------------------------------------------------

    def _check_requests(self) -> None:
        """Every request that the policy leads to can be made. What is wrong is named with its place, all at once."""
        wrong = []
        for where, do, on, extra in self._all_requests():
            try:
                self.objects.check(self.policy.operations[do], on, extra)
            except PolicyError as problem:
                wrong.append(f"- {where}: {problem}")
        for name, person in self.policy.people.items():
            try:
                for value in (*person.values.values(), *person.headers.values()):
                    from_environment(value)
            except PolicyError as problem:
                wrong.append(f"- people.{name}: {problem}")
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
        step = StepResult(number=1, companies=[company], expected=expected, from_the_start=self.reset())
        if expected is Outcome.ALLOWED:
            step.expected_changes = _changes(company, operation, None)
            step.must_show = [shown_object(shown, on) for shown in operation.shows]
        self._observe(step, {person}, lambda: [self.connector.call(person, row.do, on, row.values, self.start)])
        return Case(id=f"{name}/{company}/{actor}", kind="matrix", company=company, actor=actor, row=name, steps=[step])

    # --- Several steps on the same data --------------------------------------------------------------------------------

    def _scenario(self, name: str, scenario: Scenario) -> Case:
        case = Case(id=name, kind="scenario")
        from_the_start = self.reset()
        ended: set[str] = set()
        for number, step in enumerate(scenario.steps, start=1):
            if step.lab:
                assert self.lab is not None
                self.lab.do(step.lab)
                ended.add(step.lab.partition(" ")[2])
                case.steps.append(StepResult(number=number, read_store=False))
                continue
            result = self._expectation(number, step)
            result.from_the_start = from_the_start
            self._observe(result, {call.who for call in step.calls}, self._sender(step))
            ended |= {call.who for call in step.calls if self.policy.operations[call.do].ends_session}
            case.steps.append(result)
        if self.store:
            for number, fact in enumerate(scenario.facts, start=1):
                result_of_fact = FactResult(number=number, equals=fact.equals, at_least=fact.at_least)
                with suppress(psycopg.Error, LookupError):
                    result_of_fact.value = self.store.number(fact.sql, self.objects.names())
                case.facts.append(result_of_fact)
        for person in ended:  # who has signed out here signs in again for the next one
            self.connector.forget(person)
        return case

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
        for person in people:  # signing in writes as well, and is not what this step is about
            self.connector.client(person)
        step.read_store = self.store is not None
        before = self.picture()
        step.answers = send()
        after = self.picture()
        if before is not None and after is not None:
            step.changes = plain(difference(before, after, self.objects))

    # --- The database without the server -------------------------------------------------------------------------------

    def _database_case(self, name: str) -> Case:
        assert self.lab is not None
        check = self.policy.database[name]
        step = StepResult(number=1, from_the_start=self.reset())
        names = self.objects.names()
        for call in check.prepare:
            self.connector.call(call.who, call.do, call.on, call.values, self.start)
        case = Case(id=name, kind="database", actor=check.who, steps=[step])
        if check.given and self.store:
            with suppress(psycopg.Error, LookupError):
                case.given = self.store.number(check.given, names)
        session = self.lab.session_of(self.connector.client(check.who).cookies) if check.who else None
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

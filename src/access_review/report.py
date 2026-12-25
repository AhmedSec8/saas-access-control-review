"""One HTML file from a finished run, in Arabic, English or both. It works offline and links to nothing."""

from __future__ import annotations

import base64
import hashlib
import html
import re
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from functools import cache
from importlib.resources import files
from typing import Any, Literal

import yaml
from jinja2 import Environment, PackageLoader, StrictUndefined
from markupsafe import Markup, escape

from .evaluate import DENIED
from .policy import Outcome, Part, Policy, PolicyError, Words, missing_text
from .record import Case, Changes, Problem, Run, StepResult, Verdict, worst

Language = Literal["ar", "en"]
LANGUAGES: tuple[Language, ...] = ("en", "ar")


@cache
def texts(language: Language) -> dict[str, Any]:
    data = yaml.safe_load(files(__package__).joinpath(f"texts/{language}.yaml").read_text("utf-8"))
    assert isinstance(data, dict)
    return data


def code(value: object) -> Markup:
    """Numbers, addresses and names that are read from left to right, also inside Arabic."""
    return Markup('<bdi dir="ltr">{}</bdi>').format(value)


def languages_of(source: Part, choice: str | None) -> tuple[tuple[Language, ...], str]:
    """
    The languages of a report, and what to tell about them. Without a choice these are all in which the file is completely
    written. A text that somebody has forgotten must not silently cost the whole language.
    """
    wanted = [language for language in LANGUAGES if choice in (None, "both", language)]
    missing = {language: list(missing_text(source, language)) for language in wanted}
    complete = tuple(language for language in wanted if not missing[language])
    told = "\n".join(_told(language, places) for language, places in missing.items() if places)
    if not complete or (choice == "both" and told):
        raise PolicyError(told)
    count = len(list(missing_text(source, None)))
    forgotten = any(0 < len(places) < count for places in missing.values())
    return complete, told if forgotten else ""


def _told(language: Language, places: list[str]) -> str:
    more = f" and {len(places) - 5} more" if len(places) > 5 else ""
    return f"No report in {'Arabic' if language == 'ar' else 'English'}: it has no text for {', '.join(places[:5])}{more}"


class Speaker:
    """Everything a template says in one language."""

    def __init__(self, language: Language) -> None:
        self.language = language
        self.texts = texts(language)
        self.direction = self.texts["direction"]

    def __call__(self, key: str, **values: object) -> Markup:
        found: Any = self.texts
        for part in key.split("."):
            found = found[part]
        return Markup(escape(found)).format(**values)  # noqa: S704 - escaped

    def words(self, words: Words) -> str:
        return str(getattr(words, self.language))

    def date(self, moment: datetime) -> str:
        return str(self.texts["date"]).format(day=moment.day, month=self.texts["months"][moment.month - 1], year=moment.year)

    def apart(self, value: object) -> Markup:
        """A text that may end with a Latin name: what follows must not join it."""
        return Markup('<span dir="{}">{}</span>').format(self.direction, value)

    @staticmethod
    def whole(value: object) -> Markup:
        """Kept on one line."""
        return Markup('<span class="number">{}</span>').format(value)

    def join(self, parts: list[Markup]) -> Markup:
        return Markup(escape(self.texts["comma"])).join(parts)  # noqa: S704 - escaped


class ReviewText(Speaker):
    def __init__(self, language: Language, run: Run) -> None:
        super().__init__(language)
        self.run = run
        self.policy: Policy = run.policy

    def title_of(self, case: Case) -> Markup:
        policy = self.policy
        if case.kind == "scenario":
            return escape(self.words(policy.scenarios[case.id].title))
        if case.kind == "database":
            return escape(self.words(policy.database[case.id].title))
        if case.kind == "screen" and policy.screen:
            return escape(self.words(policy.screen.title))
        if case.kind == "control":
            answer = case.steps[0].answers[0]
            who = escape(policy.people[answer.who].name) if answer.who else self("nobody")
            return Markup("{}: {}").format(self.words(policy.operations[answer.do].title), who)
        assert case.row
        return Markup("{}: {}").format(self.row_title(case.row), self.actor(case))

    def actor_title(self, actor: str) -> str:
        assert self.policy.matrix
        return next(self.words(one.title) for one in self.policy.matrix.actors if one.id == actor)

    def actors(self, cases: list[Case]) -> Markup:
        return self.join([escape(self.actor_title(actor)) for actor in dict.fromkeys(case.actor for case in cases) if actor])

    def actor(self, case: Case) -> Markup:
        """Who asked in one cell of the table."""
        policy = self.policy
        assert policy.matrix and case.actor and case.company
        person = policy.matrix.companies[case.company][case.actor]
        actor = self.actor_title(case.actor)
        return Markup("{} ({})").format(actor, policy.people[person].name) if person else escape(actor)

    def row_title(self, row: str) -> str:
        assert self.policy.matrix
        line = self.policy.matrix.rows[row]
        return self.words(line.title or self.policy.operations[line.do].title)

    def counts(self, counts: Mapping[Outcome, int] | Mapping[str, int]) -> Markup:
        ordered = sorted(((Outcome(key), n) for key, n in counts.items()), key=lambda item: list(Outcome).index(item[0]))
        return self.join([self(f"count.{outcome.value}", n=n) for outcome, n in ordered])

    def step_result(self, step: StepResult) -> Markup:
        seen = Counter(answer.outcome for answer in step.answers if answer.outcome)
        if len(step.answers) > 1:
            return self.counts(seen)
        if not seen:
            return Markup("")
        return Markup("{} {}").format(self(f"outcome.{next(iter(seen)).value}"), code(step.answers[0].status))

    def changes(self, changes: Changes) -> Markup:
        parts = [self("changed", table=code(f"{company}.{table}"), count=n) for company, tables in changes.items() for table, n in tables.items()]
        return self.join(parts) if parts else self("nothing")

    def problem(self, problem: Problem) -> Markup:
        values: dict[str, object] = dict(problem.values)
        if problem.code in ("outcome", "unexpected"):
            values = {key: self(f"outcome.{value}") for key, value in values.items()}
        elif problem.code == "counts":
            values = {key: self.counts(value) for key, value in problem.values.items()}
        elif problem.code in ("store", "other_company", "later", "still_at_work"):
            values = {key: self.changes(value) for key, value in problem.values.items()}
        elif "objects" in values:
            values = {key: self.join([code(name) for name in value]) for key, value in problem.values.items()}
        elif problem.code == "never_worked":
            values = {"who": code(self.policy.people[problem.values["who"]].name)}
        elif problem.code == "no_answer":
            values = {"reason": code(problem.values["reason"])}
        return self(f"problem.{problem.code}", **values)

    def problems_of(self, case: Case) -> list[dict[str, Any]]:
        """What went wrong, and at which request."""
        found: list[dict[str, Any]] = []
        scenario = self.policy.scenarios.get(case.id) if case.kind == "scenario" else None
        for step in case.steps:
            note = self.words(scenario.steps[step.number - 1].note) if scenario else None
            told = [self.problem(problem) for problem in step.problems]
            if told:
                found.append({"note": note, "number": step.number, "problems": told, "answers": step.answers[:1] if len(step.answers) == 1 else []})
        rest: list[Markup] = []
        if scenario:
            for fact in case.facts:
                if fact.verdict is not Verdict.PASS:
                    wanted = fact.at_least if fact.equals is None else fact.equals
                    rest.append(self.fact(self.words(scenario.facts[fact.number - 1].title), fact.value, wanted))
                    if fact.error:
                        rest.append(self("problem.fact_error", reason=code(fact.error)))
        if case.kind == "database" and case.steps and case.observed != self.policy.database[case.id].expect:
            rest.append(self("problem.database", value=self.observed(case)))
        elif case.kind == "database" and not case.signed_in:
            rest.append(self("problem.session_unknown"))
        elif case.kind == "database" and self.policy.database[case.id].given and not case.given:
            rest.append(self("problem.nothing_to_find"))
        if case.kind == "screen" and self.policy.screen:
            for name, on_screen in self.policy.screen.steps.items():
                seen = case.screen.get(name)
                if seen != on_screen.expect:
                    rest.append(self.fact(self.words(on_screen.title), self.seen(seen), self.seen(on_screen.expect)))
        if len(case.steps) < (len(scenario.steps) if scenario else 0 if case.kind == "screen" else 1):
            rest.append(self("problem.missing_steps"))
        if scenario and len(case.facts) < len(scenario.facts):
            rest.append(self("problem.missing_facts"))
        if rest:
            found.append({"note": None, "number": None, "problems": rest, "answers": []})
        return found

    def fact(self, title: str, value: object, wanted: object) -> Markup:
        return self("problem.fact", title=title, value="?" if value is None else value, equals="?" if wanted is None else wanted)

    def seen(self, value: str | None) -> Markup:
        known = self.texts["screen"]
        return self("screen.nothing") if value is None else escape(known[value]) if value in known else code(value)

    def observed(self, case: Case) -> Markup:
        if case.observed in ("refused", "nothing", "own_company"):
            return self(f"database.{case.observed}")
        return code(case.observed)


# Proof that somebody got at something, whatever the step was about.
REACHED = {"leaked", "reveals_existence", "other_company", "other_record", "later"}


def _is_about_access(case: Case, policy: Policy) -> bool:
    return case.kind != "scenario" or policy.scenarios[case.id].about == "access"


def _access_steps(case: Case, policy: Policy) -> list[StepResult]:
    """Everything that had to be refused counts, also in the middle of a test about work."""
    ours = _is_about_access(case, policy)
    return [step for step in case.steps if step.answers and (step.expected in DENIED or (ours and step.expected is not Outcome.ALLOWED))]


def access_verdict(run: Run) -> Verdict:
    """Everything that had to be refused, and everything that reached somebody it does not belong to."""
    verdicts = []
    for case in run.cases:
        verdicts += [step.verdict for step in _access_steps(case, run.policy)]
        verdicts += [Verdict.FAIL for step in case.steps if any(problem.code in REACHED for problem in step.problems)]
        if _is_about_access(case, run.policy):
            verdicts += [fact.verdict for fact in case.facts]
            if case.kind in ("database", "screen") or _is_cut_short(case, run.policy):
                verdicts.append(case.verdict)
    return worst(verdicts)


def work_verdict(run: Run) -> Verdict:
    """Everything that is permitted, and everything about work that has to come out right."""
    verdicts = []
    for case in run.cases:
        work = not _is_about_access(case, run.policy)
        verdicts += [step.verdict for step in case.steps if step.answers and (work or step.expected is Outcome.ALLOWED)]
        verdicts += [fact.verdict for fact in case.facts if work]
        if work and _is_cut_short(case, run.policy):
            verdicts.append(case.verdict)
    return worst(verdicts)


def _is_cut_short(case: Case, policy: Policy) -> bool:
    """Whether a step or a value that the policy asks for was never observed."""
    if case.kind != "scenario":
        return not case.steps
    scenario = policy.scenarios[case.id]
    return len(case.steps) < len(scenario.steps) or len(case.facts) < len(scenario.facts)


def only_another_answer(run: Run) -> bool:
    """Whether everything that failed was refused all the same, for example with 404 where 403 was expected."""
    for case in run.cases:
        if any(problem.code in REACHED for step in case.steps for problem in step.problems):
            return False
        for step in _access_steps(case, run.policy):
            if any(problem.code != "outcome" or problem.values["actual"] == "allowed" for problem in step.problems):
                return False
        if _is_about_access(case, run.policy):
            if any(fact.verdict is not Verdict.PASS for fact in case.facts) or _is_cut_short(case, run.policy):
                return False
            if case.kind in ("database", "screen") and case.verdict is not Verdict.PASS:
                return False
    return True


def headline(run: Run, name: str, verdict: Verdict) -> str:
    """Which sentence is true. Without a look at the database there is less to say."""
    kind = verdict.value
    if name == "access" and verdict is Verdict.FAIL and only_another_answer(run):
        kind = "OTHERWISE"
    return f"{name}.{kind}" if run.database or kind not in ("PASS", "OTHERWISE") else f"{name}.{kind}_answers"


def legend(run: Run) -> list[tuple[str, str]]:
    """What the status codes in the table mean in this run, as key of the text and codes."""
    answers = [answer for case in run.cases if case.kind == "matrix" for step in case.steps for answer in step.answers]
    found = []
    for outcome in Outcome:
        ours = [answer for answer in answers if answer.outcome is outcome]
        if not ours:
            continue
        key = outcome.value
        if outcome is Outcome.ALLOWED and (not run.database or run.verdict_of(["matrix"]) is not Verdict.PASS):
            key = "allowed_answers"
        if outcome is Outcome.HIDDEN and all(answer.like_unknown for answer in ours):
            key = "hidden_same"
        found.append((f"matrix.legend.{key}", "/".join(sorted({str(answer.status) for answer in ours}))))
    return found


def reasons(run: Run, case: Case) -> list[str]:
    """In English and without markup, for the terminal."""
    if any(True for _ in missing_text(run.policy, "en")):
        return []
    found = [str(problem) for part in ReviewText("en", run).problems_of(case) for problem in part["problems"]]
    return [html.unescape(re.sub(r"<[^>]+>", "", text)) for text in dict.fromkeys(found)]


def troubles(run: Run) -> list[list[Case]]:
    """What did not pass. The cells of one line of the table that went wrong in the same way belong together."""
    groups: dict[tuple[object, ...], list[Case]] = {}
    for case in run.cases:
        if case.verdict in (Verdict.FAIL, Verdict.INCONCLUSIVE):
            codes = frozenset(problem.code for step in case.steps for problem in step.problems) - {"leaked"}
            alike = (case.row, case.verdict, codes) if case.kind == "matrix" else (case.kind, case.id)
            groups.setdefault(alike, []).append(case)
    # The first case is shown in full, so it is the one with most to tell.
    return [sorted(cases, key=lambda case: -sum(len(step.problems) for step in case.steps)) for cases in groups.values()]


def cells(run: Run, row: str) -> list[dict[str, Any]]:
    """One cell for each actor. If the companies differ, the one that went wrong is shown."""
    assert run.policy.matrix
    found: list[dict[str, Any]] = []
    for actor in run.policy.matrix.actors:
        cases = [case for case in run.cases if case.kind == "matrix" and case.row == row and case.actor == actor.id]
        if not cases:
            found.append({"verdict": Verdict.NOT_RUN, "outcome": None, "status": None})
            continue
        shown = next((case for case in cases if case.verdict is not Verdict.PASS), cases[0])
        answer = shown.steps[0].answers[0] if shown.steps and shown.steps[0].answers else None
        verdict = worst([case.verdict for case in cases])
        found.append({"verdict": verdict, "outcome": answer.outcome if answer else None, "status": answer.status if answer else None})
    return found


def fonts() -> Markup:
    """
    Ordinary letters, and the same ones on every computer: the Naskh of printed Arabic, and a Latin with the shapes and widths
    of Arial. Both are free. Naskh letters are small for their size, so they are drawn a little larger beside Latin ones.
    """
    rules = []
    for family, weight, name in (
        ("Noto Naskh Arabic", "400;size-adjust:112%", "NotoNaskhArabic-Regular"),
        ("Noto Naskh Arabic", "700;size-adjust:112%", "NotoNaskhArabic-Bold"),
        ("Arimo", "400", "Arimo-Regular"),
        ("Arimo", "700", "Arimo-Bold"),
    ):
        data = base64.b64encode(files(__package__).joinpath(f"fonts/{name}.woff2").read_bytes()).decode()
        rules.append(f'@font-face{{font-family:"{family}";font-weight:{weight};src:url(data:font/woff2;base64,{data}) format("woff2")}}')
    return Markup("".join(rules))  # noqa: S704 - only our own fonts


SCRIPT = files(__package__).joinpath("templates/language.js").read_text("utf-8")


def environment() -> Environment:
    env = Environment(loader=PackageLoader("access_review"), autoescape=True, undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True)
    env.filters["code"] = code
    env.globals.update(
        style=Markup(files(__package__).joinpath("templates/report.css").read_text("utf-8")),  # noqa: S704 - our own file
        fonts=fonts(),
        script=Markup(SCRIPT),  # noqa: S704 - our own file
        script_hash=base64.b64encode(hashlib.sha256(SCRIPT.encode()).digest()).decode(),
        Verdict=Verdict,
        Outcome=Outcome,
    )
    return env


def render(run: Run, languages: tuple[Language, ...] = LANGUAGES) -> str:
    kinds = {kind: [case for case in run.cases if case.kind == kind] for kind in ("matrix", "scenario", "database", "screen")}
    access, work = access_verdict(run), work_verdict(run)
    template = environment().get_template("review.html.j2")
    return template.render(
        run=run,
        policy=run.policy,
        speakers=[ReviewText(language, run) for language in languages],
        titles={language: texts(language)["review"]["title"] for language in languages},
        started=datetime.fromisoformat(run.started_at),
        answers=[("access", access, headline(run, "access", access)), ("work", work, headline(run, "work", work))],
        passed=sum(case.verdict is Verdict.PASS for case in run.cases),
        troubled=troubles(run),
        kinds=kinds,
        legend=legend(run),
        cells=cells,
    )

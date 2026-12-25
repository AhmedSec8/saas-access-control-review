"""
A report from findings that a person wrote down. The program adds nothing to them: it checks that the parts are there,
works out the CVSS score from the vector, hides secrets in the evidence and lays the report out in both languages.
"""

from __future__ import annotations

import base64
import re
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from cvss import CVSS4
from cvss.exceptions import CVSS4Error
from pydantic import Field, StringConstraints, ValidationError, field_validator, model_validator

from .policy import Part, PlainLoader, PolicyError, Words, _lines, read_text
from .report import LANGUAGES, Language, Speaker, environment

MASK = "[…]"
HEADERS = r"(?:(?:proxy-)?authorization|(?:set-)?cookie2?|x-(?:api-key|auth-token|csrf-token|xsrf-token))"
NAMES = (
    r"(?:(?:password|passwd|passphrase|secret|token|api[_-]?key|private[_-]?key|session(?:[_-]?id)?|sessid|credential)[\w-]{0,300}"
    r"|(?<![A-Za-z])(?:pin|pwd|otp|jwt)(?:[_-]\w{0,40})?)"
)
# What may stand in front of such a name. Only used after something fixed, and with an end: otherwise a long text without
# spaces would take minutes.
FRONT = r"[\w-]{0,40}"
QUOTE = r"""\\?["']"""  # also as it looks in JSON inside of JSON
QUOTED = r"""\\"[^"\\\n]*\\"|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'"""
SECRETS = [
    # A header: as an option of a command, where it ends with the quote it began with; as a name and a value in quotes; and
    # raw, where it goes on to the end of the line whatever stands in it, also if it only begins on the next one.
    (re.compile(rf"""(?i)(["'])({HEADERS}\s*:\s*)(?:(?!\1)[^\n])+"""), rf"\1\2{MASK}"),
    (re.compile(rf"""(?i)({HEADERS}(?:{QUOTE})?\s*[:,=]\s*)(?:{QUOTED})"""), rf"\1{MASK}"),
    (re.compile(rf"""(?i)({HEADERS}[ \t]*:[ \t]*(?:\r?\n[ \t]*)?)(?!{re.escape(MASK)})[^\s"'][^\n]*"""), rf"\1{MASK}"),
    (re.compile(r"""(--(?:header|data-raw)[=\s]+)("[^"]*"|'[^']*')"""), rf"\1{MASK}"),
    (re.compile(r"""((?:--(?:cookie|auth-cred)[=\s]+|(?:^|\s)-b\s*(?=["']?[^\s"'=]+=)))("[^"]*"|'[^']*'|[^\s"']+)"""), rf"\1{MASK}"),
    (re.compile(rf"(?i)({NAMES}(?:{QUOTE})?\s*[:=]\s*)\{{[^}}]*\}}"), rf"\1{MASK}"),
    # After a colon a value goes on to the end, as in "Password: two words". After an equals sign it is one word.
    (re.compile(rf"""(?i)({NAMES}(?:{QUOTE})?\s*:\s*)(?:{QUOTED}|[^,;&}}"'\n]+)"""), rf"\1{MASK}"),
    (re.compile(rf"""(?i)({NAMES}(?:{QUOTE})?\s*=>?\s*)(?:{QUOTED}|[^\s,;&?}}"'<]+)"""), rf"\1{MASK}"),
    (re.compile(rf"(?i)(<(?:[\w.-]{{1,40}}:)?{FRONT}{NAMES}(?:\s[^<>]*)?>)[^<]+(</)"), rf"\1{MASK}\2"),
    # A form: as HTML, and as it is sent in parts.
    (re.compile(rf"""(?i)(<input\b(?=[^>]*(?:type|name)=["']?{FRONT}{NAMES})[^>]*\bvalue=)(?:"[^"]*"|'[^']*'|[^\s>]+)"""), rf"\1{MASK}"),
    (re.compile(rf"""(?i)(name=["']{FRONT}{NAMES}["'][^\n]*\n(?:[\w-]+:[^\n]*\n)*\s*\n)[^\n]*"""), rf"\1{MASK}"),
    (re.compile(r"(?i)([?&](?:code|key|sig|signature|auth)=)[^\s&\"'#]+"), rf"\1{MASK}"),
    (re.compile(r"(?i)(\bbearer\s+)[\w.~+/=-]+"), rf"\1{MASK}"),
    (re.compile(r"\beyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]*"), MASK),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bgh[pousr]_\w{20,}|\bsk[-_]\w[\w-]{18,}"), MASK),
    (re.compile(r"""((?:^|\s)(?:-u|--user)[\s=]+["']?)[^\s"']+"""), rf"\1{MASK}"),
    (re.compile(r"(\b[a-z][a-z0-9+.-]{0,20}://)[^\s/@]{1,500}@"), rf"\1{MASK}@"),
    (re.compile(r"\b[\w.%+-]{1,64}(?:@|%40)(?!example\.(?:com|net|org)\b)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+){0,10}\.[A-Za-z]{2,}\b"), MASK),
]


class Evidence(Part):
    title: Words
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000)] | None = None
    picture: str | None = None

    @model_validator(mode="after")
    def one_kind(self) -> Evidence:
        if (self.text is None) == (self.picture is None):
            raise ValueError('evidence is either "text" or a "picture"')
        return self


class Retest(Part):
    state: Literal["fixed", "still_there", "not_retested"]
    on: date | None = None
    note: Words | None = None

    @model_validator(mode="after")
    def when(self) -> Retest:
        if self.state != "not_retested" and self.on is None:
            raise ValueError('say "on" which day it was tested again')
        return self


class Finding(Part):
    id: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,20}$")]
    title: Words
    where: str
    cvss: str
    impact: Words
    steps: Annotated[list[Words], Field(min_length=1)]
    evidence: Annotated[list[Evidence], Field(min_length=1)]
    fix: Words
    asvs: list[Annotated[str, Field(pattern=r"^([1-9]|1[0-7])\.\d{1,2}\.\d{1,2}$")]] = []
    retest: Retest

    @field_validator("cvss")
    @classmethod
    def valid_vector(cls, vector: str) -> str:
        try:
            CVSS4(vector)
        except CVSS4Error as problem:
            raise ValueError(f"not a CVSS 4.0 vector: {problem}") from None
        return vector

    @property
    def score(self) -> float:
        return float(CVSS4(self.cvss).base_score)

    @property
    def severity(self) -> str:
        return str(CVSS4(self.cvss).severity).lower()


class Dismissed(Part):
    seemed: Words
    because: Words
    evidence: Annotated[list[Evidence], Field(min_length=1)]


class Findings(Part):
    format: Literal[1]
    title: Words
    target: str
    authorization: Words
    """Why this testing was allowed. For a public training app, that it ran on your own computer."""
    prepared_by: str
    begun: date
    finished: date
    tools: list[str] = []
    summary: Words
    confirmed: list[Finding] = []
    dismissed: list[Dismissed] = []
    scope: list[Words] = []

    @model_validator(mode="after")
    def complete(self) -> Findings:
        ids = [finding.id for finding in self.confirmed]
        if len(set(ids)) < len(ids):
            raise ValueError("two findings have the same id")
        if self.finished < self.begun:
            raise ValueError("the work finished before it began")
        for finding in self.confirmed:
            if finding.retest.on is not None and finding.retest.on < self.begun:
                raise ValueError(f"{finding.id} was tested again before the work began")
        return self


def load(path: Path) -> Findings:
    text = read_text(path)
    open_lines = [str(number) for number, line in enumerate(text.splitlines(), start=1) if "TODO" in line and not line.lstrip().startswith("#")]
    if open_lines:
        raise PolicyError(f"{path.name} still has a TODO in line {', '.join(open_lines)}. A report is only made from finished text")
    try:
        found = Findings.model_validate(yaml.load(text, PlainLoader))  # noqa: S506 - a safe loader
    except yaml.YAMLError as problem:
        raise PolicyError(f"{path.name} is not valid YAML: {problem}") from None
    except ValidationError as problem:
        raise PolicyError(f"{path.name}:\n" + "\n".join(_lines(problem))) from None
    for item in [*(e for f in found.confirmed for e in f.evidence), *(e for d in found.dismissed for e in d.evidence)]:
        if item.picture:
            picture(path.parent, item.picture)
    return found


def hide_secrets(text: str) -> str:
    """The usual forms of passwords, tokens, cookies and e-mail addresses. A person has to look all the same."""
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    return text


def picture(folder: Path, name: str) -> str:
    file = (folder / name).resolve()
    kinds = {b"\x89PNG": "image/png", b"\xff\xd8\xff": "image/jpeg"}
    if not file.is_relative_to(folder.resolve()) or not file.is_file():
        raise PolicyError(f'There is no picture "{name}" next to the findings')
    data = file.read_bytes()
    kind = next((kind for start, kind in kinds.items() if data.startswith(start)), None)
    if kind is None:
        raise PolicyError(f'"{name}" is neither PNG nor JPEG')
    return f"data:{kind};base64,{base64.b64encode(data).decode()}"


def render(found: Findings, folder: Path, languages: tuple[Language, ...] = LANGUAGES) -> str:
    values: dict[str, Any] = {
        "found": found,
        "confirmed": sorted(found.confirmed, key=lambda finding: -finding.score),
        "speakers": [Speaker(language) for language in languages],
        "titles": {language: Speaker(language).words(found.title) for language in languages},
        "hide": hide_secrets,
        "picture": lambda name: picture(folder, name),
    }
    return environment().get_template("findings.html.j2").render(values)

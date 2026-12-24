"""Sends what the policy describes and notes what comes back. It never judges."""

from __future__ import annotations

import html
import json
import re
import secrets
import string
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any

import httpx

from .policy import Call, Operation, Outcome, Person, Policy, PolicyError, Request, from_environment
from .record import Answer

PLACE = re.compile(r"\{(\w+)\}")
MADE_UP = ("key", "text")
"""Values that every request can use without anybody naming them: a new identifier and a new text."""


class Objects:
    """The records the policy talks about, by the names it gives them, such as cedar.sent."""

    def __init__(self, objects: Mapping[str, Mapping[str, Any]], people: Mapping[str, str]) -> None:
        self._objects = {name: dict(values) for name, values in objects.items()}
        self._people = dict(people)
        self.marks: dict[str, str] = {}
        for name, values in self._objects.items():
            mark = str(values.get("mark", ""))
            if mark in self.marks:
                raise PolicyError(f'objects.{name}: "{self.marks[mark]}" has the same mark, so a leak could not be told apart')
            if mark:
                self.marks[mark] = name
        self.companies = {str(values["company"]): name.partition(".")[0] for name, values in self._objects.items() if "company" in values}

    def values(self, name: str, extra: Mapping[str, Any]) -> dict[str, Any]:
        if name not in self._objects:
            raise PolicyError(f'there is no object "{name}"')
        return {**self._objects[name], **{key: self._resolve(value) for key, value in extra.items()}}

    def names(self) -> dict[str, str]:
        """For queries: %(nour)s is a person, %(cedar)s a company, %(cedar_sent)s an order."""
        found = dict(self._people)
        for name, values in self._objects.items():
            found[name.replace(".", "_")] = str(values.get("id") or values["company"])
        return found

    def target(self, name: str, extra: Mapping[str, Any]) -> str:
        """The record a request asks for: {id: "@palm.sent"} asks for that one, whatever company the address names."""
        other = extra.get("id")
        return other[1:] if isinstance(other, str) and other.startswith("@") and other[1:] in self._objects else name

    def check(self, operation: Operation, name: str, extra: Mapping[str, Any]) -> None:
        """Whether this request can be made at all. Raises what is missing."""
        known = {**self.values(name, extra), **dict.fromkeys(MADE_UP, "")}
        for place in _places([operation.request.path, operation.request.body]):
            if place not in known:
                raise PolicyError(f'nothing says what "{{{place}}}" is')
        for shown in operation.shows:
            if shown_object(shown, name) not in self.marks.values():
                raise PolicyError(f'"shows" needs an object "{shown_object(shown, name)}" with a "mark"')

    def _resolve(self, value: Any) -> Any:
        """@nour is the identifier of a person, @cedar.draft that of a record."""
        if not isinstance(value, str) or not value.startswith("@"):
            return value
        names = self.names()
        key = value[1:].replace(".", "_")
        if key not in names:
            raise PolicyError(f'"{value}" is neither a person with an "id" nor an object')
        return names[key]


def shown_object(shown: str, on: str) -> str:
    return on if shown == "self" else f"{on.partition('.')[0]}.{shown}"


def _places(template: Any) -> Iterator[str]:
    if isinstance(template, dict):
        template = list(template.values())
    if isinstance(template, list):
        for value in template:
            yield from _places(value)
    elif isinstance(template, str):
        yield from PLACE.findall(template)


def fill(template: Any, values: Mapping[str, Any]) -> Any:
    """Puts values into a request. "{version}" alone keeps its type, so a number stays a number."""
    if isinstance(template, dict):
        return {key: fill(value, values) for key, value in template.items()}
    if isinstance(template, list):
        return [fill(value, values) for value in template]
    if not isinstance(template, str):
        return template
    whole = PLACE.fullmatch(template)

    def one(name: str) -> Any:
        if name not in values:
            raise PolicyError(f'nothing says what "{{{name}}}" is')
        return values[name]

    return one(whole.group(1)) if whole else PLACE.sub(lambda match: str(one(match.group(1))), template)


class Connector:
    def __init__(self, policy: Policy, base_url: str, objects: Objects, people: Mapping[str, Mapping[str, str]]) -> None:
        self.policy = policy
        self.base_url = base_url.rstrip("/")
        self.objects = objects
        self._people = people
        self._clients: dict[str | None, httpx.Client] = {}
        self._lock = threading.Lock()
        self._codes = {status: outcome for outcome, statuses in policy.outcomes.items() for status in statuses}
        marked = sorted(objects.marks.values())
        self._visible = {name: [mark for mark in marked if mark.partition(".")[0] in person.companies] for name, person in policy.people.items()}

    # --- Sessions -----------------------------------------------------------------------------------------------------

    def client(self, who: str | None) -> httpx.Client:
        """One session for each person, for as long as the run lasts. A new role never brings a new session."""
        with self._lock:
            if who not in self._clients:
                self._clients[who] = self._signed_in(who)
            return self._clients[who]

    def _signed_in(self, who: str | None) -> httpx.Client:
        client = httpx.Client(base_url=self.base_url, timeout=20, follow_redirects=False, trust_env=False)
        if who is None:
            return client
        person: Person = self.policy.people[who]
        client.headers.update({name: from_environment(value) for name, value in person.headers.items()})
        values = {**{key: from_environment(value) for key, value in person.values.items()}, **self._people.get(who, {})}
        if self.policy.sign_in is not None and values:
            request = self.policy.sign_in
            answer = self._request(client, request, values)
            if not answer.is_success:
                client.close()
                raise PolicyError(f"{person.name} cannot sign in: HTTP {answer.status_code}")
            if request.token:
                token = answer.json().get(request.token) if "json" in answer.headers.get("content-type", "") else None
                if not isinstance(token, str):
                    client.close()
                    raise PolicyError(f'{person.name} signed in, but the answer has no "{request.token}"')
                client.headers["Authorization"] = f"Bearer {token}"
        return client

    def forget(self, who: str) -> None:
        """The next request of this person signs in again."""
        with self._lock:
            client = self._clients.pop(who, None)
        if client:
            client.close()

    def close(self) -> None:
        for client in self._clients.values():
            client.close()

    def reset(self) -> None:
        if self.policy.reset is not None:
            answer = self._request(self.client(None), self.policy.reset, {})
            if not answer.is_success:
                raise PolicyError(f"The app could not be reset: HTTP {answer.status_code}")

    # --- Requests -----------------------------------------------------------------------------------------------------

    def _request(self, client: httpx.Client, request: Request, values: Mapping[str, Any]) -> httpx.Response:
        """The only place from which anything is sent."""
        prepared = client.build_request(request.method, fill(request.path, values), json=fill(request.body, values))
        allowed = httpx.URL(self.base_url)
        if (prepared.url.scheme, prepared.url.host, prepared.url.port) != (allowed.scheme, allowed.host, allowed.port):
            raise PolicyError(f"A request would have left {self.base_url}. Look at the values that are put into {request.path}")
        return client.send(prepared)

    def call(self, who: str | None, do: str, on: str, extra: Mapping[str, Any], start: float) -> Answer:
        operation = self.policy.operations[do]
        request = operation.request
        values = self.objects.values(on, {"key": uuid.uuid4().hex, "text": f"changed-{uuid.uuid4().hex[:8]}", **extra})
        client = self.client(who)
        answer = Answer(
            who=who,
            do=do,
            on=on,
            target=self.objects.target(on, extra),
            method=request.method,
            path=fill(request.path, values),
            body=fill(request.body, values),
            may_see=self._visible[who] if who else [],
            started=time.perf_counter() - start,
        )
        session = httpx.Cookies(client.cookies) if operation.ends_session else None
        try:
            response = self._request(client, request, values)
        except httpx.HTTPError as problem:
            answer.error = type(problem).__name__
            return answer
        finally:
            answer.ended = time.perf_counter() - start
        if session is not None:
            client.cookies = session  # as somebody would who has kept a copy
        answer.status = response.status_code
        answer.outcome = self._codes.get(response.status_code)
        answer.marks = sorted(name for mark, name in self.objects.marks.items() if contains(response, mark))
        answer.code = code_of(response)
        places = PLACE.findall(request.path)
        if answer.outcome is Outcome.HIDDEN and places:
            answer.compared = True
            answer.like_unknown = self._same_for_unknown(client, request, values, places[-1])
        return answer

    def _same_for_unknown(self, client: httpx.Client, request: Request, values: Mapping[str, Any], place: str) -> bool | None:
        """
        Whether a hidden record is answered like one that does not exist.

        Asks for something unknown, for the hidden record again, and for something else unknown. Whatever differs between the
        two unknown ones, such as a time or a request number, says nothing. Whatever they have in common must be the same for
        the hidden one. None if that could not be found out.
        """
        hidden = str(values[place])
        asked = [like(hidden), hidden, like(hidden)]
        try:
            first, middle, last = (_shape(self._request(client, request, {**values, place: identifier}), identifier) for identifier in asked)
        except httpx.HTTPError:
            return None
        if len(first) != len(last):
            return None
        return len(middle) == len(first) and all(one == two for one, two, three in zip(first, middle, last, strict=True) if one == three)

    def call_together(self, calls: list[Call], start: float) -> list[Answer]:
        """All requests are ready before the first one is let go. Answers are in the order in which they came."""
        single = [call for call in calls for _ in range(call.repeat)]
        for who in {call.who for call in single}:
            self.client(who)
        width = min(len(single), 10)
        gate = threading.Barrier(width)
        first = threading.local()

        def send(call: Call) -> Answer:
            if not getattr(first, "passed", False):
                first.passed = True
                gate.wait(timeout=10)
            return self.call(call.who, call.do, call.on, call.values, start)

        with ThreadPoolExecutor(width) as pool:
            answers = [future.result() for future in [pool.submit(send, call) for call in single]]
        return sorted(answers, key=lambda answer: answer.ended)


def like(identifier: str) -> str:
    """
    An identifier of the same kind that nothing has, so that it is not refused only for its form.

    A short one is made longer: otherwise it might exist after all.
    """
    if identifier.isdecimal():
        return str(secrets.randbelow(10**8) + 9 * 10**8)
    try:
        uuid.UUID(identifier)
        return str(uuid.uuid4())
    except ValueError:
        letters = string.ascii_lowercase + string.digits
        same = "".join(secrets.choice(letters) if char.isalnum() else char for char in identifier)
        return same + "".join(secrets.choice(letters) for _ in range(12 - len(identifier)))


CLOCKS = {"date", "expires", "age", "content-length"}


def _shape(response: httpx.Response, identifier: str) -> list[str]:
    """Status, headers and text in small pieces, without the identifier that was asked for: an answer may repeat it."""
    headers = sorted(f"{name}: {value}" for name, value in response.headers.items() if name not in CLOCKS)
    text = "\n".join([*headers, response.text])
    text = re.sub(rf"(?<!\w){re.escape(identifier)}(?!\w)", "?", text)
    return [str(response.status_code), *re.findall(r"\w+|\W", text)]


def contains(response: httpx.Response, mark: str) -> bool:
    """Also if the text is written in another way: JSON may escape every letter that is not English, and HTML some signs."""
    texts = [response.text, html.unescape(response.text), response.text.replace('""', '"')]
    if "json" in response.headers.get("content-type", ""):
        with suppress(json.JSONDecodeError, UnicodeDecodeError):  # then it is not JSON, and its text has been looked at
            texts += _strings(response.json())
    return any(mark in text for text in texts)


def _strings(data: Any) -> Iterator[str]:
    if isinstance(data, dict):
        yield from data
        data = list(data.values())
    if isinstance(data, list):
        for value in data:
            yield from _strings(value)
    elif isinstance(data, str):
        yield data


def code_of(response: httpx.Response) -> str | None:
    """The app's own reason, if it gives one in a field "code"."""
    if "json" not in response.headers.get("content-type", ""):
        return None
    try:
        data = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    code = data.get("code") if isinstance(data, dict) else None
    return code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", code) else None

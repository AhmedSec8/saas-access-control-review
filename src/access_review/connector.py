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
import zlib
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import unquote

import httpx

from .policy import Call, Operation, Outcome, Person, Policy, PolicyError, Request, from_environment
from .record import Answer

PLACE = re.compile(r"\{(\w+)\}")
MADE_UP = ("key", "text")
"""Values that every request can use without anybody naming them: a new identifier and a new text."""


class Objects:
    """The records the policy talks about, by the names it gives them, such as cedar.sent."""

    def __init__(self, objects: Mapping[str, Mapping[str, Any]], people: Mapping[str, str]) -> None:
        self._objects = {name: {key: _given(name, value) for key, value in values.items()} for name, values in objects.items()}
        self._people = dict(people)
        self.marks: dict[str, str] = {}
        for name, values in self._objects.items():
            mark = str(values.get("mark", ""))
            for other, owner in self.marks.items():
                if mark and (mark in other or other in mark):
                    raise PolicyError(f'objects.{name}: its mark and the one of "{owner}" contain each other, so a leak could not be told apart')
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

    def target(self, request: Request, values: Mapping[str, Any], extra: Mapping[str, Any] | None = None) -> str:
        """
        What a request asks for, by the name in the policy or by its identifier: the last thing its path names. If that is
        no record, it is the record that its body names. An identifier made up for a new record names nothing that could be
        there, so what counts is the place it is put into.
        """
        records = {str(own["id"]) for own in self._objects.values() if "id" in own}
        places = [place for place in PLACE.findall(request.path) if place not in MADE_UP]
        named = [str(values[place]) for place in places]
        inside = [str(values[place]) for place in self.named_in_body(request, values)]
        if not named and not inside:
            return request.path
        asked = named[-1] if named and (named[-1] in records or not inside) else inside[-1]
        same = [name for name, own in self._objects.items() if str(own.get("id", own.get("company"))) == asked]
        if len(same) < 2:
            return same[0] if same else asked
        return self._one_of(same, places, values, extra or {}) or asked

    def _one_of(self, names: list[str], places: list[str], values: Mapping[str, Any], extra: Mapping[str, Any]) -> str | None:
        """
        Which of several records with the same number is meant, as with issue 1 of two projects: the one that fits what
        else the request names. What a step puts in on purpose counts more, since that is the record it is after. None if
        two fit equally well: evidence for one must not be taken for the other.
        """

        def fits(name: str) -> tuple[int, int]:
            own = self._objects[name]
            agree = [place for place in places if place in own and str(own[place]) == str(values[place])]
            return sum(place in extra for place in agree), len(agree)

        best = max(map(fits, names))
        found = [name for name in names if fits(name) == best]
        return found[0] if len(found) == 1 else None

    def named_in_body(self, request: Request, values: Mapping[str, Any]) -> list[str]:
        """The places of the body that hold the identifier of a record."""
        records = {str(own["id"]) for own in self._objects.values() if "id" in own}
        return [place for place in dict.fromkeys(_places(request.body)) if str(values[place]) in records]

    def where(self, target: str) -> tuple[str | None, str | None]:
        """The company of a record, and the table that holds it if the policy names one."""
        own = self._objects.get(target, {})
        return (str(own["company"]) if "company" in own else None), own.get("table")

    def row(self, target: str) -> str:
        """The key of its row in the store: its identifier, unless the policy says that the app keeps it under another one."""
        own = self._objects.get(target, {})
        return str(own.get("row", own.get("id", own.get("company", target))))

    def check(self, operation: Operation, name: str, extra: Mapping[str, Any]) -> None:
        """Whether this request can be made at all. Raises what is missing."""
        known = {**self.values(name, extra), **dict.fromkeys(MADE_UP, "")}
        places = set(_places([operation.request.path, operation.request.body]))
        for place in sorted(places):
            if place not in known:
                raise PolicyError(f'nothing says what "{{{place}}}" is')
        for given in extra:
            if given not in places:
                raise PolicyError(f'"with" gives "{given}", and the request does not use it')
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


def _given(name: str, value: Any) -> Any:
    """${NAME} in an object, for identifiers that are only known once the test data has been made."""
    try:
        return from_environment(value) if isinstance(value, str) else value
    except PolicyError as problem:
        raise PolicyError(f"objects.{name}: {problem}") from None


def shown_object(shown: str, on: str) -> str:
    return on if shown == "self" else f"{on.partition('.')[0]}.{shown}"


def _places(template: Any) -> Iterator[str]:
    if isinstance(template, dict):
        template = [*template, *template.values()]
    if isinstance(template, list):
        for value in template:
            yield from _places(value)
    elif isinstance(template, str):
        yield from PLACE.findall(template)


def fill(template: Any, values: Mapping[str, Any]) -> Any:
    """Puts values into a request. "{version}" alone keeps its type, so a number stays a number."""
    if isinstance(template, dict):
        return {fill(key, values): fill(value, values) for key, value in template.items()}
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


def _fields(body: Mapping[str, Any]) -> dict[str, Any]:
    """What a form can say: texts. A box that is not ticked is left out, as browsers do."""
    ticked = {name: "on" if value is True else value for name, value in body.items() if value is not None and value is not False}
    return {
        name: value if isinstance(value, str) else [str(one) for one in value] if isinstance(value, list) else str(value)
        for name, value in ticked.items()
    }


class Connector:
    def __init__(self, policy: Policy, base_url: str, objects: Objects, people: Mapping[str, Mapping[str, str]]) -> None:
        self.policy = policy
        self.base_url = base_url.rstrip("/")
        self.objects = objects
        self._people = people
        self._clients: dict[str | None, httpx.Client] = {}
        self._lock = threading.Lock()
        self._sessions: dict[str | None, int] = {}
        self.left: set[tuple[str, str]] = set()
        """Who has lost which company in the scenario that is under way."""
        marked = sorted(objects.marks.values())
        self._visible = {name: [mark for mark in marked if mark.partition(".")[0] in person.companies] for name, person in policy.people.items()}

    # --- Sessions -----------------------------------------------------------------------------------------------------

    def client(self, who: str | None) -> httpx.Client:
        """One session for each person, for as long as the run lasts. A new role never brings a new session."""
        with self._lock:
            if who not in self._clients:
                self._clients[who] = self._signed_in(who)
                self._sessions[who] = self._sessions.get(who, 0) + 1
            return self._clients[who]

    def is_signed_in(self, who: str | None) -> bool:
        with self._lock:
            return who in self._clients

    def _signed_in(self, who: str | None) -> httpx.Client:
        plain = {"Accept-Encoding": "identity"}
        client = httpx.Client(base_url=self.base_url, timeout=20, follow_redirects=False, trust_env=False, headers=plain)
        if who is None:
            return client
        person: Person = self.policy.people[who]
        client.headers.update({name: from_environment(value) for name, value in person.headers.items()})
        values = {**{key: from_environment(value) for key, value in person.values.items()}, **self._people.get(who, {})}
        if self.policy.sign_in is not None and values:
            request = self.policy.sign_in
            answer = self._request(client, request, values)
            # Many pages lead on to another one after signing in. If it did not work after all, nobody's refusals will count.
            if not (answer.is_success or answer.has_redirect_location):
                client.close()
                raise PolicyError(f"{person.name} cannot sign in: HTTP {answer.status_code}")
            if request.token:
                token = _inside(answer, request.token)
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

    def sign_in_everybody(self) -> None:
        """At the start, so that a wrong password shows before anything else is sent."""
        for who in self.policy.people:
            self.client(who)

    def reset(self) -> None:
        """Tries again if the server has a problem: a reset does the same however often it is sent."""
        if self.policy.reset is not None:
            for _ in range(3):
                answer = self._request(self.client(self.policy.reset.who), self.policy.reset, {})
                if answer.status_code < 500:
                    break
            if not (answer.is_success or answer.has_redirect_location):
                raise PolicyError(f"The app could not be reset: HTTP {answer.status_code}")

    # --- Requests -----------------------------------------------------------------------------------------------------

    def _request(self, client: httpx.Client, request: Request, values: Mapping[str, Any]) -> httpx.Response:
        body = fill(request.body, values)
        content: dict[str, Any] = {"data": _fields(body)} if request.form and body is not None else {"json": body}
        headers = self._csrf(client) if request.method != "GET" else {}
        return self._send(client, client.build_request(request.method, fill(request.path, values), headers=headers, **content), request.path)

    def _csrf(self, client: httpx.Client) -> dict[str, str]:
        """The token as the page would send it: from the cookie as it is now, because an app may change it when somebody signs in."""
        csrf = self.policy.csrf
        if csrf is None:
            return {}
        if csrf.cookie not in {cookie.name for cookie in client.cookies.jar}:
            self._send(client, client.build_request("GET", csrf.path), csrf.path)
        given = [cookie.value or "" for cookie in client.cookies.jar if cookie.name == csrf.cookie]
        if not given:
            raise PolicyError(f'csrf: {csrf.path} gives no cookie "{csrf.cookie}"')
        own = httpx.URL(self.base_url)
        origin = f"{own.scheme}://{own.netloc.decode()}"
        return {csrf.header: unquote(given[-1]), "Origin": origin, "Referer": f"{origin}/"}

    def _send(self, client: httpx.Client, prepared: httpx.Request, path: str) -> httpx.Response:
        """The only place from which anything is sent."""
        allowed = httpx.URL(self.base_url)
        if (prepared.url.scheme, prepared.url.host, prepared.url.port) != (allowed.scheme, allowed.host, allowed.port):
            raise PolicyError(f"A request would have left {self.base_url}. Look at the values that are put into {path}")
        deadline = time.monotonic() + ANSWER_SECONDS
        return _read(client.send(prepared, stream=True), deadline)

    def call(self, who: str | None, do: str, on: str, extra: Mapping[str, Any], start: float) -> Answer:
        operation = self.policy.operations[do]
        request = operation.request
        values = self.objects.values(on, {"key": uuid.uuid4().hex, "text": f"changed-{uuid.uuid4().hex[:8]}", **extra})
        client = self.client(who)
        answer = Answer(
            who=who,
            do=do,
            on=on,
            target=self.objects.target(request, values, extra),
            session=self._sessions.get(who, 1),
            method=request.method,
            path=fill(request.path, values),
            body=fill(request.body, values),
            may_see=[mark for mark in self._visible[who] if (who, mark.partition(".")[0]) not in self.left] if who else [],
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
        answer.outcome = self.policy.outcome_of(response.status_code, f"{response.text}\n{response.headers.get('location', '')}")
        answer.marks = sorted(name for mark, name in self.objects.marks.items() if contains(response, mark))
        answer.code = code_of(response)
        places = PLACE.findall(request.path) + self.objects.named_in_body(request, values)
        if answer.outcome is Outcome.HIDDEN and places:
            answer.compared = True
            same = [self._same_for_unknown(client, request, values, place) for place in dict.fromkeys(places)]
            answer.like_unknown = False if False in same else None if None in same else True
        return answer

    def _same_for_unknown(self, client: httpx.Client, request: Request, values: Mapping[str, Any], place: str) -> bool | None:
        """
        Whether a hidden record is answered like one that does not exist.

        Asks in turn for something unknown and for the hidden record. Answers differ for many reasons, such as a time, a
        request number or another server behind the same address. So only a difference counts that is always there: all
        answers for unknown ones agree, all for the hidden one agree, and the two are not the same. As long as there is one,
        it asks again, up to ROUNDS times. None if that could not be found out.
        """
        hidden = str(values[place])
        unknown: list[dict[str, str]] = []
        known: list[dict[str, str]] = []
        try:
            for turn in range(ROUNDS):
                for identifier, answers in ((like(hidden), unknown), (hidden, known)):
                    # Both are left out of both: a short one such as 1 also stands in addresses and dates of an answer.
                    answers.append(_pieces(self._request(client, request, {**values, place: identifier}), {identifier, hidden}))
                if turn > 0 and not _always_different(unknown, known):
                    return None if _never_the_same_length(unknown) else True
        except httpx.HTTPError:
            return None
        return False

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


ROUNDS = 8
ANSWER_BYTES = 10 * 1024 * 1024
ANSWER_SECONDS = 60


class AnswerTooLong(httpx.HTTPError):
    pass


class AnswerTooSlow(httpx.HTTPError):
    pass


class AnswerNotReadable(httpx.HTTPError):
    pass


class Unpacked:
    """The review asks for answers that are not packed. Some servers pack them all the same."""

    def __init__(self, packed: str) -> None:
        packed = packed.strip().lower()
        if packed not in ("", "identity", "gzip", "x-gzip", "deflate"):
            raise AnswerNotReadable(f"packed as {packed}, although it was asked for as it is")
        self._unfolding = zlib.decompressobj(zlib.MAX_WBITS | 32) if packed not in ("", "identity") else None
        self._begun = False

    def add(self, piece: bytes, room: int) -> bytes:
        if self._unfolding is None:
            return piece
        self._begun = self._begun or bool(piece)
        try:
            text = self._unfolding.decompress(piece, room)
        except zlib.error as problem:
            raise AnswerNotReadable(str(problem)) from None
        if self._unfolding.unused_data:  # what follows after its end must not go unread
            raise AnswerNotReadable("there is something after its end")
        return text

    def close(self) -> None:
        if self._unfolding is not None and self._begun and not self._unfolding.eof:
            raise AnswerNotReadable("its end is missing")


def _read(response: httpx.Response, deadline: float) -> httpx.Response:
    """
    The whole answer, unless it is larger or takes longer than any that makes sense here. A small packed one can unfold to
    fill the memory, and one that comes drop by drop never times out by itself. So both are looked at after every piece
    that arrives, and nothing is unpacked further than to the limit.
    """
    data = bytearray()
    try:
        unpacked = Unpacked(response.headers.get("content-encoding", ""))
        for piece in response.iter_raw():
            data += unpacked.add(piece, ANSWER_BYTES + 1 - len(data))
            if len(data) > ANSWER_BYTES:
                raise AnswerTooLong(f"more than {ANSWER_BYTES // 1024 // 1024} MB")
            if time.monotonic() > deadline:
                raise AnswerTooSlow(f"more than {ANSWER_SECONDS} seconds")
        unpacked.close()
    finally:
        response.close()
    headers = [(name, value) for name, value in response.headers.multi_items() if name not in ("content-encoding", "transfer-encoding")]
    return httpx.Response(response.status_code, headers=headers, content=bytes(data), request=response.request)


def _inside(answer: httpx.Response, path: str) -> Any:
    """The field "data.token" of an answer."""
    try:
        found = answer.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    for name in path.split("."):
        found = found.get(name) if isinstance(found, dict) else None
    return found


def _pieces(response: httpx.Response, identifiers: set[str]) -> dict[str, str]:
    """Status, every header and every word of the text by its place, without the identifiers: an answer may repeat them."""
    either = "|".join(re.escape(identifier) for identifier in sorted(identifiers, key=len, reverse=True))

    def without(text: str) -> str:
        # "@@" and no sign that ends a word: a random word with a 2 between two dashes would otherwise become three.
        return re.sub(rf"(?<!\w)(?:{either})(?!\w)", "@@", text)

    headers = {f"header {name}": without(value) for name, value in response.headers.items() if name != "content-length"}
    words = re.findall(r"[\w.:+/=@-]+|[^\s\w]", without(response.text))
    return {"status": str(response.status_code), **headers, "words": str(len(words)), **{str(place): word for place, word in enumerate(words)}}


def _always_different(some: list[dict[str, str]], others: list[dict[str, str]]) -> bool:
    for name in {name for pieces in (*some, *others) for name in pieces}:
        one, other = {pieces.get(name) for pieces in some}, {pieces.get(name) for pieces in others}
        if len(one) == len(other) == 1 and one != other:
            return True
    return False


def _never_the_same_length(answers: list[dict[str, str]]) -> bool:
    """Then no word has a place, and nothing can be said about the text."""
    return len({pieces["words"] for pieces in answers}) == len(answers) > 1


def contains(response: httpx.Response, mark: str) -> bool:
    """
    Also if the text is written in another way: JSON may escape every letter that is not English, whatever the answer calls
    itself, HTML escapes some signs, a table doubles its quotes, and a header may carry the name of a file.
    """
    raw = "\n".join([response.text, *response.headers.values()])
    texts = [raw, html.unescape(raw), raw.replace('""', '"'), unquote(raw), _without_escapes(raw)]
    return any(mark in text for text in texts)


def _without_escapes(text: str) -> str:
    plain = re.sub(r"\\u([0-9a-fA-F]{4})", lambda match: chr(int(match.group(1), 16)), text)
    plain = re.sub(r'\\(["/\\])', r"\1", plain)
    return plain.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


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

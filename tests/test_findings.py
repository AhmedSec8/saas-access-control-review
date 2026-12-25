"""The report from findings that a person wrote. The texts here are made up for the test."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from access_review import findings
from access_review.cli import main
from access_review.policy import PolicyError

PIXEL = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360606060000000050001a5f645400000000049454e44ae426082"
)
TEXT = """
format: 1
title: {ar: تقرير تجريبي, en: Sample report}
target: Sample app 1.0
authorization: {ar: على حاسوبي, en: On my own computer}
prepared_by: Tester
begun: 2026-01-01
finished: 2026-01-02
tools: [Burp Suite]
summary: {ar: ملخص, en: Summary}
confirmed:
  - id: F1
    title: {ar: عنوان <b>, en: Title <b>}
    where: GET /things/{id}
    cvss: CVSS:4.0/AV:N/AC:L/AT:N/PR:L/UI:N/VC:H/VI:N/VA:N/SC:N/SI:N/SA:N
    impact: {ar: أثر, en: Impact}
    steps: [{ar: خطوة, en: Step}]
    evidence:
      - title: {ar: رد, en: Answer}
        text: |
          GET /things/2 HTTP/1.1
          Authorization: Bearer abc.def
          Cookie: session=12345

          {"owner": "someone@company.org", "password": "hunter2", "size": 5}
      - {title: {ar: صورة, en: Picture}, picture: one.png}
    fix: {ar: إصلاح, en: Fix}
    asvs: ["8.2.2"]
    retest: {state: fixed, on: 2026-01-02}
dismissed: []
"""


@pytest.fixture
def file(tmp_path: Path) -> Path:
    (tmp_path / "one.png").write_bytes(PIXEL)
    path = tmp_path / "mine.yaml"
    path.write_text(TEXT, "utf-8")
    return path


def test_the_report(file: Path) -> None:
    assert main(["findings", str(file)]) == 0
    page = file.with_suffix(".html").read_text("utf-8")
    assert "Title &lt;b&gt;" in page
    assert "7.1" in page  # worked out from the vector
    assert "GET /things/2" in page
    assert "&#34;size&#34;: 5" in page
    for secret in ("abc.def", "12345", "someone@company.org", "hunter2"):
        assert secret not in page


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("CVSS:4.0/AV:N", "CVSS:4.0/AV:X", "not a CVSS 4.0 vector"),
        ("picture: one.png", "picture: ../one.png", "There is no picture"),
        ("picture: one.png", "picture: mine.yaml", "neither PNG nor JPEG"),
        ("finished: 2026-01-02", "finished: 2025-01-02", "finished before it began"),
        ("impact: {ar: أثر, en: Impact}", "impact: {}", "impact"),
        ("retest: {state: fixed, on: 2026-01-02}", "retest: {state: fixed}", 'say "on" which day'),
        ("retest: {state: fixed, on: 2026-01-02}", "retest: {state: fixed, on: 2025-01-02}", "tested again before the work began"),
        ('asvs: ["8.2.2"]', 'asvs: ["99.9.9"]', "asvs"),
        ("tools: [Burp Suite]", "tools: [TODO]", "TODO in line 9"),
    ],
)
def test_what_is_missing_or_wrong_is_named(file: Path, old: str, new: str, message: str) -> None:
    assert old in TEXT
    file.write_text(TEXT.replace(old, new), "utf-8")
    with pytest.raises(PolicyError) as problem:
        findings.load(file)
    assert message in str(problem.value)


def test_a_finding_needs_evidence(file: Path) -> None:
    file.write_text(TEXT[: TEXT.index("    evidence:")] + "    evidence: []\n" + TEXT[TEXT.index("    fix:") :], "utf-8")
    with pytest.raises(PolicyError, match="evidence"):
        findings.load(file)


def test_blank_evidence_is_none(file: Path) -> None:
    start, end = TEXT.index("        text: |"), TEXT.index("      - {title: {ar: صورة")
    file.write_text(TEXT[:start] + '        text: "   "\n' + TEXT[end:], "utf-8")
    with pytest.raises(PolicyError, match="evidence"):
        findings.load(file)


def test_a_report_in_one_language(file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    file.write_text(TEXT.replace("impact: {ar: أثر, en: Impact}", "impact: {en: Impact}"), "utf-8")
    assert main(["findings", str(file)]) == 0
    assert '<main lang="ar"' not in file.with_suffix(".html").read_text("utf-8")
    assert main(["findings", str(file), "--language", "ar"]) == 2
    assert "No report in Arabic: it has no text for confirmed.1.impact" in capsys.readouterr().err


def test_a_new_file_is_not_a_report_yet(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "new.yaml"
    assert main(["findings", "--new", str(path)]) == 0
    assert main(["findings", str(path)]) == 2
    assert "still has a TODO" in capsys.readouterr().err
    assert main(["findings", "--new", str(path)]) == 2  # never overwrites what somebody wrote


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ('{"access_token":"abc123"}', "abc123"),
        ("password=abc123&next=1", "abc123"),
        ("set-cookie: a=abc123; Path=/", "abc123"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc123", "abc123"),
        ("X-Api-Key: abc123", "abc123"),
        ("> Authorization: Basic abc123", "abc123"),
        ("    Cookie: sid=abc123", "abc123"),
        ("curl -H 'Authorization: Bearer abc123' http://127.0.0.1", "abc123"),
        ('curl -H "Cookie: connect.sid=abc123" http://127.0.0.1', "abc123"),
        ("curl -u reader:abc123 http://127.0.0.1", "abc123"),
        ("< Set-Cookie: sid=abc123; HttpOnly", "abc123"),
        ("{'password': 'abc123'}", "abc123"),
        ('{"pin": 123456}', "123456"),
        ('{"otp_code": "123456"}', "123456"),
        ('{"token": {"value": "abc123"}}', "abc123"),
        ("http://user:abc123@127.0.0.1/", "abc123"),
        ("email=somebody%40company.org", "somebody"),
        ('{"data": "{\\"password\\":\\"abc123\\"}"}', "abc123"),
        ("<password>abc123</password>", "abc123"),
        ("Password: two words abc123", "abc123"),
        ("'password' => 'abc123'", "abc123"),
        ("PHPSESSID=abc123", "abc123"),
        ("somebody@example.company.org", "somebody"),
        ('Content-Disposition: form-data; name="password"\n\nabc123\n--x--', "abc123"),
        ('<input type="password" name="p" value="abc123">', "abc123"),
        ('sqlmap --cookie="sid=abc123"', "abc123"),
        ("GET /reset?code=abc123 HTTP/1.1", "abc123"),
        ("AKIAABCDEFGHIJKLMNOP", "ABCDEFGHIJKLMNOP"),
        # Found by an audit of this repository.
        ('"x-api-key": "abc123"', "abc123"),
        ('{"Authorization": "Basic abc123"}', "abc123"),
        ("{'Cookie': 'sid=abc123; theme=dark'}", "abc123"),
        ("headers = {'x-api-key' : 'abc123'}", "abc123"),
        ('{"data": "{\\"x-api-key\\": \\"abc123\\"}"}', "abc123"),
        ('Authorization: Token token="abc123"', "abc123"),
        ('Authorization: Digest username="x", response="abc123"', "abc123"),
        ('Cookie: theme="dark"; sid=abc123', "abc123"),
        ('Cookie: first=1; connect.sid="abc123"', "abc123"),
        ("curl 'http://127.0.0.1' \\\n  -b 'connect.sid=abc123' \\\n  -H 'Accept: */*'", "abc123"),
        ("curl -b connect.sid=abc123 http://127.0.0.1", "abc123"),
        ("curl --cookie connect.sid=abc123 http://127.0.0.1", "abc123"),
        ('<wsse:Password Type="PasswordText">abc123</wsse:Password>', "abc123"),
        ("<user_password>abc123</user_password>", "abc123"),
        ("SMTP_PASSWORD=abc123", "abc123"),
        ("user_pin: 123456", "123456"),
        ("Cookie:\nsid=abc123", "abc123"),
        ("Authorization:\r\n  Basic abc123", "abc123"),
        ("__RequestVerificationToken_" + "L2FwcA2" * 20 + "=abc123", "abc123"),
    ],
)
def test_secrets_are_hidden(text: str, hidden: str) -> None:
    assert hidden not in findings.hide_secrets(text)


def test_what_is_not_a_secret_stays() -> None:
    text = 'GET /orders/2 HTTP/1.1\nHost: 127.0.0.1\n\n{"code": "not_found", "size": 5, "shipping": "Pine Street"}'
    assert findings.hide_secrets(text) == text
    assert findings.hide_secrets("GET /login;jsessionid=abc123?user=5 HTTP/1.1") == "GET /login;jsessionid=[…]?user=5 HTTP/1.1"
    command = "curl -b 'sid=abc123' -H 'Accept: */*' http://127.0.0.1/orders/2 -d '{}'"
    assert findings.hide_secrets(command) == "curl -b […] -H 'Accept: */*' http://127.0.0.1/orders/2 -d '{}'"
    assert findings.hide_secrets("sort -b names.txt") == "sort -b names.txt"


@pytest.mark.parametrize("piece", ["a1", "a.", "a-", "x@y.", "token:", "token", "Cookie:\n", "<a:token ", '"a', 'name="password"\n', "://a"])
def test_long_evidence_does_not_take_minutes(piece: str) -> None:
    text = piece * (20_000 // len(piece))
    begun = time.perf_counter()
    findings.hide_secrets(text)
    assert time.perf_counter() - begun < 3


def test_evidence_is_an_excerpt_and_not_a_whole_download(file: Path) -> None:
    file.write_text(TEXT.replace("GET /things/2", "GET /things/2" + "x" * 20_000), "utf-8")
    with pytest.raises(PolicyError, match="20000 characters"):
        findings.load(file)

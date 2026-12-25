"""
The review against an app that somebody else wrote. VAMPI_SOURCE names a copy of https://github.com/erev0s/VAmPI. Without it
these tests are left out, because nothing is downloaded behind anybody's back.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from access_review import policy as policies
from access_review.record import Run, Verdict
from access_review.runner import review

SOURCE = os.environ.get("VAMPI_SOURCE")
POLICY = Path(__file__).resolve().parent.parent / "examples" / "vampi" / "policy.yaml"

pytestmark = pytest.mark.skipif(not SOURCE, reason="VAMPI_SOURCE is not set")


@pytest.fixture
def vampi(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[str, Path]]:
    folder = shutil.copytree(SOURCE or "", tmp_path / "vampi")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    start = f"from config import vuln_app; vuln_app.run(host='127.0.0.1', port={port})"
    command = ["uv", "run", "--no-project", "--managed-python", "--python", "3.11", "--with-requirements", "requirements.txt", "python", "-c", start]
    settings = {name: value for name, value in os.environ.items() if name != "VIRTUAL_ENV"}
    with (tmp_path / "log").open("wb") as log:
        settings.update(vulnerable=str(request.param), tokentimetolive="3600")
        server = subprocess.Popen(command, cwd=folder, env=settings, stdout=log, stderr=log)
        try:
            for _ in range(240):
                time.sleep(0.5)
                try:
                    httpx.get(f"http://127.0.0.1:{port}/createdb", trust_env=False).raise_for_status()
                    break
                except httpx.HTTPError:
                    assert server.poll() is None, (tmp_path / "log").read_text("utf-8", "replace")[-2000:]
            yield f"http://127.0.0.1:{port}", folder / "database" / "database.db"
        finally:
            server.terminate()
            server.wait(timeout=20)


def failed(address: str, database: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Run, set[str]]:
    monkeypatch.setenv("VAMPI_DATABASE", str(database))
    policy, _ = policies.load(POLICY)
    run = review(policy.model_copy(update={"base_url": address}), "")
    assert {case.verdict for case in run.cases} == {Verdict.PASS, Verdict.FAIL}  # nothing is left open
    return run, {case.row or case.id for case in run.cases if case.verdict is Verdict.FAIL}


@pytest.mark.parametrize("vampi", [1], indirect=True)
def test_every_mistake_about_permissions_is_found(vampi: tuple[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    _, found = failed(*vampi, monkeypatch)
    assert found == {"change_password", "book-secret", "register-as-admin", "all_details", "change_email"}


@pytest.mark.parametrize("vampi", [0], indirect=True)
def test_what_has_been_corrected_passes(vampi: tuple[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    run, found = failed(*vampi, monkeypatch)
    assert found == {"change_password", "all_details", "change_email"}
    # The other person's password stays as it is now. It is the caller's own that changes.
    for case in run.cases:
        if case.row in ("change_password", "change_email") and case.verdict is Verdict.FAIL:
            assert case.company not in (case.steps[0].changes or {})

"""The commands as a person types them."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from access_review import browser
from access_review.cli import main
from access_review.evaluate import open_run
from access_review.policy import Outcome
from access_review.record import Run


@pytest.fixture
def results(run: Run, tmp_path: Path) -> Path:
    path = tmp_path / "results.json"
    path.write_text(run.text(), "utf-8")
    return path


def test_the_whole_review(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "--output", str(tmp_path / "out")]) == 0
    assert "140 of 140 checks passed" in capsys.readouterr().out
    page = (tmp_path / "out" / "report.html").read_text("utf-8")
    assert not re.search(r"""(?:src|href)=["'](?!data:)""", page), "the report must not depend on other files"
    assert {file.name for file in (tmp_path / "out").iterdir()} == {"results.json", "report.html"}


@pytest.mark.parametrize(("language", "there"), [("ar", {"ar"}), ("en", {"en"}), ("both", {"ar", "en"})])
def test_the_reader_chooses_the_language(results: Path, language: str, there: set[str]) -> None:
    assert main(["render", str(results), "--language", language]) == 0
    page = results.with_name("report.html").read_text("utf-8")
    assert set(re.findall(r'<main lang="(\w+)"', page)) == there
    assert ('type="radio"' in page) == (len(there) == 2)


def test_a_failed_review_is_visible_to_a_pipeline(run: Run, capsys: pytest.CaptureFixture[str]) -> None:
    from access_review.cli import _tell

    changed = run.model_copy(deep=True)
    case = next(case for case in changed.cases if case.id == "list_orders/cedar/outsider")
    case.steps[0].answers[0].outcome = Outcome.ALLOWED
    assert _tell(open_run(changed.text())) == 1
    said = capsys.readouterr().out
    assert "FAILED: list_orders/cedar/outsider" in said
    assert "Expected: not found. What happened: carried out." in said
    case.steps[0].answers = []
    assert _tell(open_run(changed.text())) == 3


@pytest.mark.parametrize("arguments", [["run", "--policy", "nothing.yaml"], ["render", "nothing.json"], ["findings", "nothing.yaml"]])
def test_a_wrong_path_is_explained_without_a_traceback(arguments: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(arguments) == 2
    assert "Cannot read nothing" in capsys.readouterr().err


def test_something_else_than_results(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "x.json").write_text("{}", "utf-8")
    assert main(["render", str(tmp_path / "x.json")]) == 2
    assert "not a results file" in capsys.readouterr().err


def test_options_without_a_command_mean_run(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--policy", "nothing.yaml", "--language", "ar"]) == 2
    assert "Cannot read nothing.yaml" in capsys.readouterr().err


def test_a_folder_that_cannot_be_written_is_noticed_first(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "taken").write_text("a file", "utf-8")
    assert main(["run", "--output", str(tmp_path / "taken")]) == 2
    said = capsys.readouterr()
    assert "Cannot write to" in said.err
    assert "Reviewing" not in said.out


@pytest.mark.parametrize("wrong", [["--database-url", "banana"], ["--policy", "nothing.yaml"]])
def test_an_older_report_does_not_stay_when_the_review_cannot_run(tmp_path: Path, wrong: list[str]) -> None:
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "report.html").write_text("passed", "utf-8")
    assert main(["run", "--output", str(folder), *wrong]) == 2
    assert not folder.exists()  # with nothing in it, it is no use either


@pytest.mark.parametrize("address", ["banana", "postgresql://admin:very-secret@127.0.0.1:x/one", "postgresql://admin:very-secret@127.0.0.1:9/one"])
def test_a_wrong_database_address_does_not_show_the_password(tmp_path: Path, address: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "--output", str(tmp_path), "--database-url", address]) == 2
    said = capsys.readouterr()
    assert "very-secret" not in said.err + said.out


def test_a_port_in_use_is_explained(lab: object, capsys: pytest.CaptureFixture[str]) -> None:
    port = getattr(lab, "base_url").rpartition(":")[2]  # noqa: B009
    assert main(["demo", "--port", port]) == 2
    assert f"Port {port} is in use" in capsys.readouterr().err


@pytest.fixture
def short_folder() -> Iterator[Path]:
    """PostgreSQL's socket lies in it, and the name of a socket has to be short."""
    with tempfile.TemporaryDirectory(prefix="od-", dir="/tmp" if os.name == "posix" else None) as folder:  # noqa: S108
        yield Path(folder)


def test_the_demo_answers_and_cleans_up(short_folder: Path) -> None:
    place = {**os.environ, "TMPDIR": str(short_folder)} if os.name == "posix" else dict(os.environ)
    demo = subprocess.Popen(
        [sys.executable, "-m", "access_review", "demo", "--port", "0"], stdout=subprocess.PIPE, text=True, encoding="utf-8", env=place
    )
    try:
        assert demo.stdout is not None
        address = demo.stdout.readline().split()[-1]
        assert httpx.get(address, trust_env=False).status_code == 200
        assert "Layla" in httpx.get(address + "/api/demo", trust_env=False).text
    finally:
        demo.terminate()
        demo.wait(timeout=30)
        assert demo.stdout is not None
        demo.stdout.close()
    if sys.platform != "win32":  # where a program is ended without being told
        assert demo.returncode == 128 + signal.SIGTERM
        assert list(short_folder.iterdir()) == []


def test_on_screen(tmp_path: Path) -> None:
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    from access_review.lab import LabError

    with sync_playwright() as playwright:
        try:
            browser.launch(playwright.chromium).close()
        except LabError:
            pytest.skip("no browser on this computer")
    assert main(["run", "--browser", "--output", str(tmp_path)]) == 0
    run = open_run((tmp_path / "results.json").read_text("utf-8"))
    assert run.verdict_of(["screen"]).value == "PASS"
    assert len(run.shots) == 6

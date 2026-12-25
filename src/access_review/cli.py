"""The command line: access-review."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import tempfile
import threading
import time
import webbrowser
from contextlib import suppress
from importlib.resources import as_file, files
from pathlib import Path

import httpx
import psycopg

from . import VERSION
from . import findings as own_findings
from . import policy as policies
from .evaluate import open_run
from .lab import LabError, OrdersDesk
from .policy import Part, PolicyError
from .record import Run, Verdict
from .report import Language, access_verdict, languages_of, reasons, render, work_verdict

PASSED, FAILED, COULD_NOT_RUN, NOT_DECIDED = 0, 1, 2, 3
COMMANDS = ("run", "demo", "render", "findings")
DATABASE = "ACCESS_REVIEW_DATABASE_URL"


def main(arguments: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")  # a Windows console may not have every character
    # Closing the window or stopping a service must end the database as well, just like Ctrl+C.
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), _stop)
    words = list(sys.argv[1:] if arguments is None else arguments)
    if not words or (words[0].startswith("-") and words[0] not in ("-h", "--help", "--version")):
        words.insert(0, "run")
    given = _parser().parse_args(words)
    try:
        return int(given.run(given))
    except (PolicyError, LabError) as problem:
        return _could_not_run(str(problem))
    except httpx.HTTPError as problem:
        return _could_not_run(f"The app does not answer: {problem}")
    except psycopg.Error as problem:
        return _could_not_run(f"The database stopped the review: {problem.diag.message_primary or type(problem).__name__}")
    except OSError as problem:
        return _could_not_run(f"{problem.strerror or type(problem).__name__}: {problem.filename or ''}".rstrip(": "))
    except KeyboardInterrupt:
        return 130


def _could_not_run(why: str) -> int:
    sys.stdout.flush()
    print(printable(why), file=sys.stderr)
    return COULD_NOT_RUN


def printable(text: str) -> str:
    """Parts of a message can come from the app. A terminal obeys some characters, and could then show another result."""
    return "".join(char if char == "\n" or char.isprintable() else ascii(char)[1:-1] for char in text)


def _stop(number: int, frame: object) -> None:
    raise SystemExit(128 + number)


def _port(text: str) -> int:
    if not text.isdecimal() or int(text) > 65535:
        raise argparse.ArgumentTypeError(f"{text} is not a port, which is a number up to 65535")
    return int(text)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="access-review",
        description="Checks who may do what in an app that several companies share.",
        epilog='Without a command, "run" is meant. Each command has a --help of its own.',
    )
    parser.add_argument("--version", action="version", version=f"access-review {VERSION}")
    commands = parser.add_subparsers(title="commands", metavar="command", required=True)

    def languages(command: argparse.ArgumentParser) -> None:
        command.add_argument("--language", choices=["ar", "en", "both"], help="language of the report (every one the texts are written in)")

    review = commands.add_parser("run", help="run every check and write the report")
    review.add_argument("--policy", type=Path, help="the policy of your own app (the orders desk that comes with this program)")
    review.add_argument("--output", type=Path, default=Path("access-review-report"), help="folder for the report (access-review-report)")
    languages(review)
    review.add_argument("--browser", action="store_true", help="also look at two browser windows of the orders desk (needs playwright)")
    review.add_argument(
        "--database-url",
        help=f"run the orders desk on an empty PostgreSQL database of yours. Better in the environment, as {DATABASE}: others can see this line",
    )
    review.add_argument("--open", action="store_true", help="open the report when it is ready")
    review.set_defaults(run=_review)

    demo = commands.add_parser("demo", help="use the orders desk yourself in the browser")
    demo.add_argument("--port", type=_port, default=8000, help="port on this computer (8000)")
    demo.add_argument("--database-url", help="as for run")
    demo.add_argument("--open", action="store_true", help="open the browser")
    demo.set_defaults(run=_demo)

    again = commands.add_parser("render", help="write the report again from a saved results.json")
    again.add_argument("results", type=Path)
    again.add_argument("--output", type=Path, help="the new file (report.html next to the results)")
    languages(again)
    again.set_defaults(run=_render)

    own = commands.add_parser("findings", help="make a report from findings that you wrote down yourself")
    own.add_argument("file", type=Path, help="your YAML file")
    own.add_argument("--new", action="store_true", help="create the file with everything that has to be filled in")
    own.add_argument("--output", type=Path, help="the report (same name, .html)")
    languages(own)
    own.set_defaults(run=_findings)
    return parser


def _review(given: argparse.Namespace) -> int:
    from .runner import review

    results, report = _prepare(given.output)
    try:
        if given.policy is None:
            with as_file(files(__package__).joinpath("policies/orders-desk.yaml")) as path:
                policy, sha256 = policies.load(path)
        else:
            policy, sha256 = policies.load(given.policy)
        if not policy.lab and (given.browser or given.database_url):
            raise PolicyError("--browser and --database-url are for the orders desk that comes along, not for an app of your own")
        if given.browser:
            from .browser import check_installed

            check_installed()
        languages = _languages(policy, given.language)
        print(f"Reviewing {printable(policy.base_url or 'the orders desk, on this computer')}", flush=True)
        if policy.base_url and policy.base_url.startswith("http:") and not policies.is_local(policy.base_url):
            print("This address does not encrypt: passwords and data of the test accounts can be read on the way", file=sys.stderr)
        run = review(policy, sha256, database_url=given.database_url or os.environ.get(DATABASE), browser=given.browser)
    except BaseException:
        with suppress(OSError):
            given.output.rmdir()  # only if there is nothing in it
        raise
    results.write_text(run.text(), "utf-8", newline="\n")
    report.write_text(render(run, languages), "utf-8", newline="\n")
    code = _tell(run)
    print(f"\nReport: {report.resolve()}")
    if given.open:
        webbrowser.open(report.resolve().as_uri())
    return code


def _languages(source: Part, choice: str | None) -> tuple[Language, ...]:
    languages, told = languages_of(source, choice)
    if told:
        print(printable(told), file=sys.stderr)
    return languages


def _prepare(folder: Path) -> tuple[Path, Path]:
    """
    Finds out now whether the report can be written, and not after the review. Takes an older report away, so that
    nobody mistakes it for this one if the review cannot run.
    """
    results, report = folder / "results.json", folder / "report.html"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            pass
        for file in (results, report):
            file.unlink(missing_ok=True)
    except OSError as problem:
        raise PolicyError(f"Cannot write to {folder}: {problem.strerror}. Choose another folder with --output") from None
    return results, report


def _tell(run: Run) -> int:
    words = {Verdict.PASS: "passed", Verdict.FAIL: "FAILED", Verdict.INCONCLUSIVE: "not decided", Verdict.NOT_RUN: "not run"}
    print(f"\n  Everyone stays within their permissions   {words[access_verdict(run)]}")
    print(f"  Permitted work goes on                    {words[work_verdict(run)]}")
    verdicts = [case.verdict for case in run.cases]
    print(f"\n  {verdicts.count(Verdict.PASS)} of {len(verdicts)} checks passed in {run.seconds} seconds")
    for case in run.cases:
        if case.verdict is not Verdict.PASS:
            print(f"  {words[case.verdict]}: {printable(case.id)}")
            for reason in reasons(run, case)[:3]:
                print(f"      {printable(reason)}")
    return FAILED if Verdict.FAIL in verdicts else PASSED if verdicts and set(verdicts) == {Verdict.PASS} else NOT_DECIDED


def _demo(given: argparse.Namespace) -> int:
    with OrdersDesk(given.database_url or os.environ.get(DATABASE), port=given.port) as lab:
        print(f"The orders desk is open: {lab.base_url}\n")
        for person in lab.demo_people:
            roles = ", ".join(f"{one['role']} at {one['company']}" for one in person["roles"])
            print(f"  {person['name']:<8}{person['email']:<24}{person['password']:<20}{roles}")
        print("\nThe people and their data are made up, and deleted when you stop with Ctrl+C.", flush=True)
        if given.open:
            webbrowser.open(lab.base_url)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            print("\nStopped.")
    return PASSED


def _render(given: argparse.Namespace) -> int:
    text = policies.read_text(given.results)
    try:
        run = open_run(text)
    except ValueError:
        raise PolicyError(f"{given.results} is not a results file of this version") from None
    output = given.output or given.results.with_name("report.html")
    output.write_text(render(run, _languages(run.policy, given.language)), "utf-8", newline="\n")
    print(f"Report: {output.resolve()}")
    return PASSED


def _findings(given: argparse.Namespace) -> int:
    if given.new:
        if given.file.exists():
            raise PolicyError(f"{given.file} already exists and was not touched")
        given.file.write_text(files(__package__).joinpath("templates/new-findings.yaml").read_text("utf-8"), "utf-8", newline="\n")
        print(f"Fill in every TODO in {given.file}, then run: access-review findings {given.file}")
        return PASSED
    found = own_findings.load(given.file)
    output = given.output or given.file.with_suffix(".html")
    output.write_text(own_findings.render(found, given.file.parent, _languages(found, given.language)), "utf-8", newline="\n")
    print(f"Report: {output.resolve()}")
    return PASSED


if __name__ == "__main__":
    raise SystemExit(main())

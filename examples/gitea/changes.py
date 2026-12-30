"""Would the review notice it if somebody changed Gitea's settings? Changes one thing at a time, runs the review, undoes it.

    . ./review.env
    uv run python changes.py

Each change is one that an owner can make with two clicks, and that nobody else hears about.
"""

import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SITE = "http://127.0.0.1:3300"
READERS, WRITERS = os.environ["RED_READERS"], os.environ["RED_WRITERS"]
CODE_AND_ISSUES = {"repo.code": "read", "repo.issues": "read"}


def olga(method: str, path: str, body: dict | None = None) -> None:
    request = urllib.request.Request(
        SITE + "/api/v1" + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"token {os.environ['TOKEN_OLGA']}", "Content-Type": "application/json"},
    )
    urllib.request.urlopen(request, timeout=30).close()


def readers(rights: dict[str, str]) -> None:
    olga("PATCH", f"/teams/{READERS}", {"name": "readers", "units_map": rights})


CHANGES = {
    "Nothing": (lambda: None, lambda: None),
    "Somebody of the other organisation is put into the team that may read": (
        lambda: olga("PUT", f"/teams/{READERS}/members/beth"),
        lambda: olga("DELETE", f"/teams/{READERS}/members/beth"),
    ),
    "The team that may read is allowed to write issues": (
        lambda: readers({**CODE_AND_ISSUES, "repo.issues": "write"}),
        lambda: readers(CODE_AND_ISSUES),
    ),
    "The team that may read loses the code": (
        lambda: readers({"repo.issues": "read"}),
        lambda: readers(CODE_AND_ISSUES),
    ),
    "The organisation and its repository are opened to everybody": (
        lambda: (olga("PATCH", "/orgs/red", {"visibility": "public"}), olga("PATCH", "/repos/red/red-plans", {"private": False})),
        lambda: (olga("PATCH", "/repos/red/red-plans", {"private": True}), olga("PATCH", "/orgs/red", {"visibility": "private"})),
    ),
}


def review(folder: Path) -> list[str]:
    command = [sys.executable, "-m", "access_review", "run", "--policy", str(HERE / "policy.yaml"), "--output", str(folder)]
    done = subprocess.run(command, capture_output=True, text=True)
    if not (folder / "results.json").exists():
        sys.exit(done.stderr or done.stdout)
    cases = json.loads((folder / "results.json").read_text(encoding="utf-8"))["cases"]
    return [f"{case['id']} ({case['verdict']})" for case in cases if case["verdict"] != "PASS"]


def main() -> int:
    unnoticed = 0
    for name, (change, undo) in CHANGES.items():
        change()
        try:
            with tempfile.TemporaryDirectory() as folder:
                found = review(Path(folder) / "report")
        finally:
            undo()
        print(f"{name}: {len(found)} checks do not pass", *(f"    {one}" for one in found), sep="\n", flush=True)
        unnoticed += (not found) is (name != "Nothing")
    return 1 if unnoticed else 0


if __name__ == "__main__":
    sys.exit(main())

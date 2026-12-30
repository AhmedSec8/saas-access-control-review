"""Starts Gitea on this computer and gives it two organisations with invented people, through its own API.

    python prepare.py            start, fill, and write review.env next to this file
    python prepare.py --stop     stop, and throw everything away

It needs Docker with Compose and nothing else. Everything listens on 127.0.0.1 only.
"""

import base64
import json
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SITE = "http://127.0.0.1:3300"
COMPOSE = ["docker", "compose", "--project-name", "access-review-gitea", "--file", str(HERE / "compose.yaml")]
# Teams of an organisation, with what their members may do in every repository of it.
TEAMS = {"writers": "write", "readers": "read"}
PEOPLE = {
    "olga": {"red": "Owners"},
    "will": {"red": "writers"},
    "rita": {"red": "readers"},
    "mona": {"red": "writers", "blue": "readers"},
    "bob": {"blue": "Owners"},
    "beth": {"blue": "writers"},
}
# Texts that stand nowhere else, so that an answer with one of them has shown the record.
MARK = {"red": "red-7f3c19aa", "blue": "blue-52d8e0bb"}
ISSUE = {"red": "red-issue-91b4", "blue": "blue-issue-3c6d"}


def compose(*args: str, **more) -> subprocess.CompletedProcess:
    return subprocess.run([*COMPOSE, *args], check=True, text=True, **more)


class Site:
    def __init__(self, name: str, password: str):
        self.sign_in = "Basic " + base64.b64encode(f"{name}:{password}".encode()).decode()

    def __call__(self, method: str, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": self.sign_in, "Content-Type": "application/json"}
        request = urllib.request.Request(SITE + "/api/v1" + path, method=method, data=data, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                return json.loads(answer.read() or b"null")
        except urllib.error.HTTPError as e:
            sys.exit(f"{method} {path} answered {e.code}: {e.read().decode()[:300]}")


def main() -> None:
    if "--stop" in sys.argv:
        compose("down", "--volumes")
        (HERE / "review.env").unlink(missing_ok=True)
        return
    compose("up", "--detach", "--wait")
    for _ in range(120):
        try:
            urllib.request.urlopen(SITE + "/api/healthz", timeout=2)
            break
        except OSError:
            time.sleep(0.5)
    passwords = {name: secrets.token_hex(16) for name in ("keeper", *PEOPLE)}
    account = ["--username", "keeper", "--email", "keeper@people.example", "--password", passwords["keeper"], "--must-change-password=false"]
    compose("exec", "--user", "git", "gitea", "gitea", "admin", "user", "create", "--admin", *account, stdout=subprocess.DEVNULL)
    keeper = Site("keeper", passwords["keeper"])
    for name in PEOPLE:
        person = {"username": name, "email": f"{name}@people.example", "password": passwords[name], "must_change_password": False}
        keeper("POST", "/admin/users", person)
    env = {}
    for company, boss in (("red", "olga"), ("blue", "bob")):
        owner = Site(boss, passwords[boss])
        owner("POST", "/orgs", {"username": company, "visibility": "private"})
        for team, right in TEAMS.items():
            rights = {"permission": right, "units": ["repo.code", "repo.issues"], "includes_all_repositories": True, "can_create_org_repo": False}
            made = owner("POST", f"/orgs/{company}/teams", {"name": team, **rights})
            env[f"{company}_{team}".upper()] = made["id"]
            for person, where in PEOPLE.items():
                if where.get(company) == team:
                    owner("PUT", f"/teams/{made['id']}/members/{person}")
        for repository in ("plans", "spare"):
            about = {"name": f"{company}-{repository}", "description": f"What {company} has in {repository}"}
            owner("POST", f"/orgs/{company}/repos", {**about, "private": True, "auto_init": True})
        text = base64.b64encode(f"The plan of {company}, {MARK[company]}".encode()).decode()
        owner("POST", f"/repos/{company}/{company}-plans/contents/plan.txt", {"content": text, "message": "The plan"})
        owner("POST", f"/repos/{company}/{company}-plans/issues", {"title": f"The first issue of {company}, {ISSUE[company]}"})
    for person in PEOPLE:
        token = Site(person, passwords[person])("POST", f"/users/{person}/tokens", {"name": "review", "scopes": ["all"]})["sha1"]
        env[f"TOKEN_{person.upper()}"] = token
    login = secrets.token_hex(16)
    role = f"create role reviewer login password '{login}'; grant pg_read_all_data to reviewer"
    compose("exec", "db", "psql", "--username", "gitea", "--quiet", "--set", "ON_ERROR_STOP=1", "--command", role)
    env["GITEA_DATABASE_URL"] = f"postgresql://reviewer:{login}@127.0.0.1:55433/gitea"
    file = HERE / "review.env"
    file.touch(0o600)
    file.write_text("".join(f"export {name}={value}\n" for name, value in env.items()))
    print(f"Gitea is ready at {SITE}. The review needs the values in {file}")


if __name__ == "__main__":
    main()

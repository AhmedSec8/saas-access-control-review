# saas-access-control-review

[![verify](https://github.com/AhmedSec8/saas-access-control-review/actions/workflows/ci.yml/badge.svg)](https://github.com/AhmedSec8/saas-access-control-review/actions/workflows/ci.yml) [العربية](README.ar.md)

Several companies share one app. This project answers two questions about it: **does everyone stay within their permissions, and does permitted work go on?**

It contains a small order management app with roles and row level security in PostgreSQL, and a review that signs in as seven people, tries the operations of the app in both companies, reads the database to see what really changed, and writes a report in Arabic and English.

![Nour's page after her permission was withdrawn: the change was refused](docs/images/withdrawn-en.png)

Nour works for two companies. While she was editing an order, an owner of the first one withdrew her permission. Her page was not reloaded and she did not sign in again. Saving was refused, and her work in the second company went on.

## Try it

PostgreSQL comes with the package, runs in a temporary folder and is deleted afterwards. With [uv](https://docs.astral.sh/uv/) it is one line, and nothing stays installed:

```sh
uvx --from https://github.com/AhmedSec8/saas-access-control-review/archive/refs/heads/main.zip access-review
```

For the other commands below, put them at the end of the same line: `uvx --from https://… access-review demo --open`.

Or install it with Python 3.10 or newer, in a folder of its own:

```sh
python3 -m venv review
. review/bin/activate
pip install https://github.com/AhmedSec8/saas-access-control-review/archive/refs/heads/main.zip
access-review
```

On Windows, type `python` instead of `python3`, and `review\Scripts\activate` in the second line.

The complete source code as one ZIP file, the package and the sample reports are in the [latest release](https://github.com/AhmedSec8/saas-access-control-review/releases/latest).

After about 15 seconds it prints where the report is. It opens in Arabic or English, as your browser prefers, with a switch at the top.

To use the app yourself, in Arabic or English:

```sh
access-review demo --open
```

[A report from a real run](https://ahmedsec8.github.io/reports/saas-orders.html#en) opens in your browser. The same file is in [`docs/sample-report.html`](docs/sample-report.html).

## On apps that others wrote

A review that only ever looks at its own app proves little.

**An app that companies use.** [Gitea](https://about.gitea.com) keeps the code of many companies, with organisations, teams and private repositories. The review checks an unchanged Gitea 29 with two organisations against [Gitea’s own page about permissions](https://docs.gitea.com/usage/permissions): 74 checks, all passed. Then it changes one setting at a time, as an owner could with two clicks, and runs again:

| Change in Gitea | Checks that no longer pass |
|---|---|
| Somebody of the other organisation is put into the team that may read | 7 |
| The team that may read is allowed to write issues | 2 |
| The team that may read loses the code | 2 |
| The organisation and its repository are opened to everybody | 17 |

[Open the report](https://ahmedsec8.github.io/reports/saas-gitea.html#en), or see [the policy and how to repeat it](examples/gitea).

**An app with known mistakes.** [VAmPI](https://github.com/erev0s/VAmPI) is a public training API with a switch that corrects most of them:

| | With its mistakes | Corrected mode |
|---|---|---|
| Any user can change the password of another | **found** | the other password stays |
| Any user can read the secret of somebody else's book | **found** | passed |
| Whoever registers can make themselves an administrator | **found** | passed |
| One address shows all users with their passwords | **found** | **found**, it is still there |

These are the four mistakes about permissions in VAmPI's own list. The review also found one that is not in it: a change of somebody else's e-mail address is answered with success and changes one's own. [Open the report](https://ahmedsec8.github.io/reports/saas-vampi.html#en), or see [the policy, all results and how to repeat it](examples/vampi). Both apps are part of the tests on every push.

## What it checks

| | |
|---|---|
| Who can do what | 11 operations and states, 5 kinds of people, 2 companies: 110 checks, each on fresh data |
| Changes during work | permission withdrawn in one of two companies, a single permission given and withdrawn, withdrawal while 40 refunds are under way, an older page that must not bring a role back |
| Records and fields | another company's order under one's own address, protected fields, limits on giving permissions |
| Sessions | expired, signed out |
| Business logic | two refunds at the same moment, the same refund sent five times, two edits of the same version. Kept apart from access control: the people here have the permission |
| The database alone | 19 queries with the server's own login and without the server, at least one for every row level policy |

A check does not trust the app's answer. It passes only if the answer is right, no text of another company is in it, and the database changed exactly where it should. A refused request that still changed the database is a failure.

Being refused proves nothing by itself: the person may not have been signed in, or the record may not have been there. So a refusal only counts if there is evidence of both: the same person gets something done afterwards that needs a session, and the record is in the database or somebody permitted opens it. Where such evidence is missing, the result is inconclusive and not passed.

The report also has a section for **what looked like a finding and was dismissed**, with the evidence for each, and maps the results to [OWASP ASVS 5.0.0](https://github.com/OWASP/ASVS).

[How it works, and what it does not cover](docs/METHOD.md) · [Threat model](docs/threat-model.md)

## Use it on your app

Write down who may do what in a YAML file and point it at your app:

```yaml
rows:
  write:
    do: write
    on: note
    expect: {editor: allowed, reader: refused, outsider: hidden, nobody: signed_out}
```

```sh
access-review run --policy my-app.yaml
```

The app can be written in anything that speaks HTTP: a JSON API, or pages with forms, a login page and a CSRF token as in Django. If it stores its data in PostgreSQL or SQLite, the review can also see what a request really changed. [`examples/notes-app`](examples/notes-app) is a small complete example, [`examples/gitea`](examples/gitea) one for an app that has no test setting of its own, and [docs/OWN-APP.md](docs/OWN-APP.md) explains every part of the file.

A policy can name an app on your own computer. For any other address it must say who allowed the review.

## Report your own findings

For manual work, for example with Burp Suite on a training app such as [crAPI](https://github.com/OWASP/crAPI):

```sh
access-review findings --new my-findings.yaml
access-review findings my-findings.yaml
```

The first command creates a file to fill in, the second makes the report from it: confirmed findings, dismissed ones with reasons, fixes and retests. The program adds nothing to what you write. It works out the CVSS 4.0 score, hides the usual forms of passwords, tokens and e-mail addresses in the evidence, and refuses a finding without evidence. Look through the report before you share it all the same.

## More

```sh
access-review --language ar          # report in one language
access-review --browser              # adds two browser windows with pictures
access-review render access-review-report/results.json
```

To run the orders desk on a PostgreSQL server of your own, put the address of an empty database into the variable `ACCESS_REVIEW_DATABASE_URL`, with the login of an administrator. There is an option `--database-url` as well, but other users of the computer can see a password in a command.

`--browser` needs Chrome or Edge and one more package: `pip install playwright`. The variable `ACCESS_REVIEW_BROWSER` can name another Chromium.

In a pipeline: the exit code is 0 if everything passed, 1 if something failed, 3 if evidence is missing and 2 if the review could not run.

## Development

```sh
git clone https://github.com/AhmedSec8/saas-access-control-review.git
cd saas-access-control-review
uv run pytest
```

All companies, people and orders are made up. Passwords are new in every run. MIT licence; the fonts are [Noto Naskh Arabic](https://github.com/notofonts/arabic) and [Arimo](https://github.com/googlefonts/arimo) under the SIL Open Font License.

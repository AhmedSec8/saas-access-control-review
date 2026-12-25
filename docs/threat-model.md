# Threat model: orders desk and access review
<!-- threat-model-format: 1 -->

Who can do harm here, what must hold, and where the code makes sure of it. The format is that of Cloudflare's
[security-audit skill](https://github.com/cloudflare/security-audit-skill), so an audit can start from it.

## System
Two parts in one Python package. `orders_desk` is a small web app for several companies, on FastAPI and PostgreSQL.
`access_review` is a command line tool that signs in to an app, tries what a policy describes, reads the stored data and
writes a report. The tool is run by one person on their own computer or in a pipeline. The orders desk is only started by
the tool, listens on 127.0.0.1 and holds made-up data. `tests/`, `examples/` and `docs/` do not ship in the package.

## Principals
- P1 Somebody without an account who can reach the orders desk. Controls: every byte of a request. Trusted for: nothing.
- P2 A member of a company. Controls: the content of orders and requests, and the moment at which they arrive.
  Trusted for: what their role and extra permissions say, in that company alone.
- P3 An owner. Controls: roles and extra permissions in their company. Trusted for: that company, nothing in another one.
- P4 A page on another site, open in a member's browser. Controls: requests that the browser sends along. Trusted for: nothing.
- P5 The app under review, and its users. Controls: every answer that the review reads and every row it finds in the
  database. Trusted for: nothing. It may even want to look better than it is.
- P6 Another user or program on the same computer. Controls: local connections. Trusted for: nothing.
- P7 Whoever runs the review and writes the policy. Trusted for: the policy, the addresses in it and what is allowed there.
- P8 Whoever receives a report. Trusted for: reading it. It must not contain what was used to sign in.

## Assets
- A1 Data of a company: orders, refunds, members, history.
- A2 The verdict. A false "passed" is worse than a failure, because somebody relies on it.
- A3 Passwords, tokens and cookies of test accounts, and secrets in the evidence of somebody's findings.
- A4 The computer on which the review runs.

## Wanted
- W1 A member reads or changes data of another company, or does what their role does not permit. Where: S1, S2.
- W2 A permission that was withdrawn still has an effect. Where: S1, S2.
- W3 The review says "passed" although something was not observed. Where: S3.
- W4 A secret of a test account or of the evidence gets into a report, the results or the terminal. Where: S3, S4, S5.
- W5 The app under review makes the tool do something on the computer that it should not. Where: S3, S5.

## Not wanted
- N1 A server that somebody has taken over. Its login can look up a password hash and start a session for anybody.
  Reason: accepted, row level security protects against mistakes of the server. Source: docs/METHOD.md, "The app".
- N2 Guessing passwords from many computers. Reason: the limit counts each address and computer. Source: docs/METHOD.md, "Limits".
- N3 An order that exists twice after a lost answer. Reason: creating has no request key. Source: docs/METHOD.md, "Limits".
- N4 A policy that is wrong. Reason: P7 is trusted, and an operation that nobody wrote down is not checked.
- N5 An app that sends the headers of an answer drop by drop. Each pause ends after 20 seconds and all headers together
  after 100 KB, but not the whole after 60 seconds. Reason: whoever runs the review sees that it stands still and can stop it.

## Validation
- V1 A finding names the person, the request and the line at which a check is missing.
- V2 `uv run pytest` runs everything here. `tests/conftest.py` starts the orders desk with a temporary database.

## Surfaces
### S1 The server of the orders desk
- paths: `src/orders_desk/api.py`, `src/orders_desk/db.py`, `src/orders_desk/web/*.js`
- reached by: P1, P2, P3, P4
- input: JSON bodies, identifiers in the path, one cookie, headers
- invariants:
  - I1 Every request for a company first asks whether the person may read there, and answers "not found" if not. Enforced: `src/orders_desk/api.py` `member`.
  - I2 Every write asks for its own permission in the same transaction. Enforced: `src/orders_desk/api.py` `require`.
  - I3 Fields that are not named in the model are refused. Enforced: `src/orders_desk/api.py` `Input`.
  - I4 A request from another site changes nothing. Enforced: `src/orders_desk/api.py` `guard`.
  - I5 Nothing larger than 64 KB is read before it is known who asks. Enforced: `src/orders_desk/api.py` `SmallBodies`.
  - I6 What somebody typed enters the page as text only. Enforced: `src/orders_desk/web/app.js` `h`.
  - I23 A sign-in is counted before the password is checked, by the address of the connection and not of a header. Enforced: `src/orders_desk/api.py` `Attempts`, `src/access_review/lab.py` `_serve`.
- sinks: SQL, a CSV file that somebody opens in a spreadsheet, the page

### S2 The rules in the database
- paths: `src/orders_desk/schema.sql`
- reached by: P2, P3
- input: statements of the server's login, for the session it names
- invariants:
  - I7 The server names a session and never a person. Who it belongs to is decided in the database. Enforced: `src/orders_desk/schema.sql` `current_user_id`.
  - I8 A row of a company is only visible or writable with a permission in that company. Enforced: `src/orders_desk/schema.sql` row level policies.
  - I9 A write holds the session and the membership until it is done. Enforced: `src/orders_desk/schema.sql` `may_write`.
  - I10 No more is refunded than an order cost when it was sent. Enforced: `src/orders_desk/schema.sql` `refund_within_amount`, `order_changed`.
- sinks: functions with SECURITY DEFINER, which see every row

### S3 What the review reads, and how it judges
- paths: `src/access_review/connector.py`, `src/access_review/runner.py`, `src/access_review/evaluate.py`, `src/access_review/storage.py`, `src/access_review/record.py`
- reached by: P5
- input: answers of the app, rows of its database, a saved `results.json`
- invariants:
  - I11 No request leaves the address in the policy. Enforced: `src/access_review/connector.py` `_request`.
  - I12 Missing evidence makes a check inconclusive, never passed. Enforced: `src/access_review/evaluate.py` `judge_step`.
  - I13 The verdicts of a saved run are worked out again from its observations. Enforced: `src/access_review/evaluate.py` `open_run`.
  - I14 The review cannot write to the database of the app. Enforced: `src/access_review/storage.py` `PostgreSQL`, `SQLite`.
  - I15 An answer has an end: 10 MB and 60 seconds, looked at after every piece that arrives and before more is unpacked. Enforced: `src/access_review/connector.py` `_read`, `Unpacked`.
- sinks: requests with the token of a test account, the verdict

### S4 The policy and the findings
- paths: `src/access_review/policy.py`, `src/access_review/findings.py`, `src/access_review/browser.py`
- reached by: P5, P7
- input: YAML, evidence that was copied from another app
- invariants:
  - I16 An address that is not on this computer needs a name for who allowed the review. Enforced: `src/access_review/policy.py` `_problems`.
  - I17 A secret comes from the environment, and an empty one stops the review. Enforced: `src/access_review/policy.py` `from_environment`.
  - I18 A picture is a PNG or JPEG next to the findings and nothing else. Enforced: `src/access_review/findings.py` `picture`.
- sinks: a report that somebody sends on

### S5 Report, terminal and the temporary database
- paths: `src/access_review/report.py`, `src/access_review/cli.py`, `src/access_review/lab.py`, `src/access_review/templates/**`
- reached by: P5, P6, P8
- input: texts from the app and from a saved run, local connections
- invariants:
  - I19 Every value in a report is escaped, and the page may load nothing and run only its own script. Enforced: `src/access_review/report.py` `environment`, `src/access_review/templates/shell.html.j2`.
  - I20 A terminal gets no control characters. Enforced: `src/access_review/cli.py` `printable`.
  - I21 The temporary database asks everybody for a password. Enforced: `src/access_review/lab.py` `lock_up`.
  - I22 What people sign in with is never recorded. Enforced: `src/access_review/policy.py` `without_secrets`.
- sinks: HTML in a browser, a terminal, a PostgreSQL administrator

## Global invariants
- G1 The expectation never comes from the app that is being checked. Enforced: `src/access_review/policies/orders-desk.yaml`, written apart from `src/orders_desk`.

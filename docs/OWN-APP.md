# Review an app of your own

You need an app that runs on your computer, a few test accounts, and an hour to write down who may do what. The last part is the real work.

Start from the example, which runs as it is:

```sh
git clone https://github.com/AhmedSec8/saas-access-control-review.git
cd saas-access-control-review
python examples/notes-app/app.py
```

and in a second window:

```sh
access-review run --policy examples/notes-app/policy.yaml
```

Then copy [`policy.yaml`](../examples/notes-app/policy.yaml) and change it part by part. A mistake in the file is reported with its place before anything is sent. Texts for the report are written as `{ar: ..., en: ...}`; one of the two languages is enough if you use it everywhere.

## The parts

**`outcomes`** says what your app's status codes mean. If it answers 403 where another would answer 404, write `hidden: [403]` and choose another code for `refused`, or change the expectations. One code cannot have two meanings, unless the text of the answer tells which one it is: `refused: [403, {status: 401, text: Only admins}]` leaves every other 401 to `signed_out`. The text is also looked for in the address that a redirect leads to, for apps that send everybody without a session to a login page: `signed_out: [{status: 302, text: /login}]`. A code that is not listed is reported as "no answer that could be judged", never as passed.

| | |
|---|---|
| `allowed` | carried out |
| `refused` | exists, not permitted |
| `hidden` | answered like something that does not exist |
| `conflict` | permitted, but the state of the record does not allow it |
| `rejected` | the request itself is not acceptable |
| `signed_out` | no valid session |

**`people`** are your test accounts and the companies (teams, customers, workspaces) they belong to. There are two ways to sign in:

```yaml
sign_in:                       # with a request; cookies are kept
  method: POST
  path: /login
  body: {email: "{email}", password: "{password}"}
  token: access_token          # only if the answer contains a bearer token under this name; also data.token

people:
  ana:
    name: Ana
    companies: [red]
    values: {email: ana@example.com, password: "${ANA_PASSWORD}"}
  ben:                         # or with fixed headers
    name: Ben
    companies: [red]
    headers: {Authorization: "Bearer ${BEN_TOKEN}"}
```

`${NAME}` is read from the environment, and an empty value counts as a missing one. What people sign in with is never written to the results.

**A login page instead of an API** sends a form. Add `form: true` to the sign-in, and to each operation that sends one:

```yaml
sign_in: {method: POST, path: /login/, form: true, body: {username: "{email}", password: "{password}"}}
```

FastAPI's usual sign-in is a form as well, with `token: access_token`. If the app answers with a redirect, right or wrong, the review goes on. A wrong password shows all the same: nothing succeeds for that person, so nothing counts as proof.

**`csrf`** is for apps that give a token in a cookie and want it back in a header with every change. Without it they refuse everybody, whatever their permissions are:

```yaml
csrf: {cookie: csrftoken, header: X-CSRFToken, path: /login/}     # Django; path is a page that gives the cookie
csrf: {cookie: XSRF-TOKEN, header: X-XSRF-TOKEN, path: /login}    # Laravel
```

An app that writes the token only into its pages, as Rails does, needs the cookie of a browser and a test setting without that protection.

If your app has a sign-in that a simple request cannot do, sign in with a browser and give the cookie: `headers: {Cookie: "session=${ANA_SESSION}"}`.

Everybody needs at least one thing somewhere in the policy that they are permitted to read and that needs a session. Otherwise their refusals prove nothing, because they may not have been signed in at all, and are reported as inconclusive.

**`objects`** are the records the requests are about, named `company.something`. `company` is the company's identifier in your app, `id` the record's. `mark` is a text that only this record contains; it is searched for in every answer. `table` names the table of the `storage` that holds the record, if two of them could have a row with the same key. `row` is the key of its row there, if that is not the `id`, as with an issue that is number 1 of its project. Other values can be used in requests by their name.

An identifier that is only known once the test data has been made can come from the environment: `red.note: {company: red, id: "${RED_NOTE}"}`.

A step or row says `on: red.note` for a record and leaves `on` out, or names the company alone, for requests such as listing and creating. To ask for a record of another company under your own address, replace its identifier. Somebody has to be permitted to open that record somewhere in the policy, to show that it is there:

```yaml
steps:
  - {as: ana, do: read, on: red.note, with: {id: "@blue.note"}, expect: hidden, note: {en: A note of the other team}}
  - {as: eva, do: read, on: blue.note, expect: allowed, note: {en: It is there}}
```

**`operations`** are the requests, sent as JSON or, with `form: true`, as a web form. `{id}` and the like are filled in from the object, `{text}` is a new text each time and `{key}` a new identifier. `shows` lists the objects whose mark a successful answer must contain, so that an empty list does not count as success. `ends_session: true` belongs to signing out: the old session is then used once more on purpose.

Whenever the app answers "not found", the review sends the same request a few more times, in turn with an identifier that does not exist, to see whether the answers differ. For a request that changes something this means more attempts.

A request that has to be `rejected` should be acceptable but for one thing. Otherwise it may be rejected for another reason than you think.

**`matrix`** is the table: every row for every actor. `null` is somebody without a session. Those who have to be refused go first.

**`scenarios`** are steps on the same data. Each step has `as`, `do`, `on` and `expect`, or `together` with several calls that are sent at the same time and `counts` of what is expected:

```yaml
- together:
    - {as: ana, do: pay, on: red.invoice}
    - {as: ben, do: pay, on: red.invoice}
  counts: {allowed: 1, conflict: 1}
  note: {ar: عمليتا دفع معًا, en: Two payments together}
```

If somebody loses a company on the way, say so at that step: `leaves: {nour: cedar}`. From then on its data must not reach them any more, in no answer, until a step says `returns: {nour: cedar}`.

A scenario with `about: work` asks whether permitted work comes out right, and counts for the second question of the report instead of the first.

**`reset`** is a request that puts your test data back. It is sent before every check, without a session or as somebody: `reset: {as: ana, method: POST, path: /test/reset}`. If there is a `storage`, the review looks whether the data is really back. Without a `reset`, checks run on what the ones before left behind, and each one compares with what it found. Then let the last steps of a scenario put things back, as [the one for Gitea](../examples/gitea/policy.yaml) does, so that the review can run again.

**`storage`** lets the review see what really changed, if your app uses PostgreSQL or an SQLite file. For PostgreSQL give it a login that can only read, and that row level security does not restrict. An SQLite file is named as `sqlite:///relative/path.db`, or with four slashes for a path from the root, and is opened for reading only. Each query returns three columns: a key that no other row has, the company, and the content. Rows that belong to no company, such as sessions, return `NULL` as the company.

```yaml
storage:
  url: "${REVIEW_DATABASE_URL}"
  not_reset: [sessions]        # tables that the reset leaves as they are
  tables:
    notes: SELECT id, team_id, to_jsonb(n) FROM notes n
    sessions: SELECT id, NULL, to_jsonb(s) FROM sessions s
```

Leave out columns that a reset or every request sets anew, or the data is never back at its start: `to_jsonb(n) - 'created_at' - 'last_seen'`. Leave out tables that log refused attempts.

Then add to each operation how many rows a success changes: `changes: {notes: 1}`, or `shared_changes` for rows without a company. A scenario can read a number from the database at its end, under `facts`.

**`investigated`**, **`requirements`** and **`scope`** are for the report. Each of the first two names the checks it rests on: `matrix`, `matrix.write` for one row, or the name of a scenario.

## Other addresses

A policy can name an address outside your computer only if it also says who allowed the review:

```yaml
base_url: https://staging.example.com
authorization:
  ar: وافق على المراجعة ... حتى ...
  en: Approved by ... until ...
```

The text appears in the report. Use test accounts and test data: the review changes records. An address without `https` works too, with a warning, because everything can be read on the way.

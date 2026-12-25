# How it works

## The app

`src/orders_desk` is a small order management app. Two companies use it, Cedar Supplies and Palm Trading. One person, Nour, works for both with different permissions.

A permission is decided twice, by the server and by the database:

1. **The server** looks up the person's membership, the order and the permission before every operation and gives the reason for a refusal.
2. **PostgreSQL** decides again with row level security. The server's login owns no table and cannot bypass the policies. Each transaction carries the hash of the session it is done for, and the policies work out from it who is asking and what that person may do now.

If the server ever forgets a check, the second decision remains. The review tests it separately, with the server's own login and without the server. Both read the same tables of roles and memberships, and one function in the database answers the question for both, so a mistake in that function would be in both.

This protects against a mistake in the server, not against a server that somebody has taken over: its login can look up a password hash for signing in and start a session for anybody.

Decisions that matter:

| | |
|---|---|
| Permissions are read with every request | A session proves who somebody is, nothing more. A change of role therefore needs no new sign-in, and a withdrawal counts from the next request on. |
| A writing transaction holds a shared lock on the membership | A withdrawal waits for writes that have been decided already. Once it has been answered, no write under the old permission can take effect. |
| Members and orders carry a version | Somebody who saves from an older page gets a conflict. Without it, an owner with an old list of members would bring back a role that another owner has just withdrawn. |
| Records of another company are "not found" | "Forbidden" would tell that they exist. The review compares the answer with the one for an identifier that does not exist. |
| Unknown fields are refused | Silently ignoring `company_id` in a request hides mistakes and attacks alike. |
| A refund carries a request key | Sending the same request again returns the first refund. Another amount with the same key is a conflict. |
| Company and order are one foreign key | A refund cannot point to an order of another company, whatever the code does. |

## The review

```
policy.yaml  →  connector  →  judge  →  results.json  →  report.html
 what is         sends and      compares     no language      Arabic and English
 expected        records        only
```

The policy is written from what the companies want and not from the server's code. The judge knows no app. The report is made from the recording, so it can be written again later in another language, and its verdicts are worked out again from the observations each time.

For every step three things are compared:

- **The answer.** Its status code, by the meaning the policy gives it.
- **Its content.** Every order has a note with a random number, and every company a name and a member of its own. If one of these appears in an answer to somebody else, data leaked, whatever the status code says. Headers and escaped letters are searched as well.
- **The stored data.** Every table, including people, sessions and the permissions of the roles, is read before and after with a login of its own that can only read. Every row that was added, changed or removed is counted by company and table.

| Verdict | Meaning |
|---|---|
| Passed | Everything needed was observed and is as expected |
| Failed | Something wrong is proven, even if other evidence is missing |
| Inconclusive | Nothing wrong is proven, and evidence is missing |
| Not run | |

**When does a refusal count?** An expired token is refused everywhere, and a record that was deleted is hidden from everybody. Both would look like perfect protection. Therefore:

- The person must get something done after the refusal, and it must be something that the app refuses without a session. If the policy has nothing of the kind at the right moment, the review asks once more at the end.
- The record must have been there: either the database showed it right before, or somebody permitted opens it right after.
- "Not found" is compared with the answers for identifiers that do not exist, for each part of the address, including the headers. Answers differ for many harmless reasons, so only a difference that is there every time in up to eight rounds counts.
- After signing out, the old session is sent again, although the app has told the browser to forget it.
- The data must be back at its start before each test. A table that never returns a row counts as not read.
- A query that has to find nothing comes with one that shows that there was something to find, and the database must know the session it runs for.

**Would the judge notice a mistake?** After each run every passed step is judged again with a false expectation, and again with a foreign change in the recording. The report shows how many were noticed. The tests also run whole reviews with policies that ask for something else than the app does, and open each row level policy of a temporary database in turn. Those must fail in the right place.

**Simultaneous requests.** In the withdrawal under load, 40 refunds and the change of role are sent together, 10 at a time. The database numbers its history in the order in which changes took effect. No refund by Nour may have a higher number than her loss of permission.

## Found and fixed while building it

The orders desk was not right at the first attempt. Each of these now has a test:

| Found | How | Now |
|---|---|---|
| An owner with an older list of members brought back a role that another owner had just withdrawn | Two browser windows | Memberships have a version (`older-page` in the policy, `test_page.py`) |
| Two owners who changed each other at the same moment got a server error, because each held what the other waited for | Simultaneous requests | Changes of members happen one at a time in each company (`test_owners_who_change_each_other…`) |
| A refund that was sent again was refused instead of returning the first one | The same request five times | The order changes only after a refund is really new (`refund-twice`) |
| With the database alone, an order could be marked as sent without the permission to send | Reading the policies against the table of permissions | The database checks it itself (`test_sending_needs_its_own_permission…`) |
| A character that PostgreSQL cannot store caused a server error, even before signing in | Unusual input in every text field | Refused as invalid input |
| An owner who stepped down kept an extra permission that was withdrawn in the same request. The answer was 200 | Independent review of the code | The extra permissions are changed first (`test_an_owner_who_steps_down…`) |

The review itself had mistakes too, and they were the worse kind: it could say "passed" without proof. An expired token, a deleted record, a sign-out that only cleared the cookie and a leak written in escaped Arabic letters all went unnoticed. The rules under "When does a refusal count?" come from there.

## Limits

- It checks the operations, people and situations in the policy. An operation that nobody wrote down is not checked.
- It is a regression test for permissions, not a scanner. It finds nothing by itself in an app it has no policy for.
- Without access to the database (`storage`) it judges the answers only, and the report says so.
- It counts which records changed, not whether each new value is right.
- A leak is only noticed if it contains one of the known texts.
- A refused change to the data of an app without `storage` is only noticed if the record can no longer be opened.
- Simultaneous requests are repeated chances, not a proof. That no write can slip in follows from the lock. Without it, this test failed in 30 of 40 runs; with it, in none of 40.
- Stolen passwords, network, server settings and denial of service are outside its scope. The orders desk does not limit sign-in attempts, and an order that is created again after a lost answer exists twice.
- The ASVS table covers the checked operations. It does not mean that a whole app meets the standard.

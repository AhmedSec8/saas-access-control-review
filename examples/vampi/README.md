# A review of an app that somebody else wrote

[العربية](README.ar.md)

[VAmPI](https://github.com/erev0s/VAmPI) is a public training API with known mistakes. Its author made it to see how well security tools work: a switch starts it with the mistakes or without most of them. So it can show whether this review finds what is there, and whether it stays quiet where nothing is.

[`policy.yaml`](policy.yaml) says who may do what. It was written from VAmPI's description, not from what the review found.

## Results

Commit [`9d79f9d`](https://github.com/erev0s/VAmPI/tree/9d79f9d) of VAmPI, 42 checks, about one second. Repeated 12 times in each mode with the same result.

| | In VAmPI's list | With its mistakes | Corrected mode |
|---|---|---|---|
| Any user can change the password of another | yes | **found** | the other password stays as it is, see below |
| Any user can read the secret of somebody else's book | yes | **found** | passed |
| Whoever registers can make themselves an administrator with one more field | yes | **found** | passed |
| One address shows all users with their passwords, even without signing in | yes | **found** | **found**. A comment in its code says that this one stays |
| A change of somebody else's e-mail address is answered with success and changes one's own | no | **found** | **found** |

In the corrected mode a change of somebody else's password behaves like the last line: the app says that it worked and changes the password of whoever asked. Nobody gets at another account that way, but the answer is wrong, and the caller has lost the password they knew. The review reports it, because the policy expects a refusal and the database shows which account changed. An answer of 204 alone would have looked like success.

What it does not look for: SQL injection, the weak signing key, the slow pattern for e-mail addresses, the missing limit on attempts and the messages that give user names away. They are in VAmPI's list too, and they are not about permissions.

A report from this run: [`docs/vampi-report.html`](../../docs/vampi-report.html). Download it and open it in a browser.

## Do it yourself

VAmPI is insecure on purpose. These lines keep it on your own computer. With [uv](https://docs.astral.sh/uv/), in one window:

```sh
git clone https://github.com/erev0s/VAmPI.git
cd VAmPI
export vulnerable=1 tokentimetolive=3600
uv run --no-project --managed-python --python 3.11 --with-requirements requirements.txt python -c "from config import vuln_app; vuln_app.run(host='127.0.0.1', port=5002)"
```

In a second one, from the folder of this project:

```sh
curl http://127.0.0.1:5002/createdb
export VAMPI_DATABASE=/path/to/VAmPI/database/database.db
access-review run --policy examples/vampi/policy.yaml --output vampi-report
```

In PowerShell write `$env:vulnerable=1; $env:tokentimetolive=3600` and `$env:VAMPI_DATABASE="C:\...\database.db"` instead of the lines with `export`. For the corrected mode stop VAmPI and start it again with `vulnerable=0`.

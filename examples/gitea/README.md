# A review of an app that companies really use

[العربية](README.ar.md)

[Gitea](https://about.gitea.com) is where many companies keep their code: organisations, teams with their own permissions, private repositories. It was written by others, its people sign in with tokens, and nothing in it was made for this review. So it shows what a review of an ordinary app looks like, from the policy to the report.

Two invented organisations, red and blue, run on an unchanged Gitea 29.0.0 with PostgreSQL. Olga owns red, Will may write, Rita may read. Mona works in both. [`policy.yaml`](policy.yaml) says who may do what, from [Gitea’s page about permissions](https://docs.gitea.com/usage/permissions).

## Results

74 checks in under five seconds. All passed, each time the review was run.

| Question | What was seen |
|---|---|
| Does somebody of the other organisation reach a file, an issue, the settings or the members? | No. The answer is the same as for something that does not exist |
| Olga takes Mona out of red while Mona’s token stays valid. How far does it reach? | No longer into red, from the next request on. Her work in blue goes on |
| Rita may only read. Can she put herself, or can Will put her, into the team that may write? | No. Only Olga can, and Rita can write at once |
| A repository of blue under the address of red? | Not found |
| Can Will make a repository public, or delete it? | No, only its owner |

This says that Gitea kept to its own rules in these 74 cases. It does not say that Gitea has no mistakes: see what was not checked, at the end of [the report](https://ahmedsec8.github.io/reports/saas-gitea.html#en).

## Would it notice?

A review that always passes proves nothing. In a real organisation the app is seldom what goes wrong. Somebody changes a setting. [`changes.py`](changes.py) makes such a change as the owner, runs the review, and undoes it:

| Change | Checks that no longer pass |
|---|---|
| none | 0 |
| Somebody of the other organisation is put into the team that may read | 7 |
| The team that may read is allowed to write issues | 2 |
| The team that may read loses the code | 2, because permitted work must go on as well |
| The organisation and its repository are opened to everybody | 17 |

So the same file can be run again after an update of the app or a change of its settings, and says who can now do what they could not do before.

## Do it yourself

With Docker and [uv](https://docs.astral.sh/uv/), on Linux or macOS, from the folder of this project:

```sh
python3 examples/gitea/prepare.py
. examples/gitea/review.env
uv run access-review run --policy examples/gitea/policy.yaml --output gitea-report
uv run python examples/gitea/changes.py
python3 examples/gitea/prepare.py --stop
```

The first line starts Gitea on this computer only, and fills it through its own API. The passwords and tokens are new each time. The last line throws everything away.

## What an app without a test setting needs

- Gitea has no request that puts test data back. The policy leaves out `reset`, each check compares with what it found, and the last steps of a scenario put back what it changed.
- Every repository has an issue number 1. `row` says which row of the database belongs to which one.
- The numbers of the teams are only known once they have been made, so they come from the environment.
- The review reads the database with a login of its own that can only read.

All of it is explained in [docs/OWN-APP.md](../../docs/OWN-APP.md).

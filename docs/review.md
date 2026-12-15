# Reviewing a change against the team's knowledge

`lore review` takes the files a change touches, finds the claims whose scope covers them, puts declined work first, and flags a change whose own description reads like an approach the team already tried and declined. It is the adoption field at the moment it matters: when someone is about to redo rejected work without knowing it was rejected.

## Locally, before you push

```bash
lore review                  # the current branch against origin's default branch, plus uncommitted edits
lore review --base develop   # a different base
lore review --json           # for scripts and hooks
lore review --exit-code      # exit 5 when a declined approach is flagged (0 otherwise)
```

The change is the branch's commits since the merge base with origin's default branch (`origin/main` as the remote-tracking ref, or `--base`), the uncommitted edits, and untracked files, with a renamed file listed under both names; the text matched against claims is the commit messages. When the base cannot be found locally (a single-branch clone), only the working tree is reviewed and the report says so. The exit code stays 0 unless you pass `--exit-code`, so an assistant running the command through a shell tool does not see a flag as a failed command; a pre-push hook or a script asks for it. Reviewing does not count as reading for the lifecycle: nothing a review touches is marked served, since a CI checkout is throwaway.

## A pull request on GitHub

```bash
lore review 42                          # this repository's PR #42, through the gh CLI you already authenticated
lore review 42 --github owner/repo      # another repository
lore review 42 --comment                # also post the Markdown report as a comment on the PR
```

Without `--comment` nothing is posted; the report is printed. With it, the pull request keeps **one** comment: the first run posts it, and every later run rewrites that same comment, so a branch that is pushed ten times still has one. The comment opens with a hidden marker, and only a marked comment written by the account running the command is ever rewritten; a comment someone else wrote is left alone even if it copies the marker. Two runs that start at the same moment can each post before either sees the other's comment. A run looks again after it posts and removes its own comment if an older one is there, so they settle on one; the workflow below also avoids the overlap with a `concurrency` group.

```bash
lore review 42 --comment --comment-when declined   # only when a declined claim covers a changed file
lore review 42 --markdown-file report.md           # also append the Markdown report to a file
```

`--comment-when` sets what must be in scope before a comment is written: `always` (the default), `claims` (any claim covers a changed file), `declined` (a declined claim does) or `flagged` (the change itself reads like declined work). Below the bar no comment is posted. If an earlier run did post one and a later push takes the change below the bar, that comment is rewritten to its heading and one sentence saying the earlier report is out of date, rather than left describing a change that no longer exists. Hiding the comment on GitHub does not stop it being rewritten; delete it to get a fresh one.

The comment leads with declined work. A flagged claim is quoted with what to do instead and up to two of its sources. Other declined claims that cover the changed files are listed with their alternative and one source each, ten at most. Current claims are folded under a summary line. Every claim field is rendered inside a code span and never inside a table (GitHub splits table cells on `|` before it reads inline code), so model-written text cannot mention a person, link out, or restyle the comment; a field longer than 1,500 characters is cut. The file list comes from GitHub's paginated pull-request files endpoint, so pull requests with more than 100 files (`gh pr view` stops there without saying so) and file names with any character in them are read in full; renamed files are listed under both names. GitHub lists at most 3000 files, and a larger pull request is refused rather than reviewed in part.

When the review ran but the comment could not be written (a read-only token, say), the report is still printed and the command exits 6, so a script can tell "no comment" from "no review". With `--exit-code`, a flagged change is still exit 5 when the comment could not be written: the gate you asked for comes first. With `--json`, the report carries `counts` (claims, declined, flagged) and, when `--comment` was passed, `comment`: `posted`, `updated`, `unchanged`, `cleared`, `none` or `failed`.

## In GitHub Actions

The repository is also a GitHub Action. Commit `.lore/`, add this file as `.github/workflows/crewlore-review.yml`, and a pull request that changes files where the team tried something and declined it gets one comment quoting the source:

```yaml
name: crewlore review
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
permissions:
  contents: read
  pull-requests: write
concurrency:
  group: crewlore-review-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: true
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          ref: ${{ github.base_ref }}
      - uses: srijansk/crewlore@v0.6.0
```

- `edited` is in the trigger list because the pull request's title and description are part of what is matched.
- The checkout is the base branch at its current tip (`github.base_ref`), so a pull request is reviewed against the claims the team has now, including ones merged after it was opened, and cannot edit the claims that judge it. Only `.lore/` is read from the checkout. (`github.event.pull_request.base.sha` would not do: it is the base as it was when the pull request was opened, and does not move.)
- The `concurrency` group stops two runs for one pull request from overlapping.

What the action finds never fails the build unless you ask it to: claims are evidence, not verdicts. The step fails only when the review cannot run at all: no Python 3.10 or newer, a pull request that cannot be read, or an input it does not understand. A checkout with no `.lore/` is a warning, not a failure, so the pull request that first adds the book and the workflow passes.

| Input | Default | What it does |
| --- | --- | --- |
| `comment` | `declined` | When to keep a comment: `declined`, `flagged`, `claims`, `always`, or `never` for the job summary only. Same meanings as `--comment-when`. |
| `fail-on-flagged` | `false` | `true` fails the step when the change reads like declined work. |
| `path` | `.` | Directory that holds the `.lore/` to review against, relative to the checkout. |
| `pull-request` | the triggering pull request | Pull request number, for workflows started another way. |
| `github-token` | the workflow token | Reads the pull request and writes the comment. |
| `python` | `python3` | A Python 3.10 or newer on the runner. |

Outputs: `claims`, `declined` and `flagged` are counts; `comment` is what became of the comment (`posted`, `updated`, `unchanged`, `cleared`, `none`, `failed`, or `skipped` when the input is `never` or there was no `.lore/`). The Markdown report is written to the job summary whenever there is a `.lore/` to review against.

**How often it comments.** The default, `declined`, speaks whenever a declined claim's scope covers a changed file, whatever the change does; how often that is depends on how many declined claims the book holds and how wide their scopes are. `flagged` is the quieter setting: it speaks only when the pull request's own title and description read like the declined approach. One observation, not a rate: against this repository's example book for pydantic-ai (130 claims, 15 of them declined, compiled on 2026-10-09 from 24 pull-request threads), the 60 most recently opened of the pull requests open on that project on 2026-12-14 would have drawn a comment on 6 under `declined` and on 1 under `flagged`, and on reading, that one shared vocabulary with a declined claim without proposing it again. That is the lexical limit described under [How matching works](#how-matching-works).

**What it does on the runner.** It builds a private virtual environment under the runner's temp directory, installs its Python dependencies there from PyPI as wheels pinned by hash to the versions the release was locked to (`action-requirements.txt`; nothing is built from source, and no model SDK is installed), and runs `lore review` from the action's own pinned checkout. Python runs isolated and from the temp directory, so no file in your repository is imported or run, whatever it is named; `.lore/claims/claims.jsonl` is read as data. The job's own Python and `PATH` are left as they were, and no other action runs inside it. No model is called. The only thing it changes outside the runner is its own comment on the pull request (posted, rewritten, or removed when two runs raced and left a duplicate). Through the GitHub API it reads the pull request's title, description and file names, and the pull request's comments to find its own.

**What it needs.** GitHub-hosted Linux, macOS and Windows runners have all of it. A self-hosted runner needs bash, Python 3.10 or newer with the `venv` module and pip, the `gh` CLI, and network access to PyPI and the GitHub API. It has not been tried on GitHub Enterprise Server. Private repositories work with the same permissions. GitHub does not run `pull_request` workflows on a pull request that has a merge conflict, so one is reviewed once the conflict is resolved. A run takes about 15 seconds on a GitHub-hosted Linux runner, and with `edited` in the trigger list each title or description edit starts one. To turn it off, delete the workflow file or set `comment: never`; a comment already posted stays until someone deletes it.

**One comment per pull request.** If a repository holds more than one `.lore/`, give `comment` a value other than `never` in one job only; the others still write their report to the job summary. A claim's scope is matched against paths from the repository root, whatever `path` is.

To review against the pull request's own merged view of `.lore/` instead of the base branch's, drop the `with: ref:` lines from the checkout step. That holds under the `pull_request` event only; under `pull_request_target` a checkout with no `ref` is the default branch.

### Pull requests from forks

On a pull request from a fork, the `pull_request` event's token is read-only whatever `permissions:` says (private repositories can change that with the "Send write tokens to workflows from pull requests" setting). The action then warns that it could not comment, leaves the report in the job summary, and does not fail.

To comment on fork pull requests, the workflow has to run on `pull_request_target`, which runs in the base repository with a token that can write:

```yaml
on:
  pull_request_target:
    types: [opened, edited, synchronize, reopened]
```

Leave the rest of the workflow as it is. Two things to know first:

- **Public repositories block this event by default.** GitHub's default Actions policy blocks `pull_request_target` in public repositories (its documentation gives 2 December 2026 as the date enforcement begins); an admin has to add an event policy that allows it. See GitHub's [Securely using `pull_request_target`](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target).
- **The workflow file comes from the default branch,** so a change to it takes effect only once merged there. The checkout step above still names the pull request's base branch, which is the base repository's own code.

Why this action is safe under that event: it reads the pull request's title, description and file names through the API as text to match, the checkout it reads `.lore/` from is the base repository's own branch, and it never imports or runs a file from the checkout. The usual warning still applies to everything else in the job: do not add steps that check out or run the pull request's code in a workflow triggered this way.

The fork paths are covered by tests that run the action's script with a read-only stand-in for `gh`; they have not been exercised on a live fork pull request.

## How matching works

A claim's scope is a repository path or area (`services/billing`, `.github/`, `pydantic_ai_slim/pydantic_ai/models`); it covers a file that is the scope or sits under it. A scope that names several areas, comma-separated, counts for each. The repository-wide scope `.` is ignored here: it would match every file and say nothing. Scopes the model wrote as prose rather than paths match nothing, which fails closed.

A declined claim is flagged when at least half of its content words appear in the change's title and description, and at least two words are shared. The content words are the statement and topic minus stopwords and the extractor's own template words (tried, adopted, declined, instead, and the like). The action is left out on purpose: it is the recommended alternative, and a change that does the recommended thing must not be flagged for matching it. At least one shared word must also be specific to the declined approach: in the statement but in neither the topic nor the action, so a change that only names the question or the alternative is not flagged. The match is lexical, like retrieval, so it has limits: a change that reuses another noun from the declined statement (`key store`, say) can still be flagged, so can a change that describes the declined approach in order to remove or replace it, and a paraphrase that shares no words is missed. Treat a flag as "read this before merging" rather than "this is the same approach".

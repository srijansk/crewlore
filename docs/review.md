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

Without `--comment` nothing is posted; the report is printed. With it, the pull request keeps **one** comment: the first run posts it, and every later run rewrites that same comment, so a branch that is pushed ten times still has one. The comment opens with a hidden marker, and only a marked comment written by the account running the command is ever rewritten; a comment someone else wrote is left alone even if it copies the marker.

```bash
lore review 42 --comment --comment-when declined   # only when declined work covers a changed file
lore review 42 --markdown-file report.md           # also append the Markdown report to a file
```

`--comment-when` sets what must be in scope before a comment is written: `always` (the default), `claims` (any claim covers a changed file), `declined` (a declined claim does) or `flagged` (the change itself reads like declined work). Below the bar no comment is posted. If an earlier run did post one and a later push takes the change below the bar, that comment is rewritten to a single line saying so, rather than left describing a change that no longer exists.

The comment leads with declined work. A flagged claim is quoted with what to do instead and up to two of its sources. Other declined claims that cover the changed files are listed with their alternative and one source each, ten at most. Current claims are folded under a summary line. Every claim field is rendered inside a code span and never inside a table (GitHub splits table cells on `|` before it reads inline code), so model-written text cannot mention a person, link out, or restyle the comment. The file list comes from GitHub's paginated pull-request files endpoint, so pull requests with more than 100 files (`gh pr view` stops there without saying so) and non-ASCII paths are read in full; renamed files are listed under both names. GitHub lists at most 3000 files, and a larger pull request is refused rather than reviewed in part.

When the review ran but the comment could not be written (a read-only token, say), the report is still printed and the command exits 6, so a script can tell "no comment" from "no review". With `--json`, the report carries `counts` (claims, declined, flagged) and, when `--comment` was passed, `comment`: `posted`, `updated`, `unchanged`, `cleared`, `none` or `failed`.

## In GitHub Actions

The repository is also a GitHub Action. Commit `.lore/`, add this file as `.github/workflows/crewlore-review.yml`, and a pull request that touches work the team declined gets one comment quoting the source:

```yaml
name: crewlore review
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
permissions:
  contents: read
  pull-requests: write
jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: srijansk/crewlore@v0.6.0
```

`edited` is in the list because the pull request's title and description are part of what is matched. The action never fails the build unless you ask it to: claims are evidence, not verdicts.

| Input | Default | What it does |
| --- | --- | --- |
| `comment` | `declined` | When to keep a comment: `declined`, `flagged`, `claims`, `always`, or `never` for the job summary only. Same meanings as `--comment-when`. |
| `fail-on-flagged` | `false` | `true` fails the step when the change reads like declined work. |
| `path` | `.` | Directory that holds the `.lore/` to review against. |
| `pull-request` | the triggering pull request | Pull request number, for workflows started another way. |
| `github-token` | the workflow token | Reads the pull request and writes the comment. |
| `python` | `python3` | A Python 3.10 or newer on the runner. |

Outputs: `claims`, `declined` and `flagged` are counts; `comment` is what became of the comment (`posted`, `updated`, `unchanged`, `cleared`, `none`, `failed`, or `skipped` when the input is `never`). The Markdown report is always written to the job summary.

What it does on the runner: builds a private virtual environment under the runner's temp directory, installs crewlore from the action's own pinned checkout (not from PyPI), and runs `lore review`. The job's Python and `PATH` are left as they were, and no other action runs inside it. It needs Python 3.10 or newer and the `gh` CLI, both present on GitHub-hosted Linux, macOS and Windows runners. No model is called: the review reads the committed `.lore/claims/claims.jsonl` and the pull request's title, description and file names. Nothing leaves the runner except the comment.

With the workflow above, `actions/checkout` gives the pull request merged into its base, so a pull request that edits `.lore/` is reviewed against its own edits. To review against the base branch's claims only, check out the base: `with: { ref: ${{ github.event.pull_request.base.sha }} }`.

### Pull requests from forks

On a pull request from a fork, the `pull_request` event's token is read-only whatever `permissions:` says. The action then warns that it could not comment, leaves the report in the job summary, and does not fail.

To comment on fork pull requests, run on `pull_request_target`, which runs in the base repository with a token that can write:

```yaml
on:
  pull_request_target:
    types: [opened, edited, synchronize, reopened]
```

Leave the rest of the workflow as it is. Under this event `actions/checkout` checks out the base branch, so the claims come from the base repository, and the action reads the pull request's title, description and file names through the API as text to match, never as code. That is what makes it safe here. The usual warning still applies to anything else in the job: do not add steps that check out or run the pull request's code in a workflow triggered this way.

## How matching works

A claim's scope is a repository path or area (`services/billing`, `.github/`, `pydantic_ai_slim/pydantic_ai/models`); it covers a file that is the scope or sits under it. A scope that names several areas, comma-separated, counts for each. The repository-wide scope `.` is ignored here: it would match every file and say nothing. Scopes the model wrote as prose rather than paths match nothing, which fails closed.

A declined claim is flagged when at least half of its content words appear in the change's title and description, and at least two words are shared. The content words are the statement and topic minus stopwords and the extractor's own template words (tried, adopted, declined, instead, and the like). The action is left out on purpose: it is the recommended alternative, and a change that does the recommended thing must not be flagged for matching it. At least one shared word must also be specific to the declined approach: in the statement but in neither the topic nor the action, so a change that only names the question or the alternative is not flagged. The match is lexical, like retrieval, so it has limits: a change that reuses another noun from the declined statement (`key store`, say) can still be flagged, and a paraphrase that shares no words is missed. Treat a flag as "read this before merging" rather than "this is the same approach".

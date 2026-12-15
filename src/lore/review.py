"""Review a change against the team's compiled knowledge.

Given the files a change touches, from a pull request on GitHub or from the local branch
against its base, find the claims whose scope covers those files, put declined work
first, and flag a change whose own description reads like an approach the team already
tried and declined. The adoption field exists for exactly this moment: the point where
someone is about to redo rejected work without knowing it was rejected.

A pull-request comment is kept as one comment: it opens with a hidden marker, and the
next run rewrites the comment this account wrote instead of adding another.

No model is called. The change's title and description are other people's text: they
are tokenised for overlap and never printed beyond a cleaned label (the JSON report
carries the cleaned title), file names are cleaned before they are printed, and every
claim field that reaches a pull-request comment is rendered inside a code span, never a
table, so model-written text cannot mention a person, link out, or restyle the comment.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from lore.schemas import Claim
from lore.serve.server import _tokens, anchor_attribution, claim_label, claim_to_dict
from lore.text import sanitize_line

# Share of a declined claim's content words that also appear in the change's title and
# description before the change is flagged as re-proposing it, and the least number of
# shared words, so a one-word claim is not flagged by one word. Lexical, like retrieval;
# the flag says "look at this", not "this is the same approach". Only the statement and
# topic count: the action is the recommended alternative, and a change that does the
# recommended thing must not be flagged for matching it.
REPROPOSAL_MIN_OVERLAP = 0.5
REPROPOSAL_MIN_SHARED_WORDS = 2
# The extractor's own template words for declined work carry no signal about a change.
_TEMPLATE_WORDS = frozenset(
    "tried adopted declined rejected reverted proposed merged instead".split()
)
# One claim field (a statement, a quote) in the Markdown report is cut past this many
# characters, so a single long field cannot use up the comment.
MARKDOWN_FIELD_CHARS = 1500
# Anchors quoted per flagged claim in the Markdown report; a declined claim that is
# listed without being flagged carries its first.
MARKDOWN_ANCHORS = 2
# Uncovered files named in the text report before "…".
UNCOVERED_LISTED = 8
# GitHub rejects comments over 65,536 characters; stop well short, measured in UTF-8
# bytes so the bound holds whatever unit GitHub counts in, and say so.
MARKDOWN_MAX_BYTES = 60_000
# GitHub's pull-request files endpoint lists at most this many files.
GITHUB_FILES_CAP = 3000
# Claims listed in the Markdown report below the flagged ones, declined and current
# counted separately, before "and N more": a comment is read on a pull request, not
# searched, and `lore review` prints the full list.
MARKDOWN_DECLINED_LISTED = 10
MARKDOWN_CURRENT_LISTED = 10
# First line of every comment this module writes; how the next run finds its own.
COMMENT_MARKER = "<!-- crewlore-review -->"
# What must be in scope before a comment is written, most talkative first: `always`;
# `claims`, any claim covers a changed file; `declined`, a declined claim does;
# `flagged`, the change itself reads like declined work.
COMMENT_WHEN = ("always", "claims", "declined", "flagged")
PROJECT_URL = "https://github.com/srijansk/crewlore"


class ChangeError(RuntimeError):
    """The change could not be read (git or gh failed, or is not installed)."""


@dataclass
class Change:
    label: str
    title: str
    body: str
    files: list[str]
    # True when the change could only be read in part (a local base that is not
    # present), so the caller can say so instead of presenting a smaller review as whole.
    partial: bool = False


@dataclass
class Match:
    claim: Claim
    files: list[str]
    overlap: float = 0.0

    @property
    def flagged(self) -> bool:
        return self.claim.adoption == "not_adopted" and self.overlap >= REPROPOSAL_MIN_OVERLAP


@dataclass
class Report:
    change: Change
    matches: list[Match] = field(default_factory=list)
    uncovered: list[str] = field(default_factory=list)

    @property
    def flagged(self) -> list[Match]:
        return [m for m in self.matches if m.flagged]

    @property
    def declined(self) -> list[Match]:
        """Every match on declined work, flagged or not."""
        return [m for m in self.matches if m.claim.adoption == "not_adopted"]


# --- what a scope covers ------------------------------------------------------------


def _norm(path: str) -> str:
    """A path as the repository sees it: forward slashes, no leading `./` or `/`."""
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def scope_parts(scope: str) -> list[str]:
    """A scope is a path or area; the extractor sometimes writes several, comma-separated.
    The repository-wide scope `.` is left out: it covers every file and says nothing."""
    parts = []
    for raw in sanitize_line(scope).split(","):
        part = _norm(raw.strip().strip("`")).rstrip("/")
        if part and part != ".":
            parts.append(part)
    return parts


def _covered_by(parts: list[str], path: str) -> bool:
    file = _norm(path)
    return any(file == part or file.startswith(part + "/") for part in parts)


def scope_covers(scope: str, path: str) -> bool:
    """True when the file is the scope or sits under it."""
    return _covered_by(scope_parts(scope), path)


def _content_words(claim: Claim) -> set[str]:
    return _tokens(" ".join(filter(None, [claim.statement, claim.topic]))) - _TEMPLATE_WORDS


def _specific_words(claim: Claim) -> set[str]:
    """The words that name the declined approach itself: in the statement, but in neither
    the topic (the shared question) nor the action (the recommended alternative). A
    change that only names the subject, as the recommended alternative does too, shares
    none of them."""
    subject = _tokens(" ".join(filter(None, [claim.topic, claim.action])))
    return _tokens(claim.statement) - subject - _TEMPLATE_WORDS


def overlap(claim: Claim, text: str) -> float:
    """Share of the claim's content words (statement and topic, minus the extractor's
    template words) present in the change text; 0 when fewer than
    `REPROPOSAL_MIN_SHARED_WORDS` are shared, or when none of the shared words is
    specific to the declined approach."""
    words = _content_words(claim)
    present = _tokens(text)
    shared = words & present
    if not words or len(shared) < REPROPOSAL_MIN_SHARED_WORDS:
        return 0.0
    specific = _specific_words(claim)
    if specific and not (specific & present):
        return 0.0
    return len(shared) / len(words)


def review(claims: list[Claim], change: Change) -> Report:
    text = f"{change.title}\n{change.body}"
    matches: list[Match] = []
    covered: set[str] = set()
    for c in claims:
        if c.status != "active":
            continue
        parts = scope_parts(c.scope)
        files = [f for f in change.files if _covered_by(parts, f)]
        if not files:
            continue
        covered.update(files)
        matches.append(Match(c, files, overlap(c, text)))
    # Declined work first, flagged before unflagged, then authority, then id: stable.
    matches.sort(
        key=lambda m: (m.claim.adoption == "current", not m.flagged, -m.claim.authority, m.claim.id)
    )
    uncovered = [f for f in change.files if f not in covered]
    return Report(change, matches, uncovered)


# --- change sources -------------------------------------------------------------------


def _run(cmd: list[str], cwd: Path | None = None, stdin: str | None = None) -> str:
    # Bytes both ways: text mode would write a comment body's line ends as \r\n on
    # Windows, and GitHub stores what it is sent.
    try:
        proc = subprocess.run(
            cmd, capture_output=True, check=False, cwd=cwd,
            input=None if stdin is None else stdin.encode("utf-8"),
            stdin=subprocess.DEVNULL if stdin is None else None,
        )
    except FileNotFoundError as exc:
        raise ChangeError(f"{cmd[0]} is not installed") from exc
    out = proc.stdout.decode("utf-8", "replace").replace("\r\n", "\n")
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        detail = sanitize_line(err.strip() or out.strip())
        raise ChangeError(f"{' '.join(cmd[:3])} failed: {detail}")
    return out


def _paths(output: str) -> list[str]:
    """File paths from a NUL-separated git listing: spaces, quotes and non-ASCII intact."""
    return [p for p in output.split("\0") if p]


def default_base(repo: Path) -> str:
    """The ref the local change will merge into: origin's default branch as the
    remote-tracking ref (it exists whenever origin's HEAD is known; a local copy of
    that branch may not), else `main`."""
    try:
        ref = _run(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=repo)
    except ChangeError:
        return "main"
    return ref.strip() or "main"


def local_change(repo: Path, base: str | None = None) -> Change:
    """The current branch against its base, plus uncommitted edits: what is about to land.

    The text matched against claims is the commit messages since the merge base. When
    the base cannot be found locally, the working tree alone is reviewed and the label
    says so, so a smaller review is never mistaken for the whole one.
    """
    # Every git call runs from the repository root, so the paths it lists are what the
    # claims' scopes are measured against even when `--repo` names a subdirectory.
    repo = Path(_run(["git", "rev-parse", "--show-toplevel"], cwd=Path(repo)).strip())
    base = base or default_base(repo)
    try:
        branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo).strip()
    except ChangeError as exc:
        if "ambiguous argument" in str(exc) or "single revision" in str(exc):
            raise ChangeError(f"nothing to review: {repo} has no commits yet") from exc
        raise
    if branch == "HEAD":  # detached: name the commit rather than the word HEAD
        short = _run(["git", "rev-parse", "--short", "HEAD"], cwd=repo).strip()
        branch = f"detached HEAD at {short}"
    files: list[str] = []
    partial = False
    try:
        merge_base = _run(["git", "merge-base", base, "HEAD"], cwd=repo).strip()
    except ChangeError:
        label = f"working tree of {sanitize_line(branch)} (base {sanitize_line(base)} not found)"
        body, partial = "", True
    else:
        label = f"{sanitize_line(branch)} against {sanitize_line(base)}"
        if not branch.startswith("detached"):
            label = "branch " + label
        span = f"{merge_base}..HEAD"
        files += _paths(_run(["git", "diff", "--name-only", "--no-renames", "-z", span], cwd=repo))
        body = _run(["git", "log", "--format=%s%n%b", span], cwd=repo)
    files += _paths(_run(["git", "diff", "--name-only", "--no-renames", "-z", "HEAD"], cwd=repo))
    files += _paths(_run(["git", "ls-files", "-z", "--others", "--exclude-standard"], cwd=repo))
    return Change(
        label=label, title=branch, body=body, files=list(dict.fromkeys(files)), partial=partial
    )


def github_change(number: int, repo_slug: str | None = None, cwd: Path | None = None) -> Change:
    """A pull request's title, description and files, through the `gh` CLI, run in the
    repository being reviewed so the pull request resolves against it.

    The files come from the paginated pull-request files endpoint: `gh pr view --json
    files` stops at 100 files without saying so, and `gh pr diff --name-only` fails on
    large diffs and quotes non-ASCII names. Renamed files are listed under both names,
    as the local review does, so a claim about the old location still speaks.
    """
    where = ["--repo", repo_slug] if repo_slug else []
    fields = "title,body,baseRefName,headRefName,changedFiles"
    data = json.loads(_run(["gh", "pr", "view", str(number), "--json", fields, *where], cwd=cwd))
    slug = _slug(repo_slug, cwd)
    listing = _run(
        [
            "gh", "api", "--paginate", f"repos/{slug}/pulls/{number}/files",
            "--jq", ".[] | .filename, (.previous_filename // empty) | @json",
        ],
        cwd=cwd,
    )
    try:
        # One JSON string per line: a file name may hold any character, a line break
        # included, and only "\n" separates what jq prints.
        files = list(dict.fromkeys(json.loads(ln) for ln in listing.split("\n") if ln.strip()))
    except json.JSONDecodeError as exc:
        raise ChangeError("gh returned file names that could not be read") from exc
    expected = data.get("changedFiles")
    if isinstance(expected, int) and expected > GITHUB_FILES_CAP:
        raise ChangeError(
            f"the pull request changes {expected} files; GitHub lists at most "
            f"{GITHUB_FILES_CAP}, so it cannot be reviewed in full"
        )
    if isinstance(expected, int) and len(files) < expected:
        raise ChangeError(
            f"gh listed {len(files)} file(s) for a pull request that changes {expected}"
        )
    place = f" in {sanitize_line(repo_slug)}" if repo_slug else ""
    head, into = sanitize_line(data.get("headRefName")), sanitize_line(data.get("baseRefName"))
    return Change(
        label=f"pull request #{number}{place} ({head} into {into})",
        title=str(data.get("title") or ""),
        body=str(data.get("body") or ""),
        files=files,
    )


def post_comment(
    number: int, body: str, repo_slug: str | None = None, cwd: Path | None = None
) -> None:
    where = ["--repo", repo_slug] if repo_slug else []
    _run(["gh", "pr", "comment", str(number), "--body-file", "-", *where], cwd=cwd, stdin=body)


# One page of a pull request's comments with what is needed to tell which one this
# account wrote. `viewerDidAuthor` is GitHub's own answer; the login comparison covers
# an app token, where the viewer is `name[bot]` and the comment's author is the Bot
# `name` (a person may hold the login `name` too, hence the type check).
_OWN_COMMENT_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      comments(first: 100, after: $endCursor) {
        nodes { databaseId body viewerDidAuthor author { __typename login } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""
# One compact JSON object per page, so the pages `--paginate` prints back to back can
# be read a line at a time.
_OWN_COMMENT_JQ = (
    "{viewer: .data.viewer.login, comments: [.data.repository.pullRequest.comments.nodes[]"
    " | {id: .databaseId, body: .body, own: .viewerDidAuthor,"
    " kind: .author.__typename, login: .author.login}]}"
)
_BOT_SUFFIX = "[bot]"


def _slug(repo_slug: str | None, cwd: Path | None) -> str:
    if repo_slug:
        return repo_slug
    return _run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], cwd=cwd
    ).strip()


def _wrote(comment: dict, viewer: str) -> bool:
    if comment.get("own") is True:
        return True
    return (
        viewer.endswith(_BOT_SUFFIX)
        and comment.get("kind") == "Bot"
        and comment.get("login") == viewer[: -len(_BOT_SUFFIX)]
    )


def own_comments(number: int, slug: str, cwd: Path | None = None) -> list[tuple[int, str]]:
    """The id and body of every review comment this account already wrote on the pull
    request, oldest first. There is normally one; two runs that started together can
    each have posted. Someone else's comment that copies the marker is never taken:
    rewriting or removing it would be acting on their words."""
    owner, _, name = slug.partition("/")
    if not owner or not name:
        raise ChangeError(f"not an OWNER/REPO name: {sanitize_line(slug)}")
    pages = _run(
        [
            "gh", "api", "graphql", "--paginate",
            "-f", f"query={_OWN_COMMENT_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
            "-F", f"number={number}", "--jq", _OWN_COMMENT_JQ,
        ],
        cwd=cwd,
    )
    found: list[tuple[int, str]] = []
    # "\n" only: gh prints a page per line, and a comment body may hold other
    # characters that `splitlines` would break a page on.
    for line in pages.split("\n"):
        if not line.strip():
            continue
        try:
            page = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ChangeError("gh returned comments that could not be read") from exc
        viewer = str(page.get("viewer") or "")
        for comment in page.get("comments") or []:
            body = str(comment.get("body") or "")
            if body.startswith(COMMENT_MARKER) and _wrote(comment, viewer):
                found.append((int(comment["id"]), body))
    return sorted(found)


def own_comment(number: int, slug: str, cwd: Path | None = None) -> tuple[int, str] | None:
    """The first of `own_comments`, or None."""
    found = own_comments(number, slug, cwd)
    return found[0] if found else None


def _same_text(a: str, b: str) -> bool:
    """Whether two comment bodies say the same thing: GitHub stores a comment without
    its trailing newline, and with \r\n line ends when it was sent them."""
    return a.replace("\r\n", "\n").strip() == b.replace("\r\n", "\n").strip()


def edit_comment(comment_id: int, body: str, slug: str, cwd: Path | None = None) -> None:
    _run(
        [
            "gh", "api", "--method", "PATCH", f"repos/{slug}/issues/comments/{comment_id}",
            "-F", "body=@-", "--silent",
        ],
        cwd=cwd, stdin=body,
    )


def delete_comment(comment_id: int, slug: str, cwd: Path | None = None) -> None:
    _run(
        ["gh", "api", "--method", "DELETE", f"repos/{slug}/issues/comments/{comment_id}",
         "--silent"],
        cwd=cwd,
    )


def _keep_the_oldest(found: list[tuple[int, str]], slug: str, cwd: Path | None) -> None:
    """Remove every review comment of this account but the oldest. Runs that raced each
    see the same oldest comment, so they agree on which one stays; a comment another run
    already removed, or one that cannot be removed, is left for the next run."""
    for comment_id, _ in found[1:]:
        try:
            delete_comment(comment_id, slug, cwd)
        except ChangeError:
            continue


def worth_comment(report: Report, when: str) -> bool:
    """Whether the report clears the bar `when` sets (one of `COMMENT_WHEN`)."""
    if when == "always":
        return True
    if when == "claims":
        return bool(report.matches)
    if when == "declined":
        return bool(report.declined)
    if when == "flagged":
        return bool(report.flagged)
    raise ValueError(f"unknown --comment-when value: {when}")


def sync_comment(
    number: int, report: Report, when: str = "always",
    repo_slug: str | None = None, cwd: Path | None = None,
) -> str:
    """Bring the pull request's one review comment in line with the report.

    Returns what was done: `posted`, `updated`, `unchanged`, `cleared` (the report no
    longer clears the bar, so the earlier comment now says only that) or `none` (no
    comment existed and none was due).
    """
    slug = _slug(repo_slug, cwd)
    existing = own_comments(number, slug, cwd)
    due = worth_comment(report, when)
    if not existing:
        if not due:
            return "none"
        body = render_markdown(report)
        post_comment(number, body, slug, cwd)
        # Nothing can lock a pull request between the look and the post, so two runs
        # that started together may both have posted. Look again and keep the oldest:
        # whichever run posted second sees both. When this run still sees both, the one
        # kept may be the other run's, so it is brought to this report. (If the other run
        # already removed this run's comment, its report stands until the next run.)
        try:
            found = own_comments(number, slug, cwd)
            _keep_the_oldest(found, slug, cwd)
            if len(found) > 1 and not _same_text(found[0][1], body):
                edit_comment(found[0][0], body, slug, cwd)
        except ChangeError:
            pass  # the comment is posted; the next run tidies up
        return "posted"
    _keep_the_oldest(existing, slug, cwd)
    comment_id, current = existing[0]
    body = render_markdown(report, brief=not due)
    if _same_text(current, body):
        return "unchanged"
    edit_comment(comment_id, body, slug, cwd)
    return "updated" if due else "cleared"


# --- rendering ----------------------------------------------------------------------------


def _names(files: list[str]) -> str:
    """File names for a terminal: git hands them over raw, so they are cleaned here."""
    return ", ".join(sanitize_line(f) for f in files)


def _line(m: Match) -> str:
    c = m.claim
    return f"[{claim_label(c)}] ({sanitize_line(c.scope)}) {sanitize_line(c.statement)}  [{c.id}]"


def render_text(report: Report) -> str:
    lines = [
        f"review: {report.change.label}",
        f"files: {len(report.change.files)}, claims in scope: {len(report.matches)}",
    ]
    for m in report.flagged:
        lines.append("")
        share = f"{m.overlap:.0%} overlap"
        lines.append(f"!! declined before, and this change reads like it ({share}):")
        lines.append("   " + _line(m))
        if m.claim.action:
            lines.append(f"   -> instead: {sanitize_line(m.claim.action)}")
        lines.append(f"   files: {_names(m.files)}")
    others = [m for m in report.matches if not m.flagged]
    if others:
        lines.append("")
        for m in others:
            lines.append(_line(m))
            if m.claim.action:
                verb = "" if m.claim.adoption == "current" else "instead: "
                lines.append(f"    -> {verb}{sanitize_line(m.claim.action)}")
            lines.append(f"    files: {_names(m.files)}")
    if report.uncovered:
        lines.append("")
        shown = _names(report.uncovered[:UNCOVERED_LISTED])
        more = " …" if len(report.uncovered) > UNCOVERED_LISTED else ""
        lines.append(f"no claims cover {len(report.uncovered)} of the files: {shown}{more}")
    return "\n".join(lines)


def code(text: object) -> str:
    """Model-written text as a Markdown code span: never a mention, a link or markup.

    The report never puts a code span in a table: GitHub splits table cells on `|`
    before it reads inline code, so a `|` in a claim would end the span.
    """
    cleaned = sanitize_line(text).replace("`", "'")
    if len(cleaned) > MARKDOWN_FIELD_CHARS:
        cleaned = cleaned[:MARKDOWN_FIELD_CHARS].rstrip() + " [...]"
    return f"`{cleaned}`" if cleaned else "`(empty)`"


def _headline(report: Report) -> str:
    flagged, declined = len(report.flagged), len(report.declined)
    if flagged:
        return (
            f"**This change reads like {_count(flagged, 'approach', 'approaches')} the team "
            "tried and declined.** The quoted source is below; read it before merging."
        )
    if declined:
        return (
            f"The team tried and declined {_count(declined, 'thing')} in the files this "
            "change touches."
        )
    if report.matches:
        return (
            f"{_count(len(report.matches), 'claim')} from the team's knowledge "
            f"{'covers' if len(report.matches) == 1 else 'cover'} the files this change "
            "touches. None of it is declined work."
        )
    return "Nothing in the team's knowledge covers the files this change touches."


def _count(n: int, noun: str, plural: str | None = None) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {plural or noun + 's'}"


def _quoted(a) -> str:
    """An anchor as `where (who): "what was said"`, each part a code span."""
    who = anchor_attribution(a)
    by = f" ({code(who)})" if who else ""
    return f"{code(a.ref)}{by}: {code(a.quote)}"


def _listed(matches: list[Match], cap: int) -> list[str]:
    """Claims as list items. Declined work also says what to do instead and quotes its
    source: the quote is what lets a reviewer check the claim without leaving the page."""
    lines = []
    for m in matches[:cap]:
        lines.append(
            f"- {code(claim_label(m.claim))} {code(m.claim.scope)}: {code(m.claim.statement)}"
        )
        if m.claim.adoption == "current":
            continue
        if m.claim.action:
            lines.append(f"  - instead: {code(m.claim.action)}")
        if m.claim.anchors:
            lines.append(f"  - source: {_quoted(m.claim.anchors[0])}")
    if len(matches) > cap:
        lines.append(f"- and {len(matches) - cap} more; `lore review` prints every one.")
    return lines


_FOOTER = (
    "<sub>From this repository's `.lore/`. Claims are evidence, not verdicts. "
    f"Posted by [crewlore]({PROJECT_URL}).</sub>"
)


_BRIEF = (
    "Nothing to raise on this change as it stands. The report that was here earlier "
    "is out of date."
)
_CUT = "<sub>Report cut here; `lore review` locally prints it in full.</sub>"


def render_markdown(report: Report, *, brief: bool = False) -> str:
    """The report as a pull-request comment. `brief` says only that there is nothing to
    raise: what an earlier comment is rewritten to once the change no longer calls for
    one."""
    lines = [COMMENT_MARKER, "### crewlore review", "", _BRIEF if brief else _headline(report)]
    flagged = [] if brief else report.flagged
    for m in flagged:
        # A blank quoted line between the parts: a job summary joins adjacent lines
        # into one paragraph, where a comment would break them.
        parts = [f"**Declined before.** {code(m.claim.statement)}"]
        if m.claim.action:
            parts.append(f"**Instead:** {code(m.claim.action)}")
        parts += [_quoted(a) for a in m.claim.anchors[:MARKDOWN_ANCHORS]]
        lines.append("")
        lines.append("\n>\n".join(f"> {part}" for part in parts))
    declined = [] if brief else [m for m in report.declined if not m.flagged]
    if declined:
        lines.append("")
        also = "Also declined" if flagged else "Declined"
        lines.append(f"**{also} in these files**")
        lines.append("")
        lines += _listed(declined, MARKDOWN_DECLINED_LISTED)
    current = [] if brief else [m for m in report.matches if m.claim.adoption == "current"]
    if current:
        extra = " also" if flagged or declined else ""
        verb = "covers" if len(current) == 1 else "cover"
        lines.append("")
        lines.append(
            f"<details><summary>{_count(len(current), 'current claim')}{extra} {verb} "
            "these files</summary>"
        )
        lines.append("")
        lines += _listed(current, MARKDOWN_CURRENT_LISTED)
        lines.append("")
        lines.append("</details>")
    lines.append("")
    lines.append(_FOOTER)
    text = "\n".join(lines)
    if len(text.encode("utf-8")) > MARKDOWN_MAX_BYTES:
        cut = text.encode("utf-8")[:MARKDOWN_MAX_BYTES].decode("utf-8", "ignore")
        cut = cut.rsplit("\n", 1)[0]
        # A cut inside the folded list would leave it open and fold the notice away.
        rows = cut.split("\n")  # the report's own tags sit at the start of a line
        opened = sum(row.startswith("<details>") for row in rows)
        closing = "\n\n</details>" if opened > rows.count("</details>") else ""
        text = f"{cut}{closing}\n\n{_CUT}"
    return text


def _entry(m: Match) -> dict:
    return {**claim_to_dict(m.claim), "overlap": round(m.overlap, 3), "files": m.files}


def to_json(report: Report) -> dict:
    return {
        "change": {
            "label": report.change.label,
            "title": sanitize_line(report.change.title),
            "files": report.change.files,
            "partial": report.change.partial,
        },
        "counts": {
            "claims": len(report.matches),
            "declined": len(report.declined),
            "flagged": len(report.flagged),
        },
        "flagged": [_entry(m) for m in report.flagged],
        "claims": [_entry(m) for m in report.matches if not m.flagged],
        "uncovered_files": report.uncovered,
    }

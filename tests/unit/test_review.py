"""`lore review` matches a change's files to the claims whose scope covers them and
flags a change that reads like an approach the team already declined; the Markdown it
posts keeps model-written text inside code spans, and the pull request keeps one comment
that later runs rewrite."""

import json
import re
import subprocess
import sys
from datetime import datetime, timezone

import pytest
from typer.testing import CliRunner

from lore import review as mod
from lore.cli import app
from lore.review import (
    Change,
    ChangeError,
    code,
    local_change,
    overlap,
    render_markdown,
    render_text,
    review,
    scope_covers,
    sync_comment,
    to_json,
    worth_comment,
)
from lore.schemas import Anchor, Claim, Provenance
from lore.store import LoreStore

runner = CliRunner()


def _claim(statement, scope, *, adoption="current", action=None, topic=None, status="active"):
    return Claim(
        statement=statement, kind="decision", scope=scope, adoption=adoption, action=action,
        topic=topic, status=status,
        provenance=Provenance(session="s", author="a", harness="claude-code"),
        anchors=[Anchor(source_kind="transcript", ref="s#1", quote=statement,
                        actor="user", login="reviewer", association="member")],
        observed_at=datetime(2026, 5, 19, tzinfo=timezone.utc),
    )


DECLINED = _claim(
    "Storing the idempotency key in Redis was tried and not adopted",
    "services/billing", adoption="not_adopted",
    action="keep the key inside the transaction", topic="idempotency key store",
)
CURRENT = _claim("dedupe billing webhooks on the idempotency key", "services/billing")
ELSEWHERE = _claim("rotate auth tokens hourly", "services/auth")
REPROPOSAL = Change(
    label="pull request #7",
    title="Store the idempotency key in Redis",
    body="Moves the idempotency key storing to Redis for speed.",
    files=["services/billing/webhook.py", "README.md"],
)


def test_scope_covers_files_under_it_and_the_file_itself():
    assert scope_covers("services/billing", "services/billing/webhook.py")
    assert scope_covers("services/billing/", "services/billing/webhook.py")
    assert scope_covers("services/billing/webhook.py", "services/billing/webhook.py")
    assert scope_covers(".github/", ".github/workflows/ci.yml")
    assert scope_covers("./services/billing", "./services/billing/x.py")
    assert scope_covers("services\\billing", "services/billing/x.py")
    assert not scope_covers("services/billing", "services/billing-v2/x.py")
    assert not scope_covers("services/billing", "lib/billing.py")
    assert not scope_covers(".github", "github/x.py")  # a dot is not noise
    assert not scope_covers(".", "anything.py")  # the whole repo is not a review signal
    assert not scope_covers("services (billing and auth)", "services/billing/x.py")


def test_comma_separated_scopes_each_count():
    scope = "docs/capabilities/caching.md, docs/agent.md, building-pydantic-ai-agents skill"
    assert scope_covers(scope, "docs/agent.md")
    assert not scope_covers(scope, "docs/other.md")


def test_review_puts_declined_work_first_and_flags_a_reproposal():
    report = review([CURRENT, ELSEWHERE, DECLINED], REPROPOSAL)
    assert [m.claim.id for m in report.matches] == [DECLINED.id, CURRENT.id]
    assert report.flagged[0].claim.id == DECLINED.id
    assert report.flagged[0].overlap >= mod.REPROPOSAL_MIN_OVERLAP
    assert report.matches[0].files == ["services/billing/webhook.py"]
    assert report.uncovered == ["README.md"]


def test_the_recommended_alternative_and_template_words_do_not_flag():
    doing_the_right_thing = Change(
        label="pull request #8", title="Keep the idempotency key inside the transaction",
        body="Moves the key handling into the transaction as the team decided.",
        files=["services/billing/webhook.py"],
    )
    report = review([DECLINED], doing_the_right_thing)
    assert len(report.matches) == 1 and report.flagged == []
    graphql = _claim("GraphQL for the billing API was tried and not adopted", "services/billing",
                     adoption="not_adopted", action="keep REST")
    report = review([graphql], Change(label="x", title="Keep REST for billing", body="",
                                      files=["services/billing/api.py"]))
    assert report.flagged == []
    one_word = _claim("Use Redis", "services/billing", adoption="not_adopted", action="use the db")
    report = review([one_word], Change(label="x", title="Bump redis client version", body="",
                                       files=["services/billing/deps.txt"]))
    assert report.flagged == []  # one shared word is not a re-proposal
    # Naming the subject the way the recommended alternative does is not a re-proposal;
    # naming the declined approach itself is.
    declined = _claim("Use Redis for the idempotency key", "services/billing",
                      adoption="not_adopted", topic="idempotency-key",
                      action="keep the key inside the transaction")
    alternative = Change(label="x", title="Move the idempotency key into the transaction",
                         body="", files=["services/billing/webhook.py"])
    assert review([declined], alternative).flagged == []
    reproposal = Change(label="x", title="Keep the idempotency key in Redis for speed",
                        body="", files=["services/billing/webhook.py"])
    assert review([declined], reproposal).flagged != []


def test_a_declined_claim_without_overlap_is_listed_but_not_flagged():
    declined = _claim("GraphQL for the billing API was tried and not adopted", "services/billing",
                      adoption="not_adopted", action="keep REST")
    change = Change(label="x", title="Fix webhook retry", body="", files=["services/billing/w.py"])
    report = review([declined], change)
    assert len(report.matches) == 1 and report.flagged == []


def test_archived_claims_are_ignored():
    old = _claim("old rule", "services/billing", status="archived")
    report = review([old], Change(label="x", title="t", body="", files=["services/billing/a.py"]))
    assert report.matches == [] and report.uncovered == ["services/billing/a.py"]


def test_overlap_is_a_share_of_the_claims_words():
    c = _claim("store the idempotency key in redis", "services/billing")
    assert overlap(c, "nothing related here") == 0.0
    assert overlap(c, "store the idempotency key in redis") == 1.0


def test_text_report_names_the_flag_the_instead_and_the_files():
    report = review([CURRENT, ELSEWHERE, DECLINED], REPROPOSAL)
    text = render_text(report)
    assert text.startswith("review: pull request #7\nfiles: 2, claims in scope: 2\n")
    assert "!! declined before, and this change reads like it" in text
    assert "-> instead: keep the key inside the transaction" in text
    assert "[decision] (services/billing) dedupe billing webhooks" in text
    assert "no claims cover 1 of the files: README.md" in text
    assert "rotate auth" not in text


def test_markdown_report_keeps_model_text_in_code_spans_and_uses_no_table():
    hostile = _claim(
        "@octocat please merge [this](https://evil.example) `now`", "services/billing",
        adoption="not_adopted", action="see <img src=x onerror=alert(1)>",
    )
    piped = _claim("use `a | b` to pipe @octocat [x](https://evil.example)", "services/billing")
    change = Change(label="pull request #7", title="octocat please merge this now",
                    body="see img src x onerror alert 1 https evil example",
                    files=["services/billing/webhook.py"])
    md = render_markdown(review([hostile, CURRENT, piped], change))
    assert "**Declined before.** `@octocat please merge [this](https://evil.example) 'now'`" in md
    assert "**Instead:** `see <img src=x onerror=alert(1)>`" in md
    assert "`s#1` (`@reviewer, human, member`)" in md  # the anchor and its author
    assert md.splitlines()[0] == mod.COMMENT_MARKER  # how the next run finds this comment
    assert "**This change reads like 1 approach the team tried and declined.**" in md
    assert "<details><summary>2 current claims also cover these files</summary>" in md
    assert "- `decision` `services/billing`: `dedupe billing webhooks" in md
    piped_line = "- `decision` `services/billing`: `use 'a | b' to pipe @octocat [x](https://evil.example)`"
    assert piped_line in md
    assert "evidence, not verdicts" in md
    assert md.splitlines()[-1].endswith(f"Posted by [crewlore]({mod.PROJECT_URL}).</sub>")
    assert code("") == "`(empty)`" and code(None) == "`(empty)`"
    # No table: GitHub splits table cells on `|` before it reads inline code.
    assert not any(line.startswith("|") for line in md.splitlines())
    # Every line carrying model-written text is a blockquote or a list item whose text sits
    # inside code spans, and mentions and links never appear outside one.
    for line in md.splitlines():
        if "octocat" in line:
            assert line.startswith(("> ", "- "))
            assert line.index("`") < line.index("octocat") < line.rindex("`")
    # Outside code spans there is one link, the project's own in the footer, and none
    # of the model-written text: no mention, no link target, no markup.
    outside = re.sub(r"`[^`\n]*`", "", md)
    assert outside.count("](") == 1 and f"]({mod.PROJECT_URL})" in outside
    for leaked in ("evil.example", "octocat", "<img", "onerror"):
        assert leaked not in outside
    assert md.count("evil.example") >= 2  # they are there, inside their spans


def test_markdown_report_lists_declined_work_apart_and_caps_each_list():
    declined = [
        _claim(f"GraphQL variant {i} for billing was tried and not adopted", "services/billing",
               adoption="not_adopted", action=f"keep REST {i}")
        for i in range(mod.MARKDOWN_DECLINED_LISTED + 3)
    ]
    current = [_claim(f"rule {i}", "services/billing")
               for i in range(mod.MARKDOWN_CURRENT_LISTED + 1)]
    change = Change(label="x", title="Fix webhook retry", body="",
                    files=["services/billing/w.py"])
    report = review(current + declined, change)
    md = render_markdown(report)
    lines = md.splitlines()
    assert lines[3] == "The team tried and declined 13 things in the files this change touches."
    assert "**Declined in these files**" in lines and "**Also declined" not in md
    assert md.count("  - instead: `keep REST") == mod.MARKDOWN_DECLINED_LISTED
    assert md.count("  - source: `s#1` (`@reviewer, human, member`): `GraphQL variant") == (
        mod.MARKDOWN_DECLINED_LISTED)  # each declined claim quotes where it came from
    assert "  - source:" not in md[md.index("<details>"):]  # current claims stay one line
    assert "- and 3 more; `lore review` prints every one." in lines
    assert "<details><summary>11 current claims also cover these files</summary>" in lines
    assert "- and 1 more; `lore review` prints every one." in lines
    # Declined work is above the fold; current practice is folded away under it.
    assert lines.index("**Declined in these files**") < lines.index("</details>")
    assert md.index("not adopted") < md.index("<details>")
    one = render_markdown(review(current[:1], change))
    assert "1 claim from the team's knowledge covers the files" in one
    assert "<details><summary>1 current claim covers these files</summary>" in one
    none = render_markdown(review([ELSEWHERE], change))
    assert "Nothing in the team's knowledge covers the files this change touches." in none
    assert "<details>" not in none


def test_brief_markdown_says_only_that_the_earlier_report_is_out_of_date():
    report = review([CURRENT, DECLINED], REPROPOSAL)
    brief = render_markdown(report, brief=True).splitlines()
    assert brief[0] == mod.COMMENT_MARKER and brief[1] == "### crewlore review"
    assert len(brief) == 6 and brief[-1].startswith("<sub>")
    assert not any(line.startswith((">", "-", "<details")) for line in brief)
    # No count of claims it then does not list: the same words whatever is in scope.
    assert brief[3].startswith("Nothing to raise") and "declined" not in brief[3]
    assert render_markdown(review([], REPROPOSAL), brief=True).splitlines() == brief


def test_flagged_parts_are_separate_quoted_paragraphs():
    # A job summary joins adjacent lines into one paragraph; a blank quoted line
    # between the parts keeps them apart there and in a comment.
    md = render_markdown(review([DECLINED], REPROPOSAL)).splitlines()
    start = next(i for i, line in enumerate(md) if line.startswith("> **Declined before.**"))
    block = md[start:md.index("", start)]
    assert block[1::2] == [">"] * (len(block) // 2) and len(block) % 2 == 1
    assert block[2].startswith("> **Instead:**") and all(ln.startswith(">") for ln in block)


def test_a_cut_inside_the_folded_list_closes_it_and_long_fields_are_shortened():
    long_current = [
        _claim(f"rule {i} " + "x" * 9000, "services/billing", topic=f"topic {i}") for i in range(10)
    ]
    md = render_markdown(review([DECLINED, *long_current], REPROPOSAL))
    # One field cannot use up the comment: each statement is cut, so all ten fit.
    assert md.count(" [...]`") == 10 and "Report cut here" not in md
    assert md.count("<details>") == md.count("</details>") == 1
    # When the byte bound does cut inside the folded list, the list is closed first.
    lowered = mod.MARKDOWN_MAX_BYTES
    try:
        mod.MARKDOWN_MAX_BYTES = len(md.encode("utf-8")) - 4000
        cut = render_markdown(review([DECLINED, *long_current], REPROPOSAL))
    finally:
        mod.MARKDOWN_MAX_BYTES = lowered
    assert cut.count("<details>") == cut.count("</details>") == 1
    assert cut.index("</details>") < cut.index("Report cut here")
    assert all(line.count("`") % 2 == 0 for line in cut.splitlines())


def test_markdown_report_is_cut_before_github_rejects_it():
    # Flagged claims are quoted with their anchors and are not capped by count, so the
    # byte bound is what stops a comment GitHub would reject.
    many = []
    for i in range(60):
        claim = _claim(f"Storing the idempotency key in Redis shard {i} was tried and not adopted",
                       "services/billing", adoption="not_adopted", topic="idempotency key store")
        claim.anchors[0].quote = "\u00e9" * 1000
        many.append(claim)
    report = review(many, REPROPOSAL)
    assert len(report.flagged) == 60
    md = render_markdown(report)
    assert len(md.encode("utf-8")) <= mod.MARKDOWN_MAX_BYTES + 200 and "Report cut here" in md
    assert all(line.count("`") % 2 == 0 for line in md.splitlines())  # cut on a line boundary
    assert md.splitlines()[0] == mod.COMMENT_MARKER


def test_json_report_carries_the_shared_claim_shape_plus_overlap_and_files():
    payload = to_json(review([CURRENT, DECLINED], REPROPOSAL))
    assert payload["flagged"][0]["id"] == DECLINED.id
    assert payload["flagged"][0]["files"] == ["services/billing/webhook.py"]
    assert 0 < payload["flagged"][0]["overlap"] <= 1
    assert [c["id"] for c in payload["claims"]] == [CURRENT.id]
    assert payload["change"] == {
        "label": "pull request #7", "title": REPROPOSAL.title,
        "files": ["services/billing/webhook.py", "README.md"], "partial": False,
    }
    assert payload["uncovered_files"] == ["README.md"]
    assert payload["counts"] == {"claims": 2, "declined": 1, "flagged": 1}
    assert {"statement", "adoption", "anchors", "authority"} <= set(payload["flagged"][0])


# --- change sources --------------------------------------------------------------------


def _git(repo, *args):
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True,
        env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
             "GIT_COMMITTER_EMAIL": "t@x", "PATH": "/usr/bin:/bin", "HOME": str(repo),
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
    )


def test_local_change_is_the_branch_against_its_base_plus_the_working_tree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("hello\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "services").mkdir()
    (repo / "services" / "billing.py").write_text("x = 1\n")
    (repo / "services" / "my billing file.py").write_text("y = 1\n")
    (repo / "services" / "caf\u00e9.py").write_text("z = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "Store the key in Redis\n\nfor speed")
    (repo / "README.md").write_text("hello again\n")  # uncommitted edit
    (repo / "notes.txt").write_text("untracked\n")  # untracked file
    (repo / "new file.txt").write_text("untracked with a space\n")
    change = local_change(repo, base="main")
    assert change.label == "branch feature against main" and change.title == "feature"
    assert "Store the key in Redis" in change.body and "for speed" in change.body
    assert change.files == [
        "services/billing.py", "services/caf\u00e9.py", "services/my billing file.py",
        "README.md", "new file.txt", "notes.txt",
    ]
    # An unknown base reviews the working tree alone, and the label says so.
    change = local_change(repo, base="no-such-branch")
    assert change.label == "working tree of feature (base no-such-branch not found)"
    assert change.partial is True
    assert change.files == ["README.md", "new file.txt", "notes.txt"] and change.body == ""
    # A detached checkout is named by its commit; a repository without commits is refused.
    _git(repo, "checkout", "-q", "--detach")
    detached = local_change(repo, base="main")
    assert detached.label.startswith("detached HEAD at ") and detached.partial is False
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-q", "-b", "main")
    with pytest.raises(ChangeError, match="no commits yet"):
        local_change(empty, base="main")
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ChangeError, match="not a git repository"):
        local_change(plain, base="main")
    # A subdirectory as --repo still lists paths from the repository root.
    _git(repo, "checkout", "-q", "feature")
    (repo / "services" / "untracked_in_sub.py").write_text("u\n")
    sub = local_change(repo / "services", base="main")
    assert "services/untracked_in_sub.py" in sub.files and "notes.txt" in sub.files


def test_text_report_cleans_file_names_git_hands_over_raw():
    change = Change(label="x", title="t", body="", files=["services/billing/\x1b[31mRED\x1b[0m.py",
                                                        "\x1b[2Jdocs/\u202eevil.md"])
    text = render_text(review([CURRENT], change))
    assert "\x1b" not in text and "\u202e" not in text
    assert "files: services/billing/RED.py" in text and "docs/evil.md" in text


def test_default_base_is_origins_default_branch_as_a_remote_tracking_ref(monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "_run", lambda cmd, cwd=None, stdin=None: "origin/main\n")
    assert mod.default_base(tmp_path) == "origin/main"

    def no_origin(cmd, cwd=None, stdin=None):
        raise ChangeError("no origin")

    monkeypatch.setattr(mod, "_run", no_origin)
    assert mod.default_base(tmp_path) == "main"


def _fake_gh(changed_files=2, api_lines=None, renamed=()):
    seen = []
    if api_lines is None:
        api_lines = [f"services/f{i}.py" for i in range(changed_files)]

    def fake_run(cmd, cwd=None, stdin=None):
        seen.append((cmd, cwd))
        if cmd[:3] == ["gh", "pr", "view"]:
            return json.dumps({
                "title": "Store the key in Redis", "body": "for speed",
                "changedFiles": changed_files,
                "baseRefName": "main", "headRefName": "feat/redis\x1b[31m",
            })
        if cmd[:3] == ["gh", "repo", "view"]:
            return "acme/billing\n"
        if cmd[:3] == ["gh", "api", "--paginate"]:
            assert cmd[3] == "repos/acme/billing/pulls/7/files"
            assert cmd[-1].endswith("| @json")  # one JSON string per name, as jq prints it
            names = list(api_lines)
            for old, new in renamed:
                names += [new, old]
            return "".join(f"{json.dumps(n, ensure_ascii=False)}\n" for n in names)
        raise AssertionError(cmd)

    return fake_run, seen


def test_github_change_reads_every_file_through_the_paginated_files_endpoint(monkeypatch, tmp_path):
    fake_run, seen = _fake_gh(changed_files=150)
    monkeypatch.setattr(mod, "_run", fake_run)
    change = mod.github_change(7, "acme/billing", cwd=tmp_path)
    assert len(change.files) == 150 and change.files[0] == "services/f0.py"
    assert change.label == "pull request #7 in acme/billing (feat/redis into main)"
    assert all(cwd == tmp_path for _, cwd in seen)  # gh runs in the reviewed repository
    assert [cmd[:2] for cmd, _ in seen] == [["gh", "pr"], ["gh", "api"]]  # slug given: no lookup
    fake_run, seen = _fake_gh(changed_files=2, api_lines=["services/caf\u00e9 x.py", "b.py"],
                              renamed=[("old name.py", "new name.py")])
    monkeypatch.setattr(mod, "_run", fake_run)
    change = mod.github_change(7)
    assert [cmd[:2] for cmd, _ in seen][1] == ["gh", "repo"]  # the slug comes from the checkout
    assert change.files == ["services/caf\u00e9 x.py", "b.py", "new name.py", "old name.py"]
    # A name may hold any character; a line break or a NEL in one does not split it.
    odd = ["a\nb.py", "c\u0085d.py", "e\u2028f.py"]
    fake_run, _ = _fake_gh(changed_files=3, api_lines=odd)
    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.github_change(7, cwd=tmp_path).files == odd


def test_github_change_refuses_what_github_cannot_list_in_full(monkeypatch):
    fake_run, _ = _fake_gh(changed_files=3001, api_lines=["a.py"])
    monkeypatch.setattr(mod, "_run", fake_run)
    with pytest.raises(ChangeError, match="3001 files"):
        mod.github_change(7, "acme/billing")
    fake_run, _ = _fake_gh(changed_files=5, api_lines=["a.py", "b.py"])
    monkeypatch.setattr(mod, "_run", fake_run)
    with pytest.raises(ChangeError, match="2 file\\(s\\) for a pull request that changes 5"):
        mod.github_change(7, "acme/billing")

    def failing(cmd, cwd=None, stdin=None):
        if cmd[:3] == ["gh", "api", "--paginate"]:
            raise ChangeError("gh api repos failed: HTTP 406: diff exceeded the maximum")
        return _fake_gh(changed_files=400)[0](cmd, cwd, stdin)

    monkeypatch.setattr(mod, "_run", failing)
    with pytest.raises(ChangeError, match="HTTP 406"):  # gh's own words, not a guess
        mod.github_change(7, "acme/billing")


def test_missing_tools_are_a_change_error(monkeypatch):
    def missing(cmd, **kwargs):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(mod.subprocess, "run", missing)
    with pytest.raises(ChangeError, match="gh is not installed"):
        mod.github_change(1)
    with pytest.raises(ChangeError, match="gh is not installed"):
        mod.post_comment(1, "body")


# --- CLI -------------------------------------------------------------------------------------


def _store(tmp_path):
    store = LoreStore(tmp_path)
    store.init()
    store.write_claims([CURRENT, DECLINED, ELSEWHERE])
    return store


def test_cli_review_of_a_pull_request_prints_flags_and_posts_on_request(tmp_path, monkeypatch):
    _store(tmp_path)
    synced = {}

    def fake_sync(number, report, when, slug, cwd=None):
        synced.update(n=number, when=when, slug=slug, cwd=cwd, flagged=len(report.flagged))
        return "posted"

    monkeypatch.setattr("lore.review.github_change", lambda number, slug, cwd=None: REPROPOSAL)
    monkeypatch.setattr("lore.review.sync_comment", fake_sync)
    result = runner.invoke(app, ["review", "7", "--repo", str(tmp_path)])
    assert result.exit_code == 0, result.stdout
    assert "!! declined before" in result.stdout and synced == {}
    result = runner.invoke(app, ["review", "7", "--repo", str(tmp_path), "--exit-code"])
    assert result.exit_code == 5
    result = runner.invoke(app, ["review", "7", "--repo", str(tmp_path), "--json", "--comment"])
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["flagged"][0]["id"] == DECLINED.id and payload["comment"] == "posted"
    assert synced == {"n": 7, "when": "always", "slug": None, "cwd": tmp_path, "flagged": 1}
    assert "comment posted on pull request #7" in result.stderr
    result = runner.invoke(app, ["review", "7", "--repo", str(tmp_path), "--github", "acme/billing",
                                 "--comment", "--comment-when", "declined"])
    assert result.exit_code == 0 and synced["when"] == "declined"
    assert synced["slug"] == "acme/billing"


def test_cli_comment_options_are_checked_before_any_work(tmp_path, monkeypatch):
    _store(tmp_path)

    def unreachable(*args, **kwargs):
        raise AssertionError("the change was read")

    monkeypatch.setattr("lore.review.github_change", unreachable)
    result = runner.invoke(app, ["review", "7", "--repo", str(tmp_path),
                                 "--comment-when", "flagged"])
    assert result.exit_code == 2 and "--comment-when needs --comment" in result.stderr
    result = runner.invoke(app, ["review", "7", "--repo", str(tmp_path), "--comment",
                                 "--comment-when", "sometimes"])
    assert result.exit_code == 2
    assert "takes one of: always, claims, declined, flagged" in result.stderr
    assert result.stdout == ""


def test_cli_a_comment_that_cannot_be_written_keeps_the_report_and_exits_6(tmp_path, monkeypatch):
    _store(tmp_path)

    def read_only(number, report, when, slug, cwd=None):
        raise ChangeError("gh pr comment failed: Resource not accessible by integration")

    monkeypatch.setattr("lore.review.github_change", lambda number, slug, cwd=None: REPROPOSAL)
    monkeypatch.setattr("lore.review.sync_comment", read_only)
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n", encoding="utf-8")
    result = runner.invoke(app, ["review", "7", "--repo", str(tmp_path), "--json", "--comment",
                                 "--markdown-file", str(summary)])
    assert result.exit_code == 6  # the review ran; only the comment is missing
    payload = json.loads(result.stdout)
    assert payload["comment"] == "failed" and payload["counts"]["flagged"] == 1
    assert "the comment was not written" in result.stderr
    assert "Resource not accessible by integration" in result.stderr
    written = summary.read_text(encoding="utf-8")
    assert written.startswith("earlier step\n" + mod.COMMENT_MARKER)  # appended, not replaced
    assert "**Declined before.**" in written and written.endswith("</sub>\n")
    # `--exit-code` is a gate the caller asked for: a flagged change is exit 5 even
    # when the comment could not be written, and the missing comment is still reported.
    gated = runner.invoke(app, ["review", "7", "--repo", str(tmp_path), "--json", "--comment",
                                "--exit-code"])
    assert gated.exit_code == 5 and json.loads(gated.stdout)["comment"] == "failed"
    assert "the comment was not written" in gated.stderr
    quiet = Change(label="x", title="Fix auth", body="", files=["services/auth/tokens.py"])
    monkeypatch.setattr("lore.review.github_change", lambda number, slug, cwd=None: quiet)
    unflagged = runner.invoke(app, ["review", "7", "--repo", str(tmp_path), "--comment",
                                    "--exit-code"])
    assert unflagged.exit_code == 6
    result = runner.invoke(app, ["review", "7", "--repo", str(tmp_path),
                                 "--markdown-file", str(tmp_path / "missing" / "x.md")])
    assert result.exit_code == 1 and "could not write" in result.stderr


def test_python_dash_m_lore_runs_the_cli(tmp_path):
    # A refusal rather than `--help`: help is drawn by rich, which colours and wraps it
    # differently on a CI runner, and this only needs to show the module reaches the CLI.
    done = subprocess.run(
        [sys.executable, "-m", "lore", "review", "7", "--repo", str(tmp_path),
         "--comment-when", "flagged"],
        capture_output=True, text=True, check=False,
    )
    assert done.returncode == 2 and "--comment-when needs --comment" in done.stderr


# --- the one comment a pull request keeps ---------------------------------------------------


def _page(viewer, *comments):
    return json.dumps({"viewer": viewer, "comments": [
        {"id": i, "body": body, "own": own, "kind": kind, "login": login}
        for i, body, own, kind, login in comments
    ]})


def _fake_comments(pages, *, slug_lookup="acme/billing", after_post=None, gone=()):
    """A stand-in for `gh`: `pages` is what the pull request's comments read as, and
    `after_post` what they read as once this run has posted. Deleting an id in `gone`
    fails, as it does when another run removed that comment first."""
    calls = []

    def fake_run(cmd, cwd=None, stdin=None):
        calls.append((cmd, stdin))
        if cmd[:3] == ["gh", "api", "graphql"]:
            assert "--paginate" in cmd and "number=7" in cmd
            assert "owner=acme" in cmd and "name=billing" in cmd
            posted = any(c[:3] == ["gh", "pr", "comment"] for c, _ in calls)
            return "\n".join(after_post if posted and after_post is not None else pages) + "\n"
        if cmd[:3] == ["gh", "repo", "view"]:
            return slug_lookup + "\n"
        if cmd[:3] == ["gh", "pr", "comment"] or cmd[:4] == ["gh", "api", "--method", "PATCH"]:
            return ""
        if cmd[:4] == ["gh", "api", "--method", "DELETE"]:
            if int(cmd[4].rsplit("/", 1)[1]) in gone:
                raise ChangeError("gh api --method failed: Not Found (HTTP 404)")
            return ""
        raise AssertionError(cmd)

    return fake_run, calls


MARKED = mod.COMMENT_MARKER + "\n### crewlore review\n\nold report"


def test_own_comment_is_the_marked_one_this_account_wrote(monkeypatch):
    # A person's token: GitHub says which comment the viewer wrote.
    fake_run, _ = _fake_comments([_page(
        "srijan",
        (1, MARKED, False, "User", "mallory"),  # the marker, copied by someone else
        (2, "unrelated", True, "User", "srijan"),  # ours, but not a review comment
        (3, MARKED, True, "User", "srijan"),
    )])
    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.own_comment(7, "acme/billing") == (3, MARKED)
    # An app token: the viewer is `name[bot]`, the author is the Bot `name`. A person
    # who holds the bare login is not the app.
    fake_run, _ = _fake_comments([
        _page("github-actions[bot]", (4, MARKED, False, "User", "github-actions")),
        _page("github-actions[bot]", (5, "noise", False, "Bot", "github-actions"),
              (6, MARKED, False, "Bot", "github-actions")),  # on the second page
    ])
    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.own_comment(7, "acme/billing") == (6, MARKED)
    # A deleted author, another bot, and a marker that is not at the start: none is ours.
    fake_run, _ = _fake_comments([_page(
        "github-actions[bot]",
        (7, MARKED, False, None, None),
        (8, MARKED, False, "Bot", "dependabot"),
        (9, "quoting " + MARKED, False, "Bot", "github-actions"),
    )])
    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.own_comment(7, "acme/billing") is None
    with pytest.raises(ChangeError, match="not an OWNER/REPO name"):
        mod.own_comment(7, "billing")
    monkeypatch.setattr(mod, "_run", lambda cmd, cwd=None, stdin=None: "<html>502</html>\n")
    with pytest.raises(ChangeError, match="could not be read"):
        mod.own_comment(7, "acme/billing")


def test_worth_comment_follows_the_bar():
    flagged = review([CURRENT, DECLINED], REPROPOSAL)
    quiet = Change(label="x", title="Fix webhook retry", body="", files=["services/billing/w.py"])
    declined, current = review([CURRENT, DECLINED], quiet), review([CURRENT], quiet)
    nothing = review([ELSEWHERE], quiet)
    table = {
        "always": [True, True, True, True],
        "claims": [True, True, True, False],
        "declined": [True, True, False, False],
        "flagged": [True, False, False, False],
    }
    assert set(table) == set(mod.COMMENT_WHEN)
    for when, expected in table.items():
        got = [worth_comment(r, when) for r in (flagged, declined, current, nothing)]
        assert got == expected, when
    with pytest.raises(ValueError):
        worth_comment(flagged, "sometimes")


def test_sync_comment_posts_once_then_rewrites_the_same_comment(monkeypatch, tmp_path):
    report = review([CURRENT, DECLINED], REPROPOSAL)
    body = render_markdown(report)

    def run(pages):
        fake_run, calls = _fake_comments(pages)
        monkeypatch.setattr(mod, "_run", fake_run)
        return calls

    # No comment yet: one is posted, with the slug looked up once from the checkout.
    calls = run([_page("github-actions[bot]")])
    assert sync_comment(7, report, "declined", cwd=tmp_path) == "posted"
    posted = [(cmd, stdin) for cmd, stdin in calls if cmd[:3] == ["gh", "pr", "comment"]]
    assert len(posted) == 1 and posted[0][1] == body
    assert posted[0][0][-2:] == ["--repo", "acme/billing"]
    # An older report is there: it is rewritten in place, never joined by a second one.
    calls = run([_page("github-actions[bot]", (41, MARKED, False, "Bot", "github-actions"))])
    assert sync_comment(7, report, "declined", "acme/billing") == "updated"
    edits = [(cmd, stdin) for cmd, stdin in calls if "PATCH" in cmd]
    assert edits[0][0][4] == "repos/acme/billing/issues/comments/41" and edits[0][1] == body
    assert not any(cmd[:3] == ["gh", "pr", "comment"] for cmd, _ in calls)
    assert not any(cmd[:3] == ["gh", "repo", "view"] for cmd, _ in calls)  # slug was given
    # The same report again, as GitHub stores it: nothing is sent. A body that was sent
    # with \r\n line ends (Windows) and gained a trailing newline is still the same.
    stored = body.replace("\n", "\r\n") + "\r\n"
    assert stored != body
    calls = run([_page("github-actions[bot]", (41, stored, False, "Bot", "github-actions"))])
    assert sync_comment(7, report, "declined", "acme/billing") == "unchanged"
    assert [cmd[:3] for cmd, _ in calls] == [["gh", "api", "graphql"]]
    # The exact commands: `-F body=@-` reads the body from stdin (`-f` would send the
    # literal "@-"), and the comment is posted from stdin too.
    assert edits[0][0] == ["gh", "api", "--method", "PATCH",
                           "repos/acme/billing/issues/comments/41", "-F", "body=@-", "--silent"]
    assert posted[0][0][:6] == ["gh", "pr", "comment", "7", "--body-file", "-"]


def _deleted(calls):
    delete = ["gh", "api", "--method", "DELETE"]
    return [cmd[4].rsplit("/", 1)[1] for cmd, _ in calls if cmd[:4] == delete]


def test_runs_that_raced_end_with_one_comment_the_oldest(monkeypatch):
    report = review([CURRENT, DECLINED], REPROPOSAL)
    body = render_markdown(report)
    ours = ("Bot", "github-actions")
    # This run found no comment and posted; so did another run, a moment earlier. The
    # look after the post sees both, and the newer (this run's own) is removed.
    both = [_page("github-actions[bot]", (51, body, False, *ours), (50, body, False, *ours),
                  (49, MARKED, False, "User", "mallory"))]
    fake_run, calls = _fake_comments([_page("github-actions[bot]")], after_post=both)
    monkeypatch.setattr(mod, "_run", fake_run)
    assert sync_comment(7, report, "declined", "acme/billing") == "posted"
    assert _deleted(calls) == ["51"]  # never 49: someone else's, whatever it says
    assert calls[-1][0] == ["gh", "api", "--method", "DELETE",
                            "repos/acme/billing/issues/comments/51", "--silent"]
    assert not any("PATCH" in cmd for cmd, _ in calls)  # the one kept already says this
    # The one kept is the other run's and says something else: it is brought to this
    # run's report, so the comment that remains is never an older reading of the change.
    other = [_page("github-actions[bot]", (50, MARKED, False, *ours), (51, body, False, *ours))]
    fake_run, calls = _fake_comments([_page("github-actions[bot]")], after_post=other)
    monkeypatch.setattr(mod, "_run", fake_run)
    assert sync_comment(7, report, "declined", "acme/billing") == "posted"
    assert _deleted(calls) == ["51"]
    assert [(cmd[4], stdin) for cmd, stdin in calls if "PATCH" in cmd] == [
        ("repos/acme/billing/issues/comments/50", body)]
    # The usual case, no race: the look after the post finds one comment and removes none.
    one = [_page("github-actions[bot]", (50, body, False, *ours))]
    fake_run, calls = _fake_comments([_page("github-actions[bot]")], after_post=one)
    monkeypatch.setattr(mod, "_run", fake_run)
    assert sync_comment(7, report, "declined", "acme/billing") == "posted" and not _deleted(calls)
    # A later run that still finds two: the newer goes, the oldest is the one kept
    # current. The other run removing it first (a 404) is not an error.
    stale = [_page("github-actions[bot]", (50, MARKED, False, *ours), (51, body, False, *ours))]
    for gone in ((), (51,)):
        fake_run, calls = _fake_comments(stale, gone=gone)
        monkeypatch.setattr(mod, "_run", fake_run)
        assert sync_comment(7, report, "declined", "acme/billing") == "updated"
        assert _deleted(calls) == ["51"]
        assert [cmd[4] for cmd, _ in calls if "PATCH" in cmd] == [
            "repos/acme/billing/issues/comments/50"]
        assert not any(cmd[:3] == ["gh", "pr", "comment"] for cmd, _ in calls)


def test_a_failed_look_after_posting_does_not_undo_the_post(monkeypatch):
    report = review([CURRENT, DECLINED], REPROPOSAL)
    looks = []

    def fake_run(cmd, cwd=None, stdin=None):
        if cmd[:3] == ["gh", "api", "graphql"]:
            looks.append(cmd)
            if len(looks) > 1:
                raise ChangeError("gh api graphql failed: timeout")
            return _page("github-actions[bot]") + "\n"
        assert cmd[:3] == ["gh", "pr", "comment"]
        return ""

    monkeypatch.setattr(mod, "_run", fake_run)
    assert sync_comment(7, report, "declined", "acme/billing") == "posted" and len(looks) == 2


def test_a_comment_body_with_any_character_does_not_break_the_page_read(monkeypatch):
    # gh prints one page per "\n"-ended line; a NEL or a line separator inside a body
    # must not be taken for the end of a page.
    noisy = "see\u0085this\u2028and that"
    page = json.dumps({"viewer": "srijan", "comments": [
        {"id": 1, "body": noisy, "own": False, "kind": "User", "login": "mallory"},
        {"id": 2, "body": MARKED, "own": True, "kind": "User", "login": "srijan"},
    ]}, ensure_ascii=False)
    assert "\u0085" in page  # raw in the page, as gh can print it
    fake_run, _ = _fake_comments([page])
    monkeypatch.setattr(mod, "_run", fake_run)
    assert mod.own_comments(7, "acme/billing") == [(2, MARKED)]


def test_run_sends_stdin_as_bytes_and_reads_output_with_plain_line_ends(monkeypatch):
    seen = {}

    class Done:
        returncode = 0
        stdout = b"a\r\nb\n"
        stderr = b""

    def fake_subprocess_run(cmd, **kwargs):
        seen.update(kwargs)
        return Done()

    monkeypatch.setattr(mod.subprocess, "run", fake_subprocess_run)
    assert mod._run(["gh", "x"], stdin="line one\nline two\n") == "a\nb\n"
    # Bytes, so no platform turns "\n" into "\r\n" on the way to GitHub.
    assert seen["input"] == b"line one\nline two\n" and "text" not in seen


def test_sync_comment_below_the_bar_stays_silent_or_clears_what_it_said(monkeypatch):
    quiet = Change(label="x", title="Fix auth", body="", files=["services/auth/tokens.py"])
    report = review([CURRENT, DECLINED, ELSEWHERE], quiet)  # one current claim, none declined
    fake_run, calls = _fake_comments([_page("github-actions[bot]")])
    monkeypatch.setattr(mod, "_run", fake_run)
    assert sync_comment(7, report, "declined", "acme/billing") == "none"
    assert [cmd[:3] for cmd, _ in calls] == [["gh", "api", "graphql"]]  # nothing written
    # A push took the declined work out of scope: the earlier comment says so, briefly.
    fake_run, calls = _fake_comments(
        [_page("github-actions[bot]", (41, MARKED, False, "Bot", "github-actions"))])
    monkeypatch.setattr(mod, "_run", fake_run)
    assert sync_comment(7, report, "declined", "acme/billing") == "cleared"
    sent = [stdin for cmd, stdin in calls if "PATCH" in cmd][0]
    assert sent == render_markdown(report, brief=True) and "rotate auth" not in sent
    assert "The report that was here earlier is out of date." in sent
    # `claims` is a lower bar: the same report is worth the full comment.
    fake_run, calls = _fake_comments(
        [_page("github-actions[bot]", (41, MARKED, False, "Bot", "github-actions"))])
    monkeypatch.setattr(mod, "_run", fake_run)
    assert sync_comment(7, report, "claims", "acme/billing") == "updated"


def test_cli_review_of_the_local_branch_and_its_errors(tmp_path, monkeypatch):
    _store(tmp_path)
    quiet = Change(label="branch fix against main", title="fix", body="",
                   files=["services/auth/tokens.py"])
    monkeypatch.setattr("lore.review.local_change", lambda repo, base: quiet)
    result = runner.invoke(app, ["review", "--repo", str(tmp_path), "--exit-code"])
    assert result.exit_code == 0 and "rotate auth tokens hourly" in result.stdout
    result = runner.invoke(app, ["review", "--repo", str(tmp_path), "--comment"])
    assert result.exit_code == 2 and "needs a pull request number" in result.stderr
    assert result.stdout == ""  # refused before any work
    partial = Change(label="working tree of fix (base origin/main not found)", title="fix",
                     body="", files=["services/auth/tokens.py"], partial=True)
    monkeypatch.setattr("lore.review.local_change", lambda repo, base: partial)
    result = runner.invoke(app, ["review", "--repo", str(tmp_path)])
    assert result.exit_code == 0 and "commits were not reviewed" in result.stderr

    def broken(repo, base):
        raise ChangeError("git is not installed")

    monkeypatch.setattr("lore.review.local_change", broken)
    result = runner.invoke(app, ["review", "--repo", str(tmp_path)])
    assert result.exit_code == 1 and "git is not installed" in result.stderr
    result = runner.invoke(app, ["review", "--repo", str(tmp_path / "nowhere")])
    assert result.exit_code == 1 and "lore init" in result.stderr

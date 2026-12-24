"""The GitHub Action at the repository root (`action.yml`) wraps `lore review`: it is a
composite action that never pastes an input into a script and never runs Python from
the checked-out repository, its dependencies are the locked ones, its review step
behaves under the flags GitHub's runner starts it with, the workflow the docs show pins
the release this checkout is, and the fixture book its self-test reads is a store
`lore review` can open."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lore import __version__
from lore.review import COMMENT_WHEN, Change, review
from lore.store import LoreStore

REPO_ROOT = Path(__file__).resolve().parents[2]
if not (REPO_ROOT / "action.yml").is_file():
    # The sdist leaves the action and the workflows out; these tests are about them.
    pytest.skip("action.yml is not part of this tree", allow_module_level=True)

ACTION = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
REQUIREMENTS = REPO_ROOT / "action-requirements.txt"
EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.S)
# The ref ends on a letter or digit, so a pin followed by a backtick, a bracket or a
# full stop is still read as the tag alone.
PINNED = re.compile(r"srijansk/crewlore@([\w.\-]*\w)")
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "action-book"
SELFTEST = REPO_ROOT / ".github" / "workflows" / "action-selftest.yml"


def test_the_action_is_a_composite_with_the_marketplace_fields():
    assert ACTION["runs"]["using"] == "composite"
    # The Marketplace release form rejects 125 characters and over.
    assert ACTION["name"] and len(ACTION["description"]) < 125
    assert set(ACTION["branding"]) == {"icon", "color"}
    assert set(ACTION["inputs"]) == {
        "pull-request", "path", "comment", "fail-on-flagged", "github-token", "python",
    }
    assert all("description" in spec for spec in ACTION["inputs"].values())
    assert ACTION["inputs"]["comment"]["default"] == "declined"
    assert ACTION["inputs"]["fail-on-flagged"]["default"] == "false"
    assert set(ACTION["outputs"]) == {"claims", "declined", "flagged", "comment"}


def test_no_expression_is_ever_pasted_into_a_script():
    """`${{ }}` inside `run:` is substituted before the shell reads the script, so a
    pull request's title or branch name could be run as code. Inputs travel through
    `env:` and are read as quoted variables."""
    steps = ACTION["runs"]["steps"]
    assert steps and all(step.get("shell") == "bash" for step in steps)
    assert not any("uses" in step for step in steps)  # no third-party action runs inside
    for step in steps:
        assert not EXPRESSION.search(step["run"]), step["name"]
    workflow = yaml.safe_load(SELFTEST.read_text(encoding="utf-8"))
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            assert not EXPRESSION.search(step.get("run", "")), step.get("name")


def test_python_never_runs_from_the_checked_out_repository():
    """A file in the repository named like a module (`json.py`, `lore/`) must never be
    imported: every interpreter call is isolated (`-I`), and both steps leave the
    workspace before the first one."""
    for step in ACTION["runs"]["steps"]:
        script = step["run"]
        calls = re.findall(r'(?<!command -v )"\$(?:py|vpy|CREWLORE_VENV_PYTHON)" (\S+)', script)
        assert calls and set(calls) == {"-I"}, (step["name"], calls)
        first_call = re.search(r'"\$(?:py|vpy|CREWLORE_VENV_PYTHON)" -I', script).start()
        assert script.index('cd "$RUNNER_TEMP"') < first_call, step["name"]


def test_dependencies_are_installed_by_hash_and_are_the_locked_ones():
    install = ACTION["runs"]["steps"][0]["run"]
    assert "--require-hashes --only-binary :all:" in install
    assert '-r "$GITHUB_ACTION_PATH/action-requirements.txt"' in install
    assert "pip install" in install and install.count("pip install") == 1
    pinned = [ln for ln in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
              if ln and not ln.startswith((" ", "#"))]
    names = {ln.split("==")[0] for ln in pinned}
    assert all("==" in ln and ln.endswith("\\") for ln in pinned)  # each has its hashes
    assert {"typer", "rich", "pydantic", "pyyaml"} <= names
    # Reviewing calls no model, so no model SDK is installed.
    assert not [n for n in names if n.startswith(("anthropic", "openai", "httpx", "mcp"))]
    if shutil.which("uv") is None:
        pytest.skip("uv is needed to compare against uv.lock")
    exported = subprocess.run(
        ["uv", "export", "--frozen", "--no-dev", "--no-emit-project", "--prune", "anthropic",
         "--no-header", "--no-annotate"],
        cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    ).stdout
    body = "\n".join(
        ln for ln in REQUIREMENTS.read_text(encoding="utf-8").splitlines() if not ln.startswith("#")
    )
    assert body.strip() == exported.strip(), "action-requirements.txt has drifted from uv.lock"


def test_dependabot_version_updates_skip_the_exported_requirements():
    """`action-requirements.txt` is exported from `uv.lock`. Dependabot bumps a pin in a
    requirements file line by line and never runs `uv export`, so a pull request of its
    own leaves the lock behind and the test above fails it as drift. Every Python entry
    in its config therefore skips the file. (`exclude-paths` covers version updates; a
    security update does not honour it.)"""
    config = yaml.safe_load(
        (REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    )
    for update in config["updates"]:
        if update["package-ecosystem"] in {"pip", "uv"}:
            excluded = update.get("exclude-paths")
            # Dependabot reads anything but a list here as no exclusion at all.
            assert isinstance(excluded, list) and REQUIREMENTS.name in excluded, update


def _review_step(tmp_path, *, comment="declined", strict="false", book="tests/fixtures/action-book",
                 title="Tidy the docs", can_comment=False, pr="7", ref="", workspace=REPO_ROOT,
                 extra_env=None):
    """Run the review step's script as the runner would (`bash -e -o pipefail`), with a
    stand-in `gh` that serves one pull request touching `action.yml`."""
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    gh = stub / "gh"
    view = json.dumps({"title": title, "body": "", "baseRefName": "main",
                       "headRefName": "feat/x", "changedFiles": 1})
    gh.write_text(f"""#!/bin/bash
case "$1 $2" in
  "pr view") printf '%s\\n' '{view}' ;;
  "api --paginate") printf '%s\\n' '"action.yml"' ;;
  "api graphql") printf '%s\\n' '{{"viewer":"github-actions[bot]","comments":[]}}' ;;
  "pr comment") cat > /dev/null
    if [ "{int(can_comment)}" = "1" ]; then exit 0; fi
    echo "GraphQL: Resource not accessible by integration (addComment)" >&2; exit 1 ;;
  *) echo "unexpected gh call: $*" >&2; exit 9 ;;
esac
""", encoding="utf-8")
    gh.chmod(0o755)
    script = tmp_path / "step.sh"
    script.write_text(ACTION["runs"]["steps"][1]["run"], encoding="utf-8")
    temp = tmp_path / "runner temp"  # a space, as on some runners
    temp.mkdir(exist_ok=True)
    (tmp_path / "output").unlink(missing_ok=True)
    env = {
        "PATH": f"{stub}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path), "RUNNER_TEMP": str(temp), "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_OUTPUT": str(tmp_path / "output"), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_REPOSITORY": "acme/billing", "GITHUB_REF": ref,
        "CREWLORE_VENV_PYTHON": sys.executable, "CREWLORE_PR": pr, "CREWLORE_PATH": book,
        "CREWLORE_COMMENT": comment, "CREWLORE_FAIL_ON_FLAGGED": strict,
        **(extra_env or {}),
    }
    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", str(script)],
        cwd=workspace, env=env, capture_output=True, text=True, check=False,
    )
    outputs = dict(
        line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines()
    ) if (tmp_path / "output").exists() else {}
    summary = (tmp_path / "summary").read_text() if (tmp_path / "summary").exists() else ""
    return done, outputs, summary


needs_bash = pytest.mark.skipif(
    shutil.which("bash") is None or os.name == "nt", reason="runs the step script under bash"
)


@needs_bash
def test_a_read_only_token_warns_and_does_not_fail_the_step(tmp_path):
    """A fork's pull request: the review runs, the comment is refused. The step passes,
    says why there is no comment, and still reports what it found."""
    done, outputs, summary = _review_step(tmp_path, can_comment=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "::warning::crewlore could not write its comment" in done.stdout
    assert outputs == {"claims": "2", "declined": "1", "flagged": "0", "comment": "failed"}
    assert summary.startswith("<!-- crewlore-review -->") and "Declined in these files" in summary


@needs_bash
def test_nothing_in_the_checkout_is_imported_or_run(tmp_path):
    """The step starts in the checked-out repository, and a job may well put that
    checkout on PYTHONPATH. Files there named like the modules the action uses must not
    be imported: without `-I` this fails. (Leaving the checkout before Python starts is
    the second protection; the test above pins it in the script's text.)"""
    workspace = tmp_path / "checkout"
    shutil.copytree(FIXTURE, workspace / "book")
    marker = tmp_path / "ran"
    trap = f"open({str(marker)!r}, 'a').write(__name__ + '\\n')\n"
    for module in ("json", "sitecustomize", "usercustomize", "yaml", "typer", "pydantic"):
        (workspace / f"{module}.py").write_text(trap, encoding="utf-8")
        (workspace / "book" / f"{module}.py").write_text(trap, encoding="utf-8")
    (workspace / "lore").mkdir()
    (workspace / "lore" / "__init__.py").write_text(trap, encoding="utf-8")
    (workspace / "evil.pth").write_text(f"import sys; {trap}", encoding="utf-8")
    for program in ("gh", "git", "python", "python3"):
        fake = workspace / program
        fake.write_text(f"#!/bin/bash\necho {program} >> {str(marker)!r}\n", encoding="utf-8")
        fake.chmod(0o755)
    done, outputs, _ = _review_step(tmp_path, book="book", workspace=workspace, can_comment=True,
                                    extra_env={"PYTHONPATH": str(workspace)})
    assert done.returncode == 0, done.stdout + done.stderr
    assert outputs == {"claims": "2", "declined": "1", "flagged": "0", "comment": "posted"}
    assert not marker.exists(), marker.read_text()


@needs_bash
def test_a_writable_token_posts_and_reports_it(tmp_path):
    done, outputs, _ = _review_step(tmp_path, can_comment=True)
    assert done.returncode == 0 and "::warning::" not in done.stdout
    assert outputs["comment"] == "posted"


@needs_bash
def test_fail_on_flagged_fails_only_a_flagged_change_and_takes_any_case(tmp_path):
    # The approach the fixture book records as declined, proposed again.
    rerun = ("Adding a new review comment on every push, so a pull request keeps more than "
             "one comment and none is rewritten in place")
    done, outputs, _ = _review_step(tmp_path, comment="never", strict="True", title=rerun)
    assert outputs["flagged"] == "1" and outputs["comment"] == "skipped"
    assert done.returncode == 1 and "::error::this change reads like 1 approach" in done.stdout
    quiet, outputs, _ = _review_step(tmp_path, comment="never", strict="true")
    assert quiet.returncode == 0 and outputs["flagged"] == "0"


@needs_bash
def test_a_checkout_without_a_book_is_a_warning_not_a_failure(tmp_path):
    done, outputs, _ = _review_step(tmp_path, book="docs")
    assert done.returncode == 0 and "::warning::crewlore found no .lore/" in done.stdout
    assert outputs == {"claims": "0", "declined": "0", "flagged": "0", "comment": "skipped"}


@needs_bash
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"pr": "7; echo pwned"}, "crewlore review needs a pull request number"),
        ({"pr": ""}, "crewlore review needs a pull request number"),
        ({"comment": "loud"}, "the comment input takes one of"),
        ({"strict": "yes"}, "the fail-on-flagged input takes true or false"),
    ],
)
def test_bad_inputs_are_refused_before_anything_runs(tmp_path, overrides, message):
    done, outputs, _ = _review_step(tmp_path, **overrides)
    assert done.returncode == 1 and f"::error::{message}" in done.stdout
    assert outputs == {} and "pwned" not in done.stdout.replace("echo pwned", "")


@needs_bash
def test_the_pull_request_number_falls_back_to_the_ref(tmp_path):
    done, outputs, _ = _review_step(tmp_path, pr="", ref="refs/pull/7/merge", can_comment=True)
    assert done.returncode == 0 and outputs["comment"] == "posted"


def test_the_comment_input_offers_every_bar_the_cli_takes_plus_never():
    script = ACTION["runs"]["steps"][1]["run"]
    offered = set(re.search(r"\n\s*(\S+)\) set -- --comment", script).group(1).split("|"))
    assert offered == set(COMMENT_WHEN)
    assert re.search(r"\n\s*never\) set -- ;;", script)
    for word in (*COMMENT_WHEN, "never"):
        assert word in ACTION["inputs"]["comment"]["description"]


def test_a_pin_is_read_without_the_punctuation_that_follows_it():
    prose = ("`uses: srijansk/crewlore@v1.2.3`, or (srijansk/crewlore@v1.2.3). Also "
             "srijansk/crewlore@v1.2.3-rc1\nand srijansk/crewlore@main.")
    assert PINNED.findall(prose) == ["v1.2.3", "v1.2.3", "v1.2.3-rc1", "main"]


def test_the_documented_workflow_pins_this_release():
    """A reader copies the `uses:` line as it stands; it must name the tag this
    checkout is released as."""
    pins = []
    for path in (REPO_ROOT / "README.md", REPO_ROOT / "docs" / "review.md"):
        found = PINNED.findall(path.read_text(encoding="utf-8"))
        assert found, f"{path.name} shows no `uses: srijansk/crewlore@…` line"
        pins += found
    assert set(pins) == {f"v{__version__}"}


def test_the_self_test_fixture_is_a_store_the_review_can_read():
    store = LoreStore(FIXTURE)
    assert store.is_initialised
    claims = store.load_claims()
    assert {c.adoption for c in claims} == {"current", "not_adopted"}
    assert all(c.statement.startswith("Self-test fixture:") for c in claims)
    triggers = yaml.safe_load(SELFTEST.read_text(encoding="utf-8"))[True]["pull_request"]["paths"]
    for path in triggers:
        change = Change(label="x", title="t", body="", files=[path.replace("/**", "/x")])
        report = review(claims, change)
        assert report.matches, f"no fixture claim covers {path}"
        # The declined claim too: it is what gives every self-test run a comment to keep.
        assert len(report.declined) == 1, f"the declined fixture claim does not cover {path}"

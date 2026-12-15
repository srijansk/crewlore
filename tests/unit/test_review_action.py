"""The GitHub Action at the repository root (`action.yml`) wraps `lore review`: it is a
composite action that never pastes an input into a script, the workflow the docs show
pins the release this checkout is, and the fixture book its self-test reads is a store
`lore review` can open."""

import re
from pathlib import Path

import yaml

from lore import __version__
from lore.review import COMMENT_WHEN, Change, review
from lore.store import LoreStore

REPO_ROOT = Path(__file__).resolve().parents[2]
ACTION = yaml.safe_load((REPO_ROOT / "action.yml").read_text(encoding="utf-8"))
EXPRESSION = re.compile(r"\$\{\{.*?\}\}", re.S)
PINNED = re.compile(r"srijansk/crewlore@(\S+)")
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "action-book"
SELFTEST = REPO_ROOT / ".github" / "workflows" / "action-selftest.yml"


def test_the_action_is_a_composite_with_the_marketplace_fields():
    assert ACTION["runs"]["using"] == "composite"
    assert ACTION["name"] and len(ACTION["description"]) <= 125  # Marketplace's limit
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


def test_the_comment_input_offers_every_bar_the_cli_takes_plus_never():
    script = ACTION["runs"]["steps"][1]["run"]
    offered = set(re.search(r"\n\s*(\S+)\) set -- --comment", script).group(1).split("|"))
    assert offered == set(COMMENT_WHEN)
    assert re.search(r"\n\s*never\) set -- ;;", script)
    for word in (*COMMENT_WHEN, "never"):
        assert word in ACTION["inputs"]["comment"]["description"]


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
        assert review(claims, change).matches, f"no fixture claim covers {path}"
    on_action = review(claims, Change(label="x", title="t", body="", files=["action.yml"]))
    assert len(on_action.declined) == 1

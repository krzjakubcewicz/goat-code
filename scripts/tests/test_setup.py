"""`goatcode setup`: a repository's settings, written before any run.

The promise is that it never gets in a run's way - no run, no worktree, no
branch, nothing the next `init` preflight would call a dirty tree - so the
test that matters most is the one that starts a run straight after it.
"""

from __future__ import annotations

import json
import pathlib

from goatcode import configure, osenv
from goatcode import run as runmod
from goatcode.run import DEFAULT_CONFIG
from tests.test_cli import invoke, invoke_json


def setup(capsys, repo, *extra):
    return invoke_json(capsys, "--repo", str(repo), "setup", *extra)


def settings(repo):
    return json.loads((repo / ".claude" / "settings.local.json").read_text(encoding="utf-8"))


def test_setup_writes_every_setting_and_starts_no_run(capsys, git_repo):
    code, payload, _err = setup(capsys, git_repo)
    assert code == 0, payload
    config = runmod.load_config(git_repo)
    assert config == dict(DEFAULT_CONFIG, base_branch="main")
    text = (git_repo / ".goatcode" / "config.yaml").read_text(encoding="utf-8")
    assert "base_branch: main" in text and "# How many executors run in parallel" in text
    assert not runmod.runs_dir(git_repo).exists()
    worktrees = osenv.git(["worktree", "list"], cwd=git_repo).stdout.strip().splitlines()
    assert len(worktrees) == 1
    assert osenv.git(["branch", "--format=%(refname:short)"], cwd=git_repo).out == "main"


def test_a_run_starts_cleanly_straight_after_setup(capsys, git_repo):
    """No --force: the preflight must not see setup's files as a dirty tree."""
    setup(capsys, git_repo)
    # Asserted, not left to luck: a global excludes file on the machine that
    # runs this often hides settings.local.json already, and CI has none.
    exclude = (git_repo / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines()
    assert ".claude/settings.local.json" in exclude
    code, payload, err = invoke_json(
        capsys, "--repo", str(git_repo), "init", "--prompt", "add a thing", "--no-baseline"
    )
    assert code == 0, (payload, err)


def test_setup_keeps_what_the_user_wrote_and_adds_only_what_is_missing(capsys, git_repo):
    path = git_repo / ".goatcode" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# mine\nparallel: 7\nbase_branch: main\n", encoding="utf-8")

    code, payload, _err = setup(capsys, git_repo)
    assert code == 0, payload
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# mine\nparallel: 7\n")
    assert text.count("parallel:") == 1 and text.count("base_branch:") == 1
    assert "parallel" not in payload["added_keys"] and "models" in payload["added_keys"]
    assert runmod.load_config(git_repo) == dict(DEFAULT_CONFIG, parallel=7, base_branch="main")

    _code, again, _err = setup(capsys, git_repo)
    assert again["added_keys"] == []
    assert path.read_text(encoding="utf-8") == text


def test_setup_asks_for_the_base_branch_the_way_init_does(capsys, git_repo):
    osenv.git(["checkout", "-q", "-b", "my-wip"], cwd=git_repo, check=True)
    code, payload, _err = setup(capsys, git_repo)
    assert code == 3 and payload["needs"] == "base_branch"
    assert "setup --base" in payload["error"]

    code, payload, _err = setup(capsys, git_repo, "--base", "my-wip")
    assert code == 0, payload
    assert runmod.load_config(git_repo)["base_branch"] == "my-wip"


def test_allow_rules_are_pinned_to_the_cli_and_added_once(capsys, git_repo):
    target = git_repo / ".claude" / "settings.local.json"
    target.parent.mkdir()
    target.write_text(json.dumps({"permissions": {"allow": ["Bash(ls *)"]}, "theme": "dark"}), encoding="utf-8")

    setup(capsys, git_repo)
    _code, again, _err = setup(capsys, git_repo)
    data = settings(git_repo)
    allow = data["permissions"]["allow"]
    assert data["theme"] == "dark" and allow[0] == "Bash(ls *)"
    ours = allow[1:]
    assert ours and len(ours) == len(set(ours)) and again["allow_rules_added"] == []
    for rule in ours:
        # The only wildcard is the argument list: a `*` before the script
        # path would also match `python -c "<anything>" goatcode.py`.
        assert rule.startswith("Bash(") and rule.endswith('goatcode.py" *)'), rule
        assert rule.count("*") == 1, rule
    assert '"{}"'.format(configure.CLI) in " ".join(ours)


def test_unreadable_claude_settings_are_left_alone(capsys, git_repo):
    target = git_repo / ".claude" / "settings.local.json"
    target.parent.mkdir()
    target.write_text("{not json", encoding="utf-8")
    code, payload, _err = setup(capsys, git_repo)
    assert code == 0
    assert target.read_text(encoding="utf-8") == "{not json"
    assert any("settings.local.json" in w for w in payload["warnings"])


def test_tracked_claude_settings_are_not_edited(capsys, git_repo):
    """Editing a tracked file would dirty the tree the next run's preflight checks."""
    target = git_repo / ".claude" / "settings.local.json"
    target.parent.mkdir()
    target.write_text("{}\n", encoding="utf-8")
    # -f: a global excludes file often ignores it already.
    osenv.git(["add", "-f", ".claude/settings.local.json"], cwd=git_repo, check=True)
    osenv.git(["commit", "-qm", "settings"], cwd=git_repo, check=True)
    _code, payload, _err = setup(capsys, git_repo)
    assert target.read_text(encoding="utf-8") == "{}\n"
    assert any("tracked" in w for w in payload["warnings"])


def test_a_configured_python_that_does_not_run_is_a_problem(capsys, git_repo, tmp_path):
    path = git_repo / ".goatcode" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    missing = (tmp_path / "nope" / "python.exe").as_posix()
    path.write_text("base_branch: main\npython: '{}'\n".format(missing), encoding="utf-8")
    code, payload, _err = setup(capsys, git_repo)
    assert code == 1
    assert any("config.yaml" in p and "blocks every tool call" in p for p in payload["problems"])


def test_the_report_names_the_detected_gates(capsys, node_repo):
    code, out, _err = invoke(capsys, "--repo", str(node_repo), "setup")
    assert code == 0
    assert "typescript" in out and "test:" in out
    assert "no run was started" in out

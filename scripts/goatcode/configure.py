"""What `goatcode setup` writes and checks, before any run exists.

Each step is something the first run would otherwise do, or trip over,
unseen: the config file, the Claude Code allow rules the run's commands
need, and the interpreter the guard hook will pick. None of it creates a
run, and every step only adds to what is there, so repeating it is free and
doing it mid-run changes nothing the run reads: a key it adds carries the
default the run is already using.
"""

from __future__ import annotations

import json
import pathlib
import re
import sys

from . import dispatch, miniyaml, osenv
from . import run as runmod

TEMPLATE = pathlib.Path(__file__).resolve().parents[2] / "templates" / "config.yaml"

#: The script every rule pins. The same object rendered commands name.
CLI = dispatch.CLI

#: How the orchestrator skill spells the CLI. Whether Claude Code matches a
#: rule against this text or its expansion is undocumented, so both are given.
PLUGIN_CLI = "${CLAUDE_PLUGIN_ROOT}/scripts/goatcode.py"

SETTINGS = pathlib.Path(".claude") / "settings.local.json"

HEADER = """\
# goat-code per-project configuration, written by `goatcode setup`.
#
# Everything is optional; a key you delete keeps the default shown here.
# Running setup again adds back only the keys that are missing, and leaves
# every value and comment already in this file alone.
#
# Note: .goatcode/ is excluded from git via .git/info/exclude, so this file is
# local to your machine. Commit it deliberately if your team should share
# it, by adding an exception to .gitignore."""


class SetupError(RuntimeError):
    """A file setup was asked to extend and would have had to overwrite."""


def _top_key(line):
    if line[:1] in ("", " ", "\t", "#", "-") or ":" not in line:
        return None
    return line.split(":", 1)[0].strip()


def write_config(repo):
    """Write the template, or append its paragraphs for keys the file lacks.

    Returns the keys added. A paragraph is the template's comment and the
    key it explains, so an appended key arrives documented.

    ponytail: top-level keys only. A `models:` block missing one role is
    left as it is; the default fills that role in at load time anyway.
    """
    path = runmod.goatcode_dir(repo) / "config.yaml"
    # The template's own header has no key, so it falls out below.
    paragraphs = re.split(r"\n[ \t]*\n", osenv.read_text(TEMPLATE).strip("\n"))

    present = set()
    if path.exists():
        try:
            parsed = miniyaml.load(path)
        except miniyaml.YamlError as exc:
            raise SetupError("{}: {}; fix it, and setup will add what is missing".format(path, exc))
        present = set(parsed) if isinstance(parsed, dict) else set()

    out, added = [], []
    for paragraph in paragraphs:
        lines, kept, keys = paragraph.splitlines(), [], []
        i = 0
        while i < len(lines):
            key, end = _top_key(lines[i]), i + 1
            if key is None:
                kept.append(lines[i])
            else:
                while end < len(lines) and lines[end][:1] in (" ", "\t"):
                    end += 1
                if key not in present:
                    kept += lines[i:end]
                    keys.append(key)
            i = end
        if keys:
            out.append("\n".join(kept))
            added += keys

    existing = osenv.read_text(path).rstrip("\n") if path.exists() else ""
    if out:
        osenv.write_text(path, "\n\n".join([existing or HEADER] + out) + "\n")
    return added


def allow_rules(config, invoked=None):
    """Bash allow rules for every way a run spells a `goatcode` command.

    The orchestrator skill writes `python "<cli>" ...`; rendered commands
    write `"<interpreter>" "<cli>" ...`. Each rule is pinned to the script
    with the wildcard last: a `*` anywhere before the path would also match
    `python -c "<anything>" goatcode.py`, which is arbitrary code.
    """
    clis = [PLUGIN_CLI, str(CLI)]
    if invoked and invoked not in clis:
        clis.append(invoked)
    rules = ['Bash(python "{}" *)'.format(cli) for cli in clis]
    rules.append('Bash("{}" "{}" *)'.format(dispatch.interpreter_for(config), CLI))
    return list(dict.fromkeys(rules))


def add_allow_rules(repo, rules):
    """Append ``rules`` to the project's local Claude settings.

    Returns the rules added. Refuses a tracked file, since editing it dirties
    the tree the next run's preflight checks, and a file it cannot read,
    since rewriting that would lose whatever is in it.
    """
    path = pathlib.Path(repo) / SETTINGS
    rel = SETTINGS.as_posix()
    if osenv.git(["ls-files", "--error-unmatch", rel], cwd=repo).ok:
        raise SetupError("{} is tracked by git; add these allow rules yourself".format(rel))
    data = {}
    if path.exists():
        try:
            data = json.loads(osenv.read_text(path))
        except ValueError as exc:
            raise SetupError("{} is not valid JSON ({}); left untouched".format(rel, exc))
    permissions = data.setdefault("permissions", {}) if isinstance(data, dict) else None
    allow = permissions.setdefault("allow", []) if isinstance(permissions, dict) else None
    if not isinstance(allow, list):
        raise SetupError("{} has no permissions.allow list to extend; left untouched".format(rel))

    added = [rule for rule in rules if rule not in allow]
    if added:
        allow.extend(added)
        osenv.write_json(path, data)
    # Untracked and unignored, it is a dirty tree to the next preflight.
    runmod.ensure_ignored(repo, rel)
    return added


def _runs_python(exe):
    try:
        return osenv.run([exe, "-c", "import sys; sys.exit(sys.version_info < (3, 9))"], timeout=30).ok
    except osenv.CommandError:
        return False


def hook_interpreter(config):
    """The interpreter `hooks/repo_guard.sh` will settle on, or a problem.

    Returns ``(path, problem)``. Mirrors the hook's search: the configured
    `python` alone if set, else python, python3, py off PATH.

    ponytail: searches Python's PATH, not the hook shell's. Git Bash on
    Windows can see a different one; run the hook itself if they disagree.
    """
    configured = config.get("python")
    suggestion = "python: '{}'".format(pathlib.Path(sys.executable).as_posix())
    for name in [str(configured)] if configured else ["python", "python3", "py"]:
        exe = osenv.resolve_exe(name)
        if exe and _runs_python(exe):
            return exe, None
    if configured:
        return None, (
            "python in .goatcode/config.yaml ({}) does not run Python 3.9+, and while it is set the "
            "guard hook blocks every tool call in this repository; fix it, e.g. {}".format(configured, suggestion)
        )
    return None, (
        "no python, python3 or py on PATH runs Python 3.9+, so the guard hook blocks every tool "
        "call; set {} in .goatcode/config.yaml".format(suggestion)
    )

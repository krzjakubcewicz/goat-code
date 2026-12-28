"""Run lifecycle: the ``.goatcode/`` directory, ``state.json``, and config.

A *run* is one pass of the pipeline over one feature request. Its state
lives in the target repository at ``.goatcode/runs/<run-id>/`` and is
git-ignored. Everything the orchestrator needs to resume after a crash or a
context compaction is on disk here, never only in conversation memory.
"""

from __future__ import annotations

import datetime
import pathlib
import re

from . import debuglog, guard, miniyaml, osenv, stack as stackmod, workflow as workflowmod

GOATCODE_DIR = ".goatcode"
STATE_VERSION = 1

#: Placeholders a branch template may use.
BRANCH_VARIABLES = ("kind", "slug", "run_id", "date", "time", "user")

#: Characters git refuses in a ref name, plus whitespace.
_BRANCH_STRIP = re.compile(r"[^A-Za-z0-9._/-]+")

#: What a spec is asking for. A bugfix skips the end-to-end phase: the
#: slice's own enforced test-first coverage is already the right level.
KINDS = ("feature", "bugfix")
DEFAULT_KIND = "feature"

#: What goat-code creates inside a target repo and therefore asks git to ignore.
#: ``.worktrees/`` is the repo-local fallback location, used only if someone
#: points ``GOATCODE_TEMP_ROOT`` inside the repository.
GITIGNORE_ENTRIES = (GOATCODE_DIR + "/", ".worktrees/")

#: Marks the block goat-code manages, so preflight can tell its own edit apart
#: from a real change the user made.
GITIGNORE_HEADER = "# goat-code run state (managed by goat-code)"

#: Every phase the state machine can derive. Order is the happy path.
PHASES = (
    "init",
    "classify",
    "grill",
    "ask",
    "plan",
    "approve",
    "execute",
    "synthesize",
    "verify",
    "e2e",
    "record",
    "replan",
    "done",
    "failed",
    "aborted",
)

#: Phases from which no further action is taken.
TERMINAL_PHASES = ("done", "failed", "aborted")

DEFAULT_CONFIG = {
    "parallel": 3,
    "max_cycles": 3,
    "max_grill_rounds": 3,
    "max_plan_fix_attempts": 2,
    # How often one agent may be handed the identical prompt before the
    # machine stops waiting for it to report.
    "max_dispatch_attempts": 3,
    # chat: gate only a chat-mode run's first cycle. always: gate every
    # cycle. never: fully autonomous once the plan validates.
    "approval_gate": "chat",
    # Which branch a run starts from. null auto-detects: origin/HEAD, then
    # main, then master. Every branch the run creates forks from this.
    "base_branch": None,
    # Name for the branch the finished work lands on, created once the plan
    # is approved. Placeholders: kind, slug, run_id, date, time, user.
    "branch_template": "{kind}/{slug}",
    # Add goat-code's entries to the project's .gitignore on the first run.
    # The change is left uncommitted for you to review. Turn off to rely on
    # .git/info/exclude alone, which goat-code always writes either way.
    "manage_gitignore": True,
    # Set by `init --clone`, not by hand. The repository is a throwaway clone
    # inside a sandbox directory, and the run's worktrees and temp files go
    # in that directory instead of the system temp dir.
    "sandbox": False,
    # Reject a DONE whose git history shows implementation landing before any
    # test. Off leaves TDD as instruction only.
    "enforce_tdd": True,
    # After a passing verdict on a feature, dispatch an agent to write and run
    # an end-to-end test of what was built. Bugfix runs skip it either way.
    "write_e2e_tests": True,
    # Append an entry to .goatcode/progress.txt when a run completes, and read
    # earlier entries when planning. The learnings are the point: they stop a
    # later run rediscovering what this one found out.
    "write_progress": True,
    # Write a low-level trace of everything goat-code does to
    # .goatcode/runs/<id>/log.txt. GOATCODE_DEBUG=1 overrides this per invocation.
    "debug": False,
    # Classify a run's complexity and risk before planning, and route it to a
    # cheaper or heavier workflow. Off means every run takes the full
    # pipeline, exactly as it did before this existed.
    "classifier": {
        "enabled": True,
    },
    # Confine a live run to this repository. A tool call resolving outside
    # the repo, its worktrees and goat-code's own files is refused and
    # recorded. extra_roots names directories a run genuinely needs -
    # relative to the repository - for a monorepo with a sibling package.
    # In a session someone is watching the call is asked about instead, and
    # an approval is appended here as an absolute path.
    "guard": {
        "enabled": True,
        "extra_roots": [],
    },
    # Subdirectory holding the build system, for a repo where detection
    # cannot tell on its own - a monorepo with a backend/ and a frontend/.
    # null lets stack detection decide.
    "project_dir": None,
    # Gate commands that replace detected ones, as argv lists keyed by gate.
    # Validated on load: a misspelt gate would otherwise be ignored silently.
    "commands": {},
    "worktree_setup": True,
    # Standalone (`goatcode run`) only. How a headless agent's tool calls are
    # permitted. acceptEdits lets it edit files and run Bash, which every
    # agent needs for its `goatcode` calls and the repo guard keeps inside
    # the repository; any other tool that would prompt is denied, since
    # nobody can answer one. bypassPermissions lifts that last ceiling.
    "permission_mode": "acceptEdits",
    # Hard dollar cap per agent dispatch. null for none.
    "max_cost_usd": None,
    # Wall-clock limit on one agent process, in minutes. null for none.
    "agent_timeout_minutes": 60,
    # The Claude Code executable, if it is not on PATH.
    "claude_bin": "claude",
    # The Python interpreter agents are told to call, and the one the guard
    # hook runs under. null: plain `python` when PATH has one, else the
    # interpreter running goat-code, for commands; python, python3, py off
    # PATH for the hook.
    "python": None,
    "models": {
        "classifier": "haiku",
        "planner": "opus",
        "executor": "haiku",
        "executor_escalated": "sonnet",
        "synthesizer": "sonnet",
        "e2e": "sonnet",
        "scribe": "sonnet",
        "verifier": "opus",
        "replanner": "opus",
    },
    "gate_timeout_seconds": 1800,
    "setup_timeout_seconds": 1800,
}

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


class RunError(RuntimeError):
    """Something is wrong with the repository or the run directory."""


def slugify(text, limit=32):
    """Lowercase, hyphenated, filesystem-safe fragment of ``text``."""
    slug = _SLUG_STRIP.sub("-", (text or "").lower()).strip("-")
    if len(slug) > limit:
        slug = slug[:limit].rstrip("-")
    return slug or "run"


def new_run_id(title, now=None):
    """``YYYYMMDD-HHMMSS-<slug>`` - sortable and readable."""
    stamp = (now or datetime.datetime.now()).strftime("%Y%m%d-%H%M%S")
    return "{}-{}".format(stamp, slugify(title))


def goatcode_dir(repo):
    return pathlib.Path(repo) / GOATCODE_DIR


def runs_dir(repo):
    return goatcode_dir(repo) / "runs"


def ensure_ignored(repo, entry=GOATCODE_DIR + "/"):
    """Make sure ``entry`` (``.goatcode/``) never shows up in the user's git status.

    Written to ``.git/info/exclude`` rather than ``.gitignore``: run state
    is local, per-machine scratch, and editing a tracked ``.gitignore``
    would dirty the working tree the pipeline just promised not to touch.

    Returns True when the entry was added by this call.
    """
    repo = pathlib.Path(repo)

    result = osenv.git(["rev-parse", "--git-common-dir"], cwd=repo)
    if not result.ok:
        return False
    git_dir = pathlib.Path(result.out)
    if not git_dir.is_absolute():
        git_dir = repo / git_dir

    tracked = repo / ".gitignore"
    if tracked.exists():
        lines = [line.strip() for line in tracked.read_text(encoding="utf-8").splitlines()]
        if entry in lines or entry.rstrip("/") in lines:
            return False

    exclude = git_dir / "info" / "exclude"
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if entry in [line.strip() for line in existing.splitlines()]:
        return False
    prefix = "" if existing.endswith("\n") or existing == "" else "\n"
    osenv.write_text(exclude, existing + prefix + entry + "\n")
    return True


def gitignore_block():
    return "\n".join([GITIGNORE_HEADER] + list(GITIGNORE_ENTRIES)) + "\n"


def strip_gitignore_block(text):
    """``text`` with goat-code's managed block removed, as it was before.

    Used by preflight to decide whether a modified ``.gitignore`` differs
    from HEAD by nothing except goat-code's own edit.
    """
    lines = text.splitlines()
    try:
        start = lines.index(GITIGNORE_HEADER)
    except ValueError:
        return text

    end = start + 1
    while end < len(lines) and lines[end].strip() in GITIGNORE_ENTRIES:
        end += 1

    # The blank line we inserted to separate the block from what came before.
    if start > 0 and lines[start - 1].strip() == "":
        start -= 1

    kept = lines[:start] + lines[end:]
    if not kept:
        return ""
    return "\n".join(kept) + "\n"


def ensure_gitignore(repo):
    """Add goat-code's entries to the project's ``.gitignore``, creating it if
    absent. Returns True when this call changed the file.

    Deliberately left uncommitted: goat-code does not commit to your branch.
    Preflight knows to tolerate exactly this change on the next run.
    """
    path = pathlib.Path(repo) / ".gitignore"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""

    present = {line.strip() for line in existing.splitlines()}
    if all(entry in present or entry.rstrip("/") in present for entry in GITIGNORE_ENTRIES):
        return False

    prefix = existing
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    if prefix.strip():
        prefix += "\n"
    osenv.write_text(path, prefix + gitignore_block())
    return True


def load_config(repo):
    """Defaults overlaid with ``.goatcode/config.yaml`` if the user wrote one."""
    config = _deep_copy(DEFAULT_CONFIG)
    path = goatcode_dir(repo) / "config.yaml"
    if not path.exists():
        return config
    try:
        overrides = miniyaml.load(path) or {}
    except miniyaml.YamlError as exc:
        raise RunError("{}: {}".format(path, exc))
    if not isinstance(overrides, dict):
        raise RunError("{} must contain a mapping".format(path))
    _deep_merge(config, overrides)
    return config


def check_commands(repo, config):
    """Refuse a gate command the stack would otherwise drop without a word.

    Editing the config and seeing nothing change is how a failed run's user
    lost an evening: a typo in a gate name, or a shell string where an argv
    list belongs, must stop the run at init instead.

    Called where the commands are used, never from ``load_config``: the
    repo guard hook reads the config on every tool call and allows the call
    when that raises, so a typo here would switch the guard off.
    """
    path = goatcode_dir(repo) / "config.yaml"
    commands = config.get("commands")
    if commands is None:
        return config
    if not isinstance(commands, dict):
        raise RunError("commands in {} must be a mapping of gate to argv list".format(path))
    for name, argv in commands.items():
        if name not in stackmod.COMMAND_NAMES:
            raise RunError(
                "commands.{} in {} is not a gate; use one of {}".format(
                    name, path, ", ".join(stackmod.COMMAND_NAMES)
                )
            )
        if argv is None:
            continue
        if isinstance(argv, list):
            # YAML reads the 4 in [make, -j, 4] as a number; an int's text is
            # exactly what was typed. A float or a bool is not (1.10, yes).
            argv = commands[name] = [
                str(a) if isinstance(a, int) and not isinstance(a, bool) else a for a in argv
            ]
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise RunError(
                "commands.{} in {} must be a list of arguments, like [mvn, -B, verify]; "
                "quote an argument YAML would read as a number or true/false".format(name, path)
            )
    return config


def _deep_copy(value):
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return value


def _deep_merge(base, overrides):
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def gitignore_change_is_ours(repo):
    """True when ``.gitignore`` differs from HEAD by nothing but our block.

    goat-code writes that block on the first run and deliberately leaves it
    uncommitted. Without this, the very next run would fail its own
    clean-tree preflight on an edit goat-code made itself.
    """
    path = pathlib.Path(repo) / ".gitignore"
    if not path.exists():
        return False
    current = path.read_text(encoding="utf-8")
    if GITIGNORE_HEADER not in current:
        return False

    committed = osenv.git(["show", "HEAD:.gitignore"], cwd=repo)
    baseline = committed.stdout if committed.ok else ""
    return strip_gitignore_block(current) == baseline


def branch_tip(repo, name):
    """The commit ``name`` points at, or None if there is no such branch."""
    result = osenv.git(
        ["rev-parse", "--verify", "--quiet", "refs/heads/" + name], cwd=pathlib.Path(repo)
    )
    return result.out if result.ok and result.out else None


def resolve_base_branch(repo, configured=None):
    """The branch every run forks from, as ``(name, commit)``.

    Order: an explicit ``base_branch`` in config, then whatever
    ``origin/HEAD`` points at, then ``main``, then ``master``. Local refs
    only - goat-code never touches the network.

    A ``configured`` branch that no longer exists returns ``(None, None)``
    rather than raising: a stale recording is a question for the user, which
    `base_choice` asks, not a failure.
    """
    repo = pathlib.Path(repo)

    if configured:
        commit = branch_tip(repo, configured)
        return (configured, commit) if commit else (None, None)

    head = osenv.git(["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], cwd=repo)
    if head.ok and head.out:
        name = head.out.rsplit("/", 1)[-1]
        commit = branch_tip(repo, name)
        if commit:
            return name, commit

    for name in ("main", "master"):
        commit = branch_tip(repo, name)
        if commit:
            return name, commit
    return None, None


def current_branch(repo):
    """The checked-out branch, or None on a detached HEAD."""
    result = osenv.git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=pathlib.Path(repo))
    return result.out if result.ok and result.out else None


def base_choice(repo, configured=None, current=None):
    """What ``init`` should do about the base branch, before it builds anything.

    Returns ``{"branch", "commit", "question", "record", "reason"}``. A
    ``question`` means init cannot proceed without an answer; ``record``
    means the branch should be written into the config so no later run has
    to decide again.

    The three cases, in the order they are checked:

    1. The config records a branch that exists - settled, nothing to write.
    2. It records one that is gone - treated exactly as if nothing were
       recorded, so a deleted branch self-heals instead of failing forever.
    3. Nothing usable recorded - detect, and ask only when the user is
       standing somewhere other than what was detected. Standing on the
       detected base is not a choice, so it is recorded silently.
    """
    repo = pathlib.Path(repo)
    if current is None:
        current = current_branch(repo)

    stale = None
    if configured:
        commit = branch_tip(repo, configured)
        if commit:
            return _choice(configured, commit)
        stale = configured

    detected, commit = resolve_base_branch(repo, None)
    if detected is None:
        return _choice(None, None, reason=stale and "recorded base branch {} is gone".format(stale))

    reason = (
        "recorded base branch {} no longer exists".format(stale)
        if stale
        else "no base branch recorded yet"
    )
    if current is None or current == detected:
        return _choice(detected, commit, record=True, reason=reason)

    return _choice(
        detected,
        commit,
        record=True,
        reason=reason,
        question=_base_question(detected, current, reason),
    )


def _choice(branch, commit, question=None, record=False, reason=None):
    return {
        "branch": branch,
        "commit": commit,
        "question": question,
        "record": record,
        "reason": reason,
    }


def _base_question(detected, current, reason):
    """An ``AskUserQuestion``-shaped question, one option per candidate.

    The detected branch carries ``(Recommended)`` because taking it is what
    goat-code already did before it asked at all: an unattended ``--yes`` run
    means the same thing today as it did yesterday. ``driver.recommended``
    and ``driver.plain`` read that marker, so both front-ends get the
    default from the same string.
    """
    return {
        "id": "base_branch",
        "question": "Which branch should this repository's runs fork from?",
        "header": "Base branch",
        "context": "{}, and you are on {} rather than {}.".format(reason, current, detected),
        "options": [
            {
                "label": "{} (Recommended)".format(detected),
                "description": "What goat-code detects. Your commits on {} are not in it.".format(
                    current
                ),
            },
            {
                "label": current,
                "description": "The branch you are on. Every run forks from here from now on.",
            },
        ],
    }


def record_base_branch(repo, name):
    """Write ``base_branch: <name>`` into ``.goatcode/config.yaml``.

    A line-level edit rather than a re-serialise: ``miniyaml.dumps`` over the
    whole file would drop every comment in it, and this file is mostly
    comments explaining the knobs. Rendering the single line through
    ``dumps`` still gets the quoting right for a branch name git allows but
    YAML would otherwise read as something else.
    """
    path = goatcode_dir(repo) / "config.yaml"
    line = miniyaml.dumps({"base_branch": name}).strip()

    if not path.exists():
        osenv.write_text(
            path,
            "# goat-code per-project configuration. Every option and its default\n"
            "# is documented in templates/config.yaml in the plugin.\n"
            "\n" + line + "\n",
        )
        return path

    out = []
    replaced = False
    for existing in path.read_text(encoding="utf-8").splitlines():
        if not replaced and _is_base_branch_key(existing):
            out.append(line)
            replaced = True
        else:
            out.append(existing)
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append(line)
    osenv.write_text(path, "\n".join(out) + "\n")
    return path


def _is_base_branch_key(line):
    """A top-level, uncommented ``base_branch:`` key - not one nested under
    another mapping, and not the commented example in the template."""
    if line[:1] in (" ", "\t", "#"):
        return False
    stripped = line.rstrip()
    return stripped == "base_branch:" or stripped.startswith("base_branch: ")


def add_extra_root(repo, root):
    """Append ``root`` to ``guard.extra_roots`` in ``.goatcode/config.yaml``.

    Called when the user approves a tool call outside the run, so the same
    place is not asked about twice. Line-level for the reason
    :func:`record_base_branch` is: the file is mostly comments. Locked,
    because a wave of executors can each be approved at once. Returns False
    when the root was already there.

    ponytail: understands the block form the template ships (``guard:`` on
    its own line). An inline ``guard: {...}`` gets a second ``guard:`` block
    appended; teach it flow mappings if anyone writes one.
    """
    path = goatcode_dir(repo) / "config.yaml"
    root = str(root).replace("\\", "/")
    with osenv.FileLock(path):
        current = [str(r) for r in (load_config(repo).get("guard") or {}).get("extra_roots") or []]
        if root in current:
            return False
        block = miniyaml.dumps({"guard": {"extra_roots": current + [root]}}).rstrip().splitlines()
        base = len(block[1]) - len(block[1].lstrip())

        if path.exists():
            lines = path.read_text(encoding="utf-8").splitlines()
        else:
            lines = [
                "# goat-code per-project configuration. Every option and its default",
                "# is documented in templates/config.yaml in the plugin.",
            ]

        start = next((i for i, line in enumerate(lines) if line.rstrip() == "guard:"), None)
        if start is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines += block
        else:
            end = start + 1
            while end < len(lines) and (not lines[end].strip() or lines[end][:1] in (" ", "\t")):
                end += 1
            body = [i for i in range(start + 1, end) if lines[i].strip()]
            key = next((i for i in body if lines[i].strip().startswith("extra_roots:")), None)
            # Whatever indentation the user's block already has, keep it:
            # mixing it with the serialiser's would stop the file parsing.
            like = lines[key if key is not None else body[0]] if body else block[1]
            indent = like[: len(like) - len(like.lstrip())]
            fresh = [indent + line[base:] for line in block[1:]]
            if key is None:
                lines[start + 1 : start + 1] = fresh
            else:
                last = key + 1
                while last < end and lines[last].lstrip().startswith("-"):
                    last += 1
                lines[key:last] = fresh
        osenv.write_text(path, "\n".join(lines) + "\n")
    return True


def divergence(repo, base_branch):
    """Commits on the current branch that the base does not have.

    Not an error - the user asked to start from the base - but they need
    telling before executors build on something their work is missing from.
    """
    repo = pathlib.Path(repo)
    current = osenv.git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=repo)
    if not current.ok or not current.out or current.out == base_branch:
        return None
    log = osenv.git(
        ["log", "--oneline", "--no-decorate", "{}..HEAD".format(base_branch)], cwd=repo
    )
    if not log.ok:
        return None
    commits = [line.strip() for line in log.stdout.splitlines() if line.strip()]
    if not commits:
        return None
    return {"branch": current.out, "base": base_branch, "commits": commits}


def sanitise_branch(name):
    """Coerce a rendered template into something git will accept."""
    text = _BRANCH_STRIP.sub("-", str(name).strip())
    while "//" in text:
        text = text.replace("//", "/")
    while ".." in text:
        text = text.replace("..", ".")
    text = text.strip("/-.")
    if text.endswith(".lock"):
        text = text[: -len(".lock")]
    return text or "goatcode-run"


def render_branch_name(template, values):
    """Fill a branch template, failing loudly on an unknown placeholder."""
    try:
        rendered = template.format(**values)
    except KeyError as exc:
        raise RunError(
            "branch_template uses unknown placeholder {}; available: {}".format(
                exc, ", ".join(BRANCH_VARIABLES)
            )
        )
    except (IndexError, ValueError) as exc:
        raise RunError("branch_template is malformed: {}".format(exc))
    return sanitise_branch(rendered)


def unique_branch(repo, name):
    """``name``, or the first free ``name-2``, ``name-3`` ... variant."""
    repo = pathlib.Path(repo)

    def taken(candidate):
        return osenv.git(["rev-parse", "--verify", "--quiet", "refs/heads/" + candidate], cwd=repo).ok

    if not taken(name):
        return name
    for suffix in range(2, 100):
        candidate = "{}-{}".format(name, suffix)
        if not taken(candidate):
            return candidate
    raise RunError("cannot find a free branch name near {}".format(name))


def preflight(repo=None):
    """Check the repository is fit to run a pipeline against.

    Returns ``(root, problems)``. ``root`` is None when there is no repo.
    """
    start = pathlib.Path(repo) if repo else pathlib.Path.cwd()
    root = osenv.repo_root(start)
    if root is None:
        return None, ["not inside a git repository (run 'git init' first)"]

    problems = []
    if not osenv.git(["rev-parse", "--verify", "HEAD"], cwd=root).ok:
        problems.append("the repository has no commits yet; make an initial commit first")

    # stdout, not .out: porcelain status is column-aligned and .out strips the
    # leading space off " M path", which would mis-slice the first entry.
    status = osenv.git(["status", "--porcelain", "--untracked-files=normal"], cwd=root)
    paths = [line[3:].strip('"') for line in status.stdout.splitlines() if line.strip()]
    dirty = [
        path
        for path in paths
        if not path.startswith(GOATCODE_DIR + "/")
        and not (path == ".gitignore" and gitignore_change_is_ours(root))
    ]
    if dirty:
        preview = ", ".join(dirty[:5])
        more = "" if len(dirty) <= 5 else " (+{} more)".format(len(dirty) - 5)
        problems.append("working tree is not clean: {}{}".format(preview, more))

    branch = osenv.git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=root)
    if not branch.ok:
        problems.append("HEAD is detached; check out a branch before starting a run")

    # Only "there is nothing to fork from" is a preflight problem. A config
    # naming a branch that has since been deleted is not: `base_choice` falls
    # back to detection and init asks the user to pin one again. A config
    # that does not load raises instead of joining the list: --force skips a
    # preflight problem, and every command after this one reads the config.
    choice = base_choice(root, load_config(root).get("base_branch"), current=branch.out or None)
    if choice["branch"] is None:
        problems.append(
            "no base branch found (looked for origin/HEAD, main, master); "
            "set base_branch in .goatcode/config.yaml"
        )

    if osenv.in_linked_worktree(root):
        problems.append(
            "this is a linked worktree; start the run from the main work tree at {}".format(
                osenv.main_repo_root(root)
            )
        )

    return root, problems


class Run:
    """Handle on one pipeline run's on-disk state."""

    def __init__(self, repo, run_id, state):
        self.repo = pathlib.Path(repo)
        self.run_id = run_id
        self.state = state

    # -- construction ----------------------------------------------------

    @classmethod
    def create(cls, repo, title, mode, spec_text="", now=None):
        repo = pathlib.Path(repo)
        run_id = _unique_run_id(repo, new_run_id(title, now=now))
        config = check_commands(repo, load_config(repo))
        # The whole run forks from the base branch, not from wherever the
        # user happens to be standing: baseline gates, slice branches and the
        # feature branch all share one base, so the final diff is exactly
        # base..feature - the thing you would open a pull request with.
        base_branch, base_commit = resolve_base_branch(repo, config.get("base_branch"))
        if base_branch is None:
            raise RunError(
                "cannot find a base branch (looked for origin/HEAD, main, master); "
                "set base_branch in .goatcode/config.yaml"
            )
        current = current_branch(repo)
        state = {
            "version": STATE_VERSION,
            "run_id": run_id,
            "mode": mode,
            "phase": "init",
            "cycle": 1,
            "grill_rounds": 0,
            "plan_fix_attempts": 0,
            "approval": None,
            "escalations": {},
            "kind_override": None,
            "created_at": _now_iso(now),
            "updated_at": _now_iso(now),
            "repo": str(repo),
            "base_branch": base_branch,
            "base_commit": base_commit,
            "current_branch": current or None,
            # Provisional. Renamed to the configured convention once the plan
            # is approved and `kind` is known - see `goatcode branch`.
            "integration_branch": "goatcode/{}/integration".format(run_id),
            "feature_branch": None,
            "temp_root": str(osenv.temp_root() / osenv.run_slug(run_id)),
            "worktrees": {},
            "config": config,
        }
        run = cls(repo, run_id, state)
        run.root.mkdir(parents=True, exist_ok=True)
        run.cycle_dir().mkdir(parents=True, exist_ok=True)
        (run.cycle_dir() / "briefs").mkdir(exist_ok=True)
        (run.cycle_dir() / "reports").mkdir(exist_ok=True)
        osenv.write_text(run.spec_path, spec_text or _placeholder_spec(title))
        osenv.write_text(run.ledger_path, "# goat-code ledger - {}\n\n".format(run_id))
        run.save()
        return run

    @classmethod
    def load(cls, repo, run_id=None):
        repo = pathlib.Path(repo)
        if run_id is None:
            run_id = latest_run_id(repo)
            if run_id is None:
                raise RunError("no runs found under {}".format(runs_dir(repo)))
        path = runs_dir(repo) / run_id / "state.json"
        if not path.exists():
            raise RunError("no such run: {}".format(run_id))
        return cls(repo, run_id, osenv.read_json(path))

    # -- paths -----------------------------------------------------------

    @property
    def root(self):
        return runs_dir(self.repo) / self.run_id

    @property
    def state_path(self):
        return self.root / "state.json"

    @property
    def spec_path(self):
        return self.root / "spec.md"

    @property
    def stack_path(self):
        return self.root / "stack.json"

    @property
    def tasks_path(self):
        return self.root / "tasks.yaml"

    @property
    def ledger_path(self):
        return self.root / "ledger.md"

    @property
    def baseline_path(self):
        return self.root / "baseline-gates.json"

    def cycle_dir(self, cycle=None):
        return self.root / "cycle-{}".format(cycle or self.cycle)

    def brief_path(self, slice_id):
        return self.cycle_dir() / "briefs" / "{}.md".format(slice_id)

    def report_path(self, slice_id):
        return self.cycle_dir() / "reports" / "{}.md".format(slice_id)

    # -- state -----------------------------------------------------------

    @property
    def cycle(self):
        return self.state.get("cycle", 1)

    @property
    def phase(self):
        return self.state.get("phase", "init")

    @property
    def config(self):
        return self.state.get("config", DEFAULT_CONFIG)

    @property
    def base_commit(self):
        return self.state["base_commit"]

    @property
    def integration_branch(self):
        return self.state["integration_branch"]

    @property
    def temp_root(self):
        return pathlib.Path(self.state["temp_root"])

    @property
    def scratch_dir(self):
        """Where agents put throwaway files. Under ``temp_root`` so the guard
        already admits it and reaping the run removes it; an agent with no
        named place invented one in the system temp directory instead."""
        return self.temp_root / "scratch"

    def save(self):
        self.state["updated_at"] = _now_iso()
        osenv.write_json(self.state_path, self.state)

    def set_phase(self, phase):
        if phase not in PHASES:
            raise RunError("unknown phase {!r}".format(phase))
        was = self.state.get("phase")
        self.state["phase"] = phase
        self.save()
        if phase == was:
            return
        debuglog.log("phase", was=was, now=phase, cycle=self.cycle)
        # Not behind `debug`. Across eleven recorded runs debug was never on,
        # so no log.txt was ever written and nothing says where a run's hours
        # went. The ledger is always written, so phase timing belongs here.
        from . import ledger

        ledger.append(self, "phase {} -> {}".format(was, phase))

    # -- counters, all capped in code rather than in prose ---------------

    @property
    def grill_rounds(self):
        return self.state.get("grill_rounds", 0)

    def bump_grill_round(self):
        """Count a completed question round. Returns the new total."""
        self.state["grill_rounds"] = self.grill_rounds + 1
        self.save()
        return self.state["grill_rounds"]

    def grill_exhausted(self):
        return self.grill_rounds >= self.config.get("max_grill_rounds", 3)

    @property
    def plan_fix_attempts(self):
        return self.state.get("plan_fix_attempts", 0)

    def bump_plan_fix(self):
        self.state["plan_fix_attempts"] = self.plan_fix_attempts + 1
        self.save()
        return self.state["plan_fix_attempts"]

    def plan_fixes_exhausted(self):
        return self.plan_fix_attempts >= self.config.get("max_plan_fix_attempts", 2)

    def dispatch_attempts(self, key):
        """How often the dispatch ``key`` names has been handed to an agent."""
        return self.state.get("dispatch_attempts", {}).get(key, 0)

    def bump_dispatch(self, key):
        recorded = self.state.setdefault("dispatch_attempts", {})
        recorded[key] = recorded.get(key, 0) + 1
        self.save()
        return recorded[key]

    def escalations(self, slice_id=None):
        recorded = self.state.setdefault("escalations", {})
        return recorded if slice_id is None else recorded.get(slice_id, 0)

    def escalate(self, slice_id):
        """Record one model escalation for a slice. Returns the new count."""
        recorded = self.state.setdefault("escalations", {})
        recorded[slice_id] = recorded.get(slice_id, 0) + 1
        self.save()
        return recorded[slice_id]

    # -- what kind of change this is --------------------------------------

    @property
    def kind_override(self):
        return self.state.get("kind_override")

    def set_kind_override(self, kind):
        if kind is not None and kind not in KINDS:
            raise RunError("kind must be one of {}, not {!r}".format(", ".join(KINDS), kind))
        self.state["kind_override"] = kind
        self.save()
        return kind

    def kind(self, doc=None):
        """feature or bugfix. An explicit --kind beats the planner's guess."""
        if self.kind_override:
            return self.kind_override
        declared = (doc or {}).get("kind")
        return declared if declared in KINDS else DEFAULT_KIND

    def wants_progress(self):
        return bool(self.config.get("write_progress", True))

    def wants_e2e(self, doc=None):
        return self.config.get("write_e2e_tests", True) and self.kind(doc) == "feature"

    def wants_classification(self):
        return bool((self.config.get("classifier") or {}).get("enabled", True))

    @property
    def classification(self):
        """The final classification, once one has been recorded."""
        return self.state.get("classification")

    @property
    def workflow(self):
        """Which pipeline this run gets.

        Absent classification means the full pipeline: that is what every run
        did before the classifier existed, and turning it off must not
        quietly buy less verification.
        """
        return self.state.get("workflow") or "PLANNED_DEVELOPMENT"

    def set_classification(self, final, selected):
        self.state["classification"] = dict(final)
        self.state["workflow"] = selected
        self.save()

    # -- the feature branch ------------------------------------------------

    @property
    def feature_branch(self):
        """The named branch the work lands on, once it has been created."""
        return self.state.get("feature_branch")

    def branch_values(self, doc=None, now=None):
        """Placeholder values for the branch template."""
        stamp = now or datetime.datetime.now()
        doc = doc or {}
        author = osenv.git(["config", "user.name"], cwd=self.repo).out
        return {
            "kind": self.kind(doc),
            "slug": slugify(doc.get("goal") or self.run_id, limit=40),
            "run_id": self.run_id,
            "date": stamp.strftime("%Y%m%d"),
            "time": stamp.strftime("%H%M%S"),
            "user": slugify(author, limit=20) if author else "unknown",
        }

    def proposed_branch(self, doc=None, now=None):
        template = self.config.get("branch_template") or "{kind}/{slug}"
        return render_branch_name(template, self.branch_values(doc, now))

    def adopt_branch(self, name):
        """Record ``name`` as both the feature branch and the merge target."""
        self.state["feature_branch"] = name
        self.state["integration_branch"] = name
        self.save()
        return name

    # -- the approval gate -----------------------------------------------

    @property
    def approval(self):
        return self.state.get("approval")

    def set_approval(self, decision):
        if decision not in ("approved", "revise", "aborted", None):
            raise RunError("unknown approval decision {!r}".format(decision))
        self.state["approval"] = decision
        self.save()
        return decision

    def gate_applies(self):
        """Whether this cycle needs the user to approve the plan.

        A high-risk classification forces the gate on regardless of config:
        `approval_gate: never` is the user waiving review for ordinary work,
        not for a change the deterministic rules flagged as touching
        authentication, secrets or production.
        """
        if workflowmod.wants_approval(self.workflow):
            return True

        gate = self.config.get("approval_gate", "chat")
        if gate == "never":
            return False
        if gate == "always":
            return True
        return self.state.get("mode") == "chat" and self.cycle == 1

    def needs_approval(self):
        return self.gate_applies() and self.approval != "approved"

    def advance_cycle(self):
        """Move to the next cycle, creating its directory. Returns the number."""
        self.state["cycle"] = self.cycle + 1
        # Per-cycle counters start over; grill_rounds does not, because
        # replan cycles never grill.
        self.state["plan_fix_attempts"] = 0
        self.state["approval"] = None
        # The merge record describes the last cycle's integration. Left in
        # place, derive_phase reads it as a clean merge, skips synthesize,
        # and verify judges the previous cycle's ref.
        self.state.pop("merge", None)
        self.cycle_dir().mkdir(parents=True, exist_ok=True)
        (self.cycle_dir() / "briefs").mkdir(exist_ok=True)
        (self.cycle_dir() / "reports").mkdir(exist_ok=True)
        self.save()
        return self.cycle

    def cycles_exhausted(self):
        return self.cycle > self.config.get("max_cycles", 3)

    def record_worktree(self, slice_id, path):
        self.state.setdefault("worktrees", {})[slice_id] = str(path)
        self.save()

    def forget_worktree(self, slice_id):
        self.state.get("worktrees", {}).pop(slice_id, None)
        self.save()

    def append_spec(self, section):
        """Append a clarification section to the spec, keeping it the record."""
        existing = osenv.read_text(self.spec_path) if self.spec_path.exists() else ""
        prefix = "" if existing.endswith("\n\n") or existing == "" else "\n\n"
        osenv.append_text(self.spec_path, prefix + section.rstrip() + "\n")

    def summary(self):
        """Compact dict for ``goatcode status``."""
        return {
            "run_id": self.run_id,
            "phase": self.phase,
            "cycle": self.cycle,
            "max_cycles": self.config.get("max_cycles", 3),
            "mode": self.state.get("mode"),
            "grill_rounds": self.grill_rounds,
            "approval": self.approval,
            "kind_override": self.kind_override,
            "base_branch": self.state.get("base_branch"),
            "base_commit": (self.base_commit or "")[:7],
            "integration_branch": self.integration_branch,
            "worktrees": self.state.get("worktrees", {}),
            "guard_violations": len(guard.violations(self.root)),
            "updated_at": self.state.get("updated_at"),
        }


def _unique_run_id(repo, run_id):
    """Two runs started in the same second must not share a directory."""
    directory = runs_dir(repo)
    if not (directory / run_id).exists():
        return run_id
    for suffix in range(2, 100):
        candidate = "{}-{}".format(run_id, suffix)
        if not (directory / candidate).exists():
            return candidate
    raise RunError("cannot allocate a run id for {}".format(run_id))


def latest_run_id(repo):
    """Most recently created run id, or None."""
    directory = runs_dir(repo)
    if not directory.is_dir():
        return None
    candidates = sorted(p.name for p in directory.iterdir() if (p / "state.json").exists())
    return candidates[-1] if candidates else None


def list_runs(repo):
    """All runs, oldest first, as summary dicts."""
    directory = runs_dir(repo)
    if not directory.is_dir():
        return []
    out = []
    for entry in sorted(directory.iterdir()):
        if not (entry / "state.json").exists():
            continue
        out.append(Run.load(repo, entry.name).summary())
    return out


def _now_iso(now=None):
    return (now or datetime.datetime.now()).replace(microsecond=0).isoformat()


def _placeholder_spec(title):
    return "\n".join(
        [
            "# {}".format(title),
            "",
            "## Goal",
            "",
            title,
            "",
            "## Requirements",
            "",
            "_Captured from the chat prompt; the planner will grill for the rest._",
            "",
        ]
    )

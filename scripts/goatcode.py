#!/usr/bin/env python3
"""goat-code command line - the deterministic half of the pipeline.

Everything mechanical lives behind this one entry point so the agents spend
their tokens on judgement instead of rediscovering git plumbing.

    python goatcode.py init --prompt "add magic-link login"
    python goatcode.py plan validate
    python goatcode.py wave next
    python goatcode.py worktree create S1
    python goatcode.py brief S1
    python goatcode.py merge
    python goatcode.py gates run
    python goatcode.py verify-package
    python goatcode.py finish

Run ``python goatcode.py --help`` for the full list. Every subcommand accepts
``--json`` for machine-readable output and ``--run <id>`` to target a run
other than the most recent one.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from goatcode import (  # noqa: E402
    brief as briefmod,
    configure as configuremod,
    debuglog,
    diffpkg,
    dispatch as dispatchmod,
    gates as gatesmod,
    guard as guardmod,
    ledger as ledgermod,
    machine as machinemod,
    merge as mergemod,
    progress as progressmod,
    miniyaml,
    osenv,
    report as reportmod,
    run as runmod,
    schema,
    stack as stackmod,
    stats as statsmod,
    tasks as tasksmod,
    worktree as worktreemod,
)
from goatcode.run import Run, RunError  # noqa: E402

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_NEEDS_ANSWER = 3


class CliError(RuntimeError):
    """A problem worth reporting to the caller without a traceback."""


class NeedsBaseChoice(CliError):
    """`init` cannot pick a base branch on its own and must ask.

    Raised before anything is created, so answering it costs nothing to redo.
    The caller - the orchestrator skill, or `cmd_run` - puts ``question`` to
    the user and re-runs `init --base <answer>`.
    """

    def __init__(self, question, command="init"):
        self.question = question
        options = "\n".join(
            "  {}) {}".format(index, option["label"])
            for index, option in enumerate(question["options"], 1)
        )
        super().__init__(
            "{}\n{}\n{}\n\nre-run with: {} --base <branch>".format(
                question["question"], question["context"], options, command
            )
        )


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def emit(args, payload, text):
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
    elif text:
        print(text)


def resolve_repo(args):
    """The main work tree, where .goatcode/ lives.

    Deliberately not ``repo_root``: executor agents run inside their own
    linked worktree, and every command they issue must still reach the run
    state in the main repository.
    """
    start = pathlib.Path(getattr(args, "repo", None) or pathlib.Path.cwd())
    # Asked before git is: a sandbox made inside some other checkout would
    # otherwise resolve to that checkout, and the session stands in the
    # sandbox, one level above the clone it is driving.
    if (start / SANDBOX_REPO / runmod.GOATCODE_DIR).is_dir():
        start = start / SANDBOX_REPO
    root = osenv.main_repo_root(start)
    if root is None:
        raise CliError("not inside a git repository (run 'git init' first)")
    _enter_sandbox(root)
    return root


#: The clone's directory name inside a sandbox. Fixed, because every later
#: command has to find the repository from the sandbox with nothing to go on.
SANDBOX_REPO = "repo"


def _enter_sandbox(repo):
    """Keep a sandboxed run's worktrees and temp files next to its clone.

    Set on ``os.environ`` rather than threaded through as arguments because
    ``osenv`` already hands the environment to every subprocess - gates,
    dependency installs, headless agents - and ``osenv.temp_root`` already
    honours ``GOATCODE_TEMP_ROOT``. Re-derived on every invocation from the
    config, since nothing else survives from one command to the next.
    """
    try:
        sandboxed = runmod.load_config(repo).get("sandbox")
    except (RunError, miniyaml.YamlError):
        # A broken config is reported by whichever command needs it.
        return
    if not sandboxed:
        return
    sandbox = pathlib.Path(repo).parent
    tmp = sandbox / "tmp"
    tmp.mkdir(exist_ok=True)
    os.environ["GOATCODE_TEMP_ROOT"] = str(sandbox)
    for name in ("TEMP", "TMP", "TMPDIR"):
        os.environ[name] = str(tmp)


def _clone_sandbox(args):
    """Shallow-clone ``args.clone`` into ``./repo`` and mark it a sandbox.

    Returns the clone's path. Depth 1 because a run only ever forks from the
    tip it was given; history is download time and disk for nothing.
    """
    sandbox = pathlib.Path.cwd()
    spec = pathlib.Path(args.spec).resolve() if args.spec else None
    # Before the clone, not after: a typo in the spec path should not cost a
    # download and leave a directory that is no longer empty.
    if spec is not None and not spec.exists():
        raise CliError("no spec file at {}".format(args.spec))
    if spec is None and not args.prompt:
        raise CliError('pass --prompt "..." or --spec <file>')

    strays = sorted(
        entry.name
        for entry in sandbox.iterdir()
        if not entry.name.startswith(".") and entry.resolve() != spec
    )
    if strays and not args.force:
        raise CliError(
            "--clone wants an empty directory, and this one holds: {}{}\n"
            "Start from an empty one, or pass --force.".format(
                ", ".join(strays[:5]), "" if len(strays) <= 5 else " (+{} more)".format(len(strays) - 5)
            )
        )

    repo = sandbox / SANDBOX_REPO
    argv = ["clone", "--depth", "1"]
    if args.base:
        argv += ["--branch", args.base]
    result = osenv.git(argv + [args.clone, str(repo)], cwd=sandbox)
    if not result.ok:
        raise CliError("could not clone {}: {}".format(args.clone, result.stderr.strip()))

    # manage_gitignore off: the clone exists only for this run, and an
    # uncommitted .gitignore edit in it is noise in the one tree the user
    # will push from. .git/info/exclude hides .goatcode/ either way.
    osenv.write_text(
        runmod.goatcode_dir(repo) / "config.yaml",
        "# written by `init --clone`: worktrees and temp files stay in the parent directory\n"
        "sandbox: true\n"
        "manage_gitignore: false\n",
    )
    _enter_sandbox(repo)
    return repo


def resolve_run(args, repo=None):
    """Load the run. Pass ``repo`` when the caller already resolved it -
    locating the repository costs a subprocess."""
    repo = repo or resolve_repo(args)
    try:
        run = Run.load(repo, getattr(args, "run", None))
    except RunError as exc:
        raise CliError(str(exc))
    _start_trace(run)
    return run


def _start_trace(run):
    """Point the debug trace at this run, if debug is on.

    Config is read from the run's own state, so a run started with debug on
    keeps tracing even when the environment does not say so.
    """
    debuglog.configure(run.config.get("debug", False))
    if debuglog.enabled() and debuglog.target() is None:
        debuglog.attach(run.root)


def load_plan(run):
    try:
        return tasksmod.load(run.tasks_path)
    except tasksmod.TaskError as exc:
        raise CliError(str(exc))
    except miniyaml.YamlError as exc:
        raise CliError("{} is not valid YAML: {}".format(run.tasks_path, exc))


def load_stack(run):
    path = pathlib.Path(run.stack_path)
    return osenv.read_json(path) if path.exists() else {}


# --------------------------------------------------------------------------
# run - the whole pipeline, with no Claude Code session
# --------------------------------------------------------------------------


def claude_bin(args):
    """The claude executable: --claude-bin, else claude_bin in the config.

    The flag defaulted to "claude", so the config's setting never won - while
    the driver's docs said it was read on every start.
    """
    if args.claude_bin:
        return args.claude_bin
    try:
        return runmod.load_config(resolve_repo(args)).get("claude_bin") or "claude"
    except (CliError, RunError):
        # No repository yet (init --clone makes one), or a config `init`
        # will report properly; the probe only needs a name to try.
        return "claude"


def cmd_run(args):
    from goatcode import agentcli, driver as drivermod

    binary = claude_bin(args)
    version = agentcli.available({"claude_bin": binary})
    if not version:
        raise CliError(
            "cannot run {!r}. Install the Claude Code CLI "
            "(https://claude.com/claude-code), or pass --claude-bin.".format(binary)
        )

    console = drivermod.Console(quiet=args.quiet)

    if not args.resume:
        try:
            code = cmd_init(args)
        except NeedsBaseChoice as exc:
            # Nothing has been built yet, so answering and starting over is
            # free. The prompter already knows how to take the recommendation
            # under --yes and how to refuse when there is no terminal.
            try:
                args.base = drivermod.Prompter(console, yes=args.yes).answers([exc.question])[0][1]
            except drivermod.DriverError as err:
                raise CliError(str(err))
            console.write("base branch: {}".format(args.base))
            code = cmd_init(args)
        if code != EXIT_OK:
            return code

    repo = resolve_repo(args)
    run = resolve_run(args, repo)
    config = drivermod.live_settings(run)
    if config.get("permission_mode") != run.config.get("permission_mode"):
        console.write(
            "permission_mode: {} from .goatcode/config.yaml (this run started with {})".format(
                config.get("permission_mode"), run.config.get("permission_mode")
            )
        )
    if args.max_cost:
        config["max_cost_usd"] = args.max_cost
    if args.claude_bin:
        config["claude_bin"] = args.claude_bin
    config["extra_args"] = args.claude_arg or []

    console.write("goat-code {} | {} | {}".format(run.run_id, version, repo))
    driver = drivermod.Driver(
        repo,
        drivermod.claude_backend(repo, config),
        console=console,
        prompter=drivermod.Prompter(console, yes=args.yes),
    )

    try:
        final = driver.loop()
    except drivermod.DriverError as exc:
        raise CliError(str(exc))
    except KeyboardInterrupt:
        console.write("")
        console.write("interrupted. `goatcode run --resume` picks up where this stopped.")
        return EXIT_FAIL

    cost = sum(r.cost_usd or 0 for r in driver.receipts)
    if cost:
        console.write("{} dispatches, ${:.2f}".format(len(driver.receipts), cost))
    return EXIT_OK if final.get("outcome") == "done" else EXIT_FAIL


# --------------------------------------------------------------------------
# init
# --------------------------------------------------------------------------


def _pin_base_branch(args, repo, command="init"):
    """Settle which branch this repository's runs fork from, once and for all.

    Returns the branch name if this call recorded it, else None.

    ``--base`` is the answer channel, whoever is asking: the orchestrator
    after an `AskUserQuestion`, the driver after a terminal prompt, or a
    person who already knows. ``--force`` means the same here as everywhere
    else - proceed - so it takes the recommended answer rather than asking.
    """
    configured = runmod.load_config(repo).get("base_branch")
    if args.base:
        if not runmod.branch_tip(repo, args.base):
            raise CliError("no branch named {} in this repository".format(args.base))
        runmod.record_base_branch(repo, args.base)
        return args.base

    choice = runmod.base_choice(repo, configured)
    if choice["question"] and not args.force:
        raise NeedsBaseChoice(choice["question"], command)
    if choice["record"] and choice["branch"]:
        runmod.record_base_branch(repo, choice["branch"])
        return choice["branch"]
    return None


def cmd_init(args):
    if getattr(args, "clone", None):
        args.repo = str(_clone_sandbox(args))
        # `run` calls init a second time after a base-branch question; the
        # clone is already there by then.
        args.clone = None
    repo, problems = runmod.preflight(getattr(args, "repo", None))
    if repo is None:
        raise CliError(problems[0])
    if problems and not args.force:
        raise CliError(
            "preflight failed:\n  - " + "\n  - ".join(problems) + "\n\nFix these, or pass --force."
        )

    spec_text = ""
    title = args.prompt or "feature"
    if args.spec:
        spec_path = pathlib.Path(args.spec)
        if not spec_path.exists():
            raise CliError("no spec file at {}".format(spec_path))
        spec_text = osenv.read_text(spec_path)
        title = _spec_title(spec_text) or spec_path.stem
    elif not args.prompt:
        raise CliError("pass --prompt \"...\" or --spec <file>")

    # Settled before anything is built. The integration worktree and the
    # baseline gates are both measured against the base commit, and installing
    # a project's dependencies is the most expensive thing init does - so the
    # one question that can change the base is asked before any of it.
    base_recorded = _pin_base_branch(args, repo)

    runmod.ensure_ignored(repo)
    gitignored = False
    if runmod.load_config(repo).get("manage_gitignore", True):
        gitignored = runmod.ensure_gitignore(repo)
    worktreemod.reap_orphans(repo)

    run = Run.create(repo, title, "spec" if args.spec else "chat", spec_text=spec_text)
    _start_trace(run)
    profile = stackmod.write(
        repo, run.stack_path, project_dir=run.config.get("project_dir"), commands=run.config.get("commands")
    )
    if not stackmod.usable(profile):
        problems.append(
            "no test command detected - the gates check nothing until there is one; "
            "set commands.test in .goatcode/config.yaml, then run "
            "`goatcode.py stack detect` so this run picks it up"
        )

    baseline = None
    integration = None
    if not args.no_baseline:
        integration, _branch = worktreemod.create_integration(run)
        setup = worktreemod.run_setup(run, integration, profile)
        if setup is not None and not setup.ok:
            run.state["setup_warning"] = setup.stderr.strip()[-2000:] or setup.stdout.strip()[-2000:]
            run.save()
        baseline = gatesmod.capture_baseline(run, integration, profile=profile)

    if args.kind:
        run.set_kind_override(args.kind)
    diverged = runmod.divergence(repo, run.state["base_branch"])
    if diverged:
        run.state["divergence"] = diverged
        run.save()

    run.set_phase("grill")
    ledgermod.append(
        run,
        "run started ({} mode) off {} at {}".format(
            run.state["mode"], run.state["base_branch"], run.base_commit[:7]
        ),
    )

    payload = {
        "run_id": run.run_id,
        "run_dir": str(run.root),
        "spec": str(run.spec_path),
        "stack": str(run.stack_path),
        "tasks": str(run.tasks_path),
        "base_commit": run.base_commit,
        "base_branch": run.state["base_branch"],
        "integration_branch": run.integration_branch,
        "integration_worktree": str(integration) if integration else None,
        "stack_summary": stackmod.summary_line(profile),
        "specialist_skills": profile.get("specialist_skills", []),
        "baseline": (baseline or {}).get("summary"),
        "gitignore_updated": gitignored,
        "base_branch_recorded": base_recorded,
        "debug_log": str(debuglog.target()) if debuglog.target() else None,
        "divergence": diverged,
        "kind_override": run.kind_override,
        "warnings": problems,
    }

    lines = [
        "run {} ready".format(run.run_id),
        "  dir:    {}".format(run.root),
        "  spec:   {}".format(run.spec_path),
        "  stack:  {}".format(stackmod.summary_line(profile)),
        "  skills: {}".format(", ".join(profile.get("specialist_skills") or []) or "-"),
        "  base:   {} on {}{}".format(
            run.base_commit[:7],
            run.state["base_branch"],
            " (recorded in .goatcode/config.yaml)" if base_recorded else "",
        ),
        "  you:    {}".format(run.state.get("current_branch") or "(detached)"),
        "  branch: {}".format(run.integration_branch),
    ]
    if diverged:
        lines.append("")
        lines.append(
            "you are on {}, which has {} commit(s) that {} does not - they are"
            " NOT included in this run:".format(
                diverged["branch"], len(diverged["commits"]), diverged["base"]
            )
        )
        for entry in diverged["commits"][:5]:
            lines.append("  {}".format(entry))
        if len(diverged["commits"]) > 5:
            lines.append("  (+{} more)".format(len(diverged["commits"]) - 5))
    if gitignored:
        lines.append("")
        lines.append(
            "added goat-code's entries to .gitignore - an uncommitted change in "
            "your tree, left for you to review and commit"
        )
    if baseline:
        lines.append("")
        lines.append(gatesmod.render(baseline))
    if problems:
        lines.append("")
        lines.append("proceeding despite: " + "; ".join(problems))
    emit(args, payload, "\n".join(lines))
    return EXIT_OK


def _spec_title(text):
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return None


# --------------------------------------------------------------------------
# stack
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# setup
# --------------------------------------------------------------------------


def cmd_setup(args):
    """Settle a repository's goat-code settings without starting a run.

    Everything here the first `init` would otherwise do or discover
    mid-run, moved earlier so it can be read and edited first. It creates
    no run, worktree or branch, and the files it leaves are ones the
    preflight already accepts, so the next `init` starts as if it had not
    happened - except with the settings in place.
    """
    repo = resolve_repo(args)
    warnings, problems = [], []
    fresh = not (runmod.goatcode_dir(repo) / "config.yaml").exists()
    try:
        added = configuremod.write_config(repo)
    except configuremod.SetupError as exc:
        raise CliError(str(exc))
    # After the template, so the recorded branch replaces its documented
    # `base_branch: null` rather than landing in a file with no comments.
    recorded = _pin_base_branch(args, repo, command="setup")
    config = runmod.load_config(repo)

    excluded = runmod.ensure_ignored(repo)
    gitignored = runmod.ensure_gitignore(repo) if config.get("manage_gitignore", True) else False

    commands = config.get("commands")
    try:
        runmod.check_commands(repo, config)
    except RunError as exc:
        # Reported, then detected without them: init would refuse them anyway.
        problems.append(str(exc))
        commands = None
    profile = stackmod.detect(repo, project_dir=config.get("project_dir"), commands=commands)
    if not stackmod.usable(profile):
        warnings.append(
            "no test command detected - a run's gates would check nothing; "
            "set commands.test in .goatcode/config.yaml"
        )

    hook, problem = configuremod.hook_interpreter(config)
    if problem:
        problems.append(problem)

    # The path this process was started by is how the orchestrator spells it.
    invoked = sys.argv[0] if pathlib.Path(sys.argv[0]).name == "goatcode.py" else None
    rules = configuremod.allow_rules(config, invoked)
    try:
        allowed = configuremod.add_allow_rules(repo, rules)
    except configuremod.SetupError as exc:
        allowed = []
        warnings.append(str(exc))

    gates = {name: argv for name, argv in (profile.get("commands") or {}).items() if argv}
    payload = {
        "ok": not problems,
        "repo": str(repo),
        "config": str(runmod.goatcode_dir(repo) / "config.yaml"),
        "added_keys": added,
        "base_branch": config.get("base_branch"),
        "base_branch_recorded": recorded,
        "exclude_updated": excluded,
        "gitignore_updated": gitignored,
        "stack_summary": stackmod.summary_line(profile),
        "commands": gates,
        "python": {"hook": hook, "commands": dispatchmod.interpreter_for(config)},
        "allow_rules": rules,
        "allow_rules_added": allowed,
        "settings": str(repo / configuremod.SETTINGS),
        "warnings": warnings,
        "problems": problems,
    }

    lines = ["goat-code setup in {}".format(repo)]
    if fresh:
        state = " written, every setting documented at its default"
    elif added:
        state = ", added {}".format(", ".join(added))
    else:
        state = " already has every setting"
    lines.append("  config: .goatcode/config.yaml{}".format(state))
    lines.append("  base:   {}{}".format(
        config.get("base_branch") or "(none found)", " (recorded)" if recorded else ""
    ))
    if gitignored:
        lines.append("  git:    added goat-code's entries to .gitignore - uncommitted, yours to review")
    lines.append("  stack:  {}".format(stackmod.summary_line(profile)))
    for name, argv in gates.items():
        lines.append("    {}: {}".format(name, stackmod.command_text(argv)))
    lines.append("  python: {} for the guard hook, `{}` in commands".format(
        hook or "(none that runs)", dispatchmod.interpreter_for(config)
    ))
    lines.append("  allow:  {} in {}".format(
        "{} rule(s) added".format(len(allowed)) if allowed else "nothing new", configuremod.SETTINGS.as_posix()
    ))
    lines += ["    {}".format(rule) for rule in allowed]
    for label, entries in (("warning", warnings), ("problem", problems)):
        lines += ["{}: {}".format(label, entry) for entry in entries]
    lines.append("no run was started; /goat-code or `goatcode run` starts one")
    emit(args, payload, "\n".join(lines))
    return EXIT_FAIL if problems else EXIT_OK


def cmd_stack(args):
    repo = resolve_repo(args)
    if args.stack_command == "detect":
        try:
            run = Run.load(repo, getattr(args, "run", None))
            target = run.stack_path
        except RunError:
            target = None
        try:
            config = runmod.check_commands(repo, runmod.load_config(repo))
        except RunError as exc:
            raise CliError(str(exc))
        profile = stackmod.detect(repo, project_dir=config.get("project_dir"), commands=config.get("commands"))
        if target:
            osenv.write_json(target, profile)
        emit(args, profile, stackmod.summary_line(profile))
        return EXIT_OK
    if args.stack_command == "show":
        run = resolve_run(args, repo)
        profile = load_stack(run)
        emit(args, profile, stackmod.summary_line(profile))
        return EXIT_OK
    raise CliError("unknown stack command")


# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------


def cmd_plan(args):
    run = resolve_run(args)
    if args.plan_command == "validate":
        try:
            doc = load_plan(run)
        except CliError as exc:
            emit(args, {"ok": False, "errors": [str(exc)], "warnings": []}, "ERROR: {}".format(exc))
            return EXIT_FAIL
        report = schema.validate(doc)
        emit(args, report.as_dict(), report.text())
        return EXIT_OK if report.ok else EXIT_FAIL

    if args.plan_command == "show":
        doc = load_plan(run)
        emit(args, doc, tasksmod.render_table(doc))
        return EXIT_OK

    if args.plan_command == "waves":
        doc = load_plan(run)
        layout = tasksmod.waves(doc)
        text = "\n".join(
            "wave {}: {}".format(i + 1, ", ".join(group)) for i, group in enumerate(layout)
        )
        emit(args, {"waves": layout}, text or "(no waves; check for a dependency cycle)")
        return EXIT_OK

    raise CliError("unknown plan command")


# --------------------------------------------------------------------------
# waves and tasks
# --------------------------------------------------------------------------


def cmd_wave(args):
    run = resolve_run(args)
    doc = load_plan(run)
    if args.wave_command == "next":
        ready = tasksmod.ready(doc)
        limit = args.limit or run.config.get("parallel", 3)
        batch = ready[:limit]
        default_model = run.config.get("models", {}).get("executor", "haiku")
        payload = {
            "ready": batch,
            "deferred": ready[limit:],
            "remaining": tasksmod.remaining(doc),
            "counts": tasksmod.counts(doc),
            "parallel_limit": limit,
            # Which model to dispatch each executor on, so the orchestrator
            # does not have to look each slice up separately.
            "models": {
                slice_id: (tasksmod.get(doc, slice_id).get("model") or default_model)
                for slice_id in batch
            },
            "escalated_model": run.config.get("models", {}).get("executor_escalated", "sonnet"),
        }
        text = " ".join(
            "{} ({})".format(slice_id, payload["models"][slice_id]) for slice_id in batch
        )
        if not batch and payload["remaining"]:
            text = "(nothing ready; blocked on {})".format(", ".join(payload["remaining"]))
        elif not batch:
            text = "(all slices finished)"
        emit(args, payload, text)
        return EXIT_OK
    raise CliError("unknown wave command")


def cmd_task(args):
    run = resolve_run(args)
    if args.task_command == "set":
        value = _coerce(args.value, args.type)
        try:
            previous = tasksmod.set_field(run.tasks_path, args.slice, args.field, value)
        except tasksmod.TaskError as exc:
            raise CliError(str(exc))
        emit(
            args,
            {"slice": args.slice, "field": args.field, "value": value, "previous": previous},
            "{}.{} = {}".format(args.slice, args.field, value),
        )
        return EXIT_OK

    if args.task_command == "status":
        try:
            previous = tasksmod.set_status(run.tasks_path, args.slice, args.value)
        except tasksmod.TaskError as exc:
            raise CliError(str(exc))
        emit(
            args,
            {"slice": args.slice, "status": args.value, "previous": previous},
            "{}: {} -> {}".format(args.slice, previous, args.value),
        )
        return EXIT_OK

    if args.task_command == "commits":
        commits = tasksmod.record_commits(run.tasks_path, args.slice, base=args.base, head=args.head)
        emit(args, {"slice": args.slice, "commits": commits}, "{}: {}".format(args.slice, commits))
        return EXIT_OK

    if args.task_command == "show":
        doc = load_plan(run)
        try:
            item = tasksmod.get(doc, args.slice)
        except tasksmod.TaskError as exc:
            raise CliError(str(exc))
        emit(args, item, miniyaml.dumps(item))
        return EXIT_OK

    raise CliError("unknown task command")


def _coerce(text, kind):
    if kind == "str":
        return text
    if kind == "int":
        return int(text)
    if kind == "bool":
        return text.strip().lower() in ("1", "true", "yes", "on")
    if kind == "json":
        return json.loads(text)
    if text.lower() in ("null", "none", "~"):
        return None
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    try:
        return int(text)
    except ValueError:
        return text


# --------------------------------------------------------------------------
# worktrees and briefs
# --------------------------------------------------------------------------


def cmd_worktree(args):
    run = resolve_run(args)
    if args.worktree_command == "create":
        doc = load_plan(run)
        profile = load_stack(run)
        created = []
        for slice_id in args.slices:
            try:
                tasksmod.get(doc, slice_id)
            except tasksmod.TaskError as exc:
                raise CliError(str(exc))
            path, branch, setup = worktreemod.create(
                run, slice_id, setup=not args.no_setup, stack_profile=profile
            )
            tasksmod.record_worktree(
                run.tasks_path, slice_id, path, branch, worktreemod.start_point(run)
            )
            created.append(
                {
                    "slice": slice_id,
                    "path": str(path),
                    "branch": branch,
                    "setup_ok": None if setup is None else setup.ok,
                    "setup_output": "" if setup is None else setup.stderr.strip()[-1000:],
                }
            )
        text = "\n".join("{}  {}  {}".format(c["slice"], c["branch"], c["path"]) for c in created)
        failed = [c for c in created if c["setup_ok"] is False]
        if failed:
            text += "\n\nsetup failed in: {}".format(", ".join(c["slice"] for c in failed))
        emit(args, {"created": created}, text)
        return EXIT_FAIL if failed and args.strict_setup else EXIT_OK

    if args.worktree_command == "integration":
        path, branch = worktreemod.create_integration(run)
        emit(args, {"path": str(path), "branch": branch}, "{}  {}".format(branch, path))
        return EXIT_OK

    if args.worktree_command == "rm":
        removed = [
            slice_id
            for slice_id in args.slices
            if worktreemod.remove(run, slice_id, delete_branch=args.delete_branch)
        ]
        emit(args, {"removed": removed}, "removed: {}".format(", ".join(removed) or "-"))
        return EXIT_OK

    if args.worktree_command == "reap":
        removed = worktreemod.reap(
            run, keep_integration=not args.all, delete_branches=args.delete_branch
        )
        orphans = worktreemod.reap_orphans(run.repo)
        emit(
            args,
            {"removed": removed, "orphans": orphans},
            "removed: {}".format(", ".join(removed) or "-"),
        )
        return EXIT_OK

    if args.worktree_command == "list":
        listed = {str(p): b for p, b in worktreemod.existing(run.repo).items()}
        text = "\n".join("{:<40} {}".format(b or "-", p) for p, b in listed.items())
        emit(args, listed, text)
        return EXIT_OK

    raise CliError("unknown worktree command")


def _stack_for_briefs(run, doc, slice_ids):
    """The stack, re-detected if a wave has since built the thing init missed.

    On the first run of a new project the build system does not exist at init,
    so wave 1's executors are told "not detected" and left to guess. By wave 2
    it does exist - in each slice's own worktree, which starts at the
    integration tip, and the first wave is merged into that before the second
    is dispatched - so the guessing can stop there rather than at the end of
    the run.
    """
    profile = load_stack(run)
    if stackmod.usable(profile):
        return profile
    for slice_id in slice_ids:
        try:
            where = tasksmod.get(doc, slice_id).get("worktree")
        except tasksmod.TaskError:
            continue
        if where and pathlib.Path(where).exists():
            profile = stackmod.fill_gaps(
                where, run.stack_path, project_dir=run.config.get("project_dir")
            )
            if stackmod.usable(profile):
                break
    return profile


def cmd_brief(args):
    run = resolve_run(args)
    doc = load_plan(run)
    profile = _stack_for_briefs(run, doc, args.slices)
    written = []
    for slice_id in args.slices:
        try:
            path = briefmod.write(run, doc, slice_id, profile)
        except KeyError as exc:
            raise CliError(str(exc))
        written.append(str(path))
    emit(args, {"briefs": written}, "\n".join(written))
    return EXIT_OK


# --------------------------------------------------------------------------
# merge, gates, verify
# --------------------------------------------------------------------------


def cmd_merge(args):
    run = resolve_run(args)
    doc = load_plan(run)
    try:
        if args.continue_merge:
            state = mergemod.resume(run, doc)
        else:
            state = mergemod.run_merge(run, doc, reset=args.reset)
    except mergemod.MergeError as exc:
        # Operational state, not a usage mistake: exit 1 so the orchestrator
        # treats it the same as any other "merge is not done yet".
        sys.stderr.write("goatcode: {}\n".format(exc))
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "status": "conflict", "error": str(exc)}, indent=2))
        return EXIT_FAIL

    report = run.cycle_dir() / "merge-report.md"
    payload = dict(state)
    payload["report"] = str(report)
    payload["head"] = mergemod.integration_head(run)

    lines = ["merge {}".format(state["status"])]
    lines.append("  merged:  {}".format(", ".join(state.get("merged") or []) or "-"))
    if state.get("status") == "conflict":
        lines.append("  slice:   {}".format(state.get("conflicted")))
        lines.append("  files:   {}".format(", ".join(state.get("conflicts") or [])))
        lines.append("  worktree:{}".format(state.get("worktree")))
    lines.append("  report:  {}".format(report))
    emit(args, payload, "\n".join(lines))
    return EXIT_FAIL if state.get("status") == "conflict" else EXIT_OK


def cmd_gates(args):
    run = resolve_run(args)
    profile = load_stack(run)
    where = args.cwd or mergemod.state_of(run).get("worktree") or worktreemod.integration_path(run)
    if not pathlib.Path(where).exists():
        raise CliError("nothing to test at {} (create the integration worktree first)".format(where))

    if args.gates_command == "baseline":
        report = gatesmod.capture_baseline(run, where, profile=profile)
        emit(args, report, gatesmod.render(report))
        return EXIT_OK

    if args.gates_command == "run":
        report = gatesmod.run_and_classify(run, where, profile=profile, only=args.only)
        emit(args, report, gatesmod.render(report) + "\n\nwrote {}".format(report["path"]))
        return EXIT_OK if gatesmod.passed(report) else EXIT_FAIL

    raise CliError("unknown gates command")


def cmd_diffpkg(args):
    run = resolve_run(args)
    where = mergemod.state_of(run).get("worktree") or run.repo
    base = args.base or run.base_commit
    head = args.head or mergemod.integration_head(run) or run.integration_branch
    out = pathlib.Path(args.out) if args.out else run.cycle_dir() / "review.diff"
    try:
        path = diffpkg.write(run.repo, base, head, out=out, cwd=where)
    except ValueError as exc:
        raise CliError(str(exc))
    payload = {
        "path": str(path),
        "base": base,
        "head": head,
        "files": diffpkg.changed_files(run.repo, base, head, cwd=where),
    }
    emit(args, payload, str(path))
    return EXIT_OK


def cmd_verify_package(args):
    """Everything the verifier agent needs, in one call."""
    run = resolve_run(args)
    doc = load_plan(run)
    where = mergemod.state_of(run).get("worktree") or worktreemod.integration_path(run)
    if not pathlib.Path(where).exists():
        raise CliError("no integration worktree; run 'goatcode merge' first")

    # The first run of a new project detects nothing at init - the build
    # system is what it is about to create. The integration worktree is the
    # first place that code exists, and it is the tree the gates run in.
    profile = stackmod.fill_gaps(
        where, run.stack_path, project_dir=run.config.get("project_dir")
    )

    head = mergemod.integration_head(run)
    review = diffpkg.write(run.repo, run.base_commit, head, out=run.cycle_dir() / "review.diff", cwd=where)
    report = gatesmod.run_and_classify(
        run, where, profile=profile, changed=diffpkg.changed_files(run.repo, run.base_commit, head, cwd=where)
    )

    criteria = []
    for item in tasksmod.slices(doc):
        for criterion in item.get("acceptance") or []:
            if isinstance(criterion, dict):
                criteria.append(
                    {
                        "slice": item.get("id"),
                        "id": criterion.get("id"),
                        "text": criterion.get("text"),
                        "status": item.get("status"),
                    }
                )

    previous = diffpkg.previous_judgement(run, doc)

    payload = {
        "run_id": run.run_id,
        "cycle": run.cycle,
        "worktree": str(where),
        "base": run.base_commit,
        "head": head,
        "gates": report["path"],
        "gates_blocking": gatesmod.blocking(report),
        "weak_assertions": report.get("weak_assertions") or [],
        "review": str(review),
        "merge_report": str(run.cycle_dir() / "merge-report.md"),
        "spec": str(run.spec_path),
        "tasks": str(run.tasks_path),
        "criteria": criteria,
        "assumptions": doc.get("assumptions") or [],
        "guard_violations": guardmod.violations(run.root),
    }
    payload.update(previous)
    lines = [
        "verify package for {} cycle {}".format(run.run_id, run.cycle),
        "  gates:   {}".format(payload["gates"]),
        "  review:  {}".format(payload["review"]),
        "  merge:   {}".format(payload["merge_report"]),
        "  spec:    {}".format(payload["spec"]),
        "  tasks:   {}".format(payload["tasks"]),
        "  criteria:{} across {} slices".format(len(criteria), len(tasksmod.slices(doc))),
    ]
    if payload["guard_violations"]:
        lines.append(
            "  guard:   {} call(s) refused for reaching outside the repository".format(
                len(payload["guard_violations"])
            )
        )
    lines += ["", gatesmod.render(report)]
    emit(args, payload, "\n".join(lines))
    return EXIT_OK


# --------------------------------------------------------------------------
# the progress log
# --------------------------------------------------------------------------


def cmd_progress(args):
    """The project's cross-run log. Appends; never rewrites."""
    repo = resolve_repo(args)

    if args.progress_command == "show":
        rules = progressmod.constraints(repo)
        found = progressmod.entries(repo) if args.all else progressmod.recent(repo, args.limit)
        payload = {
            "path": str(progressmod.path_for(repo)),
            "count": len(found),
            "entries": found,
            "constraints": rules,
        }
        if args.all:
            joiner = "\n\n{}\n\n".format(progressmod.SEPARATOR)
            text = joiner.join(found) or "(no entries yet)"
        else:
            text = progressmod.planner_view(repo, args.limit) or "(no entries yet)"
        emit(args, payload, text)
        return EXIT_OK

    if args.progress_command == "promote":
        try:
            rules = progressmod.add_constraint(repo, args.text)
        except ValueError as exc:
            raise CliError(str(exc))
        payload = {"path": str(progressmod.constraints_path(repo)), "constraints": rules}
        emit(args, payload, "standing constraints:\n" + "\n".join("- " + r for r in rules))
        return EXIT_OK

    if args.progress_command == "append":
        run = resolve_run(args, repo)
        body = args.text
        if args.body:
            source = pathlib.Path(args.body)
            if not source.exists():
                raise CliError("no entry body at {}".format(source))
            body = osenv.read_text(source)
        try:
            entry = progressmod.append(repo, run, body)
        except ValueError as exc:
            raise CliError(str(exc))

        reportmod.record_role(run, "scribe", "WRITTEN")
        payload = {"path": str(progressmod.path_for(repo)), "entry": entry}
        emit(args, payload, "appended to {}".format(payload["path"]))
        return EXIT_OK

    raise CliError("unknown progress command")


# --------------------------------------------------------------------------
# the feature branch
# --------------------------------------------------------------------------


def cmd_branch(args):
    """Give the run's branch its real name, before any code is written.

    Deferred to here rather than done at init because the name depends on
    `kind` and the goal, which only exist once the plan does.
    """
    run = resolve_run(args)
    doc = load_plan(run)

    if run.feature_branch and not args.rename:
        emit(
            args,
            {"branch": run.feature_branch, "created": False},
            "already on {}".format(run.feature_branch),
        )
        return EXIT_OK

    try:
        proposed = args.name or run.proposed_branch(doc)
    except RunError as exc:
        raise CliError(str(exc))
    name = runmod.unique_branch(run.repo, proposed)

    try:
        worktreemod.create_integration(run)
        worktreemod.rename_branch(run.repo, run.integration_branch, name)
    except worktreemod.WorktreeError as exc:
        raise CliError(str(exc))
    run.adopt_branch(name)
    ledgermod.append(run, "feature branch {} created off {}".format(name, run.state["base_branch"]))

    payload = {
        "branch": name,
        "created": True,
        "base_branch": run.state["base_branch"],
        "base_commit": run.base_commit,
        "collided": name != proposed,
    }
    text = "{} (off {} at {})".format(name, run.state["base_branch"], run.base_commit[:7])
    if payload["collided"]:
        text += "\n{} already existed".format(proposed)
    emit(args, payload, text)
    return EXIT_OK


# --------------------------------------------------------------------------
# the state machine
# --------------------------------------------------------------------------


def cmd_next(args):
    """The single next thing to do. The orchestrator loops on this."""
    run = resolve_run(args)
    action = machinemod.next_action(run, stack_profile=load_stack(run))
    emit(args, action, machinemod.render(action))
    if action["action"] == "stop":
        return EXIT_OK if action.get("outcome") == "done" else EXIT_FAIL
    if action["action"] == "escalate":
        return EXIT_FAIL
    return EXIT_OK


# --------------------------------------------------------------------------
# agent reports
# --------------------------------------------------------------------------


def cmd_report(args):
    """How an agent puts its result back into the run."""
    run = resolve_run(args)
    try:
        if args.role:
            result = reportmod.record_role(
                run, args.role, args.status, detail=args.detail, tests=args.tests,
                profile=load_stack(run),
            )
            text = "{} {}".format(args.role, result["status"].lower())
            if result.get("verdict"):
                text += "\nwrote {}".format(result["verdict"])
        else:
            if not args.slice:
                raise reportmod.ReportError("pass --slice <id> or --role synthesizer")
            result = reportmod.record_slice(
                run,
                args.slice,
                args.status,
                tests=args.tests,
                concerns=args.concerns,
                reason=args.reason,
                head=args.head,
                evidence=reportmod.parse_pairs(args.evidence),
                force=args.force,
                profile=load_stack(run),
            )
            text = "{}: {} (slice now {})".format(
                result["slice"], result["status"], result["slice_status"]
            )
    except reportmod.ReportError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            sys.stderr.write("goatcode: {}\n".format(exc))
        return EXIT_USAGE
    emit(args, result, text)
    return EXIT_OK


def cmd_context(args):
    """Record the user's answer to a slice that reported NEEDS_CONTEXT."""
    run = resolve_run(args)
    try:
        result = reportmod.record_context(run, args.slice, args.answer)
    except reportmod.ReportError as exc:
        raise CliError(str(exc))
    emit(args, result, "{}: answer recorded".format(args.slice))
    return EXIT_OK


def cmd_classify(args):
    """Record how this run was sized. Never fails the run."""
    run = resolve_run(args)
    payload = None
    reason = args.fallback
    if args.file and not reason:
        path = pathlib.Path(args.file)
        if not path.exists():
            reason = "no classification file at {}".format(path)
        else:
            try:
                payload = json.loads(osenv.read_text(path))
            except (OSError, ValueError) as exc:
                reason = "classification file is unreadable: {}".format(exc)
    result = reportmod.record_classification(run, payload, reason=reason)
    text = "{}/{} -> {}".format(
        result["classification"]["complexity"],
        result["classification"]["risk"],
        result["workflow"],
    )
    if result["fallback"]:
        text += "  (fallback: {})".format(result["fallback"])
    emit(args, result, text)
    return EXIT_OK


def cmd_answer(args):
    """Record the user's answers to a grill round."""
    run = resolve_run(args)
    path = (
        pathlib.Path(args.questions)
        if args.questions
        else dispatchmod.questions_path(run, run.grill_rounds + 1)
    )
    try:
        answers = reportmod.parse_pairs(args.pairs)
        notes = reportmod.parse_pairs(args.note)
        if args.file:
            loaded = miniyaml.load(args.file) or {}
            if not isinstance(loaded, dict):
                raise reportmod.ReportError("{} must contain a mapping of QID to answer".format(args.file))
            merged = {str(k): str(v) for k, v in loaded.items()}
            merged.update(answers)
            answers = merged
        result = reportmod.record_answers(run, path, answers, notes=notes, free_text=args.free)
    except (reportmod.ReportError, miniyaml.YamlError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            sys.stderr.write("goatcode: {}\n".format(exc))
        return EXIT_USAGE

    text = "round {} recorded ({} answered, {} left to the planner)".format(
        result["round"], result["answered"], len(result["unanswered"])
    )
    emit(args, result, text)
    return EXIT_OK


def cmd_approve(args):
    run = resolve_run(args)
    decision = "approved" if args.yes else "aborted" if args.abort else "revise"
    try:
        result = reportmod.record_approval(run, decision, feedback=args.revise)
    except reportmod.ReportError as exc:
        raise CliError(str(exc))
    if decision == "aborted":
        worktreemod.reap(run, keep_integration=False)
        run.set_phase("aborted")
    emit(args, result, "plan {}".format(decision))
    return EXIT_OK


def cmd_verdict(args):
    run = resolve_run(args)
    try:
        result = reportmod.require_verdict(run)
    except reportmod.ReportError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            sys.stderr.write("goatcode: {}\n".format(exc))
        return EXIT_USAGE

    payload = {
        "verdict": result,
        "cycle": run.cycle,
        "path": str(run.cycle_dir() / "verdict.md"),
    }
    emit(args, payload, "VERDICT: {}".format(result))
    return EXIT_OK if result == "PASS" else EXIT_FAIL


# --------------------------------------------------------------------------
# lifecycle
# --------------------------------------------------------------------------


def cmd_status(args):
    repo = resolve_repo(args)
    if args.all:
        summaries = runmod.list_runs(repo)
        text = "\n".join(
            "{:<34} {:<10} cycle {}/{}".format(s["run_id"], s["phase"], s["cycle"], s["max_cycles"])
            for s in summaries
        )
        emit(args, {"runs": summaries}, text or "(no runs yet)")
        return EXIT_OK

    run = resolve_run(args, repo)
    summary = run.summary()
    lines = [
        "run {}".format(run.run_id),
        "  phase:  {}".format(summary["phase"]),
        "  cycle:  {}/{}".format(summary["cycle"], summary["max_cycles"]),
        "  mode:   {}".format(summary["mode"]),
        "  base:   {} on {}".format(summary["base_commit"], summary["base_branch"]),
        "  branch: {}".format(summary["integration_branch"]),
    ]
    if pathlib.Path(run.tasks_path).exists():
        doc = load_plan(run)
        summary["counts"] = tasksmod.counts(doc)
        summary["ready"] = tasksmod.ready(doc)
        lines.append("  slices: {}".format(_counts_text(summary["counts"])))
        lines.append("  ready:  {}".format(", ".join(summary["ready"]) or "-"))
    if summary["guard_violations"]:
        lines.append(
            "  guard:  {} call(s) refused for reaching outside the repository - see {}".format(
                summary["guard_violations"], run.root / guardmod.LOG_NAME
            )
        )
    summary["ledger"] = ledgermod.entries(run)[-5:]
    if summary["ledger"]:
        lines.append("")
        lines.append("recent:")
        lines.extend("  {}".format(entry) for entry in summary["ledger"])
    emit(args, summary, "\n".join(lines))
    return EXIT_OK


def _counts_text(counts):
    return ", ".join("{} {}".format(v, k) for k, v in counts.items() if v)


def cmd_ledger(args):
    run = resolve_run(args)
    if args.text:
        entry = ledgermod.append(run, args.text)
        emit(args, {"entry": entry}, entry)
        return EXIT_OK
    listed = ledgermod.entries(run)
    emit(args, {"entries": listed}, "\n".join(listed))
    return EXIT_OK


def cmd_stats(args):
    """Where this run's time and cycles went, off the artifacts it always writes."""
    run = resolve_run(args)
    report = statsmod.collect(run)
    emit(args, report, statsmod.render(report))
    return EXIT_OK


def cmd_cycle(args):
    run = resolve_run(args)
    if run.cycles_exhausted():
        raise CliError(
            "cycle cap reached ({} of {}); stop and report the unmet criteria".format(
                run.cycle, run.config.get("max_cycles", 3)
            )
        )
    doc = load_plan(run)
    carried = tasksmod.update(run.tasks_path, lambda d: tasksmod.carry_forward(d, set(tasksmod.ids(d))))
    number = run.advance_cycle()
    run.state["awaiting_replan"] = True
    run.save()
    previous = run.root / "cycle-{}".format(number - 1) / "tasks-snapshot.yaml"
    miniyaml.dump(doc, previous)
    ledgermod.append(run, "advanced to cycle {} (carried {})".format(number, ", ".join(carried) or "-"))
    emit(
        args,
        {"cycle": number, "carried": carried, "cycle_dir": str(run.cycle_dir()), "snapshot": str(previous)},
        "cycle {}  carried: {}".format(number, ", ".join(carried) or "-"),
    )
    return EXIT_OK


def cmd_finish(args):
    run = resolve_run(args)
    removed = worktreemod.reap(run, keep_integration=not args.reap_integration)
    pruned = worktreemod.prune_merged_branches(run)
    run.set_phase("done")
    ledgermod.append(run, "run complete on {}".format(run.integration_branch))
    payload = {
        "run_id": run.run_id,
        "integration_branch": run.integration_branch,
        "base_commit": run.base_commit,
        "base_branch": run.state["base_branch"],
        "removed_worktrees": removed,
        "removed_branches": pruned,
        "review_command": "git diff {}..{}".format(run.base_commit[:12], run.integration_branch),
    }
    lines = [
        "DONE",
        "",
        "branch: {}".format(run.integration_branch),
        "review: {}".format(payload["review_command"]),
        "merge:  git merge {}".format(run.integration_branch),
    ]
    lines += machinemod.push_hint(run)
    lines += [
        "",
        "nothing was committed to your branch {}".format(run.state["base_branch"]),
    ]
    emit(args, payload, "\n".join(lines))
    return EXIT_OK


def cmd_abort(args):
    run = resolve_run(args)
    removed = worktreemod.reap(run, keep_integration=False, delete_branches=args.delete_branches)
    worktreemod.reap_orphans(run.repo)
    # A run aborted after it failed would otherwise go on printing why it
    # failed - a cycle cap nobody is asking about any more.
    run.state["stop_reason"] = "aborted by request"
    run.state["stop_details"] = []
    run.set_phase("aborted")
    ledgermod.append(run, "run aborted by request")
    emit(
        args,
        {"run_id": run.run_id, "removed": removed, "branches_deleted": bool(args.delete_branches)},
        "aborted {}; removed {} worktree(s)".format(run.run_id, len(removed)),
    )
    return EXIT_OK


def cmd_reopen(args):
    """Undo a `failed` phase, raising the cycle cap if asked.

    `failed` is terminal for `next`, and the config is snapshotted at init,
    so a run that spent its cap had no way back but hand-editing state.json.
    The phase is reset to `init` and re-derived from the evidence on the
    next `next`. A run that failed for a reason still on disk would fail
    again at once, so that is refused here, with the reason.
    """
    run = resolve_run(args)
    if run.phase != "failed":
        raise CliError("only a failed run can be reopened; {} is {}".format(run.run_id, run.phase))
    cap = run.config.get("max_cycles", 3)
    wanted = cap if args.max_cycles is None else args.max_cycles
    if wanted < run.cycle:
        if args.max_cycles is None:
            raise CliError(
                "cycle cap of {} is spent at cycle {}; pass --max-cycles {} or more".format(
                    cap, run.cycle, run.cycle
                )
            )
        raise CliError(
            "--max-cycles {} is below the run's current cycle {}; pass --max-cycles {} or more".format(
                wanted, run.cycle, run.cycle
            )
        )
    # A failure the evidence on disk decides - a red e2e test, a gate that
    # regressed on a direct run - comes straight back on the next `next`.
    run.state["phase"] = "init"
    if machinemod.derive_phase(run) == "failed":
        reason, details = machinemod.why_it_failed(run, machinemod.Evidence(run))
        raise CliError(
            "{}, and that is still on disk, so reopening would fail again at once{}".format(
                reason or "the run failed on evidence it still has",
                "".join("\n  - {}".format(d) for d in details),
            )
        )
    config = run.state.setdefault("config", runmod._deep_copy(runmod.DEFAULT_CONFIG))
    config["max_cycles"] = wanted
    # An agent that hit the dispatch cap is what stopped some runs; reopening
    # one without fresh attempts would stop it again on the same key.
    run.state.pop("dispatch_attempts", None)
    run.state.pop("repeated_run", None)
    run.state.pop("plan_fix_attempts", None)
    # The no-progress breaker counts cycles from here, not the ones that
    # stalled before; those would stop the reopened run on its first replan.
    run.state["stall_floor"] = run.cycle
    run.state.pop("stop_reason", None)
    run.state.pop("stop_details", None)
    run.save()
    run.set_phase("init")
    ledgermod.append(run, "run reopened (max_cycles {})".format(wanted))
    emit(
        args,
        {"run_id": run.run_id, "max_cycles": wanted, "cycle": run.cycle},
        "reopened {} at cycle {}, cap {}; run next".format(run.run_id, run.cycle, wanted),
    )
    return EXIT_OK


def cmd_resume(args):
    run = resolve_run(args)
    payload = run.summary()
    payload["completed_slices"] = []
    payload["ledger"] = ledgermod.entries(run)
    if pathlib.Path(run.tasks_path).exists():
        doc = load_plan(run)
        # From the statuses the checked `report` command wrote, not from
        # ledger prose.
        payload["completed_slices"] = sorted(tasksmod.finished(doc))
        payload["counts"] = tasksmod.counts(doc)
        payload["ready"] = tasksmod.ready(doc)
        payload["remaining"] = tasksmod.remaining(doc)
    payload["merge"] = mergemod.state_of(run)
    lines = [
        "resuming {} at phase '{}', cycle {}".format(run.run_id, run.phase, run.cycle),
        "",
        "trust this and git log over your recollection:",
        "  completed: {}".format(", ".join(payload["completed_slices"]) or "-"),
        "  ready:     {}".format(", ".join(payload.get("ready") or []) or "-"),
        "  remaining: {}".format(", ".join(payload.get("remaining") or []) or "-"),
        "  merge:     {}".format(payload["merge"].get("status")),
    ]
    emit(args, payload, "\n".join(lines))
    return EXIT_OK


# --------------------------------------------------------------------------
# argument parsing
# --------------------------------------------------------------------------


def _global_options(parser, suppress=False):
    """The three flags every subcommand accepts, in any position.

    Repeating them on each subparser with ``SUPPRESS`` defaults means
    ``goatcode --json plan validate`` and ``goatcode plan validate --json`` both
    work; without SUPPRESS the subparser's default would clobber the
    value parsed at the top level.
    """
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument("--repo", default=default, help="path inside the target repository (default: cwd)")
    parser.add_argument("--run", default=default, help="run id (default: the most recent run)")
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS if suppress else False,
        help="machine-readable output",
    )
    return parser


COMMON = _global_options(argparse.ArgumentParser(add_help=False), suppress=True)


def build_parser():
    parser = _global_options(
        argparse.ArgumentParser(prog="goatcode", description=__doc__.splitlines()[0])
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add(group, name, **kwargs):
        kwargs.setdefault("parents", [COMMON])
        return group.add_parser(name, **kwargs)

    p = add(sub, "init", help="start a run: preflight, run dir, stack, baseline gates")
    p.add_argument("--prompt", help="feature request, for chat mode")
    p.add_argument("--spec", help="path to a markdown spec file")
    p.add_argument("--base", help="the branch every run forks from; recorded for later runs")
    p.add_argument(
        "--clone",
        metavar="URL",
        help="shallow-clone URL into ./repo first and keep worktrees and temp files in this directory",
    )
    p.add_argument(
        "--kind",
        choices=runmod.KINDS,
        help="override the planner's classification; a bugfix skips the end-to-end phase",
    )
    p.add_argument("--force", action="store_true", help="proceed despite preflight problems")
    p.add_argument("--no-baseline", action="store_true", help="skip the baseline gate run")
    p.set_defaults(func=cmd_init)

    p = add(sub, "run", help="run the whole pipeline here, without Claude Code")
    p.add_argument("--prompt", help="feature request, for chat mode")
    p.add_argument("--spec", help="path to a markdown spec file")
    p.add_argument("--base", help="the branch every run forks from; recorded for later runs")
    p.add_argument(
        "--clone",
        metavar="URL",
        help="shallow-clone URL into ./repo first and keep worktrees and temp files in this directory",
    )
    p.add_argument("--resume", action="store_true", help="continue the existing run instead of starting one")
    p.add_argument("--yes", action="store_true", help="take every recommended answer and approve the plan")
    p.add_argument(
        "--kind",
        choices=runmod.KINDS,
        help="override the planner's classification; a bugfix skips the end-to-end phase",
    )
    p.add_argument("--force", action="store_true", help="proceed despite preflight problems")
    p.add_argument("--no-baseline", action="store_true", help="skip the baseline gate run")
    p.add_argument("--max-cost", type=float, help="dollar cap per agent dispatch")
    p.add_argument("--claude-bin", default=None, help="the Claude Code executable (default: claude_bin in the config)")
    p.add_argument(
        "--claude-arg",
        action="append",
        help="extra argument for every claude invocation, as --claude-arg=--safe-mode (repeatable)",
    )
    p.add_argument("--quiet", action="store_true", help="receipts only, no per-tool output")
    p.set_defaults(func=cmd_run)

    p = add(sub, "setup", help="write this repository's settings and allow rules, without starting a run")
    p.add_argument("--base", help="the branch every run forks from; recorded for later runs")
    p.add_argument("--force", action="store_true", help="take the recommended base branch instead of asking")
    p.set_defaults(func=cmd_setup)

    p = add(sub, "stack", help="stack detection")
    s = p.add_subparsers(dest="stack_command", required=True)
    add(s, "detect").set_defaults(func=cmd_stack)
    add(s, "show").set_defaults(func=cmd_stack)

    p = add(sub, "plan", help="validate and inspect tasks.yaml")
    s = p.add_subparsers(dest="plan_command", required=True)
    add(s, "validate").set_defaults(func=cmd_plan)
    add(s, "show").set_defaults(func=cmd_plan)
    add(s, "waves").set_defaults(func=cmd_plan)

    p = add(sub, "wave", help="which slices are dispatchable now")
    s = p.add_subparsers(dest="wave_command", required=True)
    nxt = add(s, "next")
    nxt.add_argument("--limit", type=int, help="override the parallel cap")
    nxt.set_defaults(func=cmd_wave)

    p = add(sub, "task", help="read and mutate one slice")
    s = p.add_subparsers(dest="task_command", required=True)
    setter = add(s, "set")
    setter.add_argument("slice")
    setter.add_argument("field")
    setter.add_argument("value")
    setter.add_argument("--type", choices=("auto", "str", "int", "bool", "json"), default="auto")
    setter.set_defaults(func=cmd_task)
    status = add(s, "status")
    status.add_argument("slice")
    status.add_argument("value", choices=schema.STATUSES)
    status.set_defaults(func=cmd_task)
    commits = add(s, "commits")
    commits.add_argument("slice")
    commits.add_argument("--base")
    commits.add_argument("--head")
    commits.set_defaults(func=cmd_task)
    show = add(s, "show")
    show.add_argument("slice")
    show.set_defaults(func=cmd_task)

    p = add(sub, "worktree", help="isolated checkouts for executors")
    s = p.add_subparsers(dest="worktree_command", required=True)
    create = add(s, "create")
    create.add_argument("slices", nargs="+")
    create.add_argument("--no-setup", action="store_true", help="skip dependency install")
    create.add_argument("--strict-setup", action="store_true", help="fail if setup fails")
    create.set_defaults(func=cmd_worktree)
    add(s, "integration").set_defaults(func=cmd_worktree)
    remove = add(s, "rm")
    remove.add_argument("slices", nargs="+")
    remove.add_argument("--delete-branch", action="store_true")
    remove.set_defaults(func=cmd_worktree)
    reap = add(s, "reap")
    reap.add_argument("--all", action="store_true", help="include the integration worktree")
    reap.add_argument("--delete-branch", action="store_true")
    reap.set_defaults(func=cmd_worktree)
    add(s, "list").set_defaults(func=cmd_worktree)

    p = add(sub, "brief", help="write self-contained slice briefs")
    p.add_argument("slices", nargs="+")
    p.set_defaults(func=cmd_brief)

    p = add(sub, "merge", help="merge slice branches into the integration branch")
    p.add_argument("--continue", dest="continue_merge", action="store_true", help="after resolving conflicts")
    p.add_argument("--reset", action="store_true", help="restart the integration branch from base")
    p.set_defaults(func=cmd_merge)

    p = add(sub, "gates", help="build / typecheck / lint / test")
    s = p.add_subparsers(dest="gates_command", required=True)
    runner = add(s, "run")
    runner.add_argument("--only", nargs="+", choices=gatesmod.GATE_ORDER)
    runner.add_argument("--cwd", help="where to run (default: the integration worktree)")
    runner.set_defaults(func=cmd_gates)
    base = add(s, "baseline")
    base.add_argument("--cwd")
    base.set_defaults(func=cmd_gates)

    p = add(sub, "diffpkg", help="one-file review package")
    p.add_argument("--base")
    p.add_argument("--head")
    p.add_argument("--out")
    p.set_defaults(func=cmd_diffpkg)

    p = add(sub, "verify-package", help="gates + diff + criteria for the verifier")
    p.set_defaults(func=cmd_verify_package)

    p = add(sub, "progress", help="the project's cross-run log of what goat-code did and learnt")
    s = p.add_subparsers(dest="progress_command", required=True)
    shower = add(s, "show")
    shower.add_argument("--limit", type=int, default=5, help="how many recent entries (0 for all)")
    shower.add_argument("--all", action="store_true", help="the whole log, not the planner's view")
    shower.set_defaults(func=cmd_progress)
    promoter = add(s, "promote", help="promote a recurring learning to a standing constraint")
    promoter.add_argument("text", help="the rule, in one sentence")
    promoter.set_defaults(func=cmd_progress)
    appender = add(s, "append")
    appender.add_argument("--body", help="file holding the entry body")
    appender.add_argument("--text", help="the entry body inline, instead of --body")
    appender.set_defaults(func=cmd_progress)

    p = add(sub, "branch", help="name the branch the work lands on, before any code")
    p.add_argument("--name", help="use this name instead of the configured template")
    p.add_argument("--rename", action="store_true", help="re-derive the name even if one exists")
    p.set_defaults(func=cmd_branch)

    p = add(sub, "next", help="the single next action; the orchestrator loops on this")
    p.set_defaults(func=cmd_next)

    p = add(sub, "report", help="how an agent records its result")
    p.add_argument("--slice", help="slice id, for an executor")
    p.add_argument(
        "--role", choices=tuple(sorted(reportmod.ROLE_STATUSES)), help="for a non-slice agent"
    )
    p.add_argument("--status", required=True, help="DONE | DONE_WITH_CONCERNS | NEEDS_CONTEXT | BLOCKED | CLEAN | ESCALATE")
    p.add_argument("--tests", help="one-line test summary")
    p.add_argument("--concerns", help="what needs a human's eye")
    p.add_argument("--reason", help="why you are blocked or need context")
    p.add_argument("--detail", help="what disagrees, for an ESCALATE")
    p.add_argument("--head", help="override the commit sha (default: your worktree's HEAD)")
    p.add_argument(
        "--evidence",
        action="append",
        metavar="AID=PATH:LINE",
        help="the test line proving one acceptance criterion; repeat for each (required for DONE)",
    )
    p.add_argument("--force", action="store_true", help="skip the DONE checks; requires --reason, and is marked on the report")
    p.set_defaults(func=cmd_report)

    p = add(sub, "classify", help="record how this run was sized, and route it")
    p.add_argument("--file", help="the classification JSON the classifier wrote")
    p.add_argument("--fallback", help="why classification could not be produced")
    p.set_defaults(func=cmd_classify)

    p = add(sub, "answer", help="record the user's answers to a grill round")
    p.add_argument("pairs", nargs="*", metavar="QID=ANSWER")
    p.add_argument("--note", action="append", metavar="QID=TEXT", help="extra note on one answer")
    p.add_argument("--free", help="unstructured extra context from the user")
    p.add_argument("--file", help="YAML mapping of QID to answer, instead of pairs")
    p.add_argument("--questions", help="questions file (default: the current round's)")
    p.set_defaults(func=cmd_answer)

    p = add(sub, "context", help="record the answer to a slice that needs context")
    p.add_argument("--slice", required=True, help="the slice that asked")
    p.add_argument("--answer", required=True, help="what the user said")
    p.set_defaults(func=cmd_context)

    p = add(sub, "approve", help="record the plan approval gate")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--yes", action="store_true", help="approve and start executing")
    group.add_argument("--revise", metavar="FEEDBACK", help="send the plan back with this feedback")
    group.add_argument("--abort", action="store_true", help="stop the run and clean up")
    p.set_defaults(func=cmd_approve)

    p = add(sub, "verdict", help="read the verifier's PASS/FAIL back")
    p.set_defaults(func=cmd_verdict)

    p = add(sub, "status", help="what is this run doing")
    p.add_argument("--all", action="store_true", help="list every run")
    p.set_defaults(func=cmd_status)

    p = add(sub, "ledger", help="read or append the durable progress ledger")
    p.add_argument("text", nargs="?", help="entry to append; omit to read")
    p.set_defaults(func=cmd_ledger)

    p = add(sub, "stats", help="per-phase durations, cycles, remedial slices, gate outcomes")
    p.set_defaults(func=cmd_stats)

    p = add(sub, "cycle", help="advance to the next replan cycle")
    p.set_defaults(func=cmd_cycle)

    p = add(sub, "finish", help="conclude a passing run")
    p.add_argument("--reap-integration", action="store_true", help="also remove the integration worktree")
    p.set_defaults(func=cmd_finish)

    p = add(sub, "abort", help="stop a run and clean up")
    p.add_argument("--delete-branches", action="store_true")
    p.set_defaults(func=cmd_abort)

    p = add(sub, "resume", help="what to trust after a crash or compaction")
    p.set_defaults(func=cmd_resume)

    p = add(sub, "reopen", help="give a failed run more cycles and let next pick it up again")
    p.add_argument("--max-cycles", type=int, default=None)
    p.set_defaults(func=cmd_reopen)

    return parser


def main(argv=None):
    osenv.require_python()
    parser = build_parser()
    args = parser.parse_args(argv)

    # Logged before the run is known, so it is buffered and flushed once the
    # run directory exists - which is what makes a failing `init` traceable.
    debuglog.log("cli", command=args.command, argv=argv if argv is not None else sys.argv[1:])
    code = EXIT_OK
    try:
        code = args.func(args)
    except NeedsBaseChoice as exc:
        if getattr(args, "json", False):
            print(json.dumps(
                {"ok": False, "needs": "base_branch", "ask": exc.question, "error": str(exc)},
                indent=2,
            ))
        else:
            sys.stderr.write("goatcode: {}\n".format(exc))
        code = EXIT_NEEDS_ANSWER
    except CliError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            sys.stderr.write("goatcode: {}\n".format(exc))
        code = EXIT_USAGE
    except (RunError, tasksmod.TaskError, worktreemod.WorktreeError, mergemod.MergeError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            sys.stderr.write("goatcode: {}\n".format(exc))
        code = EXIT_FAIL
    debuglog.log("cli-done", command=args.command, rc=code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())

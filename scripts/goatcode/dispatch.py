"""Render the prompt for each agent dispatch to a file.

The orchestrator's only job at dispatch time is
``Agent(subagent_type=..., model=..., prompt="Read <path>")``. Nothing about
what an agent is told depends on the orchestrator's model, and no brief,
diff or report is ever inlined into a prompt the orchestrator has to hold in
context.

Every prompt ends with the literal command the agent runs to report back, so
results reach ``tasks.yaml`` through the CLI instead of through prose the
orchestrator would have to parse.
"""

from __future__ import annotations

import pathlib
import shutil
import sys

from . import _scribe_prompt, osenv, progress, report, schema, tasks

#: Absolute path to the CLI, resolved from this file so a rendered command
#: is correct regardless of the agent's working directory or PATH.
CLI = pathlib.Path(__file__).resolve().parent.parent / "goatcode.py"


def command(run, *args):
    """Render a runnable ``goatcode`` invocation with everything pinned.

    The interpreter is the one running right now, and ``--repo`` is
    explicit, so the command works from an executor's worktree, from any
    shell, on any platform.
    """
    parts = ['"{}"'.format(interpreter(run)), '"{}"'.format(CLI), "--repo", '"{}"'.format(run.repo)]
    parts += ["--run", run.run_id]
    parts += [_quote(str(a)) for a in args]
    return " ".join(parts)


def interpreter(run):
    """The Python every rendered command names.

    ``python`` in the config wins: the interpreter running goat-code is not
    always one an agent can or should call - on Windows it may be a Store
    alias or a pyenv shim the guard cannot see past.

    Otherwise the bare name, when PATH has one: an absolute interpreter path
    in every command is long, machine-specific and one more place outside the
    repository for a command to name. The running interpreter is the fallback
    for a system with only ``python3``.
    """
    return interpreter_for(run.config)


def interpreter_for(config):
    """:func:`interpreter` from a config alone, for `setup`, which has no run."""
    configured = config.get("python")
    if configured:
        return str(configured)
    return "python" if shutil.which("python") else sys.executable


def _quote(value):
    # A backslash as well as a space: bash drops a bare one, so a Windows
    # path given as an argument arrived with its separators gone.
    return '"{}"'.format(value) if " " in value or "\\" in value else value


def dispatch_dir(run):
    target = run.cycle_dir() / "dispatch"
    target.mkdir(parents=True, exist_ok=True)
    return target


def write(run, name, text):
    """Persist a rendered prompt. Returns its path.

    Every prompt passes through here, so this is where each one is told
    where throwaway files go. Left unsaid, an agent picked the system temp
    directory - outside the run, and through ``$TEMP`` invisible to the guard.
    """
    run.scratch_dir.mkdir(parents=True, exist_ok=True)
    path = dispatch_dir(run) / "{}.md".format(name)
    osenv.write_text(
        path, text.rstrip() + "\n\n" + SCRATCH.format(run.scratch_dir) + "\n\n" + FILES + "\n"
    )
    return path


#: Measured on three real runs: a verdict, a slice report and a test file
#: written with `cat > f <<EOF` each held the run for 100-370 seconds, and
#: tool waits like those were 30-45% of the wall time.
FILES = """## Writing files

Create and change files with the Write and Edit tools, never with a shell
heredoc or redirect (`cat > file <<EOF`, `echo ... > file`). A shell write
stops a watched run on a permission prompt until someone answers it."""


SCRATCH = """## Scratch files

Logs, captured output and throwaway scripts go in this directory and nowhere
else - not the system temp directory, not `/tmp`, not the repository:

    {}"""


# --------------------------------------------------------------------------
# planner
# --------------------------------------------------------------------------


def planner(run, round_no, forced=False, validator_errors=None, revision=None, questions_error=None):
    lines = []
    add = lines.append

    add("# Planner dispatch - round {}".format(round_no))
    add("")
    add("Run `{}`, cycle {}.".format(run.run_id, run.cycle))
    add("")
    add("## Your inputs")
    add("")
    add("- Spec (read the `## Clarifications` sections; those are already answered): `{}`".format(run.spec_path))
    add("- Detected stack: `{}`".format(run.stack_path))
    if progress.entries(run.repo):
        add("- What earlier runs learnt about this codebase - read this before")
        add("  exploring, it will save you time and stop you asking a question")
        add("  someone already answered:")
        add("")
        add("        {}".format(command(run, "progress", "show")))
    add("")

    if validator_errors:
        add("## The plan you wrote does not validate")
        add("")
        add("Fix exactly these, change nothing else, and rewrite `{}`:".format(run.tasks_path))
        add("")
        for error in validator_errors:
            add("- {}".format(error))
        add("")
        add("Attempt {} of {}.".format(run.plan_fix_attempts + 1, run.config.get("max_plan_fix_attempts", 2)))
        add("")
        add("Return `PLAN` when the validator passes.")
        return "\n".join(lines)

    if questions_error:
        add("## The questions you wrote cannot be put to the user")
        add("")
        add(questions_error)
        add("")
        add("Rewrite `{}` so it parses and obeys the format: unique ids, two".format(
            questions_path(run, round_no)
        ))
        add("to four options each, `recommended` matching one option's `label`")
        add("exactly. Change nothing else, then return `QUESTIONS`. If the")
        add("questions no longer matter, delete the file, write the plan to")
        add("`{}` and return `PLAN`.".format(run.tasks_path))
        return "\n".join(lines)

    if revision:
        add("## The user asked for changes to your plan")
        add("")
        add(revision)
        add("")
        add("Rewrite `{}` accordingly and return `PLAN`.".format(run.tasks_path))
        return "\n".join(lines)

    add("## What to do")
    add("")
    if forced:
        add("**This is the final round. You must return `PLAN`.** Record anything")
        add("still unresolved in the plan's `assumptions:` list with the value you")
        add("chose, rather than asking about it.")
        add("")
        # No questions block: this prompt used to demand a plan and then
        # explain, path included, how to ask instead. The machine no longer
        # reads a questions file at this point either.
        return "\n".join(lines + _ready_to_plan(run, "### Write the plan"))
    else:
        add("Grill first. If anything material is ambiguous, return `QUESTIONS`;")
        add("otherwise write the plan and return `PLAN`. Rounds used so far: {} of {}.".format(
            run.grill_rounds, run.config.get("max_grill_rounds", 3)
        ))
    add("")
    add("### If you have questions")
    add("")
    add("Write them to this exact path, then return the single line `QUESTIONS`:")
    add("")
    add("    {}".format(questions_path(run, round_no)))
    add("")
    add("Do **not** write `tasks.yaml` in the same round as questions.")
    add("")
    add("Format (at most 8, most-blocking first):")
    add("")
    add("```yaml")
    add("round: {}".format(round_no))
    add("questions:")
    add("  - id: Q1")
    add("    topic: scope            # scope | edges | architecture | non-functional")
    add("    blocking: true")
    add('    question: "One sentence, ending in a question mark."')
    add('    context: "What you found in the repo that makes this a real choice."')
    add("    options:")
    add('      - label: "Short label, 1-5 words"')
    add('        detail: "What this means and what it costs."')
    add('      - label: "The other one"')
    add('        detail: "Trade-off."')
    add('    recommended: "Short label, 1-5 words"')
    add("```")
    add("")
    add("`recommended` must match one option's `label` exactly. Two to four")
    add("options per question.")
    add("")
    return "\n".join(lines + _ready_to_plan(run, "### If you are ready to plan"))


def _ready_to_plan(run, heading):
    return [
        heading,
        "",
        "Write the plan to `{}` and return the single line `PLAN`.".format(run.tasks_path),
        "",
    ] + _slice_budget() + [
        "",
        "Check it yourself first:",
        "",
        "    {}".format(command(run, "plan", "validate")),
    ]


def _slice_budget():
    """The size a slice may be for each model, from the table the validator uses.

    Rendered rather than written into the agent's markdown so the planner is
    never told one number while the validator enforces another.
    """
    lines = [
        "Size every slice to the model you give it. The validator rejects one",
        "over its budget; split it, or give it the next model up:",
        "",
        "| model | acceptance criteria | owned paths |",
        "| --- | --- | --- |",
    ]
    for model, (criteria, owns) in schema.SLICE_BUDGET.items():
        lines.append("| {} | {} | {} |".format(model, criteria, owns))
    lines += ["", "A slice with no `model` is held to the {} row.".format(schema.DEFAULT_EXECUTOR)]
    return lines


def questions_path(run, round_no):
    return run.cycle_dir() / "questions-round-{}.yaml".format(round_no)


# --------------------------------------------------------------------------
# classifier
# --------------------------------------------------------------------------


def classifier(run):
    """Prompt for the agent that sizes a run before anything is planned."""
    lines = []
    add = lines.append
    target = run.root / "classification.json"

    add("# Classifier dispatch - {}".format(run.run_id))
    add("")
    add("Decide how much machinery this task deserves, before any of it runs.")
    add("")
    add("## Read only these")
    add("")
    add("- The request: `{}`".format(run.spec_path))
    add("- The detected stack: `{}`".format(run.stack_path))
    add("")
    add("**Do not read the whole repository.** You are sizing the request, not")
    add("solving it. Look at a file only when the request names one and you")
    add("genuinely cannot judge its blast radius without it.")
    add("")
    add("Never quote a file's contents in your reasoning. Say what kind of thing")
    add("the change touches - \"the login handler\", \"the CI workflow\" - not what")
    add("is written in it. Your reasoning is recorded in the run's state, and a")
    add("secret copied into it would be recorded too.")
    add("")
    add("## Judge two independent things")
    add("")
    add("**complexity** - how much work this is:")
    add("`SIMPLE` one file, one obvious change; `NORMAL` a few files in one")
    add("module; `COMPLEX` several modules, architectural or API changes,")
    add("schema changes, concurrency, or requirements you cannot pin down.")
    add("")
    add("**risk** - what it could break:")
    add("`LOW` `MEDIUM` `HIGH` `CRITICAL`. Raise it for authentication,")
    add("authorization, cryptography, secrets, CI/CD, infrastructure,")
    add("dependency changes, migrations, data deletion, permissions, or")
    add("anything touching customer data.")
    add("")
    add("These are independent. A one-file change to a login check is SIMPLE")
    add("and HIGH, and that combination is the point of asking twice.")
    add("")
    add("## Write your answer as JSON to")
    add("")
    add("    {}".format(target))
    add("")
    add("Every angle-bracketed part below is a slot for you to fill, not text to")
    add("copy. Use one of the listed values exactly, without the brackets.")
    add("")
    add("```json")
    add("{")
    add('  "complexity": "<SIMPLE or NORMAL or COMPLEX>",')
    add('  "risk": "<LOW or MEDIUM or HIGH or CRITICAL>",')
    add('  "riskFactors": ["<what makes it risky>"],')
    add('  "complexityFactors": ["<what makes it big>"],')
    add('  "reasoning": "<one or two sentences>"')
    add("}")
    add("```")
    add("")
    add("Filled in, for a one-file change to a login check:")
    add("")
    add("```json")
    add("{")
    add('  "complexity": "SIMPLE",')
    add('  "risk": "HIGH",')
    add('  "riskFactors": ["authentication"],')
    add('  "complexityFactors": ["one file"],')
    add('  "reasoning": "Touches one function, but it decides who is logged in."')
    add("}")
    add("```")
    add("")
    add("Then run:")
    add("")
    add("    {}".format(command(run, "classify", "--file", str(target))))
    add("")
    add("Your answer is **advisory**. Deterministic rules run over the same")
    add("request and may raise what you give - they never lower it. Both ways")
    add("of being wrong cost something. Too high, and a small change waits on")
    add("questions, an approval and a review it did not need. Too low - LOW")
    add("risk with SIMPLE or NORMAL - and the run gets no question round, no")
    add("approval gate and no verifier: nothing reads the result but the")
    add("gates. Say what you actually think, and when you are torn between two")
    add("levels, take the higher.")
    add("")
    add("Return one line: the complexity and risk you chose.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# executor
# --------------------------------------------------------------------------


def executor(run, doc, slice_id, stack=None):
    item = _slice(doc, slice_id)
    lines = []
    add = lines.append

    add("# Executor dispatch - slice {}".format(slice_id))
    add("")
    add("Feature: {}".format(doc.get("goal", "")))
    add("Your slice: {}".format(item.get("intent") or item.get("title", "")))
    add("")
    add("## Read this first - it is your requirements")
    add("")
    add("    {}".format(run.brief_path(slice_id)))
    add("")
    add("Use the exact values it names. Work only inside the paths it lists as")
    add("owned, in the worktree below - you are already on the right branch.")
    add("")
    add("    {}".format(item.get("worktree") or "(run 'worktree create' first)"))
    add("")

    inherited = _inherited_interfaces(doc, item)
    if inherited:
        add("## Already built by the slices you depend on")
        add("")
        add("These exist now; code against them exactly as written:")
        add("")
        for slice_ref, interface in inherited:
            add("- `{}`  (from {})".format(interface, slice_ref))
        add("")

    notes = item.get("notes")
    if notes:
        add("## Notes from the planner")
        add("")
        add(str(notes))
        add("")

    last = item.get("report") or {}
    if last.get("status") == "BLOCKED" and last.get("reason"):
        # A blocked slice was sent to the stronger model with the identical
        # prompt: no reason, and no word that the worktree holds commits.
        add("## The last attempt at this slice stopped")
        add("")
        add("It reported:")
        add("")
        add("    {}".format(str(last["reason"]).strip()))
        add("")
        add("Whatever it committed is already in the worktree. Read `git log`")
        add("there before you start, keep what is sound, and deal with what")
        add("stopped it rather than starting again from nothing.")
        add("")

    answered = [c for c in item.get("context") or [] if isinstance(c, dict)]
    if answered:
        add("## What you asked, and the answer")
        add("")
        add("An earlier attempt at this slice stopped to ask. Work already")
        add("committed in the worktree is yours to keep or change.")
        add("")
        for exchange in answered:
            add("- You asked: {}".format(exchange.get("question")))
            add("  Answer: {}".format(exchange.get("answer")))
        add("")
        add("That was the one question this slice gets. If something is still")
        add("missing, choose the most reasonable reading and report it with")
        add("`DONE_WITH_CONCERNS`, or report `BLOCKED`.")
        add("")

    add("## Report")
    add("")
    add("Write your full report to:")
    add("")
    add("    {}".format(run.report_path(slice_id)))
    add("")
    add("Then run **exactly this**, from anywhere:")
    add("")
    criterion_ids = tasks.criterion_ids(item)
    args = ["report", "--slice", slice_id, "--status", "DONE", "--tests", "<one line>"]
    for cid in criterion_ids:
        args.extend(["--evidence", "{}=<path>:<line>".format(cid)])
    add("    {}".format(command(run, *args)))
    add("")
    if criterion_ids:
        add("One `--evidence` per acceptance criterion ({}), each naming the".format(
            ", ".join(criterion_ids)
        ))
        add("test line that would fail if the behaviour were wrong. A criterion you")
        add("cannot point a test at is not met - write the test rather than")
        add("stretching an existing one to cover it.")
        add("")
    add("It refuses a `DONE` you have not earned: it checks your worktree is")
    add("clean, that HEAD has moved, that the test files the brief names")
    add("exist and pass when it runs them, that every evidence path is a test")
    add("file and its line exists, that your tests assert something that can")
    add("fail, and that every file you changed is inside your owned paths")
    add("(shared paths: appended to, never rewritten; no merge commits). If it")
    add("rejects you, fix what it names and run it again.")
    add("")
    add("If you cannot finish, report the truth instead:")
    add("")
    add("    {}".format(
        command(run, "report", "--slice", slice_id, "--status", "BLOCKED", "--reason", "<why>")
    ))
    add("")
    add("Valid statuses: `DONE`, `DONE_WITH_CONCERNS` (add `--concerns`),")
    add("`NEEDS_CONTEXT` (add `--reason`), `BLOCKED` (add `--reason`).")
    add("")
    add("Return to the orchestrator only the status line. Nothing else - the")
    add("report file and the CLI carry everything that matters.")
    return "\n".join(lines)


def _inherited_interfaces(doc, item):
    published = {}
    for other in doc.get("slices") or []:
        if not isinstance(other, dict):
            continue
        for interface in other.get("interfaces") or []:
            published[str(interface).strip()] = other.get("id")

    out = []
    wanted = [str(i).strip() for i in (item.get("uses_interfaces") or [])]
    for interface in wanted:
        out.append((published.get(interface, "?"), interface))
    if not wanted:
        for dep in item.get("depends_on") or []:
            for other in doc.get("slices") or []:
                if isinstance(other, dict) and other.get("id") == dep:
                    for interface in other.get("interfaces") or []:
                        out.append((dep, str(interface).strip()))
    return out


# --------------------------------------------------------------------------
# synthesizer, verifier, replanner
# --------------------------------------------------------------------------


def synthesizer(run, doc, merge_state):
    lines = []
    add = lines.append

    add("# Synthesizer dispatch - cycle {}".format(run.cycle))
    add("")
    add("The mechanical merge stopped. Make the slices work together; do not")
    add("write features.")
    add("")
    add("## Where")
    add("")
    add("    {}".format(merge_state.get("worktree", "")))
    add("")
    add("Integration branch `{}`, based on `{}`.".format(run.integration_branch, run.base_commit[:12]))
    add("")
    add("## What stopped")
    add("")
    add("Slice `{}` conflicts in:".format(merge_state.get("conflicted")))
    add("")
    for conflict in merge_state.get("conflicts") or []:
        add("- `{}`".format(conflict))
    add("")
    add("Already merged: {}".format(", ".join(merge_state.get("merged") or []) or "nothing"))
    add("Still queued: {}".format(", ".join(merge_state.get("pending") or []) or "nothing"))
    add("")
    add("## Read")
    add("")
    add("- Merge report (fill in its justification table): `{}`".format(
        run.cycle_dir() / "merge-report.md"
    ))
    add("- The plan, for what each slice was meant to do: `{}`".format(run.tasks_path))
    add("")
    # It was told to keep both slices' intent and given neither, nor which
    # slices were already on the branch the conflict is against.
    sides = [merge_state.get("conflicted")] + list(merge_state.get("merged") or [])
    intents = []
    for slice_id in sides:
        try:
            item = _slice(doc, slice_id)
        except KeyError:
            continue
        intents.append((slice_id, item.get("intent") or item.get("title") or ""))
    if intents:
        add("## What each side was for")
        add("")
        for slice_id, intent in intents:
            role = "being merged" if slice_id == merge_state.get("conflicted") else "already merged"
            add("- `{}` ({}): {}".format(slice_id, role, intent))
        add("")
    add("## Method")
    add("")
    add("Resolve so **both** slices' intent survives, remove every conflict")
    add("marker, then continue the merge:")
    add("")
    add("    {}".format(command(run, "merge", "--continue")))
    add("")
    add("Repeat until it reports `clean`. Then report:")
    add("")
    add("    {}".format(command(run, "report", "--role", "synthesizer", "--status", "CLEAN")))
    add("")
    add("If the slices genuinely contradict each other - if making them work")
    add("together means deciding which one is right - do not decide. Report:")
    add("")
    add("    {}".format(
        command(run, "report", "--role", "synthesizer", "--status", "ESCALATE", "--detail", "<what disagrees>")
    ))
    return "\n".join(lines)


def _assumption_text(assumption):
    """A recorded assumption as prose.

    The planner may record one as a mapping, and formatting that straight
    handed the verifier a raw Python dict repr - seen verbatim in a recorded
    cycle-3 dispatch.
    """
    if isinstance(assumption, dict):
        return "; ".join("{}: {}".format(key, value) for key, value in assumption.items())
    if isinstance(assumption, (list, tuple)):
        return "; ".join(_assumption_text(entry) for entry in assumption)
    return str(assumption)


def _verifier_scope(add, package):
    """Narrow a remedial cycle to what actually moved.

    A replan cycle typically lands tens of lines. Re-judging every criterion
    against the whole diff again is the single most expensive thing the
    pipeline repeats, and most of it re-reads byte-identical code.

    This never asserts a criterion passed - only that its code did not
    change, and where the verifier's own previous ruling on it is written.
    """
    previous = package.get("previous_verdict")
    unchanged = package.get("unchanged_slices") or []
    if not previous or not unchanged:
        return

    add("## What changed since your last verdict")
    add("")
    add("Your previous verdict: `{}`".format(previous))
    if package.get("previous_ref"):
        add("It judged `{}`.".format(package["previous_ref"]))
    add("")
    changed = package.get("changed_files") or []
    add("Files changed since then ({}):".format(len(changed)))
    add("")
    for path in changed[:40]:
        add("- `{}`".format(path))
    if len(changed) > 40:
        add("- ... and {} more".format(len(changed) - 40))
    add("")
    add("These slices own none of them, so their code is byte-identical to what")
    add("you already judged: **{}**.".format(", ".join(unchanged)))
    add("")
    add("Read your previous verdict and carry its rulings for those slices")
    add("forward verbatim, evidence included. Re-judge only:")
    add("")
    add("- every criterion of a slice not in that list")
    add("- every criterion you previously marked ❌ or ⚠️, wherever it lives")
    add("- anything the gates now report differently")
    add("")
    add("A criterion whose ruling you carry forward still appears in your table")
    add("with its verdict and its evidence. Carrying forward is not skipping -")
    add("if you cannot find the previous ruling for one, judge it fresh.")
    add("")


def _verifier_weak_assertions(add, package):
    """Hand over the cheap scan's suspicions, without letting them rule.

    A regex cannot tell whether an assertion proves its criterion. It can tell
    where to look first, and where to look is where thirteen of twenty-one
    recorded verdicts turned out to fail.
    """
    found = package.get("weak_assertions") or []
    if not found:
        return
    add("## Assertions worth a second look")
    add("")
    add("A scan of the test files this run changed. These are **leads, not findings**:")
    add("a regex cannot tell whether an assertion proves its criterion. Check")
    add("each against the criterion it is supposed to cover; ignore the ones")
    add("that are fine and say nothing about them.")
    add("")
    for entry in found[:30]:
        add("- `{}:{}` - {}".format(entry.get("path"), entry.get("line"), entry.get("reason")))
    if len(found) > 30:
        add("- ... and {} more in `gates.json`".format(len(found) - 30))
    add("")


def verifier(run, package):
    lines = []
    add = lines.append

    add("# Verifier dispatch - cycle {}".format(run.cycle))
    add("")
    add("Judge whether this run is done. Fix nothing.")
    add("")
    add("## Read all of these")
    add("")
    add("- Gate results (already classified against the baseline): `{}`".format(package["gates"]))
    add("- The whole integration diff: `{}`".format(package["review"]))
    add("- The plan and its acceptance criteria: `{}`".format(package["tasks"]))
    add("- The spec, including the user's clarifications: `{}`".format(package["spec"]))
    add("- The merge report and its justification table: `{}`".format(package["merge_report"]))
    add("")
    add("Integration worktree, if you need a file's full context:")
    add("")
    add("    {}".format(package["worktree"]))
    add("")
    _verifier_scope(add, package)
    _verifier_weak_assertions(add, package)

    _verifier_flags(add, package)

    add("## Criteria to judge")
    add("")
    add("{} across {} slices. Every one needs a verdict and evidence.".format(
        len(package.get("criteria") or []), len({c["slice"] for c in package.get("criteria") or []})
    ))
    criteria = package.get("criteria") or []
    if criteria:
        # The table is read back against the plan, so the rows owed are given
        # rather than left to be dug out of tasks.yaml.
        add("")
        add("Your table needs exactly one row for each of these. The `verdict`")
        add("command checks the rows against the plan and refuses a `PASS` with a")
        add("row missing, unmet, or without evidence:")
        add("")
        add("| Slice | ID | Criterion |")
        add("| --- | --- | --- |")
        for criterion in criteria:
            add("| {} | {} | {} |".format(criterion.get("slice"), criterion.get("id"), criterion.get("text")))
    assumptions = package.get("assumptions") or []
    if assumptions:
        add("")
        add("Restate these recorded assumptions in your verdict so the human sees")
        add("what was decided on their behalf:")
        add("")
        for assumption in assumptions:
            add("- {}".format(_assumption_text(assumption)))
    add("")
    add("## Write your verdict to")
    add("")
    add("    {}".format(run.cycle_dir() / "verdict.md"))
    add("")
    add("Its final line must be exactly `VERDICT: PASS` or `VERDICT: FAIL`.")
    add("")
    add("Then run:")
    add("")
    add("    {}".format(command(run, "verdict")))
    add("")
    add("which reads that line back and moves the run on. Return only the")
    add("verdict line to the orchestrator.")
    return "\n".join(lines)


def _verifier_flags(add, package):
    """What executors and the repo guard put on the record for a judge to see.

    A DONE_WITH_CONCERNS, a DONE forced past its checks and a refused write
    outside the repository were all recorded, and none reached this prompt.
    """
    concerns = package.get("concerns") or []
    if concerns:
        add("## What the executors flagged")
        add("")
        add("Check each against the diff; a concern is a lead, not a finding:")
        add("")
        for entry in concerns:
            if entry.get("forced"):
                add("- {}: reported DONE with `--force`, so its report is unchecked".format(entry.get("slice")))
            if entry.get("concerns"):
                add("- {}: {}".format(entry.get("slice"), entry["concerns"]))
        add("")
    refused = package.get("guard_violations") or []
    if refused:
        add("## Writes refused outside the repository")
        add("")
        add("An agent tried these and was stopped. Say in your verdict whether")
        add("the work depended on any of them:")
        add("")
        for entry in refused[:20]:
            add("- {} `{}`: {}".format(entry.get("tool", "?"), entry.get("path", "?"), entry.get("reason", "")))
        add("")


def e2e(run, doc, package, profile=None):
    """Prompt for the agent that proves the finished feature from outside."""
    profile = profile or {}
    commands = profile.get("commands") or {}
    lines = []
    add = lines.append

    add("# End-to-end dispatch - cycle {}".format(run.cycle))
    add("")
    add("The feature is built, merged and has passed verification. Prove it")
    add("works end to end, the way a user would exercise it.")
    add("")
    add("## Where")
    add("")
    add("    {}".format(package.get("worktree", "")))
    add("")
    add("Every slice is already merged there, on `{}`.".format(run.integration_branch))
    add("")

    add("## What the test must demonstrate")
    add("")
    add("The acceptance criteria, and nothing else. Read:")
    add("")
    add("- The spec, including the user's clarifications: `{}`".format(run.spec_path))
    add("- The plan's criteria: `{}`".format(run.tasks_path))
    add("")
    for criterion in package.get("criteria") or []:
        add("- **{} {}**: {}".format(criterion.get("slice"), criterion.get("id"), criterion.get("text")))
    add("")
    add("**Do not read the diff to decide what to assert.** A test written")
    add("from the implementation only restates it, and passes even when the")
    add("feature is wrong. Assert what was asked for; if the code does not do")
    add("it, that is the finding.")
    add("")

    # Told not to read the diff, and given nothing else to find the way in.
    published = [
        (item.get("id"), interface)
        for item in (doc or {}).get("slices") or []
        if isinstance(item, dict)
        for interface in item.get("interfaces") or []
    ]
    if published:
        add("## Where to enter")
        add("")
        add("The plan fixed these signatures before any code was written. They")
        add("are the way in; drive the feature through them:")
        add("")
        for slice_id, interface in published:
            add("- `{}`  ({})".format(interface, slice_id))
        add("")

    add("## How to write it")
    add("")
    if profile.get("e2e_framework"):
        add("This project uses **{}**. Use it.".format(profile["e2e_framework"]))
        if commands.get("e2e"):
            add("")
            add("    {}".format(_render(commands["e2e"])))
    else:
        add("No end-to-end runner is installed. **Do not add one** - the plan's")
        add("no-new-dependency constraints still bind. Write the highest-level")
        add("test the existing runner can reach: drive the CLI, call the HTTP")
        add("handler, exercise the exported entry point. One test that goes")
        add("through the real path beats three that mock it.")
    if commands.get("test"):
        add("")
        add("Existing test command: `{}`".format(_render(commands["test"])))
    add("")
    add("One test, or a small suite, covering the feature's user-visible path.")
    add("Not a unit test per slice - those exist already and were enforced.")
    add("")
    add("**Test files only.** Touching production code would invalidate the")
    add("verdict this feature just earned. If the only way to make the test")
    add("pass is to change the implementation, stop and report FAILED.")
    add("")
    add("Run it. A test that has never executed is a guess. Then commit on the")
    add("integration branch with a `test:` prefix.")
    add("")

    add("## Report")
    add("")
    add("Green:")
    add("")
    add("    {}".format(command(run, "report", "--role", "e2e", "--status", "PASS", "--tests", "<one line>")))
    add("")
    add("Nothing here can reach the feature (a GUI with no runner, say):")
    add("")
    add("    {}".format(command(run, "report", "--role", "e2e", "--status", "SKIPPED", "--detail", "<why>")))
    add("")
    add("The feature is genuinely broken end to end - only after you have")
    add("satisfied yourself the fault is not in your own test:")
    add("")
    add("    {}".format(command(run, "report", "--role", "e2e", "--status", "FAILED", "--detail", "<criterion and what happened>")))
    add("")
    add("A FAILED ends the run, so be sure. Debug your test first.")
    return "\n".join(lines)


def scribe(run, doc, criteria, merge_state=None):
    """Prompt for the agent that writes the run up in the progress log."""
    lines = []
    add = lines.append
    entry_path = run.cycle_dir() / "progress-entry.md"

    add("# Progress dispatch - {}".format(run.run_id))
    add("")
    add(_scribe_prompt.INTRO)

    add("## What this run did")
    add("")
    add("Goal: {}".format((doc or {}).get("goal", "")))
    add("Kind: {}".format(run.kind(doc)))
    add("Branch: `{}`, off `{}`".format(run.integration_branch, run.state.get("base_branch")))
    add("Cycles: {}".format(run.cycle))
    add("")

    add("## Read these before writing")
    add("")
    add("- The spec, with the user's clarifications: `{}`".format(run.spec_path))
    add("- The plan and its outcomes: `{}`".format(run.tasks_path))
    add("- What each executor reported: `{}`".format(run.cycle_dir() / "reports"))
    add("- The verdict: `{}`".format(run.cycle_dir() / "verdict.md"))
    add("- The merge report: `{}`".format(run.cycle_dir() / "merge-report.md"))
    add("- The ledger, for the order things happened in: `{}`".format(run.ledger_path))
    if run.cycle > 1:
        add("- Earlier cycles under `{}` - a cycle that failed is where the".format(run.root))
        add("  most useful learnings usually are")
    add("")
    add("Existing entries and standing constraints, so you do not repeat a")
    add("learning already recorded:")
    add("")
    add("    {}".format(command(run, "progress", "show", "--all")))
    add("")
    add("### A learning you are writing for the second time is a rule, not a note")
    add("")
    add("If this run hit something an earlier entry already warned about, do not")
    add("write it again - the earlier entry was read and it did not change the")
    add("outcome. Promote it, so every future plan carries it as a constraint:")
    add("")
    add("    {}".format(command(run, "progress", "promote", "<the rule, one sentence>")))
    add("")
    add("Write it as a rule that binds a plan (\"audit rows come from service")
    add("functions, never signals\"), not as a story about this run. Promote at")
    add("most two per run: a list nobody can hold in their head constrains")
    add("nothing.")
    add("")

    add("## What to write")
    add("")
    add("Write the body of the entry - no heading, no date, no separator; the")
    add("command adds those - to:")
    add("")
    add("    {}".format(entry_path))
    add("")
    add("Shape:")
    add("")
    add("```")
    add(progress.template())
    add("```")
    add("")
    add(_scribe_prompt.LEARNINGS)
    add("")

    add("## Then record it")
    add("")
    add("    {}".format(command(run, "progress", "append", "--body", str(entry_path))))
    add("")
    add("It appends; it never rewrites what is already in the file. If there is")
    add("genuinely nothing worth recording:")
    add("")
    add("    {}".format(command(run, "report", "--role", "scribe", "--status", "SKIPPED", "--detail", "<why>")))
    add("")
    add("Return one line.")
    return "\n".join(lines)


def _render(argv):
    return " ".join(str(part) for part in argv) if argv else "(none detected)"


def replanner(run, previous_cycle):
    lines = []
    add = lines.append

    add("# Replanner dispatch - cycle {}".format(run.cycle))
    add("")
    add("The previous cycle failed verification. Diagnose the root cause, then")
    add("write the plan that fixes it.")
    add("")
    add("## Read")
    add("")
    previous = run.cycle_dir(previous_cycle)
    add("- The verdict: `{}`".format(previous / "verdict.md"))
    add("- The gate results: `{}`".format(previous / "gates.json"))
    add("- What was actually built: `{}`".format(previous / "review.diff"))
    add("- The executors' own reports: `{}`".format(previous / "reports"))
    add("- The plan that produced it: `{}`".format(run.tasks_path))
    # A failed cycle was diagnosed without the request it was meant to
    # satisfy, the merge report, or any verdict older than the last.
    add("- The request, with the user's answers under `## Clarifications`: `{}`".format(run.spec_path))
    add("- What the merge did, and the synthesizer's edits: `{}`".format(previous / "merge-report.md"))
    for cycle in range(previous_cycle - 1, 0, -1):
        older = run.cycle_dir(cycle) / "verdict.md"
        if older.exists():
            add("- The verdict of cycle {}: `{}`".format(cycle, older))
    standing = progress.constraints(run.repo)
    if standing:
        add("")
        add("Standing rules from earlier runs. A remedy that breaks one is not a")
        add("remedy; carry them in `global_constraints`:")
        add("")
        for rule in standing:
            add("- {}".format(rule))
    add("")
    add("## Write")
    add("")
    add("Rewrite `{}` for cycle {}.".format(run.tasks_path, run.cycle))
    add("")
    # Carried means merged, not passed: every finished slice is carried,
    # because its code is on the integration branch whatever the verifier
    # ruled. Saying "passed" here sent the replanner away from the slices it
    # had to remedy.
    add("Slices marked `carried` are merged into the integration branch, whether")
    add("or not the verifier accepted them. Leave them exactly as they are so")
    add("nothing re-executes them. Add only remedial slices, `status: pending`,")
    add("obeying the same ownership and acceptance rules as any plan. A remedial")
    add("slice may own a carried slice's paths: that is how it fixes them.")
    add("")
    lines.extend(_slice_budget())
    add("")
    unmet = [row for row in report.parse_verdict(run, previous_cycle) if row["mark"] != "pass"]
    if unmet:
        add("The verifier did not accept these criteria; each needs a remedy:")
        add("")
        for row in unmet:
            add("- {}/{}: {}".format(row["slice"], row["id"], row["evidence"] or "(no reason given)"))
        add("")
        before = {
            (row["slice"], row["id"])
            for row in report.parse_verdict(run, previous_cycle - 1)
            if row["mark"] != "pass"
        } if previous_cycle > 1 else set()
        repeated = [row for row in unmet if (row["slice"], row["id"]) in before]
        if repeated:
            # Nothing compared verdicts across cycles, so the same criterion
            # could fail every cycle until the cap, remedied the same way.
            add("These failed in the cycle before as well, so the last remedy did")
            add("not work. Do not repeat it: re-read the criterion and the earlier")
            add("verdict, and change the approach or the criterion's wording:")
            add("")
            for row in repeated:
                add("- {}/{}".format(row["slice"], row["id"]))
            add("")
    # The remedy went back to the tier that had just under-delivered.
    add("Give each remedial slice `model: {}` unless it is a one-line change:".format(
        run.config.get("models", {}).get("executor_escalated", "sonnet")
    ))
    add("the default executor has already had its attempt at this.")
    add("")
    add("Validate before you return:")
    add("")
    add("    {}".format(command(run, "plan", "validate")))
    add("")
    add("Return the single line `REPLAN`.")
    return "\n".join(lines)


def _slice(doc, slice_id):
    for item in doc.get("slices") or []:
        if isinstance(item, dict) and item.get("id") == slice_id:
            return item
    raise KeyError("no slice {!r} in the plan".format(slice_id))

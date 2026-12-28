# Pipeline walkthrough

One run, start to finish. Useful when debugging a run or driving the CLI by
hand.

The orchestrator does exactly two things: it starts the run, then it loops.

```bash
python scripts/goatcode.py init --prompt "add magic-link login"

# then, until it says stop:
python scripts/goatcode.py next --json
```

Each `next` returns one action — `run`, `dispatch`, `ask`, `escalate` or
`stop` — which the orchestrator performs before calling `next` again.
Everything below describes what the machine decides at each phase, and the
artifacts that come out.

`goatcode run` is that same loop, performed by Python instead of by a Claude
Code session:

```bash
python scripts/goatcode.py run --prompt "add magic-link login"
```

It does the `init` above, then reads each action and performs it — spawning
`claude -p` per dispatch, asking you the questions on stdin — until `stop`.
Everything below applies unchanged to both.

## `init`

- Preflight: git repo, at least one commit, clean tree, attached HEAD, not a
  linked worktree, and a base branch it can find. Refuses otherwise;
  `--force` proceeds and records the warnings.
- Resolves the **base branch** - `base_branch` from config, else
  `origin/HEAD`'s target, else `main`, else `master` - and records its tip as
  the run's base commit. Everything the run creates forks from there, so the
  final diff is exactly `base..feature`. If you are standing on another
  branch with commits the base lacks, it says so and names them; it does not
  block.
- On the first run this resolution is **written back** to
  `.goatcode/config.yaml`, so no later run re-derives it. When the branch you
  are standing on is not the one it detected - or when a previously recorded
  branch has since been deleted - it stops and asks which to pin, exit code
  `3`, with the question in the `--json` payload under `ask`. Answer with
  `init --base <branch>`. This happens before the run directory, the
  integration worktree and the baseline gates, so a changed answer never
  means installing dependencies twice.
- Hides `.goatcode/` from git: always in `.git/info/exclude`, and — unless
  `manage_gitignore: false` — in the project's `.gitignore`, creating that
  file if absent. The `.gitignore` change is left uncommitted for you to
  review; goat-code does not commit to your branch. Preflight recognises its
  own block, so a later run is not blocked by it.
- With `--clone <url>`, all of the above happens to a clone it makes first:
  `git clone --depth 1` into `./repo` of the empty directory it was started
  in, marked `sandbox: true` in its config. From then on every command
  re-reads that mark and points worktrees and `TEMP`/`TMP`/`TMPDIR` at the
  directory, so the run leaves nothing outside it.
- Prunes orphan worktrees left by an earlier crashed run.
- Creates `.goatcode/runs/<run-id>/` and records the base commit and branch.
- Detects the stack into `stack.json`.
- Creates the integration worktree, installs dependencies, and runs the gates
  to produce `baseline-gates.json`.

Phase becomes `grill`.

## `classify` → size the task

Unless `classifier.enabled` is false, the machine dispatches
`goat-code-classifier` on the cheapest configured model before anything else
runs. It reads `spec.md` and `stack.json`, and is told not to read the rest
of the repository - it may open one file beyond those two only when the
request names it and blast radius cannot be judged without it. It writes
`classification.json`, then runs:

```bash
python scripts/goatcode.py classify --file .goatcode/runs/<id>/classification.json
```

That command validates the JSON, merges it with the deterministic risk
rules, records the result in `state.json` and the ledger, and selects one of
three workflows:

| Workflow | Grill | Approval gate | Verifier | Human sign-off |
| --- | --- | --- | --- | --- |
| `DIRECT_DEVELOPMENT` | no | no | no - gates decide | no |
| `PLANNED_DEVELOPMENT` | yes | yes | yes | no |
| `HIGH_RISK_DEVELOPMENT` | yes | yes | yes | yes |

A `DIRECT_DEVELOPMENT` run still gets a plan - the executors need briefs,
ownership and acceptance criteria - it just skips the questions and the
gate, and a red gate fails it rather than opening a replan cycle.
`DIRECT_DEVELOPMENT` needs **LOW** risk specifically: `MEDIUM` or above
always earns at least `PLANNED_DEVELOPMENT`.

The direct path has two floors, both raise-only. "This is small" is the
classifier's call on the request alone, so once a plan exists it is held
against it: a plan with more than one slice is `COMPLEX`, which moves the
run to `PLANNED_DEVELOPMENT`. And the gates are what stand in for the
verifier on a direct run, so a direct run where no gate produced a result -
a repo with no detectable build, lint or test command - is sent to the
verifier instead of finishing unchecked.

Invalid JSON, an unknown enum, a timeout or no answer at all all take the
same conservative fallback: `NORMAL`/`MEDIUM`, which routes to
`PLANNED_DEVELOPMENT` rather than the cheap path. The deterministic rules
still run, so a fallback on a task that touches authentication still lands
in `HIGH_RISK_DEVELOPMENT`.

The same deterministic rules run a second time once a plan exists, now over
every slice's `owns` and `touches_shared` globs rather than the request
text, and can only raise the risk further. A `HIGH` or `CRITICAL` result -
from either pass - forces the approval gate on for every cycle regardless of
`approval_gate`, including a replan cycle, and the run's `done` message asks
you to sign off, naming the factors that caused it.

## `grill` → dispatch the planner

The machine renders `cycle-N/dispatch/planner-round-R.md` and dispatches
`goat-code-planner` on `opus`. The planner either writes
`cycle-N/questions-round-R.yaml` and returns `QUESTIONS`, or writes
`tasks.yaml` and returns `PLAN`.

At the round cap (`max_grill_rounds`, default 3) the prompt tells the planner
it **must** produce a plan and record anything unresolved as an assumption.

## `ask` → put the questions to the user

The action carries an `AskUserQuestion`-shaped payload built from the
planner's YAML, with its recommendation already marked. The orchestrator asks
and records:

```bash
python scripts/goatcode.py answer Q1="15-minute timer" Q2=Both --note Q1="match the cookie"
```

That appends the Q&A verbatim to `spec.md` under `## Clarifications (round
N)` and increments the round counter. The spec file, not the conversation, is
the durable record — a later cycle re-reads the same file.

Spec-mode runs are grilled too: a spec file is a starting point, not a
contract.

## `plan` → validate

Every `next` re-validates `tasks.yaml`. On failure the planner is
re-dispatched with the exact error list and told to change nothing else,
capped by `max_plan_fix_attempts`. Past the cap the run stops rather than
grinding.

## `approve` → the gate

Applies when `approval_gate` is `chat` (default) and this is a chat-mode
run's first cycle - or unconditionally, every cycle, when the run is
classified `HIGH_RISK_DEVELOPMENT` (see `classify` above). The action
carries the plan table command, the validator warnings and any recorded
assumptions.

```bash
python scripts/goatcode.py approve --yes
python scripts/goatcode.py approve --revise "Split the CLI slice in two."
python scripts/goatcode.py approve --abort
```

`--revise` sends the plan back to the planner with the feedback. `--abort`
reaps the worktrees and ends the run.

## `execute` → the branch, then waves

Before a single line is written, the run's branch gets its real name:

```bash
python scripts/goatcode.py branch
```

The name comes from `branch_template` (default `{kind}/{slug}`), so a
feature run lands on `feature/magic-link-login` and a bugfix on
`bugfix/token-expiry`. This happens here rather than at `init` because the
name depends on `kind` and the goal, which only exist once the plan does. A
name already in use gets a `-2` suffix. Your working tree is not switched to
it - goat-code has never moved your HEAD.

Then a `run` action prepares the wave:

```bash
python scripts/goatcode.py worktree create S1 S2
python scripts/goatcode.py brief S1 S2
```

Then a single `dispatch` action carrying the whole wave — every executor goes
out in one message, which is what makes them concurrent. Each gets its own
rendered prompt naming its brief, the interfaces its dependencies published,
and the command to report with.

Each executor works test-first in its own worktree, commits per green test,
and records its own result:

```bash
python scripts/goatcode.py report --slice S1 --status DONE --tests "7 passed, 0 failed"
```

A `DONE` is checked before it is accepted: clean worktree, HEAD moved from
the slice's base, and every declared test file present. A rejection lists all
the problems and changes nothing.

Where the slice wrote is checked on its commits too, for `DONE` and
`DONE_WITH_CONCERNS` alike: every changed file must match the slice's `owns`
or `touches_shared` globs or be a test file, a shared path may only gain
lines, and the branch may hold no merge commit. Disjoint ownership is what
makes a wave safe to run in parallel, so it is not left to the brief.

**A blocked slice** is retried exactly once, on `models.executor_escalated`.
If it blocks again it is marked failed and the run moves on; its dependents
never become ready, and the replanner picks it up.

## `synthesize` → merge

```bash
python scripts/goatcode.py merge
```

Creates `goatcode/<run-id>/integration` from the base commit and merges each
finished slice branch in dependency order.

This runs after every wave, not once at the end. A slice is dispatched only
when the slices it depends on are *merged*, and its worktree starts at the
integration tip, so a second-wave executor stands in a tree that holds the
code it was told to build on. A run with three waves therefore goes
`execute`, `synthesize`, `execute`, `synthesize`, `execute`, `synthesize`,
`verify`. Each merge takes whatever has finished since the last one; branches
already merged are a no-op. A conflict in one wave holds the next until it is
resolved.

- **clean** — no agent is dispatched at all.
- **conflict** — `goat-code-synthesizer` is dispatched on `sonnet` with the
  conflicted files. It resolves, runs `merge --continue`, repeats, then
  reports `CLEAN`. If the slices genuinely contradict each other it reports
  `ESCALATE`, which writes a failing verdict and sends the run to replan.

## `verify`

```bash
python scripts/goatcode.py verify-package
```

Runs the gates in the integration worktree, classifies failures against the
baseline, writes `review.diff`, and assembles every path the verifier needs.
`goat-code-verifier` reads them and writes `verdict.md`: a summary, a
per-criterion table with evidence, gate results with pre-existing failures
called out, issues ranked critical, major and minor, recommendations,
carried assumptions, an approval status listing what must change, and a
final `VERDICT: PASS` or `VERDICT: FAIL`. Critical and major issues fail
the run; minor issues and recommendations never do, and never become
remedial slices. Then it runs `goatcode verdict`, which reads that line back.

## `e2e`

Only for a `kind: feature` run, and only after the verdict passed.
`goat-code-e2e` is dispatched into the integration worktree with the spec and
every acceptance criterion, and is told **not** to read the diff: a test
written from the implementation only restates it. It writes one test through
the real user-visible path, runs it, commits it with a `test:` prefix, then:

```bash
python scripts/goatcode.py report --role e2e --status PASS --tests "3 passed"
```

`SKIPPED` (with `--detail`) when nothing available can reach the feature -
the run still finishes, with the reason surfaced. `FAILED` (with `--detail`)
when the feature is genuinely broken end to end: the run stops there. That
deliberately does **not** replan, because a brand-new E2E test that fails is
more often the test's fault than the feature's, and a flaky one would eat
the cycle budget.

A `kind: bugfix` run skips this phase entirely. Its slices already had to be
written test-first, and that is the right level for a fix.

## `record`

The last thing before `done`, on every completed run - feature or bugfix.
`goat-code-scribe` reads the run's artifacts and appends one entry to
`.goatcode/progress.txt`:

```
## 2026-08-23 14:05 - 20260823-140012-magic-link
Run: .goatcode/runs/20260823-140012-magic-link
- What was implemented
- Files changed
- **Learnings for future iterations:**
  - routes register in src/routes/index.ts, not by file convention
---
```

The first two sections are brief; git already records what changed. The
learnings are the reason the file exists, and they are drawn from what
actually happened - a `DONE_WITH_CONCERNS`, a failed verdict, a path two
slices both needed. A run that took two cycles has more to teach than one
that went straight through.

The planner is shown these entries at the start of the next run, which is
what closes the loop.

Appending is done by `goatcode progress append`, not by the agent, so "append,
never replace" is a property of the code. The log lives under `.goatcode/`, so
it is git-ignored along with the rest of the run state.

## `done`

The `stop` action carries the message and the `finish` command, which removes
the slice worktrees and keeps the integration branch.

```
DONE

branch: goatcode/20260822-114900-magic-link/integration
review: git diff a1b2c3d..goatcode/20260822-114900-magic-link/integration
merge:  git merge goatcode/20260822-114900-magic-link/integration

nothing was committed to your branch main
```

Merging is your decision, always.

## `replan`

A failing verdict runs `goatcode cycle`: satisfied slices become `carried`, the
old plan is snapshotted, `cycle-N+1/` is created. Then `goat-code-replanner` is
dispatched to diagnose root cause and write a plan containing only remedial
slices. Back to `execute`, skipping the grill and the gate.

Past `max_cycles` the run stops and reports what is still unmet. It does not
loop forever and it does not claim success.

It also stops early when three cycles in a row are verified at the same
integration commit. Remedial slices that merge nothing leave the verifier
judging the same tree, and the replan after it can only restate the same
slices - a blocked environment does that until the cycle cap or the money
runs out. `reopen` starts the count again.

## An agent that never reports

The machine moves on only when an agent runs its reporting command. One that
exits without doing so leaves the disk as it was, so `next` returns the same
dispatch. `max_dispatch_attempts` (default 3) caps how often one agent is
handed the identical prompt - identical meaning the same agent, slice, model
and prompt text, so a new grill round, a new conflict or a retry on the
stronger model each count as a fresh attempt. Past the cap:

- an executor's slice is recorded `BLOCKED`, which earns it the usual single
  retry on `executor_escalated` and then `failed`;
- the classifier is given its documented fallback, `NORMAL`/`MEDIUM`;
- any other agent stops the run as `failed`, naming the agent.

Each `next` call that returns a dispatch counts as one attempt, whether or
not the dispatch is then performed.

The same cap covers a `run` action. `worktree create`, `merge` and `branch`
exit 1 on their own errors, and both front-ends take 1 as an answer, so a
command that fails without changing anything is returned again. When the
same commands come back more than `max_dispatch_attempts` times with no
other action in between, the run stops as `failed` and names them.

## Resuming

Just run `next`. The phase is derived from what is on disk, so it is correct
regardless of what the orchestrator remembers.

```bash
python scripts/goatcode.py resume --json   # the same picture, for a human
```

`failed` is the one phase `next` never derives its way out of. A run that
spent its cycle cap comes back with
`python scripts/goatcode.py reopen --max-cycles N`, which raises the cap,
clears the dispatch and plan-fix counters and lets the next `next`
re-derive the phase. A failure the evidence still decides - a red e2e
test, a gate that regressed on a direct run - would come straight back,
so `reopen` refuses it and says which.
Editing `max_cycles` in `.goatcode/config.yaml` does not reach it: each run
snapshots its config at `init`. The standalone driver's own settings -
`permission_mode`, `max_cost_usd`, `agent_timeout_minutes`, `claude_bin` -
are the exception: they say how agents are started, not what the run
decides, so `goatcode run` reads them from the file every time it starts.

## Tracing a run

```bash
GOATCODE_DEBUG=1 python scripts/goatcode.py next     # or debug: true in the config
```

Appends to `.goatcode/runs/<run-id>/log.txt`: one timestamped line per CLI
command and exit code, per subprocess with its duration, per phase change,
per dispatch and per file written. Command output is not captured - gate
output is already in `gates.json` and agent output in the reports.

```
2026-08-23T14:05:11.208 pid=23732 cli command=next
2026-08-23T14:05:11.331 pid=23732 exec rc=0 ms=118 argv="git rev-parse HEAD"
2026-08-23T14:05:11.402 pid=23732 phase was=plan now=approve
2026-08-23T14:05:11.404 pid=23732 action kind=ask reason=approval
```

The environment variable overrides the config in both directions, so one run
can be traced without editing anything, and `GOATCODE_DEBUG=0` silences a config
that has it on.

## Aborting

```bash
python scripts/goatcode.py abort
```

Removes every worktree including the integration one. Branches survive unless
you pass `--delete-branches`, so committed work stays recoverable.

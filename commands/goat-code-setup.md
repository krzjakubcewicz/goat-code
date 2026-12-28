---
description: Write this repository's goat-code settings and allow rules, without starting a run
model: haiku
argument-hint: "[--base <branch>]"
---

Set goat-code up for this repository. This starts no run and creates no
worktree or branch.

Run:

```bash
python "${CLAUDE_PLUGIN_ROOT}/scripts/goatcode.py" setup --json $ARGUMENTS
```

Exit code `3` means it needs the base branch: put the payload's `ask` to the
user with `AskUserQuestion`, then run the same command again with
`--base <their answer>`. Every step is safe to repeat.

Then report what it did, from the payload:

- `.goatcode/config.yaml`: written fresh, or which keys were added
- the base branch, and whether it was just recorded
- whether `.gitignore` changed - uncommitted, for the user to review
- the detected stack and gate commands
- the interpreter the guard hook will use
- every rule in `allow_rules_added`, verbatim, so the user sees exactly what
  was allowed in `.claude/settings.local.json`
- every warning and problem, verbatim

Do not edit any file yourself, and do not start a run: `/goat-code` does that.

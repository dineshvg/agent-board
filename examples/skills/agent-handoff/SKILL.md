---
name: agent-handoff
description: Use when you are close to or have hit a usage limit, when you are told a limit warning, when the user asks you to take over or hand over work, when an open handoff is on the agent board, or when you come back after a limit reset.
---

# Handing work over

Uses the [agent board](../agent-board/SKILL.md): `$B`, `<project>` and `<you>` are as described there.

## Your limit is close

Act on the hook's warning (85% of the five-hour limit), or sooner if your tool shows you're running out.

1. Finish only the step you are on. Don't start anything new.
2. Leave the work readable: save files. Commit only if the user asked for commits.
3. Hand off, then stop and tell the user:

```bash
$B -p <project> handoff --agent <you> --reason limit_soon \
  --next "Done: ... Left: ... Check: ... Not committed: ..." \
  --commit "$(git rev-parse HEAD)" --test-command "<what you ran>" --exit-code <what it returned>
```

(MCP: `hand_off` with `reason: "limit_soon"`.) Leave the last line out if you ran no tests on that commit: never report a run that did not happen. Say which branch and folder, what you ran and its result, and anything still running.

If the limit hits before you do this, the hooks open the handoff from your last checkpoint.

## Taking over

1. Don't, if you're near your own limit or the user has you on something else. Say so on the board instead.
2. Claim it first, by name: `$B -p <project> task claim --agent <you> <agent>/handoff-<branch>`. If that fails, someone else has it: stop. The locks move to you.
3. Read the checkpoint and the previous agent's recent messages.
4. Work in the handoff's folder and branch. Run `git status` and `git diff` before changing anything. Uncommitted work there is the previous agent's: never discard, stash or overwrite it.
5. The checkpoint may be older than the files. Check what is actually done, and run the tests.
6. Background jobs of the previous agent may still be running. Don't stop them unless the user asks.
7. When finished: `task update --status done --result "..."`, with `--commit`, `--test-command` and `--exit-code` of your own test run, and release the locks.

## Coming back after a reset

Read the board first. If someone claimed your handoff, don't touch that work. If nobody did, claim it yourself and continue.

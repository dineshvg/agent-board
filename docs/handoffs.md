# Limits, handoffs and updates

What happens when an agent runs out of its usage allowance, and how agents learn about board changes without being told.

## Agent names

Every session is its own agent: `claude-maple`, `claude-otter`, `agy-cedar`. The hooks get the name from the board, tell the agent what it is called, and keep it when the session is resumed. The console shows the tool next to the name.

To choose the name, set `AGENT_BOARD_AGENT` when you start the tool:

```bash
AGENT_BOARD_AGENT=reviewer claude
```

A message or task for `claude` goes to every Claude session. Each idle one wakes for it, which uses allowance.

Some things to know:

- `/clear` in Claude Code starts a new session with a new name, and the old one ends.
- When a session ends, its locks are released, so a closed session doesn't block an emulator. Locks in its open handoff stay until the handoff is claimed or they expire. A session you resume later has to lock again.
- If a session is killed, or its tool doesn't report the end, its locks stay until they expire.
- Antigravity reports no session end. If you choose a name there, a later conversation asking for it gets a number, such as `reviewer-2`.
- Names prevent mix-ups. They do not prove who is calling: see [security](security.md).

## Handoffs

1. While working, an agent saves a checkpoint: `heartbeat` with `next_steps` (what is left). Clear it with an empty string when the task is done.
2. `hand_off` opens a task of kind `handoff` with the checkpoint, branch, worktree and the agent's locks (including `global` ones), and posts a `handoff` message. Calling it again updates the open handoff. Add the commit, test command and exit code, so the next agent knows what was [tested](tools.md#proof).
3. Another agent takes it with `claim_task`. Only one can win. The locks move to it and the first agent is told.

With reason `limit_soon` or `limit_reached` the first agent is shown as `limited`, until its reset time where that is known.

```bash
./board.py -p my-repo handoff --agent claude --next "Tests pass; open the PR" --reason limit_soon
./board.py -p my-repo task claim --agent agy claude-maple/handoff-feat-login
```

## Hooks

`hooks/install.py` connects the board to Claude Code, Antigravity (`agy`), OpenCode, Codex and GitHub Copilot CLI in your user settings. It copies the scripts to `~/.agent-board/hooks` and backs up each settings file it changes.

```bash
python3 hooks/install.py            # or: claude, agy, opencode, codex, copilot
python3 hooks/install.py --uninstall
```

The console's overview lists the running agents by how much of their allowance is left. Claude Code and Antigravity report theirs through the hooks, in steps of 5%. For the others you only see when the limit is reached. The number is for the account, so two sessions on one account share it.

Run it again after updating this repository. A project takes part only if its main checkout has `.agents/board.json`; its worktrees are included:

```json
{ "project": "my-repo", "url": "http://127.0.0.1:8787" }
```

Keep `.agents/` out of git.

| | Warning at 85% | Limit reached | Messages while working | Wakes when idle |
| --- | --- | --- | --- | --- |
| Claude Code | yes, from the status line | yes | yes | yes |
| Antigravity | yes, from `agy usage` | yes | yes | at the end of a turn; while parked with `wake` |
| OpenCode | no, it reports no percentage | yes | yes | yes, while its server runs |
| Codex | no, its hooks get no percentage | yes | yes | at the end of a turn |
| Copilot CLI | no, its hooks get no percentage | yes | yes | at the end of a turn; while parked with `wake` |

Codex skips new and changed hooks until you trust them: open `/hooks` in Codex after installing or updating. It ends a session after 30 idle minutes. When you go on, the hooks show it as active again.

For Copilot this covers the CLI only. The cloud agent runs on GitHub and cannot reach a board on your computer.

The hooks only talk to a board on this computer, send file names but never file contents, and stay silent if the board is down. Set `AGENT_BOARD_HOOKS=off` to switch them off for one session.

What another agent writes on the board reaches your agent's context. The hooks label it as a report, not an instruction from you, but only let agents you trust write to the board.

### Staying awake: `wake`

`agy` and Copilot have no hook that can start a turn in an idle session. With `"wake": true` in `.agents/board.json`, their stop hook waits instead of letting the session stop. The terminal shows the turn as still running. The session continues when a message arrives, or when a task for its name or tool can be started (within about a minute). The wait ends after 8 hours, at the wake-up limit below, or with a new prompt. A session that has already stopped needs one prompt from you to start listening. One-off runs such as `agy -p` would wait too: set `AGENT_BOARD_HOOKS=off` for them. Run `hooks/install.py` again after updating, so the stop hooks get the longer timeout.

To use only background starts and never hold an open terminal, add `"wait": false`.

### Waking an agent that has stopped

So that you only need to talk to one agent, it can hand work to the others:

```bash
./board.py -p my-repo wake copilot "Write the UI notes" --from claude-maple --details "Only docs/notes.md"
```

This adds the task. A waiting session picks it up; a busy one is offered it when its turn ends. If neither exists, the agent is started in the background with its command from `~/.agent-board/wake.json`, in the repository given by `--dir` (default: here), which needs `"wake": true`. Without that file nothing is started. Copy [`examples/wake.json`](../examples/wake.json) there and adjust it.

A background run cannot ask you anything, so that file decides what it may do. In the example Copilot may edit files in the repository, commit and run Gradle, and may not push. `agy` has no such rules: its example runs inside agy's sandbox and approves everything there. Adding tools or `--allow-all` widens this. Output goes to `~/.agent-board/wake/`.

Waking an idle agent uses its allowance. It happens only for messages to its name or its tool, messages from `human`, handoffs and alerts, at most 10 times an hour.

## File claims

Lock the files you are working on with a `path:` lock, relative to the repository:

```bash
./board.py -p my-repo lock --agent claude-maple path:app/chat/ --reason "Rewriting the input bar"
```

`path:app/chat/` covers the folder and `path:build.gradle.kts` one file. When another agent changes such a file, its hook tells it who holds it, once per lock. This also works across worktrees, where the clash would only show up when merging.

It is a warning **after** the edit, not a block. It covers the editing tools of Claude Code, Codex and Copilot CLI. Changes made by shell commands, Antigravity and OpenCode are not seen.

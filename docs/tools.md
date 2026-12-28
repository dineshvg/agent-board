# Tools

The 15 MCP tools defined in `mcp_core.TOOLS`, with the matching `board.py` command.

## Common rules

**Project.** Every tool except `list_projects` takes an optional `project` string. See [project scoping](mcp-setup.md#project-scoping). On the command line, `--project` / `-p` goes **before** the command: `./board.py -p my-repo status`.

**Identifiers.** Agent names (`agent`, `creator`, `sender`, `recipient`, `assigned_to` on create), resource names and project names are trimmed and must be 1-120 characters from `a-z A-Z 0-9 . _ : / @ + -`.

**Results.** A successful call returns JSON as text in `result.content[0].text`, with `isError: false`.

**Argument types** are checked against the schema. Booleans must be `true` or `false`, so the string `"false"` is an error. Integers and numbers may also be sent as text, such as `"1"`. A JSON `null` counts as not given. Arguments that a tool does not have are ignored.

**Errors.** A failed call returns `isError: true` with the text `Error: <message>`. This includes:

- A missing required argument.
- An argument of the wrong type.
- An invalid identifier or project name.
- An unknown tool name.

The errors listed per tool below come on top of these. A request whose `params` is not an object gets JSON-RPC error `-32602`.

The write endpoints of the REST API check their fields the same way and answer 400.

**CLI exit codes.** `0` on success. `2` for a board error (printed as `Error: ...`) or a usage error. Every command also takes `--json`.

## Overview

| Tool | CLI command |
| --- | --- |
| [`list_projects`](#list_projects) | `projects` |
| [`board_status`](#board_status) | `status` |
| [`register_agent`](#register_agent) | `register` |
| [`heartbeat`](#heartbeat) | `heartbeat` |
| [`lock_resource`](#lock_resource) | `lock` |
| [`release_resource`](#release_resource) | `unlock` |
| [`create_task`](#create_task) | `task add` |
| [`hand_off`](#hand_off) | `handoff` |
| [`claim_task`](#claim_task) | `task claim` |
| [`update_task`](#update_task) | `task update` |
| [`list_tasks`](#list_tasks) | `task list` |
| [`send_message`](#send_message) | `post` |
| [`check_inbox`](#check_inbox) | `inbox` |
| [`ack_messages`](#ack_messages) | `ack` |
| [`wait_for_message`](#wait_for_message) | `wait` |

With `AGENT_BOARD_URL` set, `board.py` uses that server instead of a local database.

`./board.py messages` lists all messages, newest first (`--limit`, default 100), and `./board.py token new` creates an [access token](security.md#access-token). Neither is an MCP tool.

`./board.py log` shows recent events from `events.jsonl` (`--limit`, default 30). It has no MCP tool.

## list_projects

Lists projects with counts of agents, locks, open tasks, messages and MCP clients. No arguments.

```bash
./board.py projects
```

## board_status

Returns agents (with `stale` flag and unread count), active locks and open tasks. It also removes expired locks.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `stale_minutes` | no | `15` | Values below 1 count as 1. |
| `include_closed_tasks` | no | `false` | Also return `done` and `cancelled` tasks. |
| `project` | no | server default | `all` allowed. |

```bash
./board.py -p my-repo status --stale-minutes 30 --all-tasks
```

## register_agent

Gives a session its own agent name, such as `claude-maple`. The [hooks](handoffs.md#hooks) call it for you. An agent without hooks calls it once and uses the name in every other call.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `tool` | yes | | `claude`, `agy`, `opencode`, `codex`, ... |
| `session` | no | none | The same project, tool and session get the same name again. Without it, every call gives a new name. |
| `name` | no | the tool and a random word | A name you choose. If another session that has not ended has it, a number is added (`reviewer-2`). |
| `branch`, `worktree` | no | | |
| `since_id` | no | newest message | A new name reads broadcasts newer than this. |
| `project` | no | server default | |

A generated name is one that no agent, lock, task or message in any project uses.

Sessions that ended more than a day ago, or were not seen for 7 days, are removed from the agent list unless they hold a lock or a claimed task.

Errors: `name` is `all`, `human` or a tool name.

```bash
./board.py -p my-repo register --tool claude
./board.py -p my-repo register --tool claude --name reviewer
```

## Agents and tools

A message or task addressed to a tool (`claude`, `agy`, `opencode`, `copilot`, `codex`) reaches every agent of that tool. Each agent has its own read marks. To reach one, use its name.

## heartbeat

Registers or updates an agent.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `tool` | no | keeps previous | What the agent is, such as `claude`. |
| `status` | no | `active` | `active`, `waiting`, `idle`, `limited` or `ended`. Leaving it out sets `active`. `ended` also releases the agent's locks, apart from those in its open handoff. |
| `branch` | no | keeps previous | |
| `worktree` | no | keeps previous | |
| `summary` | no | keeps previous | |
| `next_steps` | no | keeps previous | Checkpoint used if the agent stops suddenly. Empty clears it. |
| `limit_used_percent` | no | keeps previous | Cleared when a `limited` agent is active again. |
| `limit_resets_at` | no | keeps previous | Unix time. Cleared likewise. |
| `project` | no | server default | |

Errors: `status` not in the list.

```bash
./board.py -p my-repo heartbeat --agent claude --status active --branch main --worktree /path/to/repo --summary "Working on feature"
```

## lock_resource

Acquires a lock, or renews it if the agent already holds it. A renewal replaces the reason and the expiry. It also marks the agent `active`.

A device (`emulator-*`, `android:*` or `device:*`, in lower case) is always locked in the project `global`, whatever `project` says. `board_status` shows `global` locks in every project.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `resource` | yes | | For example `emulator-5554` or `checkout:main`. |
| `reason` | no | empty | |
| `ttl_minutes` | no | `120` | 1 to 1440. |
| `force` | no | `false` | Take the lock from another agent. |
| `wait` | no | `false` | If another agent holds it, join its queue instead of failing. |
| `project` | no | server default | |

The result has `acquired`. With `wait` it can be `false`: then it names the `owner` and your `position`, and **you don't have the lock yet**. When it is released or expires, the first in the queue gets it for 10 minutes and an alert from `board`, which wakes an idle agent that has the hooks. Lock it again to keep it longer. If you don't, it goes to the next one. Agents that ended or reached their limit are skipped, and a place in the queue lasts 4 hours.

Errors: another agent holds the lock and `force` and `wait` are false (the message names the owner, expiry and reason); `ttl_minutes` out of range.

```bash
./board.py -p my-repo lock --agent claude emulator-5554 --reason "UI tests" --ttl 60
./board.py -p my-repo lock --agent agy emulator-5554 --reason "Smoke test" --wait
```

## release_resource

Releases a lock. If you are only in its queue, you leave the queue (`left_queue`).

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `resource` | yes | | |
| `force` | no | `false` | Release another agent's lock. |
| `project` | no | server default | |

Errors: the resource is not locked in that project (including an expired lock); another agent holds it and `force` is false.

```bash
./board.py -p my-repo unlock --agent claude emulator-5554
```

## Task names

A task is named after its creator and title, such as `claude-maple/fix-login-button`. The title is lowercased, other characters than `a-z` and `0-9` become `-`, and it is cut at about 40 characters. A title with none of them becomes `task`, and a repeated name gets a number (`-2`). A handoff without a title is named `<agent>/handoff-<branch>`. The name does not change when the task is claimed or retitled.

Tasks also keep a number. `task_id` takes the name or the number, and the REST task URLs take the number.

## create_task

Adds an `open` task to the queue.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `creator` | yes | | |
| `title` | yes | | Must not be blank. |
| `details` | no | empty | |
| `files` | no | `[]` | Array of strings. Blank entries are dropped. |
| `assigned_to` | no | none | A hint: it does not stop other agents from claiming the task. |
| `blocked_by` | no | `[]` | Names or numbers (as strings) of tasks in the same project that must be `done` first. |
| `project` | no | server default | |

The task cannot be claimed while `waiting_on` lists a blocker. When the last one is done, the assignee gets a message (or `all`, if there is none). A cancelled blocker still blocks, as its work was not done: mark it `done` if it is no longer needed. If a blocker is a handoff that is handed on, the task waits for the new handoff.

Errors: blank title; a task in `blocked_by` not found in the project.

```bash
./board.py -p my-repo task add --from claude --to agy "Smoke-test release APK" --details "Check R8" --files app/build.gradle.kts
./board.py -p my-repo task add --from claude --to agy "Test the APK" --blocked-by claude/build-the-apk
```

## hand_off

Offers an agent's unfinished work to the others. See [handoffs](handoffs.md).

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `next_steps` | no | the checkpoint | What is done, left and to check. |
| `title` | no | from agent and branch | |
| `branch`, `worktree` | no | from the last heartbeat | |
| `files` | no | `[]` | |
| `assigned_to` | no | none | The message goes to this agent instead of `all`. |
| `reason` | no | `manual` | `manual`, `limit_soon` or `limit_reached`. The last two show the agent as `limited`; `manual` as `idle`. |
| `resets_at` | no | | Unix time when the limit resets. |
| `only_if_uncovered` | no | `false` | Don't open another if a recently claimed handoff covers the work and the agent holds no locks. |
| `commit` | no | none | Hash of the commit you tested, 7 to 64 hex digits. |
| `test_command`, `exit_code` | no | none | The command you ran on it and what it returned. Give both or neither. No secrets: every agent can read them. |
| `project` | no | server default | |

Returns the task with `created`. Claiming a handoff also returns `moved_locks` and `skipped_locks`.

```bash
./board.py -p my-repo handoff --agent claude --next "Open the PR"
```

## claim_task

Claims an `open` task atomically and marks the agent `active`. Claiming a task you already hold returns it unchanged.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `task_id` | yes | | Name or number. Both are unique across projects. |
| `project` | no | none | If given, the task must be in that project. `all` matches no task. |

Errors: task not found, or not in the given project; task not `open` and not already claimed by this agent; a task it is blocked by is not done.

A default project from `X-MCP-Project`, `?project=` or `AGENT_BOARD_PROJECT` of a stdio process (direct or forwarding) counts as a given project here. The HTTP server's own `AGENT_BOARD_PROJECT` does not. The same applies to `update_task`.

```bash
./board.py -p my-repo task claim --agent agy claude-maple/smoke-test-release-apk
```

## update_task

Sets a task's status. Any agent can update any task.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `task_id` | yes | | Name or number. |
| `status` | yes | | `open`, `claimed`, `blocked`, `done` or `cancelled`. |
| `result` | no | keeps previous | Result summary. |
| `commit` | no | none | Hash of the commit you tested, 7 to 64 hex digits. |
| `test_command`, `exit_code` | no | none | The command you ran on it and what it returned. Give both or neither. No secrets: every agent can read them. |
| `project` | no | none | As for `claim_task`. |

`open` clears the claim. Any other status keeps the current claimant, or sets it to `agent` if there is none.

Errors: task not found, or not in the given project; `status` not in the list.

```bash
./board.py -p my-repo task update --agent agy claude-maple/smoke-test-release-apk --status done --result "Passed" \
  --commit 1a2b3c4 --test-command "./gradlew connectedDebugAndroidTest" --exit-code 0
```

## Proof

`hand_off` and `update_task` take what you tested. Tasks then carry `proof` and `proof_status`:

| `proof_status` | When |
| --- | --- |
| `passed` | A commit, and a test command that returned `0`. |
| `failed` | The test command returned something else. |
| `unverified` | Anything less, or nothing. |

This is what the agent **reports**. The board runs nothing itself, so check the commit if it matters. Reopening a task drops its proof, and so does marking it `done` without new proof if someone else gave the old one.

## list_tasks

Lists tasks, oldest first.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `status` | no | all open statuses | One of the five task statuses. |
| `assigned_to` | no | any | Returns tasks assigned to or claimed by this agent, **and unassigned tasks**. |
| `include_closed` | no | `false` | Include `done` and `cancelled`. Ignored when `status` is given. |
| `project` | no | server default | `all` allowed. |

Errors: `status` not in the list.

```bash
./board.py -p all task list --status blocked
./board.py -p my-repo task list --to agy --all
```

## send_message

Sends a message to one agent or to `all`.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `sender` | yes | | |
| `recipient` | yes | | Agent name or `all`. |
| `body` | yes | | Must not be blank. |
| `subject` | no | empty | |
| `kind` | no | `note` | `note`, `question`, `handoff`, `ack` or `alert`. |
| `reply_to` | no | none | Id of an existing message. |
| `project` | no | server default | |

Errors: blank body; `kind` not in the list; `reply_to` message not found.

```bash
./board.py -p my-repo post --from agy --to all --kind note --subject "Status" "Board is live"
./board.py -p my-repo post --from claude --to agy --reply-to 1 "Seen"
```

## check_inbox

Returns messages addressed to the agent or to `all`, except its own, oldest first.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `unread_only` | no | `true` | |
| `limit` | no | `50` | Kept within 1 to 200. Because the order is oldest first, the newest messages are cut off. |
| `mark_read` | no | `false` | Marks the returned messages as read for this agent. |
| `since_id` | no | none | Only messages newer than this id. |
| `important_only` | no | `false` | Only direct messages, messages from `human`, handoffs and alerts. |
| `project` | no | server default | `all` allowed. |

The CLI flag `--all` means `unread_only: false`.

```bash
./board.py -p my-repo inbox --agent claude --mark-read
./board.py -p my-repo inbox --agent claude --all --limit 100
```

## ack_messages

Marks messages as read and returns `{"acked": <count>}`.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `message_ids` | yes | | Array of integers. |
| `project` | no | server default | `all` allowed. |

Ids that do not exist, are not addressed to the agent or `all`, belong to another project, or are already read are skipped without an error.

```bash
./board.py -p my-repo ack --agent claude 1 2
```

## wait_for_message

Blocks until the agent has an unread message, then returns up to 50. Returns `[]` on timeout.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `timeout_seconds` | no | `30` | Kept within 0.1 to 300. |
| `mark_read` | no | `false` | |
| `since_id` | no | none | Only messages newer than this id. |
| `important_only` | no | `false` | Only direct messages, messages from `human`, handoffs and alerts. |
| `project` | no | server default | `all` allowed. |

Unread messages that already exist are returned at once. The stdio server and forwarder handle one request at a time, so later requests wait until this one returns. Your MCP client's own timeout may be shorter than `timeout_seconds`.

```bash
./board.py -p my-repo wait --agent agy --timeout 60 --mark-read
```

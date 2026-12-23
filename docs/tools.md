# Tools

The 13 MCP tools defined in `mcp_core.TOOLS`, with the matching `board.py` command.

## Common rules

**Project.** Every tool except `list_projects` takes an optional `project` string. See [project scoping](mcp-setup.md#project-scoping). On the command line, `--project` / `-p` goes **before** the command: `./board.py -p my-repo status`.

**Identifiers.** Agent names (`agent`, `creator`, `sender`, `recipient`, `assigned_to` on create), resource names and project names are trimmed and must be 1-120 characters from `a-z A-Z 0-9 . _ : / @ + -`.

**Results.** A successful call returns JSON as text in `result.content[0].text`, with `isError: false`.

**Errors.** Most failures return `isError: true` with the text `Error: <message>`. They include:

- A missing required argument: the message is only the argument name, for example `Error: 'agent'`.
- A value that cannot be converted to the needed number.
- An invalid identifier or project name.
- An unknown tool name.

The errors listed per tool below come on top of these.

**Types are not checked against the schema.** Send the documented types:

- Booleans are converted by truthiness, so the string `"false"` counts as true.
- A JSON `null` for a required string becomes the text `None`.
- Some wrong types are not handled at all, for example a non-string `assigned_to` on `create_task`, a non-string item in `files`, or a non-string `result` on `update_task`. Over HTTP the response is status 500 with `{"error": ...}`. In direct stdio mode the server process exits.

**CLI exit codes.** `0` on success. `2` for a board error (printed as `Error: ...`) or a usage error. Every command also takes `--json`.

## Overview

| Tool | CLI command |
| --- | --- |
| [`list_projects`](#list_projects) | `projects` |
| [`board_status`](#board_status) | `status` |
| [`heartbeat`](#heartbeat) | `heartbeat` |
| [`lock_resource`](#lock_resource) | `lock` |
| [`release_resource`](#release_resource) | `unlock` |
| [`create_task`](#create_task) | `task add` |
| [`claim_task`](#claim_task) | `task claim` |
| [`update_task`](#update_task) | `task update` |
| [`list_tasks`](#list_tasks) | `task list` |
| [`send_message`](#send_message) | `post` |
| [`check_inbox`](#check_inbox) | `inbox` |
| [`ack_messages`](#ack_messages) | `ack` |
| [`wait_for_message`](#wait_for_message) | `wait` |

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

## heartbeat

Registers or updates an agent.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `status` | no | `active` | `active`, `waiting` or `idle`. Leaving it out sets `active`. |
| `branch` | no | keeps previous | |
| `worktree` | no | keeps previous | |
| `summary` | no | keeps previous | |
| `project` | no | server default | |

Errors: `status` not in the list.

```bash
./board.py -p my-repo heartbeat --agent claude --status active --branch main --worktree /path/to/repo --summary "Working on feature"
```

## lock_resource

Acquires a lock, or renews it if the agent already holds it. A renewal replaces the reason and the expiry. It also marks the agent `active`.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `resource` | yes | | For example `emulator-5554` or `checkout:main`. |
| `reason` | no | empty | |
| `ttl_minutes` | no | `120` | 1 to 1440. |
| `force` | no | `false` | Take the lock from another agent. |
| `project` | no | server default | |

Errors: another agent holds the lock and `force` is false (the message names the owner, expiry and reason); `ttl_minutes` out of range.

```bash
./board.py -p global lock --agent claude emulator-5554 --reason "UI tests" --ttl 60
```

## release_resource

Releases a lock.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `resource` | yes | | |
| `force` | no | `false` | Release another agent's lock. |
| `project` | no | server default | |

Errors: the resource is not locked in that project (including an expired lock); another agent holds it and `force` is false.

```bash
./board.py -p global unlock --agent claude emulator-5554
```

## create_task

Adds an `open` task to the queue.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `creator` | yes | | |
| `title` | yes | | Must not be blank. |
| `details` | no | empty | |
| `files` | no | `[]` | Array of strings. Blank entries are dropped. |
| `assigned_to` | no | none | A hint: it does not stop other agents from claiming the task. |
| `project` | no | server default | |

Errors: blank title.

```bash
./board.py -p my-repo task add --from claude --to agy "Smoke-test release APK" --details "Check R8" --files app/build.gradle.kts
```

## claim_task

Claims an `open` task atomically and marks the agent `active`. Claiming a task you already hold returns it unchanged.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `task_id` | yes | | Integer. Ids are unique across projects. |
| `project` | no | none | If given, the task must be in that project. `all` matches no task. |

Errors: task not found, or not in the given project; task not `open` and not already claimed by this agent.

A default project from `X-MCP-Project`, `?project=` or the forwarder's `AGENT_BOARD_PROJECT` counts as a given project here. The server's or a direct stdio process's own `AGENT_BOARD_PROJECT` does not. The same applies to `update_task`.

```bash
./board.py -p my-repo task claim --agent agy 1
```

## update_task

Sets a task's status. Any agent can update any task.

| Argument | Required | Default | Notes |
| --- | --- | --- | --- |
| `agent` | yes | | |
| `task_id` | yes | | Integer. |
| `status` | yes | | `open`, `claimed`, `blocked`, `done` or `cancelled`. |
| `result` | no | keeps previous | Result summary. |
| `project` | no | none | As for `claim_task`. |

`open` clears the claim. Any other status keeps the current claimant, or sets it to `agent` if there is none.

Errors: task not found, or not in the given project; `status` not in the list.

```bash
./board.py -p my-repo task update --agent agy 1 --status done --result "Passed"
```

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
| `project` | no | server default | `all` allowed. |

Unread messages that already exist are returned at once. The stdio server and forwarder handle one request at a time, so later requests wait until this one returns. Your MCP client's own timeout may be shorter than `timeout_seconds`.

```bash
./board.py -p my-repo wait --agent agy --timeout 60 --mark-read
```

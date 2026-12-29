"""Shared MCP tool definitions and dispatcher for both stdio and HTTP MCP transports."""

from __future__ import annotations

import json
import math
import sys
import time
from typing import Any

from store import (
    DEFAULT_LOCK_TTL_MINUTES,
    DEFAULT_STALE_MINUTES,
    VALID_AGENT_STATUSES,
    VALID_HANDOFF_REASONS,
    VALID_MESSAGE_KINDS,
    VALID_TASK_STATUSES,
    BoardStore,
    ValidationError,
)

SERVER_INFO = {"name": "agent-board", "version": "1.0.0"}
SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_projects",
        "description": "List known projects/namespaces on this board with counts of agents, locks, open tasks, messages, and MCP clients.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "board_status",
        "description": "Get current agent heartbeats (with stale flag and unread counts), active resource locks, and open tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "stale_minutes": {"type": "integer", "default": DEFAULT_STALE_MINUTES},
                "include_closed_tasks": {"type": "boolean", "default": False},
                "include_archived": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "register_agent",
        "description": "Get your own agent name, once per session, if the board has not already told you one. "
        "Use that name in every other call.",
        "inputSchema": {
            "type": "object",
            "required": ["tool"],
            "properties": {
                "tool": {"type": "string", "description": "What you are: claude, agy, opencode, copilot, codex, ..."},
                "session": {"type": "string", "description": "Your session ID. The same session gets the same name."},
                "name": {"type": "string", "description": "A name the user chose for this session."},
                "branch": {"type": "string"},
                "worktree": {"type": "string"},
                "since_id": {"type": "integer", "description": "Read broadcasts newer than this message ID."},
            },
        },
    },
    {
        "name": "heartbeat",
        "description": "Register or update an agent's active status, branch, worktree, and summary.",
        "inputSchema": {
            "type": "object",
            "required": ["agent"],
            "properties": {
                "agent": {"type": "string", "description": "Your own agent name, such as claude-maple."},
                "tool": {"type": "string", "description": "What you are: claude, agy, opencode, copilot, codex, ..."},
                "status": {"type": "string", "enum": list(VALID_AGENT_STATUSES), "default": "active"},
                "branch": {"type": "string"},
                "worktree": {"type": "string"},
                "summary": {"type": "string"},
                "next_steps": {"type": "string", "description": "Checkpoint: what is left to do. Used if you stop suddenly."},
                "limit_used_percent": {"type": "number"},
                "limit_resets_at": {"type": "number", "description": "Unix time when the usage limit resets."},
            },
        },
    },
    {
        "name": "hand_off",
        "description": "Offer your unfinished work to other agents, for example before a usage limit. Stop working afterwards.",
        "inputSchema": {
            "type": "object",
            "required": ["agent"],
            "properties": {
                "agent": {"type": "string"},
                "next_steps": {"type": "string", "description": "What is done, what is left and what to check."},
                "title": {"type": "string"},
                "branch": {"type": "string"},
                "worktree": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "assigned_to": {"type": "string"},
                "reason": {"type": "string", "enum": list(VALID_HANDOFF_REASONS), "default": "manual"},
                "resets_at": {"type": "number", "description": "Unix time when your usage limit resets."},
                "only_if_uncovered": {"type": "boolean", "default": False},
                "commit": {"type": "string", "description": "Hash of the commit you tested."},
                "test_command": {"type": "string", "description": "The test command you ran on it, without secrets."},
                "exit_code": {"type": "integer", "description": "What that command returned."},
            },
        },
    },
    {
        "name": "lock_resource",
        "description": "Atomically acquire or renew a TTL lock on a resource (e.g. emulator-5554, device:pixel-6-pro, checkout:main, path:app/chat/). "
        "If it is busy, wait=true puts you in its queue: check 'acquired' in the result. You get a message when it is yours.",
        "inputSchema": {
            "type": "object",
            "required": ["agent", "resource"],
            "properties": {
                "agent": {"type": "string"},
                "resource": {"type": "string"},
                "reason": {"type": "string", "default": ""},
                "ttl_minutes": {"type": "integer", "default": DEFAULT_LOCK_TTL_MINUTES},
                "force": {"type": "boolean", "default": False},
                "wait": {"type": "boolean", "default": False, "description": "Queue for it if another agent holds it."},
            },
        },
    },
    {
        "name": "release_resource",
        "description": "Release a lock held by this agent, or leave its queue.",
        "inputSchema": {
            "type": "object",
            "required": ["agent", "resource"],
            "properties": {
                "agent": {"type": "string"},
                "resource": {"type": "string"},
                "force": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "create_task",
        "description": "Post a task or handoff to the shared task queue.",
        "inputSchema": {
            "type": "object",
            "required": ["creator", "title"],
            "properties": {
                "creator": {"type": "string"},
                "title": {"type": "string"},
                "details": {"type": "string", "default": ""},
                "files": {"type": "array", "items": {"type": "string"}},
                "assigned_to": {"type": "string"},
                "blocked_by": {"type": "array", "items": {"type": "string"},
                               "description": "Names or numbers of tasks that must be done first."},
            },
        },
    },
    {
        "name": "claim_task",
        "description": "Atomically claim an open task by ID so two agents cannot grab the same task.",
        "inputSchema": {
            "type": "object",
            "required": ["agent", "task_id"],
            "properties": {
                "agent": {"type": "string"},
                "task_id": {"type": "string", "description": "Task name, such as claude-maple/fix-login, or its number."},
            },
        },
    },
    {
        "name": "update_task",
        "description": "Update a task's status (open, claimed, blocked, done, cancelled) and optional result summary. "
        "With done, say what you tested: commit, test_command and exit_code. Otherwise it shows as unverified.",
        "inputSchema": {
            "type": "object",
            "required": ["agent", "task_id", "status"],
            "properties": {
                "agent": {"type": "string"},
                "task_id": {"type": "string", "description": "Task name or number."},
                "status": {"type": "string", "enum": list(VALID_TASK_STATUSES)},
                "result": {"type": "string"},
                "commit": {"type": "string", "description": "Hash of the commit you tested."},
                "test_command": {"type": "string", "description": "The test command you ran on it, without secrets."},
                "exit_code": {"type": "integer", "description": "What that command returned."},
            },
        },
    },
    {
        "name": "list_tasks",
        "description": "List tasks filtered by status or assignee.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": list(VALID_TASK_STATUSES)},
                "assigned_to": {"type": "string"},
                "include_closed": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "send_message",
        "description": "Send a message to a specific agent or 'all'.",
        "inputSchema": {
            "type": "object",
            "required": ["sender", "recipient", "body"],
            "properties": {
                "sender": {"type": "string"},
                "recipient": {"type": "string", "description": "Agent name, a tool (all its sessions) or 'all'."},
                "body": {"type": "string"},
                "subject": {"type": "string", "default": ""},
                "kind": {"type": "string", "enum": list(VALID_MESSAGE_KINDS), "default": "note"},
                "reply_to": {"type": "integer"},
            },
        },
    },
    {
        "name": "check_inbox",
        "description": "Check unread (or all) messages addressed to an agent or 'all'.",
        "inputSchema": {
            "type": "object",
            "required": ["agent"],
            "properties": {
                "agent": {"type": "string"},
                "unread_only": {"type": "boolean", "default": True},
                "limit": {"type": "integer", "default": 50},
                "mark_read": {"type": "boolean", "default": False},
                "since_id": {"type": "integer", "description": "Only messages newer than this ID."},
                "important_only": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "ack_messages",
        "description": "Mark one or more message IDs as read for an agent.",
        "inputSchema": {
            "type": "object",
            "required": ["agent", "message_ids"],
            "properties": {
                "agent": {"type": "string"},
                "message_ids": {"type": "array", "items": {"type": "integer"}},
            },
        },
    },
    {
        "name": "wait_for_message",
        "description": "Block up to timeout_seconds until an unread message arrives for the agent.",
        "inputSchema": {
            "type": "object",
            "required": ["agent"],
            "properties": {
                "agent": {"type": "string"},
                "timeout_seconds": {"type": "number", "default": 30},
                "mark_read": {"type": "boolean", "default": False},
                "since_id": {"type": "integer", "description": "Only messages newer than this ID."},
                "important_only": {"type": "boolean", "default": False, "description": "Only direct, user, handoff and alert messages."},
            },
        },
    },
]


TOOLS += [
    {
        "name": "agent_activity",
        "description": "Counts of what each agent and tool reported: tasks finished and blocked, test results, "
        "messages and background runs. They say what was reported, not how good it was.",
        "inputSchema": {"type": "object", "properties": {"hours": {"type": "number", "description": "Omit for all time."}}},
    },
    {
        "name": "list_runs",
        "description": "Background runs of agents, newest first.",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 100}}},
    },
    {
        "name": "report_run",
        "description": "Used by 'board.py wake' to record a background run. Without run_id it starts one.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "integer"},
                "tool": {"type": "string"},
                "task": {"type": "string"},
                "title": {"type": "string"},
                "log": {"type": "string"},
                "status": {"type": "string"},
                "exit_code": {"type": "integer"},
            },
        },
    },
    {
        "name": "stop_run",
        "description": "Ask for a background run to be ended. Only when the user wants it.",
        "inputSchema": {"type": "object", "required": ["run_id"], "properties": {"run_id": {"type": "integer"}}},
    },
    {
        "name": "archive_agent",
        "description": "Hide an agent that is gone, or all inactive ones. Only when the user wants it.",
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {"type": "string", "description": "archive, unarchive or inactive"},
                "agent": {"type": "string"},
                "force": {"type": "boolean", "description": "Release its locks and reopen its tasks."},
            },
        },
    },
]


def _attach_project_schema() -> None:
    for tool in TOOLS:
        if tool["name"] == "list_projects":
            continue
        props = tool["inputSchema"].setdefault("properties", {})
        props.setdefault(
            "project",
            {
                "type": "string",
                "description": "Optional project namespace (defaults to server AGENT_BOARD_PROJECT; read tools also accept 'all').",
            },
        )


_attach_project_schema()


_TYPE_NAMES = {
    "string": "a string",
    "integer": "an integer",
    "number": "a number",
    "boolean": "true or false",
    "array": "an array",
}


def _matches_type(value: Any, schema: dict[str, Any]) -> bool:
    kind = schema["type"]
    if kind == "string":
        return isinstance(value, str)
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "array":
        return isinstance(value, list) and all(_matches_type(item, schema["items"]) for item in value)
    # Numbers may arrive as text ("1"), which clients have always been able to send.
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        number = float(value)
        if kind == "integer":
            # SQLite integers are signed 64-bit.
            return number.is_integer() and -(2**63) <= int(value) < 2**63
    except (ValueError, OverflowError):
        return False
    return math.isfinite(number)


def _validate_args(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Check arguments against the tool's input schema. Nulls count as not given."""
    schema = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
    if schema is None:
        raise ValidationError(f"Unknown tool: {name}")
    args = {key: value for key, value in args.items() if value is not None}
    # Task numbers were sent as numbers before tasks had names.
    number = args.get("task_id")
    if isinstance(number, (int, float)) and not isinstance(number, bool) and math.isfinite(number) and number == int(number):
        args["task_id"] = str(int(number))
    for key in schema.get("required", []):
        if key not in args:
            raise ValidationError(f"Missing required argument: {key}")
    for key, prop in schema["properties"].items():
        if key in args and not _matches_type(args[key], prop):
            expected = _TYPE_NAMES[prop["type"]]
            if prop["type"] == "array":
                expected += f" of {prop['items']['type']}s"
            raise ValidationError(f"Argument '{key}' must be {expected}.")
    return args


def _optional(kind: type, value: Any) -> Any:
    return None if value is None else kind(value)


def call_tool(store: BoardStore, name: str, args: dict[str, Any], default_project: str | None = None) -> Any:
    args = _validate_args(name, args)
    proj = args.get("project") if args.get("project") not in (None, "") else default_project
    if name == "list_projects":
        return store.list_projects()
    if name == "board_status":
        return store.get_status(
            stale_minutes=int(args.get("stale_minutes", DEFAULT_STALE_MINUTES)),
            include_closed_tasks=bool(args.get("include_closed_tasks", False)),
            project=proj,
            include_archived=bool(args.get("include_archived", False)),
        )
    if name == "agent_activity":
        return store.activity(project=proj, hours=_optional(float, args.get("hours")))
    if name == "list_runs":
        return store.list_runs(project=proj, limit=int(args.get("limit", 100)))
    if name == "report_run":
        if args.get("run_id") is not None:
            return store.update_run(
                int(args["run_id"]), str(args.get("status", "running")), _optional(int, args.get("exit_code"))
            )
        return store.start_run(
            str(args.get("tool", "")), str(args.get("task", "")), str(args.get("title", "")),
            str(args.get("log", "")), project=proj,
        )
    if name == "stop_run":
        return store.stop_run(int(args["run_id"]))
    if name == "archive_agent":
        action = str(args["action"])
        if action == "inactive":
            return store.archive_inactive(project=proj)
        if action not in ("archive", "unarchive"):
            raise ValidationError("action must be archive, unarchive or inactive.")
        if not args.get("agent"):
            raise ValidationError("Missing required argument: agent")
        if action == "unarchive":
            return store.unarchive_agent(str(args["agent"]), project=proj)
        return store.archive_agent(str(args["agent"]), project=proj, force=bool(args.get("force", False)))
    if name == "register_agent":
        return store.register_agent(
            tool=str(args["tool"]),
            session=args.get("session"),
            name=args.get("name"),
            branch=args.get("branch"),
            worktree=args.get("worktree"),
            since_id=_optional(int, args.get("since_id")),
            project=proj,
        )
    if name == "heartbeat":
        return store.heartbeat(
            agent=str(args["agent"]),
            status=str(args.get("status", "active")),
            branch=args.get("branch"),
            worktree=args.get("worktree"),
            summary=args.get("summary"),
            project=proj,
            next_steps=args.get("next_steps"),
            limit_used_percent=_optional(float, args.get("limit_used_percent")),
            limit_resets_at=_optional(float, args.get("limit_resets_at")),
            tool=args.get("tool"),
        )
    if name == "hand_off":
        return store.hand_off(
            agent=str(args["agent"]),
            next_steps=args.get("next_steps"),
            title=args.get("title"),
            branch=args.get("branch"),
            worktree=args.get("worktree"),
            files=list(args.get("files") or []),
            assigned_to=args.get("assigned_to"),
            reason=str(args.get("reason", "manual")),
            resets_at=_optional(float, args.get("resets_at")),
            only_if_uncovered=bool(args.get("only_if_uncovered", False)),
            project=proj,
            commit=args.get("commit"),
            test_command=args.get("test_command"),
            exit_code=_optional(int, args.get("exit_code")),
        )
    if name == "lock_resource":
        return store.lock_resource(
            agent=str(args["agent"]),
            resource=str(args["resource"]),
            reason=str(args.get("reason", "")),
            ttl_minutes=int(args.get("ttl_minutes", DEFAULT_LOCK_TTL_MINUTES)),
            force=bool(args.get("force", False)),
            wait=bool(args.get("wait", False)),
            project=proj,
        )
    if name == "release_resource":
        return store.release_resource(
            agent=str(args["agent"]),
            resource=str(args["resource"]),
            force=bool(args.get("force", False)),
            project=proj,
        )
    if name == "create_task":
        return store.create_task(
            creator=str(args["creator"]),
            title=str(args["title"]),
            details=str(args.get("details", "")),
            files=list(args.get("files") or []),
            assigned_to=args.get("assigned_to"),
            project=proj,
            blocked_by=list(args.get("blocked_by") or []),
        )
    if name == "claim_task":
        return store.claim_task(
            agent=str(args["agent"]),
            task_id=str(args["task_id"]),
            project=proj,
        )
    if name == "update_task":
        return store.update_task(
            agent=str(args["agent"]),
            task_id=str(args["task_id"]),
            status=str(args["status"]),
            result=args.get("result"),
            project=proj,
            commit=args.get("commit"),
            test_command=args.get("test_command"),
            exit_code=_optional(int, args.get("exit_code")),
        )
    if name == "list_tasks":
        return store.list_tasks(
            status=args.get("status"),
            assigned_to=args.get("assigned_to"),
            include_closed=bool(args.get("include_closed", False)),
            project=proj,
        )
    if name == "send_message":
        return store.send_message(
            sender=str(args["sender"]),
            recipient=str(args["recipient"]),
            body=str(args["body"]),
            subject=str(args.get("subject", "")),
            kind=str(args.get("kind", "note")),
            reply_to=int(args["reply_to"]) if args.get("reply_to") is not None else None,
            project=proj,
        )
    if name == "check_inbox":
        return store.check_inbox(
            agent=str(args["agent"]),
            unread_only=bool(args.get("unread_only", True)),
            limit=int(args.get("limit", 50)),
            mark_read=bool(args.get("mark_read", False)),
            project=proj,
            since_id=_optional(int, args.get("since_id")),
            important_only=bool(args.get("important_only", False)),
        )
    if name == "ack_messages":
        acked = store.ack_messages(
            agent=str(args["agent"]),
            message_ids=[int(x) for x in args["message_ids"]],
            project=proj,
        )
        return {"acked": acked}
    if name == "wait_for_message":
        return store.wait_for_message(
            agent=str(args["agent"]),
            timeout_seconds=float(args.get("timeout_seconds", 30)),
            mark_read=bool(args.get("mark_read", False)),
            project=proj,
            since_id=_optional(int, args.get("since_id")),
            important_only=bool(args.get("important_only", False)),
        )
    raise ValidationError(f"Unknown tool: {name}")


def _extract_agent_hint(args: dict[str, Any]) -> str | None:
    for key in ("agent", "sender", "creator", "recipient", "assigned_to"):
        val = args.get(key)
        if isinstance(val, str) and val.strip() and val.strip() != "all":
            return val.strip()[:64]
    return None


def _safe_record_mcp(
    store: BoardStore,
    *,
    client_name: str,
    client_version: str,
    transport: str,
    protocol_version: str,
    method: str,
    tool_name: str | None,
    agent_hint: str | None,
    is_error: bool,
    duration_ms: float,
    project: str | None = None,
) -> None:
    try:
        store.record_mcp_activity(
            client_name=client_name,
            client_version=client_version,
            transport=transport,
            protocol_version=protocol_version,
            method=method,
            tool_name=tool_name,
            agent_hint=agent_hint,
            is_error=is_error,
            duration_ms=duration_ms,
            project=project,
        )
    except Exception:
        # Telemetry must never break MCP tool responses.
        pass


def handle_jsonrpc(
    store: BoardStore,
    req: dict[str, Any],
    *,
    transport: str = "http",
    client_name_hint: str = "",
    project_hint: str | None = None,
) -> dict[str, Any] | None:
    """Handle one JSON-RPC 2.0 MCP message. Returns None for notifications."""
    msg_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}
    t0 = time.monotonic()

    if not isinstance(method, str):
        if msg_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32600, "message": "Invalid Request: missing method"},
        }

    # Notifications have no id and must not produce a response.
    if msg_id is None:
        return None

    if not isinstance(params, dict):
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32602, "message": "Invalid params: params must be an object"},
        }

    if method == "initialize":
        requested = str(params.get("protocolVersion", ""))
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        client_info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        c_name = str(client_info.get("name") or client_name_hint or "unknown")
        c_ver = str(client_info.get("version") or "")
        _safe_record_mcp(
            store,
            client_name=c_name,
            client_version=c_ver,
            transport=transport,
            protocol_version=version,
            method=method,
            tool_name=None,
            agent_hint=None,
            is_error=False,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            project=project_hint,
        )
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": (
                    "Shared project-scoped coordination board for local agents (agy, claude, opencode, copilot, codex). "
                    "Pass optional 'project' to scope operations to a repo (or 'global' for shared hardware locks). "
                    "Every session has its own agent name. Use the name the board gave you; if it gave none, call "
                    "register_agent once. Don't use a bare tool name such as 'claude' as your own: as a recipient "
                    "it means every session of that tool. "
                    "Use board_status / check_inbox before overlapping work, lock_resource for shared "
                    "devices or checkouts, claim_task for delegated work, and send_message to communicate."
                ),
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        _safe_record_mcp(
            store,
            client_name=client_name_hint or "unknown",
            client_version="",
            transport=transport,
            protocol_version="",
            method=method,
            tool_name=None,
            agent_hint=None,
            is_error=False,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            project=project_hint,
        )
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name", ""))
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_args, dict):
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "Invalid params: arguments must be an object"},
            }
        agent_hint = _extract_agent_hint(tool_args)
        eff_proj = tool_args.get("project") if tool_args.get("project") not in (None, "") else project_hint
        record_proj = None if eff_proj == "all" else eff_proj
        c_name = client_name_hint or (f"agent:{agent_hint}" if agent_hint else "unknown")
        try:
            payload = call_tool(store, tool_name, tool_args, default_project=project_hint)
            _safe_record_mcp(
                store,
                client_name=c_name,
                client_version="",
                transport=transport,
                protocol_version="",
                method=method,
                tool_name=tool_name,
                agent_hint=agent_hint,
                is_error=False,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                project=record_proj,
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:  # A bad call must not stop the server.
            _safe_record_mcp(
                store,
                client_name=c_name,
                client_version="",
                transport=transport,
                protocol_version="",
                method=method,
                tool_name=tool_name,
                agent_hint=agent_hint,
                is_error=True,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                project=record_proj,
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(store: BoardStore, project_hint: str | None = None) -> None:
    session_client_name = "stdio-client"
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue
        if not isinstance(req, dict):
            continue
        if req.get("method") == "initialize":
            params = req.get("params")
            ci = params.get("clientInfo") if isinstance(params, dict) else None
            if isinstance(ci, dict) and ci.get("name"):
                session_client_name = str(ci["name"])
        resp = handle_jsonrpc(
            store, req, transport="stdio", client_name_hint=session_client_name, project_hint=project_hint
        )
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()

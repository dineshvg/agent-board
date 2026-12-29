"""Local, zero-dependency SQLite-backed coordination store for coding agents.

Supports project scoping across agents, TTL resource locks, tasks, messages,
audit events, and MCP client telemetry. Uses WAL mode and BEGIN IMMEDIATE
transactions for atomic locks and task claims.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Iterator

from history import SCHEMA as HISTORY_SCHEMA, History

VALID_AGENT_STATUSES = ("active", "waiting", "idle", "limited", "ended")
VALID_TASK_STATUSES = ("open", "claimed", "blocked", "done", "cancelled")
VALID_MESSAGE_KINDS = ("note", "question", "handoff", "ack", "alert")

DEFAULT_LOCK_TTL_MINUTES = 120
DEFAULT_STALE_MINUTES = 15
# The next agent in a queue gets the lock for this long and renews it if it still wants it.
GRANT_TTL_MINUTES = 10
QUEUE_SECONDS = 4 * 60 * 60
BOARD_NAME = "board"  # The sender of the message about it.
MAX_WAIT_SECONDS = 300
VALID_HANDOFF_REASONS = ("limit_soon", "limit_reached", "manual")
# An automatic handoff is not repeated while one claimed within this window covers it.
HANDOFF_WINDOW_SECONDS = 5 * 60 * 60
NO_CHECKPOINT = "No checkpoint saved. Check the branch, git status and the board messages."

# A message or task for one of these names goes to every session of that tool.
KNOWN_TOOLS = ("claude", "agy", "opencode", "copilot", "codex")
RESERVED_NAMES = ("all", "human", *KNOWN_TOOLS)
# Sessions that ended or went quiet are dropped from the agent list after this long.
TASK_NAME_LENGTH = 40
NAME_WORDS = (
    "acorn alder amber anchor apple aspen badger bamboo basil beacon birch bison bramble breeze brook "
    "canyon cedar cherry cinder cliff clover cobalt comet copper coral cove crane crater cypress daisy "
    "dawn delta dune ember falcon fern fjord flint forest fox galaxy garnet ginger glacier granite grove "
    "harbor hazel heron holly indigo iris ivy jade jasper juniper kestrel lagoon larch lark laurel lemon "
    "lilac linden lotus lynx magnet mango maple marsh meadow mesa mint moss nebula nettle nutmeg oak "
    "ocean olive onyx opal orchid osprey otter panda pebble pepper pine plum poppy prairie quartz "
    "quill raven reef ridge river robin rowan saffron sage sequoia slate sparrow spruce summit swift "
    "tansy thistle thyme tiger topaz tulip tundra walnut willow wren yarrow zephyr"
).split()

# Locks on these always live here, whatever project the agent works in: there is only one device.
GLOBAL_PROJECT = "global"
DEVICE_GLOBS = ("emulator-[0-9]*", "android:*", "device:*")

_NAME_RE = re.compile(r"^[a-zA-Z0-9._:/@+-]{1,120}$")
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
MAX_TEST_COMMAND = 500


class BoardError(Exception):
    """Base exception for agent board operations."""


class ConflictError(BoardError):
    """Raised when a lock or task claim conflicts with another agent."""


class NotFoundError(BoardError):
    """Raised when a referenced task or lock does not exist."""


class ValidationError(BoardError):
    """Raised when an input value is invalid."""


def _proof(
    agent: str, commit: str | None, test_command: str | None, exit_code: int | None, now: float
) -> dict[str, Any] | None:
    """What an agent says it ran, or None when it says nothing. The board does not check it."""
    commit = (commit or "").strip().lower() or None
    command = (test_command or "").strip() or None
    if commit is None and command is None and exit_code is None:
        return None
    if commit and not _COMMIT_RE.match(commit):
        raise ValidationError("commit must be a Git commit hash of 7 to 64 hex digits.")
    if (command is None) != (exit_code is None):
        raise ValidationError("Give test_command and exit_code together.")
    if command and len(command) > MAX_TEST_COMMAND:
        raise ValidationError(f"test_command must be at most {MAX_TEST_COMMAND} characters.")
    return {
        "commit": commit, "test_command": command, "exit_code": exit_code, "by": agent, "at_iso": _utc_now_iso(now),
    }


def _proof_status(proof: dict[str, Any] | None) -> str:
    """'passed' needs a commit and a test run that ended with 0; anything less is 'unverified'."""
    if not proof or proof["exit_code"] is None:
        return "unverified"
    if proof["exit_code"] != 0:
        return "failed"
    return "passed" if proof["commit"] else "unverified"


def proof_text(proof: dict[str, Any] | None) -> str:
    if not proof:
        return "unverified: no commit or test result given"
    ran = f"`{proof['test_command']}` ended with {proof['exit_code']}" if proof["test_command"] else "no test result"
    return f"{_proof_status(proof)}: {ran} on {proof['commit'] or 'no commit'} (reported by {proof['by']})"


def default_board_dir() -> Path:
    env = os.environ.get("AGENT_BOARD_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parent


def default_project_name() -> str:
    env = os.environ.get("AGENT_BOARD_PROJECT", "").strip()
    return env or "default"


def _utc_now_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_identifier(value: str, label: str) -> str:
    cleaned = value.strip()
    if not _NAME_RE.match(cleaned):
        raise ValidationError(
            f"Invalid {label} '{value}'. Use 1-120 chars from [a-zA-Z0-9._:/@+-]."
        )
    return cleaned


def _lock_project(project: str, resource: str) -> str:
    """The project a lock belongs to: 'global' for devices, else the caller's."""
    return GLOBAL_PROJECT if any(fnmatchcase(resource, glob) for glob in DEVICE_GLOBS) else project


class BoardStore(History):
    def __init__(
        self,
        board_dir: Path | str | None = None,
        default_project: str | None = None,
    ) -> None:
        self.board_dir = Path(board_dir).expanduser().resolve() if board_dir else default_board_dir()
        self.board_dir.mkdir(parents=True, exist_ok=True)
        self.default_project = _validate_identifier(default_project or default_project_name(), "project")
        self.db_path = self.board_dir / "board.db"
        self.events_path = self.board_dir / "events.jsonl"
        self._init_db()

    def _resolve_project(self, project: str | None, *, allow_all: bool = False) -> str:
        cleaned = str(project or "").strip() or self.default_project
        if cleaned == "all":
            if allow_all:
                return "all"
            raise ValidationError("Project 'all' is for reading. Name a project to write to.")
        return _validate_identifier(cleaned, "project")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextlib.contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {r["name"] for r in rows}

    def _init_db(self) -> None:
        # executescript() issues an implicit COMMIT, so run it outside _write_tx().
        with self._read_conn() as conn:
            conn.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS agents (
                    project TEXT NOT NULL DEFAULT '{self.default_project}',
                    name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    branch TEXT,
                    worktree TEXT,
                    summary TEXT,
                    updated_at REAL NOT NULL,
                    updated_iso TEXT NOT NULL,
                    PRIMARY KEY (project, name)
                );

                CREATE TABLE IF NOT EXISTS locks (
                    project TEXT NOT NULL DEFAULT '{self.default_project}',
                    resource TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    created_iso TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    expires_iso TEXT NOT NULL,
                    PRIMARY KEY (project, resource)
                );

                CREATE TABLE IF NOT EXISTS lock_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    agent_project TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    asked_at REAL NOT NULL,
                    UNIQUE (project, resource, agent)
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT NOT NULL DEFAULT '{self.default_project}',
                    title TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '',
                    files_json TEXT NOT NULL DEFAULT '[]',
                    created_by TEXT NOT NULL,
                    assigned_to TEXT,
                    claimed_by TEXT,
                    status TEXT NOT NULL DEFAULT 'open',
                    result TEXT,
                    created_at REAL NOT NULL,
                    created_iso TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    updated_iso TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT NOT NULL DEFAULT '{self.default_project}',
                    sender TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'note',
                    subject TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    reply_to INTEGER,
                    created_at REAL NOT NULL,
                    created_iso TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS message_reads (
                    message_id INTEGER NOT NULL,
                    agent TEXT NOT NULL,
                    read_at REAL NOT NULL,
                    PRIMARY KEY (message_id, agent),
                    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS mcp_clients (
                    project TEXT NOT NULL DEFAULT '{self.default_project}',
                    client_key TEXT NOT NULL,
                    name TEXT NOT NULL,
                    version TEXT NOT NULL DEFAULT '',
                    transport TEXT NOT NULL DEFAULT 'http',
                    protocol_version TEXT NOT NULL DEFAULT '',
                    agent_hint TEXT,
                    last_method TEXT NOT NULL DEFAULT '',
                    last_tool TEXT,
                    call_count INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    first_seen_iso TEXT NOT NULL,
                    last_seen_at REAL NOT NULL,
                    last_seen_iso TEXT NOT NULL,
                    PRIMARY KEY (project, client_key)
                );

                CREATE TABLE IF NOT EXISTS mcp_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT NOT NULL DEFAULT '{self.default_project}',
                    client_key TEXT NOT NULL,
                    transport TEXT NOT NULL DEFAULT 'http',
                    method TEXT NOT NULL,
                    tool_name TEXT,
                    agent_hint TEXT,
                    status TEXT NOT NULL DEFAULT 'ok',
                    duration_ms REAL NOT NULL DEFAULT 0,
                    created_iso TEXT NOT NULL
                );
                """
            )
            # Migrate pre-project-scoping databases safely and idempotently.
            self._migrate_project_columns(conn)
            self._add_handoff_columns(conn)
            self._name_old_tasks(conn)
            self._move_device_locks(conn)
            conn.executescript(HISTORY_SCHEMA)
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_messages_project_recipient
                    ON messages (project, recipient, id);
                CREATE INDEX IF NOT EXISTS idx_tasks_project_status
                    ON tasks (project, status, id);
                CREATE INDEX IF NOT EXISTS idx_mcp_calls_project
                    ON mcp_calls (project, id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_slug
                    ON tasks (slug);
                """
            )

    def _migrate_project_columns(self, conn: sqlite3.Connection) -> None:
        dp = self.default_project

        if "project" not in self._columns(conn, "agents"):
            conn.execute("ALTER TABLE agents RENAME TO agents_legacy")
            conn.execute(
                """
                CREATE TABLE agents (
                    project TEXT NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active',
                    branch TEXT,
                    worktree TEXT,
                    summary TEXT,
                    updated_at REAL NOT NULL,
                    updated_iso TEXT NOT NULL,
                    PRIMARY KEY (project, name)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO agents (project, name, status, branch, worktree, summary, updated_at, updated_iso)
                SELECT ?, name, status, branch, worktree, summary, updated_at, updated_iso FROM agents_legacy
                """,
                (dp,),
            )
            conn.execute("DROP TABLE agents_legacy")

        if "project" not in self._columns(conn, "locks"):
            conn.execute("ALTER TABLE locks RENAME TO locks_legacy")
            conn.execute(
                """
                CREATE TABLE locks (
                    project TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    created_iso TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    expires_iso TEXT NOT NULL,
                    PRIMARY KEY (project, resource)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO locks (project, resource, owner, reason, created_at, created_iso, expires_at, expires_iso)
                SELECT ?, resource, owner, reason, created_at, created_iso, expires_at, expires_iso FROM locks_legacy
                """,
                (dp,),
            )
            conn.execute("DROP TABLE locks_legacy")

        if "project" not in self._columns(conn, "tasks"):
            conn.execute(f"ALTER TABLE tasks ADD COLUMN project TEXT NOT NULL DEFAULT '{dp}'")

        if "project" not in self._columns(conn, "messages"):
            conn.execute(f"ALTER TABLE messages ADD COLUMN project TEXT NOT NULL DEFAULT '{dp}'")

        if "project" not in self._columns(conn, "mcp_clients"):
            conn.execute("ALTER TABLE mcp_clients RENAME TO mcp_clients_legacy")
            conn.execute(
                """
                CREATE TABLE mcp_clients (
                    project TEXT NOT NULL,
                    client_key TEXT NOT NULL,
                    name TEXT NOT NULL,
                    version TEXT NOT NULL DEFAULT '',
                    transport TEXT NOT NULL DEFAULT 'http',
                    protocol_version TEXT NOT NULL DEFAULT '',
                    agent_hint TEXT,
                    last_method TEXT NOT NULL DEFAULT '',
                    last_tool TEXT,
                    call_count INTEGER NOT NULL DEFAULT 0,
                    error_count INTEGER NOT NULL DEFAULT 0,
                    first_seen_iso TEXT NOT NULL,
                    last_seen_at REAL NOT NULL,
                    last_seen_iso TEXT NOT NULL,
                    PRIMARY KEY (project, client_key)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO mcp_clients (
                    project, client_key, name, version, transport, protocol_version,
                    agent_hint, last_method, last_tool, call_count, error_count,
                    first_seen_iso, last_seen_at, last_seen_iso
                )
                SELECT ?, client_key, name, version, transport, protocol_version,
                       agent_hint, last_method, last_tool, call_count, error_count,
                       first_seen_iso, last_seen_at, last_seen_iso
                FROM mcp_clients_legacy
                """,
                (dp,),
            )
            conn.execute("DROP TABLE mcp_clients_legacy")

        if "project" not in self._columns(conn, "mcp_calls"):
            conn.execute(f"ALTER TABLE mcp_calls ADD COLUMN project TEXT NOT NULL DEFAULT '{dp}'")

    def _add_handoff_columns(self, conn: sqlite3.Connection) -> None:
        added = {
            "agents": {
                "next_steps": "TEXT",
                "limit_used_percent": "REAL",
                "limit_resets_at": "REAL",
                "tool": "TEXT",
                "session": "TEXT",
                "start_message_id": "INTEGER",
                "archived_at": "REAL",
            },
            "tasks": {
                "kind": "TEXT NOT NULL DEFAULT 'task'",
                "handoff_from": "TEXT",
                "branch": "TEXT",
                "worktree": "TEXT",
                "locks_json": "TEXT NOT NULL DEFAULT '[]'",
                "slug": "TEXT",
                "proof_json": "TEXT",
                "blocked_by_json": "TEXT NOT NULL DEFAULT '[]'",
            },
        }
        for table, columns in added.items():
            have = self._columns(conn, table)
            for name, ddl in columns.items():
                if name not in have:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        # Agents from before names and tools were separate were named after their tool.
        marks = ", ".join("?" * len(KNOWN_TOOLS))
        conn.execute(f"UPDATE agents SET tool = name WHERE tool IS NULL AND name IN ({marks})", KNOWN_TOOLS)

    @staticmethod
    def _task_name(conn: sqlite3.Connection, creator: str, label: str) -> str:
        """A readable name such as claude-maple/fix-login, unique across all projects."""
        words = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
        if len(words) > TASK_NAME_LENGTH:
            words = words[: TASK_NAME_LENGTH + 1].rsplit("-", 1)[0][:TASK_NAME_LENGTH]
        base = f"{creator}/{words or 'task'}"
        name, number = base, 1
        while conn.execute("SELECT 1 FROM tasks WHERE slug = ?", (name,)).fetchone():
            number += 1
            name = f"{base}-{number}"
        return name

    def _name_old_tasks(self, conn: sqlite3.Connection) -> None:
        if not conn.execute("SELECT 1 FROM tasks WHERE slug IS NULL LIMIT 1").fetchone():
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            for row in conn.execute("SELECT id, created_by, title FROM tasks WHERE slug IS NULL ORDER BY id").fetchall():
                name = self._task_name(conn, row["created_by"], row["title"])
                conn.execute("UPDATE tasks SET slug = ? WHERE id = ?", (name, row["id"]))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _move_device_locks(conn: sqlite3.Connection) -> None:
        """Device locks taken inside a project by an older version."""
        for glob in DEVICE_GLOBS:
            # If two projects hold the same device, the second lock stays behind until it expires.
            conn.execute(
                "UPDATE OR IGNORE locks SET project = ? WHERE project != ? AND resource GLOB ?",
                (GLOBAL_PROJECT, GLOBAL_PROJECT, glob),
            )

    def _find_task(self, conn: sqlite3.Connection, ref: int | str, project: str | None) -> sqlite3.Row:
        """A task by its name, or by its number with or without '#'."""
        text = str(ref).strip()
        row = conn.execute("SELECT * FROM tasks WHERE slug = ?", (text,)).fetchone()
        number = text.removeprefix("#")
        if not row and number.isascii() and number.isdigit() and int(number) < 2**63:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (int(number),)).fetchone()
        if not row:
            raise NotFoundError(f"Task '{text}' not found.")
        if project is not None and project.strip() and row["project"] != self._resolve_project(project):
            raise NotFoundError(f"Task '{text}' not found in project '{project}'.")
        return row

    def _append_event(self, event_type: str, actor: str, project: str, data: dict[str, Any]) -> None:
        record = {
            "ts": _utc_now_iso(),
            "project": project,
            "type": event_type,
            "actor": actor,
            "data": data,
        }
        line = json.dumps(record, ensure_ascii=False) + "\n"
        fd = os.open(self.events_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o644)
        try:
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    fh.write(line)
                    fh.flush()
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass

    def _reap_expired_locks(self, conn: sqlite3.Connection, now: float) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT project, resource, owner, expires_iso FROM locks WHERE expires_at <= ?",
            (now,),
        ).fetchall()
        if rows:
            conn.execute("DELETE FROM locks WHERE expires_at <= ?", (now,))
        for row in rows:
            self._grant_next(conn, row["project"], row["resource"], now)
        return [dict(r) for r in rows]

    def _grant_next(self, conn: sqlite3.Connection, project: str, resource: str, now: float) -> None:
        """Give a lock that was just freed to the first agent in its queue, and tell it."""
        conn.execute("DELETE FROM lock_queue WHERE asked_at <= ?", (now - QUEUE_SECONDS,))
        for row in conn.execute(
            "SELECT * FROM lock_queue WHERE project = ? AND resource = ? ORDER BY id", (project, resource)
        ).fetchall():
            conn.execute("DELETE FROM lock_queue WHERE id = ?", (row["id"],))
            state = conn.execute(
                "SELECT status FROM agents WHERE project = ? AND name = ?", (row["agent_project"], row["agent"])
            ).fetchone()
            if state and state["status"] in ("ended", "limited"):
                continue
            iso = _utc_now_iso(now)
            expires_at = now + GRANT_TTL_MINUTES * 60
            conn.execute(
                "INSERT INTO locks (project, resource, owner, reason, created_at, created_iso, expires_at, expires_iso) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (project, resource, row["agent"], row["reason"], now, iso, expires_at, _utc_now_iso(expires_at)),
            )
            conn.execute(
                "INSERT INTO messages (project, sender, recipient, kind, subject, body, created_at, created_iso) "
                "VALUES (?, ?, ?, 'alert', ?, ?, ?, ?)",
                (row["agent_project"], BOARD_NAME, row["agent"], f"{resource} is yours",
                 f"You were next in the queue and now hold {resource} until {_utc_now_iso(expires_at)}. "
                 "Call lock_resource to keep it longer, or release_resource if you no longer need it.", now, iso),
            )
            return

    def _touch_agent(
        self,
        conn: sqlite3.Connection,
        project: str,
        agent: str,
        now: float,
        status: str | None = None,
    ) -> None:
        iso = _utc_now_iso(now)
        if status is not None:
            conn.execute(
                """
                INSERT INTO agents (project, name, status, updated_at, updated_iso)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(project, name) DO UPDATE SET
                    archived_at = NULL,
                    limit_used_percent = CASE WHEN agents.status = 'limited' THEN NULL ELSE agents.limit_used_percent END,
                    limit_resets_at = CASE WHEN agents.status = 'limited' THEN NULL ELSE agents.limit_resets_at END,
                    status = excluded.status,
                    updated_at = excluded.updated_at,
                    updated_iso = excluded.updated_iso
                """,
                (project, agent, status, now, iso),
            )
            return
        conn.execute(
            """
            INSERT INTO agents (project, name, status, updated_at, updated_iso)
            VALUES (?, ?, 'active', ?, ?)
            ON CONFLICT(project, name) DO UPDATE SET
                archived_at = NULL,
                updated_at = excluded.updated_at,
                updated_iso = excluded.updated_iso
            """,
            (project, agent, now, iso),
        )

    def list_projects(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            names: set[str] = {self.default_project}
            for tbl in ("agents", "locks", "tasks", "messages", "mcp_clients"):
                for row in conn.execute(f"SELECT DISTINCT project FROM {tbl}").fetchall():
                    if row[0]:
                        names.add(row[0])

            items: list[dict[str, Any]] = []
            for p in sorted(names):
                agents_n = conn.execute("SELECT COUNT(*) FROM agents WHERE project = ?", (p,)).fetchone()[0]
                locks_n = conn.execute("SELECT COUNT(*) FROM locks WHERE project = ?", (p,)).fetchone()[0]
                tasks_n = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE project = ? AND status NOT IN ('done', 'cancelled')", (p,)
                ).fetchone()[0]
                msgs_n = conn.execute("SELECT COUNT(*) FROM messages WHERE project = ?", (p,)).fetchone()[0]
                mcp_n = conn.execute("SELECT COUNT(*) FROM mcp_clients WHERE project = ?", (p,)).fetchone()[0]
                items.append(
                    {
                        "name": p,
                        "agents": agents_n,
                        "locks": locks_n,
                        "open_tasks": tasks_n,
                        "messages": msgs_n,
                        "mcp_clients": mcp_n,
                    }
                )
        return {"default_project": self.default_project, "projects": items}

    def heartbeat(
        self,
        agent: str,
        status: str = "active",
        branch: str | None = None,
        worktree: str | None = None,
        summary: str | None = None,
        project: str | None = None,
        next_steps: str | None = None,
        limit_used_percent: float | None = None,
        limit_resets_at: float | None = None,
        tool: str | None = None,
    ) -> dict[str, Any]:
        proj = self._resolve_project(project)
        agent = _validate_identifier(agent, "agent")
        tool = _validate_identifier(tool, "tool") if (tool or "").strip() else None
        if status not in VALID_AGENT_STATUSES:
            raise ValidationError(f"status must be one of: {', '.join(VALID_AGENT_STATUSES)}")
        now = time.time()
        iso = _utc_now_iso(now)
        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM agents WHERE project = ? AND name = ?",
                (proj, agent),
            ).fetchone()
            final_tool = tool or (existing["tool"] if existing else None) or (agent if agent in KNOWN_TOOLS else None)
            final_branch = branch if branch is not None else (existing["branch"] if existing else None)
            final_worktree = worktree if worktree is not None else (existing["worktree"] if existing else None)
            final_summary = summary if summary is not None else (existing["summary"] if existing else None)
            final_next = next_steps if next_steps is not None else (existing["next_steps"] if existing else None)
            was_limited = bool(existing) and existing["status"] == "limited" and status != "limited"
            keep = existing if existing and not was_limited else None
            final_used = limit_used_percent if limit_used_percent is not None else (keep["limit_used_percent"] if keep else None)
            final_resets = limit_resets_at if limit_resets_at is not None else (keep["limit_resets_at"] if keep else None)
            conn.execute(
                """
                INSERT INTO agents (project, name, status, branch, worktree, summary, updated_at, updated_iso,
                                    next_steps, limit_used_percent, limit_resets_at, tool)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project, name) DO UPDATE SET
                    archived_at = NULL,
                    tool = excluded.tool,
                    next_steps = excluded.next_steps,
                    limit_used_percent = excluded.limit_used_percent,
                    limit_resets_at = excluded.limit_resets_at,
                    status = excluded.status,
                    branch = excluded.branch,
                    worktree = excluded.worktree,
                    summary = excluded.summary,
                    updated_at = excluded.updated_at,
                    updated_iso = excluded.updated_iso
                """,
                (proj, agent, status, final_branch, final_worktree, final_summary, now, iso,
                 final_next, final_used, final_resets, final_tool),
            )
            released = self._release_ended(conn, proj, agent) if status == "ended" else []
            row = self._agent_row(conn, proj, agent)
        for lock in released:
            self._append_event("lock.release", agent, lock["project"], {"resource": lock["resource"], "reason": "session ended"})
        self._append_event(
            "heartbeat",
            agent,
            proj,
            {"status": status, "branch": final_branch, "worktree": final_worktree, "summary": final_summary},
        )
        return row

    def _release_ended(self, conn: sqlite3.Connection, project: str, agent: str) -> list[dict[str, Any]]:
        """Free the locks of a session that ended, except those waiting in its open handoff."""
        kept = {
            (lock["project"], lock["resource"])
            for row in conn.execute(
                "SELECT locks_json FROM tasks WHERE kind = 'handoff' AND handoff_from = ? AND status = 'open'", (agent,)
            )
            for lock in json.loads(row["locks_json"] or "[]")
        }
        scopes = [project]
        # A name chosen by the user can be in use in another project, and global locks only carry the name.
        elsewhere = conn.execute(
            "SELECT 1 FROM agents WHERE name = ? AND project NOT IN (?, ?) AND status != 'ended'",
            (agent, project, GLOBAL_PROJECT),
        ).fetchone()
        if not elsewhere:
            scopes.append(GLOBAL_PROJECT)
        released = [
            dict(row)
            for scope in dict.fromkeys(scopes)
            for row in conn.execute(
                "SELECT project, resource FROM locks WHERE owner = ? AND project = ?", (agent, scope)
            ).fetchall()
            if (row["project"], row["resource"]) not in kept
        ]
        conn.execute("DELETE FROM lock_queue WHERE agent = ? AND agent_project = ?", (agent, project))
        for lock in released:
            conn.execute(
                "DELETE FROM locks WHERE project = ? AND resource = ?", (lock["project"], lock["resource"])
            )
            self._grant_next(conn, lock["project"], lock["resource"], time.time())
        return released

    @staticmethod
    def _agent_row(conn: sqlite3.Connection, project: str, name: str) -> dict[str, Any]:
        row = dict(conn.execute("SELECT * FROM agents WHERE project = ? AND name = ?", (project, name)).fetchone())
        del row["session"]  # Only the session itself needs to know it.
        return row

    @staticmethod
    def _addresses(conn: sqlite3.Connection, agent: str) -> list[str]:
        """The names that reach this agent: its own, its tool's and 'all'."""
        rows = conn.execute("SELECT DISTINCT tool FROM agents WHERE name = ? AND tool IS NOT NULL", (agent,))
        return list(dict.fromkeys([agent, *(r["tool"] for r in rows), "all"]))

    @staticmethod
    def _new_name(conn: sqlite3.Connection, tool: str) -> str:
        """A name nobody has used in any project, as 'global' locks are told apart by name."""
        used = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM agents UNION SELECT owner FROM locks "
                "UNION SELECT sender FROM messages UNION SELECT recipient FROM messages "
                "UNION SELECT created_by FROM tasks UNION SELECT assigned_to FROM tasks "
                "UNION SELECT claimed_by FROM tasks"
            )
        }
        words = random.sample(NAME_WORDS, len(NAME_WORDS))
        number = 1
        while True:
            suffix = f"-{number}" if number > 1 else ""
            for word in words:
                if f"{tool}-{word}{suffix}" not in used:
                    return f"{tool}-{word}{suffix}"
            number += 1

    @staticmethod
    def _free_name(conn: sqlite3.Connection, wanted: str) -> str:
        """The chosen name, numbered if another running session has it."""
        running = {
            row["name"]
            for row in conn.execute("SELECT name FROM agents WHERE session IS NOT NULL AND status != 'ended' AND archived_at IS NULL")
        }
        name, number = wanted, 1
        while name in running:
            number += 1
            name = f"{wanted}-{number}"
        return name

    def register_agent(
        self,
        tool: str,
        session: str | None = None,
        name: str | None = None,
        branch: str | None = None,
        worktree: str | None = None,
        since_id: int | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        """Give a session its own name. The same session gets the same name again.

        A new name starts reading broadcasts after since_id (default: the newest message).
        """
        proj = self._resolve_project(project)
        tool = _validate_identifier(tool, "tool")
        session = _validate_identifier(session, "session") if (session or "").strip() else None
        name = _validate_identifier(name, "name") if (name or "").strip() else None
        if name and (name in (*RESERVED_NAMES, BOARD_NAME) or name == tool):
            raise ValidationError(f"'{name}' cannot be an agent name. Pick one that is not a tool, 'all' or 'human'.")
        now = time.time()
        iso = _utc_now_iso(now)

        with self._write_tx() as conn:
            self._archive_old_sessions(conn, now)
            mine = None
            if session:
                mine = conn.execute(
                    "SELECT name FROM agents WHERE project = ? AND tool = ? AND session = ?", (proj, tool, session)
                ).fetchone()
            if mine:
                agent = mine["name"]
                conn.execute(
                    """
                    UPDATE agents SET status = CASE WHEN status = 'ended' THEN 'active' ELSE status END, archived_at = NULL,
                        branch = COALESCE(?, branch), worktree = COALESCE(?, worktree),
                        updated_at = ?, updated_iso = ?
                    WHERE project = ? AND name = ?
                    """,
                    (branch, worktree, now, iso, proj, agent),
                )
            else:
                agent = self._free_name(conn, name) if name else self._new_name(conn, tool)
                start = since_id
                if start is None:
                    start = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
                conn.execute(
                    """
                    INSERT OR REPLACE INTO agents (project, name, status, branch, worktree, updated_at, updated_iso,
                                                   tool, session, start_message_id)
                    VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (proj, agent, branch, worktree, now, iso, tool, session, start),
                )
            row = self._agent_row(conn, proj, agent)

        if not mine:
            self._append_event("agent.register", agent, proj, {"tool": tool})
        return row

    def lock_resource(
        self,
        agent: str,
        resource: str,
        reason: str = "",
        ttl_minutes: int = DEFAULT_LOCK_TTL_MINUTES,
        force: bool = False,
        project: str | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Take or renew a lock. With wait, a busy one puts the agent in its queue instead of failing."""
        proj = self._resolve_project(project)
        agent = _validate_identifier(agent, "agent")
        resource = _validate_identifier(resource, "resource")
        lock_proj = _lock_project(proj, resource)
        if ttl_minutes <= 0 or ttl_minutes > 24 * 60:
            raise ValidationError("ttl_minutes must be between 1 and 1440.")
        now = time.time()
        expires_at = now + ttl_minutes * 60
        now_iso = _utc_now_iso(now)
        exp_iso = _utc_now_iso(expires_at)

        with self._write_tx() as conn:
            expired = self._reap_expired_locks(conn, now)
            current = conn.execute(
                "SELECT * FROM locks WHERE project = ? AND resource = ?",
                (lock_proj, resource),
            ).fetchone()
            busy = current is not None and current["owner"] != agent and not force
            if busy and not wait:
                rem = max(0, int((current["expires_at"] - now) // 60))
                raise ConflictError(
                    f"Resource '{resource}' in project '{lock_proj}' is locked by '{current['owner']}' "
                    f"(expires in ~{rem}m at {current['expires_iso']}). Reason: {current['reason']}"
                )
            if busy:
                conn.execute(
                    "INSERT INTO lock_queue (project, resource, agent, agent_project, reason, asked_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(project, resource, agent) DO UPDATE SET "
                    "agent_project = excluded.agent_project, reason = excluded.reason, asked_at = excluded.asked_at",
                    (lock_proj, resource, agent, proj, reason.strip(), now),
                )
                self._touch_agent(conn, proj, agent, now)
                queue = self._queue(conn, lock_proj, resource)
                result = {
                    "acquired": False, "project": lock_proj, "resource": resource, "owner": current["owner"],
                    "expires_iso": current["expires_iso"], "position": queue.index(agent) + 1,
                }
            else:
                conn.execute(
                    """
                    INSERT INTO locks (project, resource, owner, reason, created_at, created_iso, expires_at, expires_iso)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(project, resource) DO UPDATE SET
                        owner = excluded.owner,
                        reason = excluded.reason,
                        created_at = excluded.created_at,
                        created_iso = excluded.created_iso,
                        expires_at = excluded.expires_at,
                        expires_iso = excluded.expires_iso
                    """,
                    (lock_proj, resource, agent, reason.strip(), now, now_iso, expires_at, exp_iso),
                )
                conn.execute(
                    "DELETE FROM lock_queue WHERE project = ? AND resource = ? AND agent = ?",
                    (lock_proj, resource, agent),
                )
                self._touch_agent(conn, proj, agent, now, status="active")
                result = {"acquired": True} | dict(
                    conn.execute("SELECT * FROM locks WHERE project = ? AND resource = ?", (lock_proj, resource)).fetchone()
                )

        for item in expired:
            self._append_event("lock.expired", "system", item["project"], item)
        if busy:
            self._append_event("lock.queue", agent, lock_proj, {"resource": resource, "position": result["position"]})
            return result
        self._append_event(
            "lock.acquire",
            agent,
            lock_proj,
            {"resource": resource, "reason": reason.strip(), "ttl_minutes": ttl_minutes, "expires_iso": exp_iso, "force": force},
        )
        return result

    @staticmethod
    def _queue(conn: sqlite3.Connection, project: str, resource: str) -> list[str]:
        return [
            row["agent"]
            for row in conn.execute(
                "SELECT agent FROM lock_queue WHERE project = ? AND resource = ? AND asked_at > ? ORDER BY id",
                (project, resource, time.time() - QUEUE_SECONDS),
            )
        ]

    def release_resource(
        self,
        agent: str,
        resource: str,
        force: bool = False,
        project: str | None = None,
    ) -> dict[str, Any]:
        proj = self._resolve_project(project)
        agent = _validate_identifier(agent, "agent")
        resource = _validate_identifier(resource, "resource")
        lock_proj = _lock_project(proj, resource)
        now = time.time()
        with self._write_tx() as conn:
            expired = self._reap_expired_locks(conn, now)
            current = conn.execute(
                "SELECT * FROM locks WHERE project = ? AND resource = ?",
                (lock_proj, resource),
            ).fetchone()
            if not current:
                # Raising rolls the reap back, so the expiry is logged when it is committed.
                raise NotFoundError(f"Resource '{resource}' is not locked in project '{lock_proj}'.")
            if current["owner"] != agent and not force:
                left = conn.execute(
                    "DELETE FROM lock_queue WHERE project = ? AND resource = ? AND agent = ?",
                    (lock_proj, resource, agent),
                ).rowcount
                if left:
                    return dict(current) | {"left_queue": True}
                raise ConflictError(
                    f"Resource '{resource}' in project '{lock_proj}' is locked by '{current['owner']}', "
                    f"not '{agent}'. Use force=True to override."
                )
            conn.execute("DELETE FROM locks WHERE project = ? AND resource = ?", (lock_proj, resource))
            self._grant_next(conn, lock_proj, resource, now)
            self._touch_agent(conn, proj, agent, now)
            released = dict(current)

        for item in expired:
            self._append_event("lock.expired", "system", item["project"], item)
        self._append_event("lock.release", agent, lock_proj, {"resource": resource, "previous_owner": released["owner"], "force": force})
        return released

    def create_task(
        self,
        creator: str,
        title: str,
        details: str = "",
        files: list[str] | None = None,
        assigned_to: str | None = None,
        project: str | None = None,
        blocked_by: list[str] | None = None,
    ) -> dict[str, Any]:
        """Add a task. It can't be claimed before every task in blocked_by is done."""
        proj = self._resolve_project(project)
        creator = _validate_identifier(creator, "creator")
        title = title.strip()
        if not title:
            raise ValidationError("Task title must not be empty.")
        if assigned_to is not None and assigned_to.strip():
            assigned_to = _validate_identifier(assigned_to, "assigned_to")
        else:
            assigned_to = None
        files_list = [f.strip() for f in (files or []) if f.strip()]
        now = time.time()
        iso = _utc_now_iso(now)

        with self._write_tx() as conn:
            # Only tasks that exist can be named, so there are no circles.
            blockers = [self._find_task(conn, ref, proj)["slug"] for ref in (blocked_by or []) if str(ref).strip()]
            cur = conn.execute(
                """
                INSERT INTO tasks (
                    project, title, details, files_json, created_by, assigned_to,
                    status, created_at, created_iso, updated_at, updated_iso, slug, blocked_by_json
                )
                VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?)
                """,
                (proj, title, details.strip(), json.dumps(files_list), creator, assigned_to, now, iso, now, iso,
                 self._task_name(conn, creator, title), json.dumps(list(dict.fromkeys(blockers)))),
            )
            task_id = cur.lastrowid
            self._touch_agent(conn, proj, creator, now)
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            task = self._with_waiting(conn, [self._format_task(row)])[0]

        self._append_event(
            "task.create",
            creator,
            proj,
            {"id": task["id"], "name": task["name"], "title": task["title"], "assigned_to": assigned_to,
             "files": files_list},
        )
        return task

    def hand_off(
        self,
        agent: str,
        next_steps: str | None = None,
        title: str | None = None,
        branch: str | None = None,
        worktree: str | None = None,
        files: list[str] | None = None,
        assigned_to: str | None = None,
        reason: str = "manual",
        resets_at: float | None = None,
        only_if_uncovered: bool = False,
        project: str | None = None,
        commit: str | None = None,
        test_command: str | None = None,
        exit_code: int | None = None,
    ) -> dict[str, Any]:
        """Offer this agent's unfinished work to the others.

        Repeating the call updates the open handoff. With only_if_uncovered (used by the
        limit hooks) nothing new is opened when a recently claimed handoff already covers
        the work and the agent holds no locks.
        """
        proj = self._resolve_project(project)
        agent = _validate_identifier(agent, "agent")
        if reason not in VALID_HANDOFF_REASONS:
            raise ValidationError(f"reason must be one of: {', '.join(VALID_HANDOFF_REASONS)}")
        assigned_to = _validate_identifier(assigned_to, "assigned_to") if (assigned_to or "").strip() else None
        files_list = [f.strip() for f in (files or []) if f.strip()]
        now = time.time()
        iso = _utc_now_iso(now)
        proof = _proof(agent, commit, test_command, exit_code, now)
        msg_id: int | None = None

        with self._write_tx() as conn:
            expired = self._reap_expired_locks(conn, now)
            self._touch_agent(conn, proj, agent, now)
            me = conn.execute("SELECT * FROM agents WHERE project = ? AND name = ?", (proj, agent)).fetchone()
            details = (next_steps or "").strip() or (me["next_steps"] or "").strip()
            branch = branch or me["branch"]
            worktree = worktree or me["worktree"]
            # Shared devices are locked under "global", so those move with the work too.
            locks = [
                {"project": r["project"], "resource": r["resource"]}
                for r in conn.execute(
                    "SELECT project, resource FROM locks WHERE owner = ? AND project IN (?, 'global') "
                    "ORDER BY project, resource",
                    (agent, proj),
                )
            ]
            current = conn.execute(
                "SELECT * FROM tasks WHERE project = ? AND kind = 'handoff' AND handoff_from = ? "
                "AND status IN ('open', 'claimed') ORDER BY status = 'open' DESC, id DESC LIMIT 1",
                (proj, agent),
            ).fetchone()
            covered = (
                only_if_uncovered
                and current is not None
                and current["status"] == "claimed"
                and now - current["updated_at"] < HANDOFF_WINDOW_SECONDS
                and not locks
            )
            created = False
            if covered:
                task_id = current["id"]
            elif current is not None and current["status"] == "open":
                task_id = current["id"]
                conn.execute(
                    """
                    UPDATE tasks SET title = ?, details = ?, files_json = ?, assigned_to = ?,
                        branch = ?, worktree = ?, locks_json = ?, updated_at = ?, updated_iso = ?
                    WHERE id = ?
                    """,
                    (
                        (title or "").strip() or current["title"],
                        details if details else current["details"],
                        json.dumps(files_list) if files_list else current["files_json"],
                        assigned_to or current["assigned_to"],
                        branch or current["branch"],
                        worktree or current["worktree"],
                        json.dumps(locks),
                        now,
                        iso,
                        task_id,
                    ),
                )
            else:
                created = True
                heading = (title or "").strip() or f"Continue {agent}'s work" + (f" on {branch}" if branch else "")
                task_id = conn.execute(
                    """
                    INSERT INTO tasks (
                        project, title, details, files_json, created_by, assigned_to, status,
                        created_at, created_iso, updated_at, updated_iso,
                        kind, handoff_from, branch, worktree, locks_json, slug
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, 'handoff', ?, ?, ?, ?, ?)
                    """,
                    (
                        proj, heading, details or NO_CHECKPOINT, json.dumps(files_list), agent, assigned_to,
                        now, iso, now, iso, agent, branch, worktree, json.dumps(locks),
                        self._task_name(conn, agent, (title or "").strip() or f"handoff {branch or ''}"),
                    ),
                ).lastrowid
            if proof:
                conn.execute("UPDATE tasks SET proof_json = ? WHERE id = ?", (json.dumps(proof), task_id))
            task_name = conn.execute("SELECT slug FROM tasks WHERE id = ?", (task_id,)).fetchone()["slug"]
            # Work this agent had taken over is now part of its own handoff.
            if not covered:
                for old in conn.execute(
                    "SELECT slug FROM tasks WHERE project = ? AND kind = 'handoff' AND claimed_by = ? "
                    "AND status = 'claimed' AND id != ?", (proj, agent, task_id),
                ).fetchall():
                    self._move_blocker(conn, old["slug"], task_name)
                conn.execute(
                    "UPDATE tasks SET status = 'done', result = ?, updated_at = ?, updated_iso = ? "
                    "WHERE project = ? AND kind = 'handoff' AND claimed_by = ? AND status = 'claimed' AND id != ?",
                    (f"Handed on as {task_name}", now, iso, proj, agent, task_id),
                )
            if reason != "manual":
                conn.execute(
                    "UPDATE agents SET status = 'limited', limit_resets_at = COALESCE(?, limit_resets_at) "
                    "WHERE project = ? AND name = ?",
                    (resets_at, proj, agent),
                )
            else:
                conn.execute("UPDATE agents SET status = 'idle' WHERE project = ? AND name = ?", (proj, agent))
            task = self._format_task(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())
            if created:
                why = {
                    "limit_soon": "is close to its usage limit",
                    "limit_reached": "reached its usage limit",
                    "manual": "is handing over its work",
                }[reason]
                lines = [f"{agent} {why}. Take over with claim_task {task_name} before touching anything."]
                if branch:
                    lines.append(f"Branch: {branch}")
                if worktree:
                    lines.append(f"Worktree: {worktree}")
                if locks:
                    lines.append("Locks that move to you: " + ", ".join(lk["resource"] for lk in locks))
                lines.append(f"Tests: {proof_text(proof)}")
                lines.append(f"Next steps: {task['details']}")
                msg_id = conn.execute(
                    """
                    INSERT INTO messages (project, sender, recipient, kind, subject, body, created_at, created_iso)
                    VALUES (?, ?, ?, 'handoff', ?, ?, ?, ?)
                    """,
                    (proj, agent, assigned_to or "all", f"Handoff {task_name}: {task['title']}", "\n".join(lines), now, iso),
                ).lastrowid

        for item in expired:
            self._append_event("lock.expired", "system", item["project"], item)
        self._append_event(
            "task.handoff",
            agent,
            proj,
            {"id": task["id"], "name": task["name"], "reason": reason, "created": created, "message_id": msg_id},
        )
        return task | {"created": created}

    def claim_task(self, agent: str, task_id: int | str, project: str | None = None) -> dict[str, Any]:
        agent = _validate_identifier(agent, "agent")
        now = time.time()
        iso = _utc_now_iso(now)
        with self._write_tx() as conn:
            row = self._find_task(conn, task_id, project)
            task_id, proj = row["id"], row["project"]
            if row["status"] == "claimed" and row["claimed_by"] == agent:
                return self._format_task(row)
            if row["status"] != "open":
                holder = row["claimed_by"] or row["status"]
                raise ConflictError(f"Task {row['slug']} cannot be claimed (status={row['status']}, held_by={holder}).")
            self._check_unblocked(conn, row)
            conn.execute(
                """
                UPDATE tasks
                SET status = 'claimed', claimed_by = ?, updated_at = ?, updated_iso = ?
                WHERE id = ?
                """,
                (agent, now, iso, task_id),
            )
            self._touch_agent(conn, proj, agent, now, status="active")
            task = self._with_waiting(
                conn, [self._format_task(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())]
            )[0]
            if row["kind"] == "handoff":
                task |= self._take_over(conn, task, agent, now)

        self._append_event("task.claim", agent, proj, {"id": task_id, "name": task["name"], "title": task["title"]})
        return task

    def _take_over(
        self, conn: sqlite3.Connection, task: dict[str, Any], agent: str, now: float
    ) -> dict[str, Any]:
        """Move the handed-off locks to the claimer and tell the previous agent."""
        previous = task["handoff_from"]
        iso = _utc_now_iso(now)
        expires_at = now + DEFAULT_LOCK_TTL_MINUTES * 60
        moved: list[str] = []
        skipped: list[str] = []
        for lock in task["locks"]:
            current = conn.execute(
                "SELECT owner FROM locks WHERE project = ? AND resource = ? AND expires_at > ?",
                (lock["project"], lock["resource"], now),
            ).fetchone()
            if current and current["owner"] not in (previous, agent):
                skipped.append(f"{lock['resource']} (held by {current['owner']})")
                continue
            conn.execute(
                """
                INSERT OR REPLACE INTO locks
                    (project, resource, owner, reason, created_at, created_iso, expires_at, expires_iso)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (lock["project"], lock["resource"], agent, f"Taken over from {previous} (handoff {task['name']})",
                 now, iso, expires_at, _utc_now_iso(expires_at)),
            )
            moved.append(lock["resource"])
        if previous and previous != agent:
            conn.execute(
                """
                INSERT INTO messages (project, sender, recipient, kind, subject, body, created_at, created_iso)
                VALUES (?, ?, ?, 'ack', ?, ?, ?, ?)
                """,
                (task["project"], agent, previous, f"{agent} took over handoff {task['name']}",
                 f"{agent} is continuing '{task['title']}'. Don't keep working on it; "
                 "read the board before you do anything else.", now, iso),
            )
        return {"moved_locks": moved, "skipped_locks": skipped}

    def update_task(
        self,
        agent: str,
        task_id: int | str,
        status: str,
        result: str | None = None,
        project: str | None = None,
        commit: str | None = None,
        test_command: str | None = None,
        exit_code: int | None = None,
    ) -> dict[str, Any]:
        agent = _validate_identifier(agent, "agent")
        if status not in VALID_TASK_STATUSES:
            raise ValidationError(f"status must be one of: {', '.join(VALID_TASK_STATUSES)}")
        now = time.time()
        iso = _utc_now_iso(now)
        proof = _proof(agent, commit, test_command, exit_code, now)
        with self._write_tx() as conn:
            row = self._find_task(conn, task_id, project)
            task_id, proj = row["id"], row["project"]
            if status == "claimed" and row["status"] != "claimed":
                self._check_unblocked(conn, row)
            claimed_by = None if status == "open" else (row["claimed_by"] or agent)
            final_result = result.strip() if result is not None else row["result"]
            final_proof = json.dumps(proof) if proof else row["proof_json"]
            if not proof and final_proof and (
                status == "open" or (status == "done" and json.loads(final_proof)["by"] != agent)
            ):
                # Reopened work, or work somebody else continued, is not covered by the earlier test run.
                final_proof = None
            conn.execute(
                """
                UPDATE tasks
                SET status = ?, claimed_by = ?, result = ?, proof_json = ?, updated_at = ?, updated_iso = ?
                WHERE id = ?
                """,
                (status, claimed_by, final_result, final_proof, now, iso, task_id),
            )
            self._touch_agent(conn, proj, agent, now)
            if status == "done" and row["status"] != "done":
                self._tell_unblocked(conn, row["slug"], proj, agent, now)
            task = self._with_waiting(
                conn, [self._format_task(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())]
            )[0]

        self._append_event("task.update", agent, proj, {"id": task_id, "name": task["name"], "status": status, "result": final_result, "proof": task["proof_status"]})
        return task

    @staticmethod
    def _waiting_on(conn: sqlite3.Connection, blocked_by: list[str]) -> list[str]:
        """The blockers that are not done. A cancelled one still counts: its work was not done."""
        if not blocked_by:
            return []
        marks = ", ".join("?" * len(blocked_by))
        done = {r["slug"] for r in conn.execute(
            f"SELECT slug FROM tasks WHERE status = 'done' AND slug IN ({marks})", blocked_by)}
        return [name for name in blocked_by if name not in done]

    def _with_waiting(self, conn: sqlite3.Connection, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [task | {"waiting_on": self._waiting_on(conn, task["blocked_by"])} for task in tasks]

    def _check_unblocked(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        waiting = self._waiting_on(conn, json.loads(row["blocked_by_json"] or "[]"))
        if waiting:
            raise ConflictError(f"Task {row['slug']} cannot be claimed before these are done: {', '.join(waiting)}.")

    @staticmethod
    def _dependents(conn: sqlite3.Connection, slug: str) -> list[sqlite3.Row]:
        rows = conn.execute("SELECT * FROM tasks WHERE status NOT IN ('done', 'cancelled') AND blocked_by_json != '[]'")
        return [r for r in rows.fetchall() if slug in json.loads(r["blocked_by_json"])]

    def _move_blocker(self, conn: sqlite3.Connection, old: str, new: str) -> None:
        """Work that was handed on is not done yet: wait for the handoff that carries it now."""
        for row in self._dependents(conn, old):
            names = [new if name == old else name for name in json.loads(row["blocked_by_json"])]
            conn.execute(
                "UPDATE tasks SET blocked_by_json = ? WHERE id = ?", (json.dumps(list(dict.fromkeys(names))), row["id"])
            )

    def _tell_unblocked(self, conn: sqlite3.Connection, slug: str, project: str, agent: str, now: float) -> None:
        for row in self._dependents(conn, slug):
            if row["status"] != "open" or self._waiting_on(conn, json.loads(row["blocked_by_json"])):
                continue
            conn.execute(
                "INSERT INTO messages (project, sender, recipient, kind, subject, body, created_at, created_iso) "
                "VALUES (?, ?, ?, 'note', ?, ?, ?, ?)",
                (project, agent, row["assigned_to"] or "all", f"Task {row['slug']} can start",
                 f"{slug} is done, so '{row['title']}' can be claimed now.", now, _utc_now_iso(now)),
            )

    def list_tasks(
        self,
        status: str | None = None,
        assigned_to: str | None = None,
        include_closed: bool = False,
        project: str | None = None,
    ) -> list[dict[str, Any]]:
        proj = self._resolve_project(project, allow_all=True)
        clauses: list[str] = []
        params: list[Any] = []
        if proj != "all":
            clauses.append("project = ?")
            params.append(proj)
        if status:
            if status not in VALID_TASK_STATUSES:
                raise ValidationError(f"status must be one of: {', '.join(VALID_TASK_STATUSES)}")
            clauses.append("status = ?")
            params.append(status)
        elif not include_closed:
            clauses.append("status NOT IN ('done', 'cancelled')")
        if assigned_to:
            with self._read_conn() as conn:
                addresses = self._addresses(conn, assigned_to)
            marks = ", ".join("?" * len(addresses))
            clauses.append(f"(assigned_to IN ({marks}) OR assigned_to IS NULL OR claimed_by = ?)")
            params.extend([*addresses, assigned_to])

        sql = "SELECT * FROM tasks"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return self._with_waiting(conn, [self._format_task(r) for r in rows])

    def send_message(
        self,
        sender: str,
        recipient: str,
        body: str,
        subject: str = "",
        kind: str = "note",
        reply_to: int | None = None,
        project: str | None = None,
    ) -> dict[str, Any]:
        proj = self._resolve_project(project)
        sender = _validate_identifier(sender, "sender")
        recipient = _validate_identifier(recipient, "recipient")
        if kind not in VALID_MESSAGE_KINDS:
            raise ValidationError(f"kind must be one of: {', '.join(VALID_MESSAGE_KINDS)}")
        body = body.strip()
        if not body:
            raise ValidationError("Message body must not be empty.")
        now = time.time()
        iso = _utc_now_iso(now)

        with self._write_tx() as conn:
            if reply_to is not None:
                exists = conn.execute("SELECT 1 FROM messages WHERE id = ?", (reply_to,)).fetchone()
                if not exists:
                    raise NotFoundError(f"reply_to message #{reply_to} not found.")
            cur = conn.execute(
                """
                INSERT INTO messages (project, sender, recipient, kind, subject, body, reply_to, created_at, created_iso)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (proj, sender, recipient, kind, subject.strip(), body, reply_to, now, iso),
            )
            msg_id = cur.lastrowid
            self._touch_agent(conn, proj, sender, now)
            msg = dict(conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone())

        self._append_event(
            "message.send",
            sender,
            proj,
            {"id": msg["id"], "to": recipient, "kind": kind, "subject": subject.strip(), "reply_to": reply_to},
        )
        return msg

    def check_inbox(
        self,
        agent: str,
        unread_only: bool = True,
        limit: int = 50,
        mark_read: bool = False,
        project: str | None = None,
        since_id: int | None = None,
        important_only: bool = False,
    ) -> list[dict[str, Any]]:
        proj = self._resolve_project(project, allow_all=True)
        agent = _validate_identifier(agent, "agent")
        limit = max(1, min(limit, 200))
        with self._read_conn() as conn:
            addresses = self._addresses(conn, agent)
        clauses = [f"m.recipient IN ({', '.join('?' * len(addresses))})", "m.sender != ?"]
        params: list[Any] = [agent, *addresses, agent]
        if proj != "all":
            clauses.append("m.project = ?")
            params.append(proj)
        if unread_only:
            clauses.append("r.message_id IS NULL")
            # What was broadcast before this agent got its name is not news to it.
            clauses.append(
                "(m.recipient = ? OR m.id > COALESCE((SELECT a.start_message_id FROM agents a "
                "WHERE a.project = m.project AND a.name = ?), 0))"
            )
            params.extend([agent, agent])
        if since_id is not None:
            clauses.append("m.id > ?")
            params.append(since_id)
        if important_only:
            # Worth interrupting an agent for: meant for it, from the user, or urgent.
            direct = [a for a in addresses if a != "all"]
            clauses.append(
                f"(m.recipient IN ({', '.join('?' * len(direct))}) "
                "OR m.sender = 'human' OR m.kind IN ('handoff', 'alert'))"
            )
            params.extend(direct)
        params.append(limit)
        sql = f"""
            SELECT m.*,
                   CASE WHEN r.message_id IS NOT NULL THEN 1 ELSE 0 END AS is_read
            FROM messages m
            LEFT JOIN message_reads r
                ON r.message_id = m.id AND r.agent = ?
            WHERE {' AND '.join(clauses)}
            ORDER BY m.id ASC LIMIT ?
        """

        if mark_read:
            now = time.time()
            with self._write_tx() as conn:
                rows = conn.execute(sql, params).fetchall()
                unread_ids = [r["id"] for r in rows if not r["is_read"]]
                for msg_id in unread_ids:
                    conn.execute(
                        "INSERT OR IGNORE INTO message_reads (message_id, agent, read_at) VALUES (?, ?, ?)",
                        (msg_id, agent, now),
                    )
                messages = [dict(r) | {"is_read": True} for r in rows]
        else:
            with self._read_conn() as conn:
                rows = conn.execute(sql, params).fetchall()
                messages = [dict(r) | {"is_read": bool(r["is_read"])} for r in rows]
        return messages

    def ack_messages(self, agent: str, message_ids: list[int], project: str | None = None) -> int:
        proj = self._resolve_project(project, allow_all=True)
        agent = _validate_identifier(agent, "agent")
        now = time.time()
        count = 0
        acked_projects: set[str] = set()
        with self._write_tx() as conn:
            addresses = self._addresses(conn, agent)
            marks = ", ".join("?" * len(addresses))
            for msg_id in message_ids:
                row = conn.execute(
                    f"SELECT id, project FROM messages WHERE id = ? AND recipient IN ({marks})",
                    (msg_id, *addresses),
                ).fetchone()
                if not row:
                    continue
                if proj != "all" and row["project"] != proj:
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO message_reads (message_id, agent, read_at) VALUES (?, ?, ?)",
                    (msg_id, agent, now),
                )
                if cur.rowcount:
                    count += cur.rowcount
                    acked_projects.add(row["project"])
            touch_proj = self.default_project if proj == "all" else proj
            if touch_proj != "all":
                self._touch_agent(conn, touch_proj, agent, now)
        if count:
            event_proj = next(iter(acked_projects)) if len(acked_projects) == 1 else (proj if proj != "all" else self.default_project)
            self._append_event("message.ack", agent, event_proj, {"message_ids": message_ids, "acked": count})
        return count

    def _sweep_locks(self) -> None:
        now = time.time()
        with self._read_conn() as conn:
            if not conn.execute("SELECT 1 FROM locks WHERE expires_at <= ? LIMIT 1", (now,)).fetchone():
                return
        with self._write_tx() as conn:
            expired = self._reap_expired_locks(conn, now)
        for item in expired:
            self._append_event("lock.expired", "system", item["project"], item)

    def wait_for_message(
        self,
        agent: str,
        timeout_seconds: float = 30.0,
        poll_interval: float = 0.5,
        mark_read: bool = False,
        project: str | None = None,
        since_id: int | None = None,
        important_only: bool = False,
    ) -> list[dict[str, Any]]:
        proj = self._resolve_project(project, allow_all=True)
        agent = _validate_identifier(agent, "agent")
        timeout_seconds = max(0.1, min(float(timeout_seconds), MAX_WAIT_SECONDS))
        poll_interval = max(0.1, min(float(poll_interval), 5.0))
        deadline = time.monotonic() + timeout_seconds
        while True:
            # Agents may all be waiting here, so an expired lock has to move on without any other call.
            self._sweep_locks()
            msgs = self.check_inbox(
                agent,
                unread_only=True,
                mark_read=mark_read,
                project=proj,
                since_id=since_id,
                important_only=important_only,
            )
            if msgs:
                return msgs
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            time.sleep(min(poll_interval, remaining))

    def get_status(
        self,
        stale_minutes: int = DEFAULT_STALE_MINUTES,
        include_closed_tasks: bool = False,
        project: str | None = None,
        include_archived: bool = False,
    ) -> dict[str, Any]:
        proj = self._resolve_project(project, allow_all=True)
        now = time.time()
        stale_seconds = max(1, stale_minutes) * 60
        with self._write_tx() as conn:
            expired = self._reap_expired_locks(conn, now)
            self._archive_old_sessions(conn, now)
            if proj == "all":
                agent_rows = conn.execute("SELECT * FROM agents ORDER BY project ASC, name ASC").fetchall()
                lock_rows = conn.execute("SELECT * FROM locks ORDER BY project ASC, resource ASC").fetchall()
                task_rows = (
                    conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()
                    if include_closed_tasks
                    else conn.execute("SELECT * FROM tasks WHERE status NOT IN ('done', 'cancelled') ORDER BY id ASC").fetchall()
                )
            else:
                agent_rows = conn.execute("SELECT * FROM agents WHERE project = ? ORDER BY name ASC", (proj,)).fetchall()
                lock_rows = conn.execute(
                    "SELECT * FROM locks WHERE project IN (?, ?) ORDER BY resource ASC", (proj, GLOBAL_PROJECT)
                ).fetchall()
                task_rows = (
                    conn.execute("SELECT * FROM tasks WHERE project = ? ORDER BY id ASC", (proj,)).fetchall()
                    if include_closed_tasks
                    else conn.execute(
                        "SELECT * FROM tasks WHERE project = ? AND status NOT IN ('done', 'cancelled') ORDER BY id ASC",
                        (proj,),
                    ).fetchall()
                )

            agents: list[dict[str, Any]] = []
            archived_count = sum(1 for r in agent_rows if r["archived_at"])
            if not include_archived:
                agent_rows = [r for r in agent_rows if not r["archived_at"]]
            for r in agent_rows:
                a_proj = r["project"]
                name = r["name"]
                addresses = self._addresses(conn, name)
                unread = conn.execute(
                    f"""
                    SELECT COUNT(*) FROM messages m
                    LEFT JOIN message_reads mr
                        ON mr.message_id = m.id AND mr.agent = ?
                    WHERE m.project = ?
                      AND m.recipient IN ({', '.join('?' * len(addresses))})
                      AND m.sender != ?
                      AND mr.message_id IS NULL
                      AND (m.recipient = ? OR m.id > ?)
                    """,
                    (name, a_proj, *addresses, name, name, r["start_message_id"] or 0),
                ).fetchone()[0]
                age_min = round(max(0.0, (now - r["updated_at"]) / 60.0), 1)
                agents.append(
                    {
                        "project": a_proj,
                        "name": name,
                        "tool": r["tool"],
                        "status": r["status"],
                        "branch": r["branch"],
                        "worktree": r["worktree"],
                        "summary": r["summary"],
                        "next_steps": r["next_steps"],
                        "limit_used_percent": r["limit_used_percent"],
                        "limit_resets_iso": _utc_now_iso(r["limit_resets_at"]) if r["limit_resets_at"] else None,
                        "updated_iso": r["updated_iso"],
                        "age_minutes": age_min,
                        "stale": (now - r["updated_at"]) > stale_seconds,
                        "unread_messages": unread,
                        "archived": bool(r["archived_at"]),
                    }
                )

            locks = [
                {
                    "project": r["project"],
                    "resource": r["resource"],
                    "owner": r["owner"],
                    "reason": r["reason"],
                    "created_iso": r["created_iso"],
                    "expires_iso": r["expires_iso"],
                    "remaining_minutes": round(max(0.0, (r["expires_at"] - now) / 60.0), 1),
                    "queue": self._queue(conn, r["project"], r["resource"]),
                }
                for r in lock_rows
            ]
            tasks = self._with_waiting(conn, [self._format_task(r) for r in task_rows])
            last_message_id = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]

        for item in expired:
            self._append_event("lock.expired", "system", item["project"], item)

        return {
            "board_dir": str(self.board_dir),
            "project": proj,
            "default_project": self.default_project,
            "generated_at": _utc_now_iso(now),
            "agents": agents,
            "archived_count": archived_count,
            "locks": locks,
            "tasks": tasks,
            "last_message_id": last_message_id,
        }

    def read_events(self, limit: int = 30, project: str | None = None) -> list[dict[str, Any]]:
        proj = self._resolve_project(project, allow_all=True)
        if not self.events_path.is_file():
            return []
        with self.events_path.open("r", encoding="utf-8") as fh:
            lines = fh.readlines()
        out: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev_proj = ev.get("project") or self.default_project
            if proj != "all" and ev_proj != proj:
                continue
            ev["project"] = ev_proj
            out.append(ev)
        return out[-max(1, limit) :]

    def list_messages(
        self,
        agent: str | None = None,
        limit: int = 100,
        project: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent messages (filtered by project and/or sender/recipient)."""
        proj = self._resolve_project(project, allow_all=True)
        limit = max(1, min(limit, 500))
        clauses: list[str] = []
        params: list[Any] = []
        if proj != "all":
            clauses.append("m.project = ?")
            params.append(proj)
        if agent and agent != "all":
            agent = _validate_identifier(agent, "agent")
            with self._read_conn() as conn:
                addresses = self._addresses(conn, agent)
            clauses.append(f"(m.sender = ? OR m.recipient IN ({', '.join('?' * len(addresses))}))")
            params.extend([agent, *addresses])
        params.append(limit)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT m.*,
                   (SELECT GROUP_CONCAT(r.agent, ',') FROM message_reads r WHERE r.message_id = m.id) AS read_by
            FROM messages m
            {where_sql}
            ORDER BY m.id DESC
            LIMIT ?
        """
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            rb = d.pop("read_by", None)
            d["read_by"] = rb.split(",") if rb else []
            out.append(d)
        return out

    def record_mcp_activity(
        self,
        *,
        client_name: str,
        client_version: str = "",
        transport: str = "http",
        protocol_version: str = "",
        method: str,
        tool_name: str | None = None,
        agent_hint: str | None = None,
        is_error: bool = False,
        duration_ms: float = 0.0,
        project: str | None = None,
    ) -> None:
        # Telemetry from a client scoped to 'all' is filed under the default project.
        proj = self._resolve_project(project, allow_all=True)
        if proj == "all":
            proj = "default" if self.default_project == "all" else self.default_project
        safe_name = (client_name or "unknown").strip()[:80]
        safe_transport = "stdio" if transport == "stdio" else "http"
        safe_key = f"{safe_transport}:{safe_name}"
        now = time.time()
        iso = _utc_now_iso(now)
        err_inc = 1 if is_error else 0

        with self._write_tx() as conn:
            conn.execute(
                """
                INSERT INTO mcp_clients (
                    project, client_key, name, version, transport, protocol_version,
                    agent_hint, last_method, last_tool, call_count, error_count,
                    first_seen_iso, last_seen_at, last_seen_iso
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                ON CONFLICT(project, client_key) DO UPDATE SET
                    version = CASE WHEN excluded.version != '' THEN excluded.version ELSE mcp_clients.version END,
                    protocol_version = CASE WHEN excluded.protocol_version != '' THEN excluded.protocol_version ELSE mcp_clients.protocol_version END,
                    agent_hint = COALESCE(excluded.agent_hint, mcp_clients.agent_hint),
                    last_method = excluded.last_method,
                    last_tool = COALESCE(excluded.last_tool, mcp_clients.last_tool),
                    call_count = mcp_clients.call_count + 1,
                    error_count = mcp_clients.error_count + excluded.error_count,
                    last_seen_at = excluded.last_seen_at,
                    last_seen_iso = excluded.last_seen_iso
                """,
                (
                    proj,
                    safe_key,
                    safe_name,
                    (client_version or "").strip()[:40],
                    safe_transport,
                    (protocol_version or "").strip()[:24],
                    agent_hint,
                    method[:64],
                    tool_name[:64] if tool_name else None,
                    err_inc,
                    iso,
                    now,
                    iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO mcp_calls (
                    project, client_key, transport, method, tool_name, agent_hint,
                    status, duration_ms, created_iso
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proj,
                    safe_key,
                    safe_transport,
                    method[:64],
                    tool_name[:64] if tool_name else None,
                    agent_hint,
                    "error" if is_error else "ok",
                    round(max(0.0, float(duration_ms)), 2),
                    iso,
                ),
            )
            conn.execute(
                """
                DELETE FROM mcp_calls
                WHERE id NOT IN (SELECT id FROM mcp_calls ORDER BY id DESC LIMIT 200)
                """
            )

    def get_mcp_info(
        self,
        stale_minutes: int = DEFAULT_STALE_MINUTES,
        limit: int = 50,
        project: str | None = None,
    ) -> dict[str, Any]:
        proj = self._resolve_project(project, allow_all=True)
        now = time.time()
        stale_seconds = max(1, stale_minutes) * 60
        limit = max(1, min(limit, 200))
        with self._read_conn() as conn:
            if proj == "all":
                client_rows = conn.execute(
                    "SELECT * FROM mcp_clients ORDER BY last_seen_at DESC"
                ).fetchall()
                call_rows = conn.execute(
                    "SELECT * FROM mcp_calls ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                total_calls = conn.execute("SELECT COUNT(*) FROM mcp_calls").fetchone()[0]
            else:
                client_rows = conn.execute(
                    "SELECT * FROM mcp_clients WHERE project = ? ORDER BY last_seen_at DESC",
                    (proj,),
                ).fetchall()
                call_rows = conn.execute(
                    "SELECT * FROM mcp_calls WHERE project = ? ORDER BY id DESC LIMIT ?",
                    (proj, limit),
                ).fetchall()
                total_calls = conn.execute(
                    "SELECT COUNT(*) FROM mcp_calls WHERE project = ?",
                    (proj,),
                ).fetchone()[0]

        clients = []
        for r in client_rows:
            age_min = round(max(0.0, (now - r["last_seen_at"]) / 60.0), 1)
            clients.append(
                {
                    "project": r["project"],
                    "client_key": r["client_key"],
                    "name": r["name"],
                    "version": r["version"],
                    "transport": r["transport"],
                    "protocol_version": r["protocol_version"],
                    "agent_hint": r["agent_hint"],
                    "last_method": r["last_method"],
                    "last_tool": r["last_tool"],
                    "call_count": r["call_count"],
                    "error_count": r["error_count"],
                    "first_seen_iso": r["first_seen_iso"],
                    "last_seen_iso": r["last_seen_iso"],
                    "age_minutes": age_min,
                    "stale": (now - r["last_seen_at"]) > stale_seconds,
                }
            )
        return {
            "project": proj,
            "clients": clients,
            "recent_calls": [dict(r) for r in call_rows],
            "buffered_calls": total_calls,
        }

    @staticmethod
    def _format_task(row: sqlite3.Row) -> dict[str, Any]:
        proof = json.loads(row["proof_json"]) if row["proof_json"] else None
        return {
            "id": row["id"],
            "name": row["slug"] or str(row["id"]),
            "project": row["project"],
            "title": row["title"],
            "details": row["details"],
            "files": json.loads(row["files_json"] or "[]"),
            "created_by": row["created_by"],
            "assigned_to": row["assigned_to"],
            "claimed_by": row["claimed_by"],
            "status": row["status"],
            "result": row["result"],
            "created_iso": row["created_iso"],
            "updated_iso": row["updated_iso"],
            "kind": row["kind"],
            "handoff_from": row["handoff_from"],
            "branch": row["branch"],
            "worktree": row["worktree"],
            "locks": json.loads(row["locks_json"] or "[]"),
            "blocked_by": json.loads(row["blocked_by_json"] or "[]"),
            "proof": proof,
            "proof_status": _proof_status(proof),
        }

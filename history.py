"""What agents did: background runs, activity counts and the archive.

Part of BoardStore; kept apart from store.py, which holds the coordination itself.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any

RUN_END_STATUSES = ("succeeded", "failed", "stopped")
# A running run that has not reported for this long has lost its supervisor.
RUN_LOST_SECONDS = 2 * 60
ARCHIVE_ENDED_SECONDS = 60 * 60
ARCHIVE_UNSEEN_SECONDS = 24 * 60 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    tool TEXT NOT NULL,
    task TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    log TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    ended_at REAL,
    exit_code INTEGER,
    stop_requested INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_runs_project ON runs (project, id);
"""


def archive_after_seconds() -> tuple[float, float]:
    """(ended, unseen). AGENT_BOARD_ARCHIVE_HOURS changes the second, and caps the first."""
    try:
        unseen = float(os.environ.get("AGENT_BOARD_ARCHIVE_HOURS", "")) * 3600
    except ValueError:
        unseen = ARCHIVE_UNSEEN_SECONDS
    if not unseen > 0:
        unseen = ARCHIVE_UNSEEN_SECONDS
    return min(ARCHIVE_ENDED_SECONDS, unseen), unseen


class History:
    """Mixin for BoardStore: uses its transactions, identifiers and events."""

    @staticmethod
    def _holds_work(conn: sqlite3.Connection, project: str, agent: str, now: float) -> list[str]:
        """The locks and claimed tasks of an agent."""
        locks = conn.execute(
            "SELECT resource FROM locks WHERE owner = ? AND expires_at > ? AND project IN (?, 'global')",
            (agent, now, project),
        )
        tasks = conn.execute(
            "SELECT slug, id FROM tasks WHERE claimed_by = ? AND status = 'claimed' AND project = ?", (agent, project)
        )
        return [f"lock {r['resource']}" for r in locks] + [f"task {r['slug'] or r['id']}" for r in tasks]

    def _archive_old_sessions(self, conn: sqlite3.Connection, now: float) -> None:
        ended, unseen = archive_after_seconds()
        rows = conn.execute(
            """
            SELECT project, name FROM agents
            WHERE archived_at IS NULL AND ((status = 'ended' AND updated_at < ?) OR updated_at < ?)
            """,
            (now - ended, now - unseen),
        ).fetchall()
        for row in rows:
            if not self._holds_work(conn, row["project"], row["name"], now):
                conn.execute(
                    "UPDATE agents SET archived_at = ? WHERE project = ? AND name = ?",
                    (now, row["project"], row["name"]),
                )

    def archive_agent(self, agent: str, project: str | None = None, force: bool = False) -> dict[str, Any]:
        """Hide an agent. With force, its locks are freed and its claimed tasks reopened."""
        from store import ConflictError, NotFoundError, _utc_now_iso, _validate_identifier

        proj = self._resolve_project(project)
        agent = _validate_identifier(agent, "agent")
        now = time.time()
        with self._write_tx() as conn:
            if not conn.execute("SELECT 1 FROM agents WHERE project = ? AND name = ?", (proj, agent)).fetchone():
                raise NotFoundError(f"Agent '{agent}' not found in project '{proj}'.")
            held = self._holds_work(conn, proj, agent, now)
            if held and not force:
                raise ConflictError(f"{agent} still holds {', '.join(held)}. Archive with force to release it.")
            if held:
                locks = conn.execute(
                    "SELECT project, resource FROM locks WHERE owner = ? AND project IN (?, 'global')", (agent, proj)
                ).fetchall()
                for lock in locks:
                    conn.execute(
                        "DELETE FROM locks WHERE project = ? AND resource = ?", (lock["project"], lock["resource"])
                    )
                    self._grant_next(conn, lock["project"], lock["resource"], now)
                conn.execute(
                    """
                    UPDATE tasks SET status = 'open', claimed_by = NULL, proof_json = NULL,
                        updated_at = ?, updated_iso = ?
                    WHERE claimed_by = ? AND status = 'claimed' AND project = ?
                    """,
                    (now, _utc_now_iso(now), agent, proj),
                )
            conn.execute("DELETE FROM lock_queue WHERE agent = ? AND agent_project = ?", (agent, proj))
            conn.execute(
                "UPDATE agents SET archived_at = ?, status = 'ended' WHERE project = ? AND name = ?", (now, proj, agent)
            )
        self._append_event("agent.archive", "human", proj, {"agent": agent, "released": held})
        return {"agent": agent, "project": proj, "released": held}

    def unarchive_agent(self, agent: str, project: str | None = None) -> dict[str, Any]:
        from store import NotFoundError, _utc_now_iso, _validate_identifier

        proj = self._resolve_project(project)
        agent = _validate_identifier(agent, "agent")
        now = time.time()
        with self._write_tx() as conn:
            # Seen now, or the next status read would archive it again.
            done = conn.execute(
                "UPDATE agents SET archived_at = NULL, updated_at = ?, updated_iso = ? WHERE project = ? AND name = ?",
                (now, _utc_now_iso(now), proj, agent),
            ).rowcount
            if not done:
                raise NotFoundError(f"Agent '{agent}' not found in project '{proj}'.")
        self._append_event("agent.unarchive", "human", proj, {"agent": agent})
        return {"agent": agent, "project": proj}

    def archive_inactive(self, project: str | None = None, stale_minutes: int = 15) -> dict[str, Any]:
        """Archive every agent that has ended or gone quiet and holds nothing."""
        proj = self._resolve_project(project, allow_all=True)
        now = time.time()
        archived = []
        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT project, name FROM agents WHERE archived_at IS NULL AND (status = 'ended' OR updated_at < ?)",
                (now - max(1, stale_minutes) * 60,),
            ).fetchall()
            for row in rows:
                if proj in ("all", row["project"]) and not self._holds_work(conn, row["project"], row["name"], now):
                    conn.execute(
                        "UPDATE agents SET archived_at = ? WHERE project = ? AND name = ?",
                        (now, row["project"], row["name"]),
                    )
                    archived.append({"project": row["project"], "agent": row["name"]})
        for item in archived:
            self._append_event("agent.archive", "human", item["project"], {"agent": item["agent"], "released": []})
        return {"archived": archived}

    @staticmethod
    def _run(row: sqlite3.Row, now: float) -> dict[str, Any]:
        from store import _utc_now_iso

        status = row["status"]
        if status == "running" and now - row["updated_at"] > RUN_LOST_SECONDS:
            status = "lost"
        end = row["ended_at"] or (row["updated_at"] if status == "lost" else now)
        return {
            "id": row["id"],
            "project": row["project"],
            "tool": row["tool"],
            "task": row["task"],
            "title": row["title"],
            "status": status,
            "log": row["log"],
            "exit_code": row["exit_code"],
            "stop_requested": bool(row["stop_requested"]),
            "started_iso": _utc_now_iso(row["started_at"]),
            "ended_iso": _utc_now_iso(row["ended_at"]) if row["ended_at"] else None,
            "seconds": int(max(0.0, end - row["started_at"])),
        }

    def _run_row(self, conn: sqlite3.Connection, run_id: int) -> sqlite3.Row:
        from store import NotFoundError

        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            raise NotFoundError(f"Run {run_id} not found.")
        return row

    def start_run(
        self, tool: str, task: str = "", title: str = "", log: str = "", project: str | None = None
    ) -> dict[str, Any]:
        from store import _validate_identifier

        proj = self._resolve_project(project)
        tool = _validate_identifier(tool, "tool")
        now = time.time()
        with self._write_tx() as conn:
            run_id = conn.execute(
                "INSERT INTO runs (project, tool, task, title, log, started_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                (proj, tool, task[:200], title[:200], log[:500], now, now),
            ).lastrowid
            run = self._run(self._run_row(conn, run_id), now)
        self._append_event("run.start", tool, proj, {"run": run["id"], "task": run["task"]})
        return run

    def update_run(self, run_id: int, status: str = "running", exit_code: int | None = None) -> dict[str, Any]:
        """A sign of life ('running') or the result. The answer says whether a stop was asked for."""
        from store import ValidationError

        if status not in ("running", *RUN_END_STATUSES):
            raise ValidationError(f"status must be one of: running, {', '.join(RUN_END_STATUSES)}")
        now = time.time()
        with self._write_tx() as conn:
            row = self._run_row(conn, run_id)
            if row["status"] == "running":
                conn.execute(
                    "UPDATE runs SET status = ?, exit_code = ?, updated_at = ?, ended_at = ? WHERE id = ?",
                    (status, exit_code, now, None if status == "running" else now, run_id),
                )
            run = self._run(self._run_row(conn, run_id), now)
        if status != "running" and row["status"] == "running":
            self._append_event("run.end", run["tool"], run["project"], {"run": run_id, "status": status})
        return run

    def stop_run(self, run_id: int) -> dict[str, Any]:
        """Ask a run's supervisor to end it. The board cannot end a process itself."""
        from store import ConflictError

        now = time.time()
        with self._write_tx() as conn:
            run = self._run(self._run_row(conn, run_id), now)
            if run["status"] != "running":
                raise ConflictError(f"Run {run_id} is not running (status={run['status']}).")
            conn.execute("UPDATE runs SET stop_requested = 1 WHERE id = ?", (run_id,))
            run["stop_requested"] = True
        self._append_event("run.stop", "human", run["project"], {"run": run_id})
        return run

    def list_runs(self, project: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Newest first."""
        proj = self._resolve_project(project, allow_all=True)
        limit = max(1, min(limit, 500))
        now = time.time()
        with self._read_conn() as conn:
            if proj == "all":
                rows = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))
            else:
                rows = conn.execute("SELECT * FROM runs WHERE project = ? ORDER BY id DESC LIMIT ?", (proj, limit))
            return [self._run(row, now) for row in rows.fetchall()]

    def activity(self, project: str | None = None, hours: float | None = None) -> dict[str, Any]:
        """Counts of what each agent and tool reported, over the last hours or all time."""
        from store import BOARD_NAME, KNOWN_TOOLS, _proof_status, _utc_now_iso

        proj = self._resolve_project(project, allow_all=True)
        now = time.time()
        since = now - hours * 3600 if hours and hours > 0 else 0.0
        since_iso = _utc_now_iso(since)
        scope, args = ("", ()) if proj == "all" else (" AND project = ?", (proj,))
        counts = ("done", "blocked", "created", "tests_passed", "tests_failed", "messages")

        with self._read_conn() as conn:
            known = {
                r["name"]: r
                for r in conn.execute(
                    f"SELECT name, tool, limit_used_percent, archived_at FROM agents WHERE 1 = 1{scope} "
                    "ORDER BY updated_at",
                    args,
                )
            }
            agents: dict[str, dict[str, Any]] = {}

            def entry(name: str) -> dict[str, Any]:
                if name not in agents:
                    row = known.get(name)
                    guess = name.split("-")[0]
                    agents[name] = {
                        "agent": name,
                        "tool": (row["tool"] if row else None) or (guess if guess in KNOWN_TOOLS else "other"),
                        "archived": bool(row and row["archived_at"]),
                        "limit_used_percent": row["limit_used_percent"] if row else None,
                        **dict.fromkeys(counts, 0),
                    }
                return agents[name]

            for row in conn.execute(
                f"SELECT claimed_by, status, proof_json FROM tasks WHERE claimed_by IS NOT NULL AND updated_at >= ?{scope}",
                (since, *args),
            ):
                if row["status"] in ("done", "blocked"):
                    entry(row["claimed_by"])[row["status"]] += 1
                if row["proof_json"]:
                    proof = json.loads(row["proof_json"])
                    outcome = _proof_status(proof)
                    if outcome != "unverified":
                        entry(proof["by"])[f"tests_{outcome}"] += 1
            for row in conn.execute(
                f"SELECT created_by FROM tasks WHERE created_at >= ?{scope}", (since, *args)
            ):
                entry(row["created_by"])["created"] += 1
            for row in conn.execute(
                f"SELECT sender FROM messages WHERE created_iso >= ? AND sender != ?{scope}",
                (since_iso, BOARD_NAME, *args),
            ):
                entry(row["sender"])["messages"] += 1

            tools: dict[str, dict[str, Any]] = {}

            def tool_entry(name: str) -> dict[str, Any]:
                return tools.setdefault(name, {"tool": name, "agents": 0, "runs": 0, "run_seconds": 0,
                                               **dict.fromkeys(counts, 0)})

            for item in agents.values():
                total = tool_entry(item["tool"])
                total["agents"] += 1
                for key in counts:
                    total[key] += item[key]
            for row in conn.execute(f"SELECT * FROM runs WHERE started_at >= ?{scope}", (since, *args)):
                total = tool_entry(row["tool"])
                total["runs"] += 1
                total["run_seconds"] += self._run(row, now)["seconds"]

        order = lambda item: (-item["done"], -item["messages"], item.get("agent", item["tool"]))  # noqa: E731
        return {
            "project": proj,
            "hours": hours if since else None,
            "agents": sorted(agents.values(), key=order),
            "tools": sorted(tools.values(), key=order),
        }

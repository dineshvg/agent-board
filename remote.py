"""Client for a running board server with the same method names as BoardStore.

Used by the CLI and the hooks when the server owns the database (Docker), so
they read and write what the console shows.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from store import BoardError

DEFAULT_TIMEOUT = 10.0


def board_home() -> Path:
    return Path(os.environ.get("AGENT_BOARD_HOME", "~/.agent-board")).expanduser()


def board_token() -> str:
    """The shared access token, or "" when the board has none."""
    token = os.environ.get("AGENT_BOARD_TOKEN", "").strip()
    if token:
        return token
    try:
        return (board_home() / "token").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def auth_headers() -> dict[str, str]:
    token = board_token()
    return {"Authorization": f"Bearer {token}"} if token else {}


class RemoteBoard:
    def __init__(self, url: str, client: str = "board-cli", timeout: float = DEFAULT_TIMEOUT) -> None:
        self.url = url.rstrip("/")
        self.client = client
        self.timeout = timeout

    def _request(self, path: str, body: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        req = urllib.request.Request(
            self.url + path,
            data=None if body is None else json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-MCP-Client": self.client, **auth_headers()},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise BoardError(
                    "The board needs its access token: set AGENT_BOARD_TOKEN or put it in ~/.agent-board/token."
                ) from exc
            raise BoardError(f"Board server refused the request: {exc.code} {exc.reason}") from exc
        except (OSError, ValueError) as exc:
            raise BoardError(f"No usable board server at {self.url}: {exc}") from exc

    def call(self, tool: str, /, timeout: float | None = None, **arguments: Any) -> Any:
        reply = self._request(
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
            timeout,
        )
        if "error" in reply:
            raise BoardError(reply["error"].get("message", "Board server error"))
        result = reply["result"]
        text = result["content"][0]["text"]
        if result.get("isError"):
            raise BoardError(text.removeprefix("Error: "))
        return json.loads(text)

    def list_projects(self) -> Any:
        return self.call("list_projects")

    def get_status(self, stale_minutes: int = 15, include_closed_tasks: bool = False, project: str | None = None,
                   include_archived: bool = False) -> Any:
        return self.call(
            "board_status", stale_minutes=stale_minutes, include_closed_tasks=include_closed_tasks,
            include_archived=include_archived, project=project,
        )

    def activity(self, project: str | None = None, hours: float | None = None) -> Any:
        return self.call("agent_activity", project=project, hours=hours)

    def list_runs(self, project: str | None = None, limit: int = 100) -> Any:
        return self.call("list_runs", project=project, limit=limit)

    def start_run(self, tool: str, task: str = "", title: str = "", log: str = "", project: str | None = None) -> Any:
        return self.call("report_run", tool=tool, task=task, title=title, log=log, project=project)

    def update_run(self, run_id: int, status: str = "running", exit_code: int | None = None) -> Any:
        return self.call("report_run", run_id=run_id, status=status, exit_code=exit_code)

    def stop_run(self, run_id: int) -> Any:
        return self.call("stop_run", run_id=run_id)

    def archive_agent(self, agent: str, project: str | None = None, force: bool = False) -> Any:
        return self.call("archive_agent", action="archive", agent=agent, project=project, force=force)

    def unarchive_agent(self, agent: str, project: str | None = None) -> Any:
        return self.call("archive_agent", action="unarchive", agent=agent, project=project)

    def archive_inactive(self, project: str | None = None) -> Any:
        return self.call("archive_agent", action="inactive", project=project)

    def register_agent(self, tool: str, session: str | None = None, name: str | None = None,
                       **more: Any) -> Any:
        return self.call("register_agent", tool=tool, session=session, name=name, **more)

    def heartbeat(self, agent: str, status: str = "active", branch: str | None = None,
                  worktree: str | None = None, summary: str | None = None, **more: Any) -> Any:
        return self.call(
            "heartbeat", agent=agent, status=status, branch=branch, worktree=worktree, summary=summary, **more
        )

    def lock_resource(self, agent: str, resource: str, reason: str = "", ttl_minutes: int = 120,
                      force: bool = False, project: str | None = None, wait: bool = False) -> Any:
        return self.call(
            "lock_resource", agent=agent, resource=resource, reason=reason,
            ttl_minutes=ttl_minutes, force=force, project=project, wait=wait,
        )

    def release_resource(self, agent: str, resource: str, force: bool = False, project: str | None = None) -> Any:
        return self.call("release_resource", agent=agent, resource=resource, force=force, project=project)

    def create_task(self, creator: str, title: str, details: str = "", files: list[str] | None = None,
                    assigned_to: str | None = None, project: str | None = None,
                    blocked_by: list[str] | None = None) -> Any:
        return self.call(
            "create_task", creator=creator, title=title, details=details, files=files,
            assigned_to=assigned_to, project=project, blocked_by=blocked_by,
        )

    def hand_off(self, agent: str, **more: Any) -> Any:
        return self.call("hand_off", agent=agent, **more)

    def claim_task(self, agent: str, task_id: int, project: str | None = None) -> Any:
        return self.call("claim_task", agent=agent, task_id=task_id, project=project)

    def update_task(self, agent: str, task_id: int, status: str, result: str | None = None,
                    project: str | None = None, **more: Any) -> Any:
        return self.call(
            "update_task", agent=agent, task_id=task_id, status=status, result=result, project=project, **more
        )

    def list_tasks(self, status: str | None = None, assigned_to: str | None = None,
                   include_closed: bool = False, project: str | None = None) -> Any:
        return self.call(
            "list_tasks", status=status, assigned_to=assigned_to, include_closed=include_closed, project=project
        )

    def send_message(self, sender: str, recipient: str, body: str, subject: str = "", kind: str = "note",
                     reply_to: int | None = None, project: str | None = None) -> Any:
        return self.call(
            "send_message", sender=sender, recipient=recipient, body=body, subject=subject,
            kind=kind, reply_to=reply_to, project=project,
        )

    def check_inbox(self, agent: str, **more: Any) -> Any:
        return self.call("check_inbox", agent=agent, **more)

    def ack_messages(self, agent: str, message_ids: list[int], project: str | None = None) -> int:
        return self.call("ack_messages", agent=agent, message_ids=message_ids, project=project)["acked"]

    def wait_for_message(self, agent: str, timeout_seconds: float = 30.0, **more: Any) -> Any:
        return self.call(
            "wait_for_message", timeout=timeout_seconds + self.timeout,
            agent=agent, timeout_seconds=timeout_seconds, **more,
        )

    def list_messages(self, agent: str | None = None, limit: int = 100, project: str | None = None) -> Any:
        query = {"limit": limit} | ({"agent": agent} if agent else {}) | ({"project": project} if project else {})
        return self._request("/api/messages?" + urllib.parse.urlencode(query))

    def read_events(self, limit: int = 30, project: str | None = None) -> Any:
        query = {"limit": limit} | ({"project": project} if project else {})
        return self._request("/api/events?" + urllib.parse.urlencode(query))

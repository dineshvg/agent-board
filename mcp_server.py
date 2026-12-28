#!/usr/bin/env python3
"""Zero-dependency stdio MCP server for the local multi-agent board.

Supports two modes:
- Local SQLite mode (default): reads/writes AGENT_BOARD_DIR/board.db directly.
- Remote HTTP mode (when AGENT_BOARD_URL is set): forwards JSON-RPC requests
  to the Docker/HTTP server's /mcp endpoint so there is one DB owner.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp_core import serve_stdio  # noqa: E402
from remote import auth_headers  # noqa: E402
from store import BoardStore  # noqa: E402


def _reply_error(msg_id: object, code: int, message: str) -> None:
    error = {"code": code, "message": message}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "error": error}) + "\n")
    sys.stdout.flush()


def _forward_stdio_to_http(base_url: str) -> None:
    endpoint = base_url.rstrip("/") + "/mcp"
    client_hint = os.environ.get("AGENT_BOARD_CLIENT", "stdio-forwarder").strip() or "stdio-forwarder"
    project_hint = os.environ.get("AGENT_BOARD_PROJECT", "").strip()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict) and parsed.get("method") == "initialize":
                params = parsed.get("params")
                ci = params.get("clientInfo") if isinstance(params, dict) else None
                if isinstance(ci, dict) and ci.get("name"):
                    client_hint = str(ci["name"])
        except json.JSONDecodeError as exc:
            _reply_error(None, -32700, f"Parse error: {exc}")
            continue
        # A message without an id is a notification and never gets a reply.
        expects_reply = not isinstance(parsed, dict) or parsed.get("id") is not None
        msg_id = parsed.get("id") if isinstance(parsed, dict) else None
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-MCP-Transport": "stdio",
            "X-MCP-Client": client_hint,
            **auth_headers(),
        }
        if project_hint:
            headers["X-MCP-Project"] = project_hint
        req = urllib.request.Request(
            endpoint,
            data=line.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=310) as resp:
                if resp.status == 202:
                    continue
                body = resp.read().decode("utf-8").strip()
                if body:
                    sys.stdout.write(body + "\n")
                    sys.stdout.flush()
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                detail = exc.read().decode("utf-8", errors="replace").strip()
                message = f"HTTP error from {endpoint}: {exc.code} {detail}"
            else:
                message = f"Error forwarding to {endpoint}: {exc}"
            print(message, file=sys.stderr)
            if expects_reply:
                _reply_error(msg_id, -32000, message)


def main() -> int:
    remote_url = os.environ.get("AGENT_BOARD_URL", "").strip()
    if remote_url:
        _forward_stdio_to_http(remote_url)
        return 0
    store = BoardStore()
    # Same scoping as the forwarder, which sends this as X-MCP-Project.
    serve_stdio(store, project_hint=os.environ.get("AGENT_BOARD_PROJECT", "").strip() or None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Gives an agent work and, when none of its sessions can take it, starts one.

A session that is waiting in its stop hook picks the task up by itself. Otherwise
this starts the agent in the background with the command for it in
~/.agent-board/wake.json. That file is yours alone, never part of a project: it
decides what a background agent may do without asking.

The agent runs under a small supervisor (this file, run as a script), which puts
the run on the board, stops it when asked or after an hour, and records how it ended.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

BUSY_MINUTES = 10
RUN_MINUTES = 60
CHECK_SECONDS = 5.0
GRACE_SECONDS = 10


def _home() -> Path:
    return Path(os.environ.get("AGENT_BOARD_HOME", "~/.agent-board")).expanduser()


def _alive(pid_file: Path) -> bool:
    try:
        os.kill(int(pid_file.read_text(encoding="utf-8")), 0)
    except (OSError, ValueError):
        return False
    return True


def _opted_in(directory: Path) -> tuple[Path, str] | None:
    """The main checkout of directory and its project, if it lets agents be woken."""
    done = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True,
    )
    root = Path(done.stdout.strip()).parent if done.returncode == 0 else directory
    try:
        config = json.loads((root / ".agents" / "board.json").read_text(encoding="utf-8"))
        return (root, str(config["project"])) if config.get("wake") is True else None
    except (OSError, ValueError, KeyError, AttributeError):
        return None


def wake(board: Any, tool: str, title: str, details: str, creator: str, directory: Path,
         board_url: str, board_script: Path) -> str:
    """Add a task for tool and make sure somebody will start on it. Says what happened."""
    found = _opted_in(directory)
    if not found:
        raise ValueError(f'{directory} has no .agents/board.json with "wake": true')
    root, project = found
    task = board.create_task(creator, title, details=details, assigned_to=tool, project=project)
    name = task["name"]
    state = _home() / "state"
    if any(_alive(marker) for marker in state.glob(f"park-{project}-{tool}-*.pid")):
        return f"{name}: a waiting {tool} session will pick it up within a minute."
    for agent in board.get_status(project=project)["agents"]:
        recent = agent.get("age_minutes", BUSY_MINUTES) < BUSY_MINUTES
        if agent.get("tool") == tool and agent["status"] == "active" and recent:
            return f"{name}: {agent['name']} is busy and is offered it when its turn ends."
    try:
        command = json.loads((_home() / "wake.json").read_text(encoding="utf-8"))[tool]
    except (OSError, ValueError, KeyError) as exc:
        return f"{name}: nothing is waiting and {_home() / 'wake.json'} has no command for {tool} ({exc})."
    running = state / f"wake-{project}-{tool}.pid"
    if _alive(running):
        return f"{name}: a background {tool} is already running. It is offered the task next time."
    prompt = (
        f"You were woken to do one task on the agent board (project {project}): {name}, \"{title}\". "
        f"Use the board's MCP tools if you have them, else {board_script} -p {project} (AGENT_BOARD_URL is set). "
        f"Claim the task, do it within "
        f"the repository rules, then set it to done, or to blocked with the reason.\n{details}"
    )
    log = _home() / "wake" / f"{project}-{tool}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    state.mkdir(parents=True, exist_ok=True)
    values = {"{prompt}": prompt, "{board}": str(board_script), "{board_dir}": str(board_script.parent)}
    args = []
    for part in command:
        for key, value in values.items():
            part = part.replace(key, value)
        args.append(part)
    spec = {
        "args": args, "cwd": str(root), "log": str(log), "project": project, "tool": tool, "task": name,
        "title": title, "url": getattr(board, "url", None), "board_dir": str(getattr(board, "board_dir", "")),
        "env": {"AGENT_BOARD_URL": board_url, "AGENT_BOARD_PARK": "off"},
    }
    started = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), json.dumps(spec)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    running.write_text(str(started.pid), encoding="utf-8")
    return f"{name}: started {tool} in the background (pid {started.pid}). Output: {log}"


def _end(process: subprocess.Popen) -> None:
    """End the agent and whatever it started."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
            process.wait(timeout=GRACE_SECONDS)
            return
        except ProcessLookupError:
            return
        except subprocess.TimeoutExpired:
            continue


def supervise(spec: dict[str, Any], board: Any, run_seconds: float = RUN_MINUTES * 60,
              check_seconds: float = CHECK_SECONDS) -> str:
    """Run the agent to its end and keep the board told. Returns how it ended."""

    def report(*values: Any) -> dict[str, Any]:
        try:
            return board.update_run(run["id"], *values) if run else {}
        except Exception:
            return {}  # A board that is down must not end the agent's work.

    try:
        run = board.start_run(spec["tool"], spec["task"], spec["title"], spec["log"], project=spec["project"])
    except Exception:
        run = None
    with open(spec["log"], "w", encoding="utf-8") as out:
        try:
            # PARK off: a background run ends with its task instead of waiting for more.
            process = subprocess.Popen(
                spec["args"], cwd=spec["cwd"], stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                start_new_session=True, env={**os.environ, **spec["env"]},
            )
        except OSError as exc:
            out.write(f"Could not start the agent: {exc}\n")
            report("failed", 127)
            return "failed"
        deadline = time.monotonic() + run_seconds
        status = None
        while status is None:
            try:
                code = process.wait(timeout=check_seconds)
                status = "succeeded" if code == 0 else "failed"
            except subprocess.TimeoutExpired:
                if report().get("stop_requested") or time.monotonic() >= deadline:
                    _end(process)
                    status, code = "stopped", process.poll()
    report(status, code)
    return status


if __name__ == "__main__":
    job = json.loads(sys.argv[1])
    if job["url"]:
        from remote import RemoteBoard

        supervise(job, RemoteBoard(job["url"], client="board-wake"))
    else:
        from store import BoardStore

        supervise(job, BoardStore(job["board_dir"]))

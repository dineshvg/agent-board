"""Gives an agent work and, when none of its sessions can take it, starts one.

A session that is waiting in its stop hook picks the task up by itself. Otherwise
this starts the agent in the background with the command for it in
~/.agent-board/wake.json. That file is yours alone, never part of a project: it
decides what a background agent may do without asking.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

BUSY_MINUTES = 10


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
    with log.open("w", encoding="utf-8") as out:
        # PARK off: a background run ends with its task instead of waiting for more.
        started = subprocess.Popen(
            args, cwd=root, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True, env={**os.environ, "AGENT_BOARD_URL": board_url, "AGENT_BOARD_PARK": "off"},
        )
    running.write_text(str(started.pid), encoding="utf-8")
    return f"{name}: started {tool} in the background (pid {started.pid}). Output: {log}"

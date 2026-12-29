#!/usr/bin/env python3
"""Add (or remove) the Agent Board hooks in each agent's user settings.

The hooks are copied to ~/.agent-board/hooks, so they keep working whatever
branch this repository is on. Every settings file is backed up before a change.
Nothing happens in a project until it has .agents/board.json.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

SOURCE = Path(__file__).resolve().parent
MARK = "board_hook.py"
AGENTS = ("claude", "agy", "opencode", "codex", "copilot")
# Longer than the stop hook waits for work, so that the tool does not cut it off.
STOP_TIMEOUT = 8 * 60 * 60 + 60


class Installer:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.hooks = home / ".agent-board" / "hooks"
        self.script = self.hooks / MARK
        self.stamp = time.strftime("%Y%m%d-%H%M%S")

    def command(self, agent: str, event: str) -> str:
        return f'python3 "{self.script}" {agent} {event}'

    def copy_files(self) -> None:
        self.hooks.mkdir(parents=True, exist_ok=True)
        for source in (SOURCE / MARK, SOURCE.parent / "remote.py", SOURCE.parent / "store.py", SOURCE.parent / "history.py"):
            shutil.copy2(source, self.hooks / source.name)

    def _read(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        # A file we can't parse is left alone rather than overwritten.
        return json.loads(path.read_text(encoding="utf-8") or "{}")

    def _write(self, path: Path, data: dict[str, Any]) -> None:
        if path.exists():
            backups = self.home / ".agent-board" / "backups"
            backups.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backups / f"{path.parent.name}-{path.name}.{self.stamp}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _drop_ours(hooks: dict[str, Any]) -> None:
        """Drop our own earlier entries first, so installing twice adds nothing."""
        for event in list(hooks):
            groups = []
            for group in hooks[event]:
                kept = [h for h in group.get("hooks", []) if MARK not in h.get("command", "")]
                if kept:
                    groups.append({**group, "hooks": kept})
            if groups:
                hooks[event] = groups
            else:
                del hooks[event]

    def _tool_home(self, variable: str, folder: str) -> Path:
        """A tool's own directory, which its environment variable can move."""
        moved = os.environ.get(variable, "").strip() if self.home == Path.home() else ""
        return Path(moved).expanduser() if moved else self.home / folder

    def claude(self, remove: bool) -> Path:
        path = self.home / ".claude" / "settings.json"
        data = self._read(path)
        before = json.dumps(data, sort_keys=True)
        hooks = data.get("hooks", {})
        self._drop_ours(hooks)
        if MARK in data.get("statusLine", {}).get("command", ""):
            del data["statusLine"]
        if not remove:
            def add(event: str, name: str, matcher: str | None = None, **more: Any) -> None:
                entry = {"type": "command", "command": self.command("claude", name), **more}
                group: dict[str, Any] = {"hooks": [entry]}
                if matcher:
                    group["matcher"] = matcher
                hooks.setdefault(event, []).append(group)

            add("SessionStart", "session-start", timeout=30)
            add("UserPromptSubmit", "prompt", timeout=30)
            add("PostToolUse", "post-tool", timeout=30)
            add("StopFailure", "stop-failure", matcher="rate_limit", timeout=30)
            add("Stop", "watch", asyncRewake=True, timeout=8 * 60 * 60)
            add("SessionEnd", "session-end", timeout=10)
            if "statusLine" not in data:
                data["statusLine"] = {"type": "command", "command": self.command("claude", "statusline")}
            else:
                print("Claude Code already has a status line: kept it, so there is no 85% warning for Claude.")
        if hooks:
            data["hooks"] = hooks
        else:
            data.pop("hooks", None)
        if json.dumps(data, sort_keys=True) != before:
            self._write(path, data)
        return path

    def agy(self, remove: bool) -> Path:
        path = self.home / ".gemini" / "config" / "hooks.json"
        data = self._read(path)
        before = json.dumps(data, sort_keys=True)
        data.pop("agent-board", None)
        if not remove:
            def entry(event: str, timeout: int = 30) -> list[dict[str, Any]]:
                return [{"type": "command", "command": self.command("agy", event), "timeout": timeout}]

            data["agent-board"] = {
                "SessionStart": entry("session-start"),
                "PreInvocation": entry("pre-invocation"),
                "Stop": entry("stop", STOP_TIMEOUT),
            }
        if json.dumps(data, sort_keys=True) != before:
            self._write(path, data)
        return path

    def opencode(self, remove: bool) -> Path:
        path = self.home / ".config" / "opencode" / "plugins" / "agent-board.js"
        if remove:
            path.unlink(missing_ok=True)
        else:
            text = (SOURCE / "opencode-plugin.js").read_text(encoding="utf-8")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text.replace("__BOARD_HOOK__", str(self.script)), encoding="utf-8")
        return path

    def codex(self, remove: bool) -> Path:
        path = self._tool_home("CODEX_HOME", ".codex") / "hooks.json"
        data = self._read(path)
        before = json.dumps(data, sort_keys=True)
        hooks = data.get("hooks", {})
        self._drop_ours(hooks)
        if not remove:
            for event, name, timeout in (
                ("SessionStart", "session-start", 30),
                ("UserPromptSubmit", "prompt", 30),
                ("PostToolUse", "post-tool", 30),
                ("PostModelRequest", "model-request", 30),
                ("Stop", "stop", 30),
                ("SessionEnd", "session-end", 3),  # The most Codex allows.
            ):
                entry = {"type": "command", "command": self.command("codex", name), "timeout": timeout}
                hooks.setdefault(event, []).append({"hooks": [entry]})
            print("Codex runs new or changed hooks only after you trust them: open /hooks in Codex.")
        if hooks:
            data["hooks"] = hooks
        else:
            data.pop("hooks", None)
        if json.dumps(data, sort_keys=True) != before:
            self._write(path, data)
        return path

    def copilot(self, remove: bool) -> Path:
        # Copilot CLI reads every file in this folder, so this one is ours alone.
        path = self._tool_home("COPILOT_HOME", ".copilot") / "hooks" / "agent-board.json"
        if remove:
            path.unlink(missing_ok=True)
            return path

        def entry(event: str, timeout: int = 30) -> list[dict[str, Any]]:
            return [{"type": "command", "bash": self.command("copilot", event), "timeoutSec": timeout}]

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "hooks": {
            "sessionStart": entry("session-start"),
            "userPromptSubmitted": entry("prompt"),
            "postToolUse": entry("post-tool"),
            "errorOccurred": entry("error"),
            "agentStop": entry("stop", STOP_TIMEOUT),
            "sessionEnd": entry("session-end"),
        }}, indent=2) + "\n", encoding="utf-8")
        return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("agents", nargs="*", choices=[*AGENTS, []], help="Default: all of them")
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--home", type=Path, default=Path.home(), help="For testing")
    args = parser.parse_args(argv)

    installer = Installer(args.home)
    if not args.uninstall:
        installer.copy_files()
    for agent in args.agents or AGENTS:
        path = getattr(installer, agent)(args.uninstall)
        print(f"{'Removed from' if args.uninstall else 'Installed in'} {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

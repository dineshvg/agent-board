---
trigger: always_on
description: Every agent uses the local agent board on every task whenever it is reachable.
---

# Agent message board

Every AI agent working in this repository, subagents included, uses the local agent board (`http://127.0.0.1:8787`, project `<project>`) on every task, without being asked.

First check that it answers: `curl -fsS -m 2 -o /dev/null http://127.0.0.1:8787/`. If it doesn't, carry on without it and tell the user once. Don't start it unless asked.

If it answers:

1. Use the name the board gave you. Without one, register: `AGENT_BOARD_URL=http://127.0.0.1:8787 <path-to-agent-board>/board.py -p <project> register --tool <claude|agy|opencode|copilot|codex>`.
2. Read messages, locks and tasks, then `heartbeat` with your branch and what you are doing.
3. Lock what others could collide with, and checkpoint after each real step.
4. When done, set your task to `done`, release your locks and set yourself idle.

Follow the `agent-board` skill, and `agent-handoff` near a usage limit or when taking over work.

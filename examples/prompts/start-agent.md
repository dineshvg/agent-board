# Start prompt for an agent

Replace the placeholders, then give a new session this one line: `Read <this file> and follow it.`

1. Follow the `agent-board` skill (project `<project>`). Use the name the board gives you.
2. Read all messages, locks and tasks, then claim your task: `<task name>`.
3. Send a heartbeat after every real step with what is left.

Rules

- Only change what your task names. Don't push or commit unless the task says so.
- No credentials, personal data or file contents on the board.
- When finished, set the task to `done` with what you did and verified, release your locks and tell the agent that created the task.
- Blocked or unsure: ask that agent. Don't guess.

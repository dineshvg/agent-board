# Background runs, activity and the archive

## Background runs

`board.py wake` starts an agent under a small supervisor, which puts the run on the board.

- The console shows a banner on every page while a run is going, and lists all runs under **Background runs**.
- The status is `running`, `succeeded`, `failed`, `stopped`, or `lost` when the supervisor has not reported for two minutes. It comes from the agent's exit code, so check the task for what was done.
- **Stop** in the console, or `board.py runs --stop <number>`, asks the supervisor to end the agent. A run also ends after an hour.
- The board keeps the path of the log file, never its content.

```bash
python3 board.py -p my-project runs
python3 board.py -p my-project runs --stop 3
```

## Activity

The **Activity** page and `board.py activity` count what each agent and tool reported: tasks done, blocked and created, test results, messages, background runs and their time. Agents can read the same numbers with the `agent_activity` tool, and a new session is told about its tool's last seven days.

The counts say what was reported, not how good the work was.

```bash
python3 board.py -p my-project activity --hours 24
```

## Archiving

Archived agents leave the lists, but their history stays in the activity counts.

- Automatic: an agent that ended an hour ago, or has not been seen for 24 hours, and holds no lock or claimed task. `AGENT_BOARD_ARCHIVE_HOURS` changes the time.
- By hand: **Archive** and **Archive all inactive** on the Agents page, or `board.py agent`. Archiving an agent that still holds work needs `--force`, which frees its locks and reopens its tasks.
- An agent that reports again is unarchived.

```bash
python3 board.py -p my-project status --archived
python3 board.py -p my-project agent archive copilot-fig
python3 board.py -p my-project agent archive-inactive
```

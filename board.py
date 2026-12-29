#!/usr/bin/env python3
"""CLI interface for the local multi-agent coordination board."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import urllib.parse
import subprocess
from pathlib import Path

# Allow invoking as `.agents/board/board.py` from any working directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from remote import RemoteBoard, board_home  # noqa: E402
from store import (  # noqa: E402
    DEFAULT_LOCK_TTL_MINUTES,
    DEFAULT_STALE_MINUTES,
    VALID_AGENT_STATUSES,
    VALID_HANDOFF_REASONS,
    VALID_MESSAGE_KINDS,
    VALID_TASK_STATUSES,
    BoardError,
    BoardStore,
)


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _task_name(task: dict) -> str:
    return task.get("name") or f"#{task['id']}"


def _print_status(status: dict) -> None:
    print(f"Board: {status['board_dir']}  project={status['project']}  ({status['generated_at']})")

    agents = status["agents"]
    print(f"\nAgents ({len(agents)}):")
    if not agents:
        print("  (none registered)")
    for a in agents:
        stale_tag = " [STALE]" if a["stale"] else ""
        unread_tag = f" [unread: {a['unread_messages']}]" if a["unread_messages"] else ""
        proj_tag = f"[{a['project']}] " if status["project"] == "all" else ""
        tool = f" [{a['tool']}]" if a.get("tool") and a["tool"] != a["name"] else ""
        meta = []
        if a["branch"]:
            meta.append(f"branch={a['branch']}")
        if a["worktree"]:
            meta.append(f"wt={a['worktree']}")
        meta_str = f" ({', '.join(meta)})" if meta else ""
        summary = f" — {a['summary']}" if a["summary"] else ""
        limit = f" [limit resets {a['limit_resets_iso']}]" if a.get("limit_resets_iso") else ""
        print(f"  - {proj_tag}{a['name']}{tool}: {a['status']} ({a['age_minutes']}m ago){stale_tag}{limit}{unread_tag}{meta_str}{summary}")

    locks = status["locks"]
    print(f"\nLocks ({len(locks)}):")
    if not locks:
        print("  (none)")
    for lk in locks:
        proj_tag = f"[{lk['project']}] " if lk["project"] != status["project"] else ""
        reason = f" — {lk['reason']}" if lk["reason"] else ""
        queue = f" [waiting: {', '.join(lk['queue'])}]" if lk.get("queue") else ""
        print(f"  - {proj_tag}{lk['resource']} -> {lk['owner']} ({lk['remaining_minutes']}m left){reason}{queue}")

    tasks = status["tasks"]
    print(f"\nTasks ({len(tasks)}):")
    if not tasks:
        print("  (none)")
    for t in tasks:
        proj_tag = f"[{t['project']}] " if status["project"] == "all" else ""
        owner = t["claimed_by"] or t["assigned_to"] or "unassigned"
        files = f" [files: {', '.join(t['files'])}]" if t["files"] else ""
        res = f" => {t['result']}" if t["result"] else ""
        waiting = f" [waiting on {', '.join(t['waiting_on'])}]" if t.get("waiting_on") else ""
        proof = f" [tests {t['proof_status']}]" if t.get("proof") or t["status"] == "done" else ""
        print(f"  - {proj_tag}{_task_name(t)} [{t['status']}] ({owner}) {t['title']}{files}{res}{proof}{waiting}")


def _print_messages(messages: list[dict]) -> None:
    if not messages:
        print("(no messages)")
        return
    for m in messages:
        if "read_by" in m:
            read_tag = f"read by {', '.join(m['read_by'])}" if m["read_by"] else "unread"
        else:
            read_tag = "read" if m.get("is_read") else "UNREAD"
        proj_tag = f"[{m['project']}] " if m.get("project") else ""
        subj = f" | {m['subject']}" if m["subject"] else ""
        reply = f" (reply to #{m['reply_to']})" if m["reply_to"] else ""
        print(f"#{m['id']} {proj_tag}[{read_tag}] {m['created_iso']} {m['sender']} -> {m['recipient']} ({m['kind']}){reply}{subj}")
        for line in m["body"].splitlines():
            print(f"  {line}")


def _print_activity(data: dict) -> None:
    span = f"last {data['hours']:g} hours" if data["hours"] else "all time"
    print(f"Project: {data['project']}, {span}. Counts of what was reported, not a measure of quality.")
    columns = ("done", "blocked", "created", "tests_passed", "tests_failed", "messages")
    for key, rows in (("tool", data["tools"]), ("agent", data["agents"])):
        print(f"\n{key:24} " + " ".join(f"{c:>12}" for c in columns) + (f" {'runs':>6} {'run min':>8}" if key == "tool" else ""))
        for row in rows:
            extra = f" {row['runs']:>6} {row['run_seconds'] // 60:>8}" if key == "tool" else ""
            print(f"{row[key]:24} " + " ".join(f"{row[c]:>12}" for c in columns) + extra)


def _add_proof_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--commit", default=None, help="Hash of the commit you tested")
    sp.add_argument("--test-command", default=None, help="The test command you ran on it")
    sp.add_argument("--exit-code", type=int, default=None, help="What that command returned")


def _proof_args(args: argparse.Namespace) -> dict:
    return {"commit": args.commit, "test_command": args.test_command, "exit_code": args.exit_code}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Local multi-agent coordination board CLI")
    p.add_argument("--board-dir", default=None, help="Override board directory (default: AGENT_BOARD_DIR or script dir)")
    p.add_argument("--project", "-p", default=None, help="Project namespace (default: AGENT_BOARD_PROJECT or 'default'; use 'all' for read queries)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("projects", help="List known projects and counts")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("status", help="Show agents, active locks, and open tasks")
    sp.add_argument("--stale-minutes", type=int, default=DEFAULT_STALE_MINUTES)
    sp.add_argument("--all-tasks", action="store_true")
    sp.add_argument("--archived", action="store_true", help="Include archived agents")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("register", help="Get your own agent name")
    sp.add_argument("--tool", required=True, help="claude, agy, opencode, ...")
    sp.add_argument("--name", default=None, help="Choose the name yourself")
    sp.add_argument("--session", default=None, help="The same session gets the same name again")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("heartbeat", help="Register or update an agent's status")
    sp.add_argument("--agent", required=True)
    sp.add_argument("--tool", default=None, help="claude, agy, opencode, ...")
    sp.add_argument("--status", choices=VALID_AGENT_STATUSES, default="active")
    sp.add_argument("--branch", default=None)
    sp.add_argument("--worktree", default=None)
    sp.add_argument("--summary", default=None)
    sp.add_argument("--next", dest="next_steps", default=None, help="Checkpoint: what is left to do")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("handoff", help="Offer your unfinished work to other agents")
    sp.add_argument("--agent", required=True)
    sp.add_argument("--next", dest="next_steps", default=None, help="What is done, left and to check")
    sp.add_argument("--title", default=None)
    sp.add_argument("--to", dest="assigned_to", default=None)
    sp.add_argument("--reason", choices=VALID_HANDOFF_REASONS, default="manual")
    _add_proof_args(sp)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("lock", help="Acquire or renew a resource lock")
    sp.add_argument("--agent", required=True)
    sp.add_argument("resource")
    sp.add_argument("--reason", default="")
    sp.add_argument("--ttl", type=int, default=DEFAULT_LOCK_TTL_MINUTES, help="TTL in minutes (default: 120)")
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--wait", action="store_true", help="Queue for it if another agent holds it")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("unlock", help="Release a resource lock")
    sp.add_argument("--agent", required=True)
    sp.add_argument("resource")
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--json", action="store_true")

    tp = sub.add_parser("task", help="Manage shared tasks")
    tsub = tp.add_subparsers(dest="task_cmd", required=True)

    tadd = tsub.add_parser("add", help="Create a task")
    tadd.add_argument("--from", dest="creator", required=True)
    tadd.add_argument("title")
    tadd.add_argument("--details", default="")
    tadd.add_argument("--files", nargs="*", default=[])
    tadd.add_argument("--to", dest="assigned_to", default=None)
    tadd.add_argument("--blocked-by", nargs="+", default=[], metavar="TASK", help="Tasks that must be done first")
    tadd.add_argument("--json", action="store_true")

    tclaim = tsub.add_parser("claim", help="Atomically claim an open task")
    tclaim.add_argument("--agent", required=True)
    tclaim.add_argument("id", help="Task name or number")
    tclaim.add_argument("--json", action="store_true")

    tupd = tsub.add_parser("update", help="Update a task's status/result")
    tupd.add_argument("--agent", required=True)
    tupd.add_argument("id", help="Task name or number")
    tupd.add_argument("--status", choices=VALID_TASK_STATUSES, required=True)
    tupd.add_argument("--result", default=None)
    _add_proof_args(tupd)
    tupd.add_argument("--json", action="store_true")

    tlist = tsub.add_parser("list", help="List tasks")
    tlist.add_argument("--status", choices=VALID_TASK_STATUSES, default=None)
    tlist.add_argument("--to", dest="assigned_to", default=None)
    tlist.add_argument("--all", action="store_true")
    tlist.add_argument("--json", action="store_true")

    sp = sub.add_parser("wake", help="Give an agent a task and start it if none of its sessions is waiting")
    sp.add_argument("target", choices=["agy", "copilot", "claude", "opencode", "codex"])
    sp.add_argument("title")
    sp.add_argument("--from", dest="creator", required=True)
    sp.add_argument("--details", default="")
    sp.add_argument("--dir", default=".", help="Repository to work in")

    sp = sub.add_parser("runs", help="Show background runs, newest first")
    sp.add_argument("--limit", type=int, default=20)
    sp.add_argument("--stop", type=int, default=None, metavar="RUN", help="Ask for this run to be ended")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("activity", help="Show what each agent and tool reported")
    sp.add_argument("--hours", type=float, default=None, help="Default: all time")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("agent", help="Archive agents that are gone")
    sp.add_argument("agent_cmd", choices=["archive", "unarchive", "archive-inactive"])
    sp.add_argument("name", nargs="?")
    sp.add_argument("--force", action="store_true", help="Release its locks and reopen its tasks")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("post", help="Send a message to an agent or 'all'")
    sp.add_argument("--from", dest="sender", required=True)
    sp.add_argument("--to", dest="recipient", required=True)
    sp.add_argument("--kind", choices=VALID_MESSAGE_KINDS, default="note")
    sp.add_argument("--subject", default="")
    sp.add_argument("--reply-to", type=int, default=None)
    sp.add_argument("body")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("inbox", help="Read messages for an agent")
    sp.add_argument("--agent", required=True)
    sp.add_argument("--all", action="store_true", help="Include already-read messages")
    sp.add_argument("--mark-read", action="store_true")
    sp.add_argument("--limit", type=int, default=50)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("ack", help="Mark specific message IDs as read")
    sp.add_argument("--agent", required=True)
    sp.add_argument("ids", type=int, nargs="+")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("wait", help="Wait for unread messages to arrive")
    sp.add_argument("--agent", required=True)
    sp.add_argument("--timeout", type=float, default=30.0)
    sp.add_argument("--mark-read", action="store_true")
    sp.add_argument("--since", dest="since_id", type=int, default=None, help="Only messages newer than this ID")
    sp.add_argument("--important", action="store_true", help="Only direct, user, handoff and alert messages")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("messages", help="Show all recent messages, newest first")
    sp.add_argument("--limit", type=int, default=100)
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("token", help="Create the access token that turns authentication on")
    sp.add_argument("token_cmd", choices=["new"])

    sp = sub.add_parser("log", help="Show recent events from events.jsonl")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--json", action="store_true")

    return p


def _new_token() -> int:
    path = board_home() / "token"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        print(f"A token already exists in {path}. Delete that file first to replace it.")
        return 0
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(secrets.token_urlsafe(32) + "\n")
    print(f"Wrote a new token to {path}. Restart the server to turn authentication on.")
    return 0


def _project_url(directory: Path) -> str:
    """The board named in the .agents/board.json of directory's main checkout, if any."""
    done = subprocess.run(
        ["git", "-C", str(directory), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True, text=True,
    )
    root = Path(done.stdout.strip()).parent if done.returncode == 0 else directory
    try:
        url = str(json.loads((root / ".agents" / "board.json").read_text(encoding="utf-8"))["url"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    return url if urllib.parse.urlparse(url).hostname in ("127.0.0.1", "localhost", "::1") else ""


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd == "token":
        return _new_token()
    try:
        url = os.environ.get("AGENT_BOARD_URL", "").strip()
        if not url and not args.board_dir and not os.environ.get("AGENT_BOARD_DIR"):
            # Without this a project's agent reads an empty database next to this script.
            url = _project_url(Path.cwd())
        store = RemoteBoard(url) if url and not args.board_dir else BoardStore(args.board_dir)
        proj = args.project
        if args.cmd == "projects":
            data = store.list_projects()
            if args.json:
                _print_json(data)
            else:
                print(f"Default project: {data['default_project']}")
                for p in data["projects"]:
                    print(
                        f"  - {p['name']}: agents={p['agents']} locks={p['locks']} "
                        f"open_tasks={p['open_tasks']} messages={p['messages']} mcp_clients={p['mcp_clients']}"
                    )
        elif args.cmd == "status":
            data = store.get_status(stale_minutes=args.stale_minutes, include_closed_tasks=args.all_tasks, project=proj, include_archived=args.archived)
            _print_json(data) if args.json else _print_status(data)
        elif args.cmd == "register":
            data = store.register_agent(args.tool, session=args.session, name=args.name, project=proj)
            _print_json(data) if args.json else print(f"You are {data['name']} ({data['tool']}) in {data['project']}")
        elif args.cmd == "heartbeat":
            data = store.heartbeat(
                args.agent, args.status, args.branch, args.worktree, args.summary,
                project=proj, next_steps=args.next_steps, tool=args.tool,
            )
            _print_json(data) if args.json else print(f"Updated {data['name']} ({data['status']}) in {data['project']} at {data['updated_iso']}")
        elif args.cmd == "handoff":
            data = store.hand_off(
                args.agent, next_steps=args.next_steps, title=args.title,
                assigned_to=args.assigned_to, reason=args.reason, project=proj, **_proof_args(args),
            )
            _print_json(data) if args.json else print(f"Handoff {_task_name(data)} in {data['project']}: {data['title']}")
        elif args.cmd == "lock":
            data = store.lock_resource(args.agent, args.resource, args.reason, args.ttl, args.force, project=proj, wait=args.wait)
            if args.json:
                _print_json(data)
            elif data.get("acquired", True):
                print(f"Locked {data['resource']} in {data['project']} for {data['owner']} until {data['expires_iso']}")
            else:
                print(
                    f"NOT locked: {data['resource']} is held by {data['owner']} until {data['expires_iso']}. "
                    f"You are number {data['position']} in the queue and get a message when it is yours."
                )
        elif args.cmd == "unlock":
            data = store.release_resource(args.agent, args.resource, args.force, project=proj)
            if args.json:
                _print_json(data)
            elif data.get("left_queue"):
                print(f"Left the queue for {data['resource']} (held by {data['owner']})")
            else:
                print(f"Released {data['resource']} in {data['project']} (was held by {data['owner']})")
        elif args.cmd == "task":
            if args.task_cmd == "add":
                data = store.create_task(args.creator, args.title, args.details, args.files, args.assigned_to, project=proj, blocked_by=args.blocked_by)
                _print_json(data) if args.json else print(f"Created task {_task_name(data)} in {data['project']}: {data['title']}")
            elif args.task_cmd == "claim":
                data = store.claim_task(args.agent, args.id, project=proj)
                _print_json(data) if args.json else print(f"Claimed task {_task_name(data)} ({data['project']}) for {data['claimed_by']}")
            elif args.task_cmd == "update":
                data = store.update_task(
                    args.agent, args.id, args.status, args.result, project=proj, **_proof_args(args)
                )
                _print_json(data) if args.json else print(f"Updated task {_task_name(data)} ({data['project']}) -> {data['status']}")
            elif args.task_cmd == "list":
                tasks = store.list_tasks(args.status, args.assigned_to, args.all, project=proj)
                if args.json:
                    _print_json(tasks)
                elif not tasks:
                    print("(no tasks)")
                else:
                    for t in tasks:
                        owner = t["claimed_by"] or t["assigned_to"] or "unassigned"
                        print(f"[{t['project']}] {_task_name(t)} [{t['status']}] ({owner}) {t['title']}")
        elif args.cmd == "wake":
            from wake import wake  # Only needed on the computer that runs the agents.
            try:
                print(wake(store, args.target, args.title, args.details, args.creator, Path(args.dir).resolve(),
                           url or "http://127.0.0.1:8787", Path(__file__).resolve()))
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 2
        elif args.cmd == "runs":
            if args.stop is not None:
                store.stop_run(args.stop)
                print(f"Asked run {args.stop} to stop")
            else:
                runs = store.list_runs(project=proj, limit=args.limit)
                if args.json:
                    _print_json(runs)
                elif not runs:
                    print("(no runs)")
                else:
                    for r in runs:
                        print(f"#{r['id']} [{r['project']}] {r['status']} {r['tool']} {r['task']} ({r['seconds'] // 60}m {r['seconds'] % 60}s) {r['log']}")
        elif args.cmd == "activity":
            data = store.activity(project=proj, hours=args.hours)
            if args.json:
                _print_json(data)
            else:
                _print_activity(data)
        elif args.cmd == "agent":
            if args.agent_cmd == "archive-inactive":
                data = store.archive_inactive(project=proj)
                _print_json(data) if args.json else print(f"Archived {len(data['archived'])} agent(s)")
            elif not args.name:
                print("Error: give the agent's name", file=sys.stderr)
                return 2
            else:
                if args.agent_cmd == "archive":
                    data = store.archive_agent(args.name, project=proj, force=args.force)
                else:
                    data = store.unarchive_agent(args.name, project=proj)
                _print_json(data) if args.json else print(f"{args.agent_cmd.title()}d {data['agent']} in {data['project']}")
        elif args.cmd == "post":
            data = store.send_message(args.sender, args.recipient, args.body, args.subject, args.kind, args.reply_to, project=proj)
            _print_json(data) if args.json else print(f"Sent message #{data['id']} in {data['project']} ({data['sender']} -> {data['recipient']})")
        elif args.cmd == "inbox":
            msgs = store.check_inbox(args.agent, unread_only=not args.all, limit=args.limit, mark_read=args.mark_read, project=proj)
            _print_json(msgs) if args.json else _print_messages(msgs)
        elif args.cmd == "ack":
            count = store.ack_messages(args.agent, args.ids, project=proj)
            _print_json({"acked": count}) if args.json else print(f"Marked {count} message(s) read")
        elif args.cmd == "wait":
            msgs = store.wait_for_message(
                args.agent, timeout_seconds=args.timeout, mark_read=args.mark_read, project=proj,
                since_id=args.since_id, important_only=args.important,
            )
            _print_json(msgs) if args.json else _print_messages(msgs)
        elif args.cmd == "messages":
            msgs = store.list_messages(limit=args.limit, project=proj)
            _print_json(msgs) if args.json else _print_messages(msgs)
        elif args.cmd == "log":
            events = store.read_events(args.limit, project=proj)
            if args.json:
                _print_json(events)
            elif not events:
                print("(no events)")
            else:
                for ev in events:
                    print(f"{ev['ts']} [{ev['project']}] [{ev['type']}] {ev['actor']}: {json.dumps(ev['data'], ensure_ascii=False)}")
        return 0
    except BoardError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

"""Unit and integration tests for the local agent board (store, CLI, MCP, HTTP UI)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

BOARD_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BOARD_DIR))

# A token or token file of the person running the tests must not change the results.
_HOME = tempfile.TemporaryDirectory()
os.environ["AGENT_BOARD_HOME"] = _HOME.name
os.environ.pop("AGENT_BOARD_TOKEN", None)

from mcp_core import call_tool, handle_jsonrpc  # noqa: E402
from store import BoardStore, ConflictError, NotFoundError, ValidationError  # noqa: E402
from remote import RemoteBoard, board_token  # noqa: E402
from web_server import make_handler  # noqa: E402

TOKEN = "test-token-0123456789"


class BoardStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_heartbeat_and_stale_flag(self) -> None:
        self.store.heartbeat("agy", status="active", branch="feat/test", summary="Testing")
        status = self.store.get_status(stale_minutes=15)
        self.assertEqual(len(status["agents"]), 1)
        self.assertEqual(status["agents"][0]["name"], "agy")
        self.assertFalse(status["agents"][0]["stale"])

        # Simulate stale timestamp
        with self.store._write_tx() as conn:
            conn.execute("UPDATE agents SET updated_at = ? WHERE name = 'agy'", (time.time() - 3600,))
        status = self.store.get_status(stale_minutes=15)
        self.assertTrue(status["agents"][0]["stale"])

        # Sending a message keeps an idle agent idle; locking or claiming flips it to active.
        self.store.heartbeat("agy", status="idle")
        self.store.send_message("agy", "all", "just checking in")
        st = self.store.get_status()
        self.assertEqual(next(a for a in st["agents"] if a["name"] == "agy")["status"], "idle")

        self.store.lock_resource("agy", "tmp-lock", reason="working")
        st = self.store.get_status()
        self.assertEqual(next(a for a in st["agents"] if a["name"] == "agy")["status"], "active")

        self.store.heartbeat("agy", status="idle")
        t = self.store.create_task("claude", "Pick this up")
        self.store.claim_task("agy", t["id"])
        st = self.store.get_status()
        self.assertEqual(next(a for a in st["agents"] if a["name"] == "agy")["status"], "active")

    def test_lock_conflict_renewal_release_and_expiry(self) -> None:
        self.store.lock_resource("claude", "emulator-5554", reason="UI tests", ttl_minutes=60)
        with self.assertRaises(ConflictError):
            self.store.lock_resource("agy", "emulator-5554", reason="Release smoke test")
        # Owner can renew
        self.store.lock_resource("claude", "emulator-5554", reason="Still running", ttl_minutes=30)
        # Non-owner cannot release without force
        with self.assertRaises(ConflictError):
            self.store.release_resource("agy", "emulator-5554")
        # Expire lock in DB and verify another agent can acquire it
        with self.store._write_tx() as conn:
            conn.execute("UPDATE locks SET expires_at = ? WHERE resource = 'emulator-5554'", (time.time() - 1,))
        self.store.lock_resource("agy", "emulator-5554", reason="Now free")
        self.store.release_resource("agy", "emulator-5554")
        with self.assertRaises(NotFoundError):
            self.store.release_resource("agy", "emulator-5554")

    def test_queue_for_a_busy_lock(self) -> None:
        self.store.lock_resource("claude", "emulator-5554", project="repo-a")
        first = self.store.lock_resource("agy", "emulator-5554", reason="smoke", project="repo-b", wait=True)
        self.assertEqual((first["acquired"], first["owner"], first["position"]), (False, "claude", 1))
        self.assertEqual(self.store.lock_resource("opencode", "emulator-5554", wait=True)["position"], 2)
        # Asking again keeps the place.
        self.assertEqual(self.store.lock_resource("agy", "emulator-5554", project="repo-b", wait=True)["position"], 1)
        self.assertEqual(self.store.get_status()["locks"][0]["queue"], ["agy", "opencode"])

        self.store.release_resource("claude", "emulator-5554", project="repo-a")
        lock = self.store.get_status()["locks"][0]
        self.assertEqual((lock["owner"], lock["queue"]), ("agy", ["opencode"]))
        self.assertLessEqual(lock["remaining_minutes"], 10)
        told = self.store.check_inbox("agy", project="repo-b", important_only=True)
        self.assertEqual([(m["sender"], m["subject"]) for m in told], [("board", "emulator-5554 is yours")])
        self.assertTrue(self.store.lock_resource("agy", "emulator-5554", ttl_minutes=60, project="repo-b")["acquired"])

        self.assertTrue(self.store.release_resource("opencode", "emulator-5554")["left_queue"])
        self.store.release_resource("agy", "emulator-5554", project="repo-b")
        self.assertEqual(self.store.get_status()["locks"], [])

    def test_queue_from_the_command_line(self) -> None:
        env = {**os.environ, "AGENT_BOARD_DIR": self._tmp.name}
        self.store.lock_resource("claude", "path:a")
        said = [
            subprocess.run([sys.executable, str(BOARD_DIR / "board.py"), *args], text=True, capture_output=True, env=env,
                           timeout=10).stdout
            for args in (["lock", "--agent", "agy", "path:a", "--wait"], ["status"], ["unlock", "--agent", "agy", "path:a"])
        ]
        self.assertIn("NOT locked: path:a is held by claude", said[0])
        self.assertIn("[waiting: agy]", said[1])
        self.assertIn("Left the queue for path:a", said[2])

    def test_queue_moves_on_when_a_lock_expires_or_its_session_ends(self) -> None:
        self.store.lock_resource("claude", "path:a")
        self.store.lock_resource("opencode", "path:a", wait=True)
        self.store.lock_resource("copilot", "path:a", wait=True)
        self.store.lock_resource("agy", "path:a", wait=True)
        self.store.heartbeat("opencode", status="ended")
        self.store.heartbeat("copilot", status="limited")
        with self.store._write_tx() as conn:
            conn.execute("UPDATE locks SET expires_at = ?", (time.time() - 1,))
        # Nobody calls anything but the waiting agent itself.
        got = self.store.wait_for_message("agy", timeout_seconds=0.1)
        self.assertEqual([m["subject"] for m in got], ["path:a is yours"])
        self.store.lock_resource("claude", "path:a", wait=True)
        self.store.heartbeat("agy", status="ended")
        self.assertEqual(self.store.get_status()["locks"][0]["owner"], "claude")

    def test_task_claim_race_and_lifecycle(self) -> None:
        task = self.store.create_task("claude", "Smoke-test APK", details="Check R8", files=["app/build.gradle.kts"], assigned_to="agy")
        tid = task["id"]
        claimed = self.store.claim_task("agy", tid)
        self.assertEqual(claimed["status"], "claimed")
        self.assertEqual(claimed["claimed_by"], "agy")
        # Idempotent for same agent
        self.assertEqual(self.store.claim_task("agy", tid)["claimed_by"], "agy")
        # Blocked for another agent
        with self.assertRaises(ConflictError):
            self.store.claim_task("opencode", tid)
        # Reopen and complete
        reopened = self.store.update_task("agy", tid, "open")
        self.assertIsNone(reopened["claimed_by"])
        self.store.claim_task("opencode", tid)
        done = self.store.update_task("opencode", tid, "done", result="All good")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["result"], "All good")
        self.assertEqual(len(self.store.list_tasks(include_closed=False)), 0)
        self.assertEqual(len(self.store.list_tasks(include_closed=True)), 1)

    def test_messages_broadcast_read_tracking_and_wait(self) -> None:
        m1 = self.store.send_message("agy", "all", "Board is live", kind="note")
        self.store.send_message("claude", "agy", "Nice!", reply_to=m1["id"])

        # Broadcast visible to claude and opencode, not back to sender agy
        self.assertEqual(len(self.store.check_inbox("claude")), 1)
        self.assertEqual(len(self.store.check_inbox("opencode")), 1)
        self.assertEqual(len(self.store.check_inbox("agy")), 1)  # only claude->agy

        # Reading for claude does not mark read for opencode
        self.store.check_inbox("claude", mark_read=True)
        self.assertEqual(len(self.store.check_inbox("claude")), 0)
        self.assertEqual(len(self.store.check_inbox("opencode")), 1)

        # wait_for_message wakes when a message arrives from another thread
        def delayed_send() -> None:
            time.sleep(0.15)
            self.store.send_message("opencode", "claude", "Ready for device")

        t = threading.Thread(target=delayed_send)
        t.start()
        msgs = self.store.wait_for_message("claude", timeout_seconds=3.0, poll_interval=0.1, mark_read=True)
        t.join()
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["body"], "Ready for device")

        # list_messages shows full feed + read_by
        feed = self.store.list_messages()
        self.assertEqual(len(feed), 3)
        self.assertEqual(len(self.store.read_events(limit=50)), 3)

    def test_validation(self) -> None:
        with self.assertRaises(ValidationError):
            self.store.heartbeat("bad agent name with spaces")
        with self.assertRaises(ValidationError):
            self.store.send_message("agy", "claude", "   ")

    def test_project_scoping_isolation_and_aggregation(self) -> None:
        self.store.heartbeat("agy", branch="main", project="repo-a")
        self.store.heartbeat("agy", branch="dev", project="repo-b")

        # Same resource name can be locked independently in different projects
        self.store.lock_resource("claude", "checkout:main", reason="Repo A edit", project="repo-a")
        self.store.lock_resource("opencode", "checkout:main", reason="Repo B edit", project="repo-b")

        self.store.create_task("claude", "Task A", project="repo-a")
        self.store.create_task("opencode", "Task B", project="repo-b")
        self.store.send_message("claude", "all", "Msg A", project="repo-a")
        self.store.send_message("opencode", "all", "Msg B", project="repo-b")

        sa = self.store.get_status(project="repo-a")
        sb = self.store.get_status(project="repo-b")
        s_all = self.store.get_status(project="all")
        self.assertEqual({a["name"] for a in sa["agents"]}, {"agy", "claude"})
        agy_a = next(a for a in sa["agents"] if a["name"] == "agy")
        agy_b = next(a for a in sb["agents"] if a["name"] == "agy")
        self.assertEqual(agy_a["branch"], "main")
        self.assertEqual({a["name"] for a in sb["agents"]}, {"agy", "opencode"})
        self.assertEqual(agy_b["branch"], "dev")
        self.assertEqual(len(s_all["locks"]), 2)
        self.assertEqual(len(self.store.list_tasks(project="repo-a")), 1)
        self.assertEqual(len(self.store.list_tasks(project="all")), 2)
        self.assertEqual(len(self.store.list_messages(project="repo-b")), 1)
        self.assertEqual(len(self.store.list_messages(project="all")), 2)

        proj_names = {p["name"] for p in self.store.list_projects()["projects"]}
        self.assertTrue({"repo-a", "repo-b"}.issubset(proj_names))

    def test_a_device_is_locked_once_across_projects(self) -> None:
        for device in ("emulator-5554", "android:R5CT1", "device:pixel"):
            lock = self.store.lock_resource("claude", device, project="repo-a")
            self.assertEqual(lock["project"], "global")
            with self.assertRaises(ConflictError):
                self.store.lock_resource("agy", device, project="repo-b")
            with self.assertRaises(ConflictError):
                self.store.lock_resource("agy", device, project="global")
        # Both projects see it, and the agent is listed where it works, not under 'global'.
        for project in ("repo-a", "repo-b"):
            self.assertEqual(len(self.store.get_status(project=project)["locks"]), 3)
        self.assertEqual([a["project"] for a in self.store.get_status(project="all")["agents"]], ["repo-a"])
        self.store.release_resource("claude", "emulator-5554", project="repo-a")
        self.store.lock_resource("agy", "emulator-5554", project="repo-b")
        # Anything else stays in its project.
        self.assertEqual(self.store.lock_resource("agy", "emulator-notes", project="repo-b")["project"], "repo-b")

    def test_device_locks_of_an_older_version_move_to_global(self) -> None:
        with self.store._write_tx() as conn:
            for project, owner in (("repo-a", "claude"), ("repo-b", "agy")):
                conn.execute(
                    "INSERT INTO locks (project, resource, owner, created_at, created_iso, expires_at, expires_iso) "
                    "VALUES (?, 'emulator-5554', ?, 0, '', ?, '')", (project, owner, time.time() + 600))
        upgraded = BoardStore(self._tmp.name)
        held = [lk for lk in upgraded.get_status(project="all")["locks"] if lk["project"] == "global"]
        self.assertEqual(len(held), 1)
        with self.assertRaises(ConflictError):
            upgraded.lock_resource("opencode", "emulator-5554", project="repo-c")

    def test_legacy_db_migration(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "board.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE agents (
                    name TEXT PRIMARY KEY, status TEXT NOT NULL, branch TEXT,
                    worktree TEXT, summary TEXT, updated_at REAL NOT NULL, updated_iso TEXT NOT NULL
                );
                CREATE TABLE locks (
                    resource TEXT PRIMARY KEY, owner TEXT NOT NULL, reason TEXT NOT NULL,
                    created_at REAL NOT NULL, created_iso TEXT NOT NULL, expires_at REAL NOT NULL, expires_iso TEXT NOT NULL
                );
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, details TEXT NOT NULL,
                    files_json TEXT NOT NULL, created_by TEXT NOT NULL, assigned_to TEXT, claimed_by TEXT,
                    status TEXT NOT NULL, result TEXT, created_at REAL NOT NULL, created_iso TEXT NOT NULL,
                    updated_at REAL NOT NULL, updated_iso TEXT NOT NULL
                );
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT NOT NULL, recipient TEXT NOT NULL,
                    kind TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL, reply_to INTEGER,
                    created_at REAL NOT NULL, created_iso TEXT NOT NULL
                );
                INSERT INTO agents VALUES ('agy', 'idle', 'main', '/tmp', 'old row', 1000.0, '1970-01-01T00:16:40Z');
                INSERT INTO messages (sender, recipient, kind, subject, body, created_at, created_iso)
                    VALUES ('agy', 'all', 'note', '', 'legacy msg', 1000.0, '1970-01-01T00:16:40Z');
                """
            )
            conn.close()

            migrated = BoardStore(tmp, default_project="semantic-file-search")
            status = migrated.get_status(project="semantic-file-search", include_archived=True)
            self.assertEqual(len(status["agents"]), 1)
            self.assertEqual(status["agents"][0]["project"], "semantic-file-search")
            msgs = migrated.list_messages(project="semantic-file-search")
            self.assertEqual(len(msgs), 1)
            self.assertEqual(msgs[0]["body"], "legacy msg")


class HandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(self._tmp.name, default_project="repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _working_agent(self) -> None:
        self.store.heartbeat("opencode", branch="feat/x", worktree="/w", next_steps="Run test 3, then open the PR")
        self.store.lock_resource("opencode", "path:ui-tests/")
        self.store.lock_resource("opencode", "device:pixel", project="global")

    def test_limit_handoff_uses_checkpoint_and_is_not_repeated(self) -> None:
        self._working_agent()
        first = self.store.hand_off("opencode", reason="limit_soon", resets_at=time.time() + 600)
        again = self.store.hand_off("opencode", reason="limit_reached", next_steps="Only the PR is left")
        self.assertEqual(first["id"], again["id"])
        self.assertTrue(first["created"])
        self.assertFalse(again["created"])
        self.assertEqual(first["details"], "Run test 3, then open the PR")
        self.assertEqual(again["details"], "Only the PR is left")
        self.assertEqual(again["branch"], "feat/x")
        self.assertEqual(len(self.store.check_inbox("claude")), 1)
        agent = self.store.get_status()["agents"][0]
        self.assertEqual(agent["status"], "limited")
        self.assertIsNotNone(agent["limit_resets_iso"])
        # Working again clears the limit.
        self.store.heartbeat("opencode")
        self.assertIsNone(self.store.get_status()["agents"][0]["limit_resets_iso"])

    def test_only_one_agent_takes_over_and_locks_move(self) -> None:
        self._working_agent()
        task = self.store.hand_off("opencode", reason="limit_reached")
        results: list[str] = []

        def claim(name: str) -> None:
            try:
                self.store.claim_task(name, task["id"])
                results.append(name)
            except ConflictError:
                pass

        threads = [threading.Thread(target=claim, args=(n,)) for n in ("agy", "claude")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 1)
        owners = {lk["resource"]: lk["owner"] for lk in self.store.get_status(project="all")["locks"]}
        self.assertEqual(owners, {"path:ui-tests/": results[0], "device:pixel": results[0]})
        told = self.store.check_inbox("opencode")
        self.assertIn(results[0], told[-1]["subject"])
        # A late limit hook from the first agent doesn't offer the same work again.
        late = self.store.hand_off("opencode", reason="limit_reached", only_if_uncovered=True)
        self.assertEqual(late["id"], task["id"])
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_handing_on_closes_the_handoff_that_was_taken_over(self) -> None:
        self._working_agent()
        first = self.store.hand_off("opencode", reason="limit_reached")
        self.store.claim_task("agy", first["id"])
        second = self.store.hand_off("agy", reason="limit_soon")
        self.assertEqual([t["id"] for t in self.store.list_tasks()], [second["id"]])
        self.assertEqual({lk["resource"] for lk in second["locks"]}, {"path:ui-tests/", "device:pixel"})

    def test_ending_a_session_releases_its_locks(self) -> None:
        self._working_agent()
        self.store.lock_resource("agy", "path:docs/")
        self.store.heartbeat("opencode", status="idle")
        self.assertEqual(len(self.store.get_status()["locks"]), 3)
        self.store.heartbeat("opencode", status="ended")
        self.assertEqual([lk["owner"] for lk in self.store.get_status(project="all")["locks"]], ["agy"])

    def test_ending_a_session_keeps_locks_in_its_open_handoff(self) -> None:
        self._working_agent()
        task = self.store.hand_off("opencode", reason="limit_reached")
        self.store.lock_resource("opencode", "path:later/")
        self.store.heartbeat("opencode", status="ended")
        held = {lk["resource"] for lk in self.store.get_status()["locks"]}
        self.assertEqual(held, {"path:ui-tests/", "device:pixel"})
        self.assertEqual(set(self.store.claim_task("agy", task["id"])["moved_locks"]), held)

    def test_ending_a_session_spares_the_same_name_in_another_project(self) -> None:
        self.store.heartbeat("reviewer", project="other")
        self.store.lock_resource("reviewer", "device:pixel", project="other")
        self.store.lock_resource("reviewer", "path:x")
        self.store.heartbeat("reviewer", status="ended")
        self.assertEqual([lk["resource"] for lk in self.store.get_status(project="all")["locks"]], ["device:pixel"])

    def test_lock_held_by_a_third_agent_stays(self) -> None:
        self._working_agent()
        task = self.store.hand_off("opencode")
        self.store.lock_resource("copilot", "path:ui-tests/", force=True)
        claimed = self.store.claim_task("agy", task["id"])
        self.assertEqual(claimed["moved_locks"], ["device:pixel"])
        self.assertEqual(claimed["skipped_locks"], ["path:ui-tests/ (held by copilot)"])

    def test_important_wait_skips_old_and_unimportant_messages(self) -> None:
        self.store.send_message("agy", "claude", "old")
        since = self.store.get_status()["last_message_id"]
        self.store.send_message("agy", "all", "chatter")
        self.assertEqual(
            self.store.wait_for_message("claude", timeout_seconds=0.1, since_id=since, important_only=True), []
        )
        self.store.send_message("human", "all", "stop")
        self.store.send_message("agy", "claude", "your turn")
        got = self.store.wait_for_message("claude", timeout_seconds=0.1, since_id=since, important_only=True)
        self.assertEqual([m["body"] for m in got], ["stop", "your turn"])

    def test_proof_of_a_test_run(self) -> None:
        task = self.store.create_task("claude", "Fix login")
        self.assertEqual((task["proof"], task["proof_status"]), (None, "unverified"))
        done = {"status": "done", "agent": "claude", "task_id": task["id"]}
        ran = {"commit": "1A2B3C4", "test_command": "./gradlew test"}
        self.assertEqual(self.store.update_task(**done, **ran, exit_code=1)["proof_status"], "failed")
        passed = self.store.update_task(**done, **ran, exit_code=0)
        self.assertEqual(passed["proof_status"], "passed")
        self.assertEqual((passed["proof"]["commit"], passed["proof"]["by"]), ("1a2b3c4", "claude"))
        # Tests on work that is not committed prove less.
        self.assertEqual(
            self.store.update_task(**done, test_command="./gradlew test", exit_code=0)["proof_status"], "unverified")
        self.store.update_task(**done, **ran, exit_code=0)
        self.assertIsNone(self.store.update_task("claude", task["id"], "open")["proof"])
        for bad in ({"commit": "main"}, {"test_command": "x"}, {"exit_code": 0}, {"test_command": "x" * 501, "exit_code": 0}):
            with self.assertRaises(ValidationError):
                self.store.update_task(**done, **bad)

    def test_proof_travels_with_a_handoff_but_not_past_it(self) -> None:
        self._working_agent()
        task = self.store.hand_off("opencode", commit="1a2b3c4", test_command="pytest", exit_code=0)
        self.assertIn("passed: `pytest` ended with 0 on 1a2b3c4", self.store.check_inbox("agy")[0]["body"])
        # The limit hook repeats the handoff without any proof.
        self.store.hand_off("opencode", reason="limit_reached")
        self.assertEqual(self.store.claim_task("agy", task["id"])["proof_status"], "passed")
        # The next agent changed things since, so the first agent's run says nothing about the result.
        self.assertEqual(self.store.update_task("agy", task["id"], "done")["proof_status"], "unverified")

    def test_a_task_waits_for_the_ones_it_is_blocked_by(self) -> None:
        build = self.store.create_task("claude", "Build the APK")
        sign = self.store.create_task("claude", "Sign it")
        test = self.store.create_task("claude", "Test it", assigned_to="agy", blocked_by=[build["name"], str(sign["id"])])
        self.assertEqual(test["waiting_on"], [build["name"], sign["name"]])
        for attempt in (lambda: self.store.claim_task("agy", test["id"]),
                        lambda: self.store.update_task("agy", test["id"], "claimed")):
            with self.assertRaises(ConflictError):
                attempt()
        self.store.update_task("claude", build["id"], "done")
        self.store.update_task("claude", sign["id"], "cancelled")
        self.assertEqual(self.store.list_tasks()[0]["waiting_on"], [sign["name"]])
        self.assertEqual(self.store.check_inbox("agy"), [])
        self.store.update_task("claude", sign["id"], "done")
        self.assertEqual([m["subject"] for m in self.store.check_inbox("agy")], [f"Task {test['name']} can start"])
        self.assertEqual(self.store.claim_task("agy", test["id"])["waiting_on"], [])
        with self.assertRaises(NotFoundError):
            self.store.create_task("claude", "x", blocked_by=["claude/nothing"])
        with self.assertRaises(NotFoundError):
            self.store.create_task("claude", "x", blocked_by=[build["name"]], project="other")

    def test_a_blocker_that_is_handed_on_keeps_blocking(self) -> None:
        self._working_agent()
        first = self.store.hand_off("opencode")
        after = self.store.create_task("claude", "Release", blocked_by=[first["name"]])
        self.store.claim_task("agy", first["id"])
        second = self.store.hand_off("agy")
        waiting = next(t for t in self.store.list_tasks() if t["id"] == after["id"])["waiting_on"]
        self.assertEqual(waiting, [second["name"]])

    def test_database_without_handoff_columns_upgrades(self) -> None:
        with self.store._write_tx() as conn:
            for table, column in (("agents", "next_steps"), ("agents", "limit_used_percent"),
                                  ("agents", "limit_resets_at"), ("tasks", "kind"), ("tasks", "handoff_from"),
                                  ("tasks", "branch"), ("tasks", "worktree"), ("tasks", "locks_json")):
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        upgraded = BoardStore(self._tmp.name, default_project="repo")
        upgraded.heartbeat("agy", next_steps="x")
        self.assertEqual(upgraded.create_task("agy", "t")["kind"], "task")

    def test_cli_and_http_reach_a_running_server(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        env = {**os.environ, "AGENT_BOARD_URL": url, "AGENT_BOARD_DIR": str(Path(self._tmp.name) / "unused")}
        try:
            def cli(*args: str) -> str:
                return subprocess.run(
                    [sys.executable, str(BOARD_DIR / "board.py"), *args],
                    env=env, capture_output=True, text=True, check=True,
                ).stdout

            cli("heartbeat", "--agent", "opencode", "--next", "finish")
            self.assertIn("Handoff opencode/handoff", cli("handoff", "--agent", "opencode", "--reason", "limit_soon"))
            cli("task", "claim", "--agent", "agy", "1")
            self.assertEqual(self.store.list_tasks()[0]["claimed_by"], "agy")
            self.assertIn("limited", cli("status"))
            self.assertFalse((Path(self._tmp.name) / "unused").exists())
        finally:
            server.shutdown()
            server.server_close()


class AgentNameTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(self._tmp.name, default_project="repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def name(self, session: str, **more: object) -> str:
        return self.store.register_agent("claude", session=session, **more)["name"]

    def age(self, name: str, seconds: float) -> None:
        with self.store._write_tx() as conn:
            conn.execute("UPDATE agents SET updated_at = updated_at - ? WHERE name = ?", (seconds, name))

    def test_sessions_get_different_names_and_keep_them(self) -> None:
        names: list[str] = []
        threads = [threading.Thread(target=lambda i=i: names.append(self.name(f"s{i}"))) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        names.append(self.name("other", project="another"))
        self.assertEqual(len(set(names)), 9)
        self.assertTrue(all(n.startswith("claude-") for n in names))
        self.assertEqual(self.name("s0"), self.name("s0"))
        self.assertEqual({a["tool"] for a in self.store.get_status()["agents"]}, {"claude"})
        self.assertNotIn("session", self.store.get_status()["agents"][0])

    def test_chosen_names(self) -> None:
        self.assertEqual(self.name("a", name="reviewer"), "reviewer")
        self.assertEqual(self.name("b", name="reviewer"), "reviewer-2")
        self.assertEqual(self.name("b", name="reviewer"), "reviewer-2")
        self.store.heartbeat("reviewer", status="ended")
        self.assertEqual(self.name("c", name="reviewer"), "reviewer")
        for reserved in ("all", "human", "claude"):
            with self.assertRaises(ValidationError):
                self.name("d", name=reserved)

    def test_tool_name_reaches_every_session_of_that_tool(self) -> None:
        self.store.send_message("agy", "all", "before anyone joined")
        first, second = self.name("a"), self.name("b")
        self.assertEqual(self.store.check_inbox(first), [])
        self.store.send_message("agy", "claude", "to the group")
        self.store.send_message("agy", first, "only you")
        self.assertEqual([m["body"] for m in self.store.check_inbox(first)], ["to the group", "only you"])
        self.assertEqual([m["body"] for m in self.store.check_inbox(second, important_only=True)], ["to the group"])
        unread = {a["name"]: a["unread_messages"] for a in self.store.get_status()["agents"] if a["tool"]}
        self.assertEqual((unread[first], unread[second]), (2, 1))
        group = self.store.check_inbox(first)[0]["id"]
        self.assertEqual(self.store.ack_messages(first, [group]), 1)
        self.assertEqual(len(self.store.check_inbox(second)), 1)
        task = self.store.create_task("agy", "review", assigned_to="claude")
        self.assertEqual([t["id"] for t in self.store.list_tasks(assigned_to=second)], [task["id"]])

    def test_old_sessions_are_archived_unless_they_hold_something(self) -> None:
        ended, holder, quiet = self.name("a"), self.name("b"), self.name("c")
        self.store.heartbeat("by-hand")
        self.store.lock_resource(holder, "emulator-5554")
        self.store.heartbeat(ended, status="ended")
        self.age(ended, 2 * 86400)
        for name in (holder, quiet, "by-hand"):
            self.age(name, 8 * 86400)
        self.name("d", name="newcomer")
        left = {a["name"] for a in self.store.get_status()["agents"]}
        self.assertEqual(left & {ended, holder, quiet, "by-hand"}, {holder})
        kept = {a["name"]: a["archived"] for a in self.store.get_status(include_archived=True)["agents"]}
        self.assertEqual([kept[n] for n in (ended, quiet, "by-hand", holder)], [True, True, True, False])
        self.store.heartbeat(quiet)  # Coming back unarchives it.
        self.assertIn(quiet, {a["name"] for a in self.store.get_status()["agents"]})


class TaskNameTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(self._tmp.name, default_project="repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def add(self, title: str, creator: str = "claude-maple", **more: object) -> str:
        return self.store.create_task(creator, title, **more)["name"]

    def test_names_link_to_the_creator_and_never_repeat(self) -> None:
        self.assertEqual(self.add("Fix login button!"), "claude-maple/fix-login-button")
        self.assertEqual(self.add("fix: login button", project="other"), "claude-maple/fix-login-button-2")
        self.assertEqual(self.add("Fix login button", "agy-cedar"), "agy-cedar/fix-login-button")
        self.assertEqual(self.add("\u65e5\u672c\u8a9e"), "claude-maple/task")
        long = self.add("Smoke test the release build on every emulator before shipping it")
        self.assertEqual(long, "claude-maple/smoke-test-the-release-build-on-every")
        self.assertEqual(self.add("x" * 200), "claude-maple/" + "x" * 40)

    def test_a_task_is_found_by_name_or_number(self) -> None:
        first, second = self.add("one"), self.add("two")
        self.assertEqual(self.store.claim_task("agy", first)["claimed_by"], "agy")
        for ref in ("2", "#2", 2):
            self.assertEqual(self.store.claim_task("agy", ref)["name"], second)
        done = call_tool(self.store, "update_task", {"agent": "agy", "task_id": 1, "status": "done"})
        self.assertEqual((done["name"], done["status"]), (first, "done"))
        for missing in ("claude-maple/three", "99", "9" * 40):
            with self.assertRaises(NotFoundError):
                self.store.claim_task("agy", missing)

    def test_handoff_keeps_its_name(self) -> None:
        task = self.store.hand_off("claude-maple", branch="feat/login")
        self.assertEqual(task["name"], "claude-maple/handoff-feat-login")
        again = self.store.hand_off("claude-maple", title="A new title")
        self.assertEqual((again["name"], again["title"]), (task["name"], "A new title"))
        message = self.store.check_inbox("agy")[0]
        self.assertIn(f"claim_task {task['name']}", message["body"])

    def test_existing_tasks_get_names(self) -> None:
        self.add("same")
        self.add("same")
        with self.store._write_tx() as conn:
            conn.execute("UPDATE tasks SET slug = NULL")
        upgraded = BoardStore(self._tmp.name, default_project="repo")
        self.assertEqual([t["name"] for t in upgraded.list_tasks()], ["claude-maple/same", "claude-maple/same-2"])


class McpAndHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(self._tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    def _req(self, path: str, method: str = "GET", payload: dict | None = None) -> tuple[int, str]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json"} if data is not None else {},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_mcp_core_dispatch(self) -> None:
        init = handle_jsonrpc(self.store, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(init["result"]["serverInfo"]["name"], "agent-board")
        self.assertIsNone(handle_jsonrpc(self.store, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        tools = handle_jsonrpc(self.store, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertIn("lock_resource", names)
        self.assertIn("wait_for_message", names)
        bad = handle_jsonrpc(self.store, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}})
        self.assertTrue(bad["result"]["isError"])

    def test_http_ui_rest_and_mcp(self) -> None:
        code, html = self._req("/")
        self.assertEqual(code, 200)
        self.assertIn("Agent Board", html)

        code, body = self._req("/api/health")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(body)["ok"])

        code, _ = self._req("/api/messages", "POST", {"sender": "agy", "recipient": "all", "body": "hello ui", "kind": "note"})
        self.assertEqual(code, 201)

        code, body = self._req("/api/locks", "POST", {"agent": "claude", "resource": "emulator-5554", "reason": "UI test"})
        self.assertEqual(code, 200)

        code, _ = self._req("/api/locks", "POST", {"agent": "agy", "resource": "emulator-5554", "reason": "conflict"})
        self.assertEqual(code, 409)

        # HTTP MCP notification -> 202
        code, _ = self._req("/mcp", "POST", {"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(code, 202)

        # HTTP MCP tool call
        code, body = self._req(
            "/mcp",
            "POST",
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "board_status", "arguments": {}}},
        )
        self.assertEqual(code, 200)
        parsed = json.loads(body)
        status = json.loads(parsed["result"]["content"][0]["text"])
        self.assertEqual(len(status["locks"]), 1)

        # Stdio MCP forwarding against live HTTP server
        env = os.environ.copy()
        env["AGENT_BOARD_URL"] = self.base_url
        proc = subprocess.run(
            [sys.executable, str(BOARD_DIR / "mcp_server.py")],
            input=(
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "clientInfo": {"name": "opencode-test", "version": "1.2.3"},
                    },
                })
                + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "check_inbox", "arguments": {"agent": "claude"}}})
                + "\n"
            ),
            text=True,
            capture_output=True,
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(lines), 2)
        inbox = json.loads(lines[1]["result"]["content"][0]["text"])
        self.assertEqual(inbox[0]["body"], "hello ui")

        # Verify /api/projects reports project summary
        code, proj_body = self._req("/api/projects")
        self.assertEqual(code, 200)
        proj_info = json.loads(proj_body)
        self.assertTrue(any(p["name"] == proj_info["default_project"] for p in proj_info["projects"]))

        # Verify /api/mcp reports both HTTP and stdio clients + recent calls
        code, mcp_body = self._req("/api/mcp")
        self.assertEqual(code, 200)
        mcp_info = json.loads(mcp_body)
        self.assertEqual(mcp_info["server"]["name"], "agent-board")
        self.assertTrue(len(mcp_info["server"]["tools"]) >= 10)
        client_keys = {c["client_key"] for c in mcp_info["clients"]}
        self.assertIn("stdio:opencode-test", client_keys)
        self.assertTrue(any(k.startswith("http:") for k in client_keys))
        self.assertTrue(mcp_info["buffered_calls"] >= 3)

    def test_untrusted_requests_are_rejected(self) -> None:
        def status(path: str, headers: dict[str, str], data: bytes | None = None) -> int:
            req = urllib.request.Request(self.base_url + path, data=data, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status
            except urllib.error.HTTPError as exc:
                return exc.code

        body = json.dumps({"sender": "x", "recipient": "all", "body": "probe"}).encode()
        as_json = {"Content-Type": "application/json"}

        self.assertEqual(status("/api/messages", {"Content-Type": "text/plain"}, body), 415)
        self.assertEqual(status("/mcp", {"Content-Type": "text/plain"}, body), 415)
        self.assertEqual(status("/api/messages", {**as_json, "Origin": "https://evil.example"}, body), 403)
        self.assertEqual(status("/api/messages", {**as_json, "Origin": "null"}, body), 403)
        self.assertEqual(status("/api/status", {"Host": "evil.example"}), 403)
        self.assertEqual(self.store.list_messages(limit=10), [])

        self.assertEqual(status("/api/messages", {**as_json, "Origin": self.base_url}, body), 201)
        self.assertEqual(status("/api/status", {"Host": f"localhost:{self.port}"}), 200)

    def test_the_console_is_allowed_when_its_origin_lost_the_port(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def status(**headers: str) -> int:
            url = f"http://127.0.0.1:{server.server_address[1]}/api/projects"
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers)) as resp:
                    return resp.status
            except urllib.error.HTTPError as exc:
                return exc.code

        try:
            stripped = {"Origin": "http://127.0.0.1"}
            self.assertEqual(status(**stripped, **{"Sec-Fetch-Site": "same-origin"}), 200)
            for site in ("same-site", "cross-site"):
                self.assertEqual(status(**stripped, **{"Sec-Fetch-Site": site}), 403)
            self.assertEqual(status(**stripped), 403)
            rebound = {"Host": "evil.example", "Sec-Fetch-Site": "same-origin"}
            self.assertEqual(status(**rebound), 403)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_smoke(self) -> None:
        env = os.environ.copy()
        env["AGENT_BOARD_DIR"] = self._tmp.name
        for args in [
            ["heartbeat", "--agent", "agy", "--status", "active", "--summary", "smoke"],
            ["lock", "--agent", "agy", "checkout:release"],
            ["task", "add", "--from", "agy", "Check UI"],
            ["task", "update", "--agent", "agy", "1", "--status", "claimed", "--commit", "1a2b3c4",
             "--test-command", "pytest", "--exit-code", "0"],
            ["handoff", "--agent", "agy", "--commit", "1a2b3c4"],
            ["task", "add", "--from", "agy", "Later", "--blocked-by", "1", "agy/handoff"],
            ["task", "update", "--agent", "agy", "2", "--status", "done"],
            ["post", "--from", "agy", "--to", "all", "CLI works"],
            ["status", "--json"],
        ]:
            proc = subprocess.run([sys.executable, str(BOARD_DIR / "board.py"), *args], text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        status = json.loads(proc.stdout)
        self.assertEqual(status["tasks"][0]["proof_status"], "passed")
        self.assertEqual(len(status["agents"]), 1)
        self.assertEqual(len(status["locks"]), 1)
        self.assertEqual(len(status["tasks"]), 2)


class InputHandlingTests(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _call(self, name: str, args: dict, **kw) -> tuple[bool, str]:
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        res = handle_jsonrpc(self.store, req, **kw)["result"]
        return res["isError"], res["content"][0]["text"]

    def _serve(self) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def _stdio(self, lines: list[str], **env_extra: str) -> list[dict]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BOARD_")}
        env.update({"AGENT_BOARD_DIR": self._tmp.name, **env_extra})
        proc = subprocess.run(
            [sys.executable, str(BOARD_DIR / "mcp_server.py")],
            input="".join(line + "\n" for line in lines),
            text=True,
            capture_output=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [json.loads(line) for line in proc.stdout.splitlines()]

    def test_wrong_argument_types_are_tool_errors(self) -> None:
        task = {"creator": "a", "title": "t"}
        for name, args in [
            ("create_task", {**task, "files": [1]}),
            ("create_task", {**task, "files": "app.py"}),
            ("create_task", {**task, "assigned_to": 5}),
            ("update_task", {"agent": "a", "task_id": 1, "status": "done", "result": 5}),
            ("claim_task", {"agent": "a", "task_id": 1.5}),
            ("claim_task", {"agent": "a", "task_id": True}),
            ("claim_task", {"agent": "a", "task_id": 10**30}),
            ("heartbeat", {"agent": "a", "branch": {"x": 1}}),
            ("list_tasks", {"assigned_to": {"x": 1}}),
        ]:
            with self.subTest(name=name, args=args):
                is_error, text = self._call(name, args)
                self.assertTrue(is_error, text)
        self.assertEqual(self.store.list_tasks(), [])

    def test_text_numbers_and_optional_nulls_still_work(self) -> None:
        self.assertFalse(self._call("create_task", {"creator": "a", "title": "t", "assigned_to": None})[0])
        self.assertFalse(self._call("claim_task", {"agent": "a", "task_id": "1"})[0])
        self.assertFalse(self._call("lock_resource", {"agent": "a", "resource": "r", "ttl_minutes": "5", "force": None})[0])

    def test_string_false_does_not_force_a_lock(self) -> None:
        self.store.lock_resource("a", "r")
        is_error, text = self._call("lock_resource", {"agent": "b", "resource": "r", "force": "false"})
        self.assertTrue(is_error)
        self.assertIn("force", text)
        self.assertEqual(self.store.get_status()["locks"][0]["owner"], "a")

    def test_null_required_argument_is_rejected(self) -> None:
        is_error, text = self._call("heartbeat", {"agent": None})
        self.assertTrue(is_error)
        self.assertIn("agent", text)
        self.assertEqual(self.store.get_status()["agents"], [])

    def test_non_object_params_do_not_stop_stdio_server(self) -> None:
        bad = '{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": [1]}'
        ping = '{"jsonrpc": "2.0", "id": 2, "method": "ping"}'
        for env in ({}, {"AGENT_BOARD_URL": self._serve()}):
            with self.subTest(env=env):
                out = self._stdio([bad, ping], **env)
                self.assertEqual(out[0]["error"]["code"], -32602)
                self.assertEqual(out[1]["result"], {})

    def test_rest_uses_the_same_argument_checks(self) -> None:
        self.store.lock_resource("a", "r")
        url = self._serve()
        for path, payload in [
            ("/api/locks", {"agent": "b", "resource": "r", "force": "false"}),
            ("/api/locks/release", {"agent": "b", "resource": "r", "force": "false"}),
            ("/api/tasks", {"creator": "a", "title": "t", "files": [1]}),
            ("/api/heartbeat", {"agent": None}),
        ]:
            with self.subTest(path=path):
                req = urllib.request.Request(
                    url + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(self.store.get_status()["locks"][0]["owner"], "a")

    def test_forwarder_replies_with_errors(self) -> None:
        out = self._stdio(
            [
                '{"jsonrpc": "2.0", "method": "notifications/initialized"}',
                '{"jsonrpc": "2.0", "id": 7, "method": "ping"}',
                "not json",
            ],
            AGENT_BOARD_URL="http://127.0.0.1:1",
        )
        self.assertEqual([(m["id"], m["error"]["code"]) for m in out], [(7, -32000), (None, -32700)])

    def test_project_all_is_read_only(self) -> None:
        for write in [
            lambda: self.store.heartbeat("a", project="all"),
            lambda: self.store.lock_resource("a", "r", project="all"),
            lambda: self.store.create_task("a", "t", project="all"),
            lambda: self.store.send_message("a", "all", "hi", project="all"),
        ]:
            with self.assertRaises(ValidationError):
                write()
        everything = BoardStore(self._tmp.name, default_project="all")
        with self.assertRaises(ValidationError):
            everything.heartbeat("a")
        everything.ack_messages("a", [])
        handle_jsonrpc(self.store, {"jsonrpc": "2.0", "id": 1, "method": "initialize"}, project_hint="all")
        self.assertEqual(self.store.get_status(project="all")["agents"], [])
        self.assertEqual([c["project"] for c in self.store.get_mcp_info(project="all")["clients"]], ["default"])

    def test_allowed_hosts_ignore_ports(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_BOARD_ALLOWED_HOSTS": "Board.local:8787, fd00::1, [fd00::2]:80, :9"}):
            url = self._serve()
        for host, expected in [
            ("board.local", 200),
            ("board.local:1234", 200),
            ("[fd00::1]:8787", 200),
            ("[fd00::2]", 200),
            ("", 403),
            ("evil.example", 403),
        ]:
            with self.subTest(host=host):
                req = urllib.request.Request(url + "/api/health", headers={"Host": host})
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        code = resp.status
                except urllib.error.HTTPError as exc:
                    code = exc.code
                self.assertEqual(code, expected)

    def test_expired_lock_is_logged_once(self) -> None:
        self.store.lock_resource("a", "r")
        with self.store._write_tx() as conn:
            conn.execute("UPDATE locks SET expires_at = 0")
        for _ in range(2):
            with self.assertRaises(NotFoundError):
                self.store.release_resource("a", "r")
        self.store.get_status()
        events = [e for e in self.store.read_events(limit=50) if e["type"] == "lock.expired"]
        self.assertEqual(len(events), 1)

    def test_direct_stdio_checks_task_project(self) -> None:
        self.store.create_task("a", "t", project="p1")

        def claim(**extra: object) -> str:
            params = {"name": "claim_task", "arguments": {"agent": "b", "task_id": 1, **extra}}
            return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})

        out = self._stdio([claim()], AGENT_BOARD_PROJECT="p2")
        self.assertTrue(out[0]["result"]["isError"])
        out = self._stdio([claim(project="p1")], AGENT_BOARD_PROJECT="p2")
        self.assertFalse(out[0]["result"]["isError"])



class AccessTokenTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.home = base / "home"
        self.store = BoardStore(base / "board", default_project="repo")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, token=TOKEN))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.env = mock.patch.dict(os.environ, {"AGENT_BOARD_HOME": str(self.home)})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def request(self, path: str, body: object = None, **headers: str) -> tuple[int, str, str]:
        if body is not None:
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            self.url + path, data=None if body is None else json.dumps(body).encode(), headers=headers
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode(), resp.headers.get("Set-Cookie", "")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode(), ""

    def write_token(self, token: str = TOKEN) -> None:
        self.home.mkdir(exist_ok=True)
        (self.home / "token").write_text(token + "\n")

    def cli(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(BOARD_DIR / "board.py"), *args],
            env={**os.environ, "AGENT_BOARD_URL": self.url, **env}, capture_output=True, text=True, timeout=30,
        )

    def test_requests_need_the_token(self) -> None:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        for headers in ({}, {"Authorization": "Bearer wrong-token-0123456789"}, {"Authorization": TOKEN},
                        {"Cookie": "agent_board_session=wrong"}, {"Cookie": f"agent_board_session={TOKEN}"}):
            with self.subTest(headers=headers):
                self.assertEqual(self.request("/api/status", **headers)[0], 401)
                self.assertEqual(self.request("/api/messages", **headers)[0], 401)
                self.assertEqual(self.request("/mcp", call, **headers)[0], 401)
                post = {"sender": "a", "recipient": "all", "body": "x"}
                self.assertEqual(self.request("/api/messages", post, **headers)[0], 401)
        self.assertEqual(self.store.list_messages(), [])
        bearer = {"Authorization": f"Bearer {TOKEN}"}
        self.assertEqual(self.request("/api/status", **bearer)[0], 200)
        self.assertEqual(self.request("/mcp", call, **bearer)[0], 200)
        info = json.loads(self.request("/api/mcp", **bearer)[1])
        self.assertTrue(info["server"]["auth"])
        self.assertNotIn(TOKEN, json.dumps(info))

    def test_health_stays_open_and_says_nothing(self) -> None:
        code, body, _ = self.request("/api/health")
        self.assertEqual((code, json.loads(body)), (200, {"ok": True}))

    def test_login_gives_a_cookie_and_logout_clears_it(self) -> None:
        code, page, _ = self.request("/")
        self.assertEqual(code, 200)
        self.assertNotIn('id="agents-table"', page)
        self.assertNotIn(TOKEN, page)
        code, _, cookie = self.request("/login", {"token": "wrong-token-0123456789"})
        self.assertEqual((code, cookie), (401, ""))
        code, _, cookie = self.request("/login", {"token": TOKEN})
        self.assertEqual(code, 200)
        for part in ("agent_board_session=", "HttpOnly", "SameSite=Strict"):
            self.assertIn(part, cookie)
        self.assertNotIn(TOKEN, cookie)
        session = {"Cookie": cookie.split(";", 1)[0]}
        self.assertIn('id="agents-table"', self.request("/", **session)[1])
        self.assertEqual(self.request("/api/status", **session)[0], 200)
        # A cookie does not get another site past the Origin check.
        foreign = session | {"Origin": "http://127.0.0.1:1"}
        self.assertEqual(self.request("/api/messages", {"sender": "a", "recipient": "all", "body": "x"}, **foreign)[0], 403)
        code, _, cleared = self.request("/logout", {}, **session)
        self.assertEqual(code, 200)
        self.assertIn("Max-Age=0", cleared)

    def test_console_password(self) -> None:
        url = self.url

        def post(path: str, body: dict, **headers: str) -> tuple[int, str]:
            request = urllib.request.Request(
                url + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers}
            )
            try:
                with urllib.request.urlopen(request) as resp:
                    return resp.status, resp.headers.get("Set-Cookie", "").split(";")[0]
            except urllib.error.HTTPError as exc:
                return exc.code, ""

        bearer = {"Authorization": f"Bearer {TOKEN}"}
        self.assertEqual(post("/password", {"password": "maple-otter-reef"})[0], 401)
        self.assertEqual(post("/password", {"password": "short"}, **bearer)[0], 400)
        old = post("/login", {"token": TOKEN})[1]
        code, cookie = post("/password", {"password": "maple-otter-reef"}, **bearer)
        self.assertEqual(code, 200)
        stored = (self.store.board_dir / "console_password").read_text()
        self.assertNotIn("maple-otter-reef", stored)
        self.assertEqual(post("/logout", {}, Cookie=old)[0], 200)
        self.assertEqual(post("/password", {"password": "another-long-one"}, Cookie=old)[0], 401)
        self.assertNotEqual(cookie, old)
        self.assertEqual(post("/login", {"token": "maple-otter-reef"})[0], 200)
        for _ in range(5):
            self.assertEqual(post("/login", {"token": "wrong"})[0], 401)
        self.assertEqual(post("/login", {"token": "maple-otter-reef"})[0], 429)
        self.assertEqual(post("/login", {"token": TOKEN})[0], 200)

    def test_cli_and_forwarder_send_the_token_from_the_file(self) -> None:
        refused = self.cli("status")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("token", refused.stderr.lower())
        self.write_token()
        self.assertEqual(board_token(), TOKEN)
        self.assertEqual(self.cli("status").returncode, 0)
        RemoteBoard(self.url).send_message("agy", "claude", "through the client", project="repo")
        listed = self.cli("-p", "repo", "messages")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("through the client", listed.stdout)
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "check_inbox", "arguments": {"agent": "claude", "project": "repo"}}}
        done = subprocess.run(
            [sys.executable, str(BOARD_DIR / "mcp_server.py")], input=json.dumps(call) + "\n",
            env={**os.environ, "AGENT_BOARD_URL": self.url}, capture_output=True, text=True, timeout=30,
        )
        self.assertIn("through the client", done.stdout)

    def test_environment_token_wins_over_the_file(self) -> None:
        self.write_token("another-token-0123456789")
        self.assertEqual(self.cli("status").returncode, 2)
        self.assertEqual(self.cli("status", AGENT_BOARD_TOKEN=TOKEN).returncode, 0)

    def test_messages_lists_a_local_board_too(self) -> None:
        self.store.send_message("agy", "claude", "local one")
        done = self.cli("--board-dir", str(self.store.board_dir), "-p", "repo", "messages", "--limit", "5")
        self.assertIn("local one", done.stdout)

    def test_token_new_writes_once_and_never_prints_it(self) -> None:
        first = self.cli("token", "new")
        self.assertEqual(first.returncode, 0, first.stderr)
        path = self.home / "token"
        token = path.read_text().strip()
        self.assertGreaterEqual(len(token), 32)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        second = self.cli("token", "new")
        self.assertEqual(path.read_text().strip(), token)
        for done in (first, second):
            self.assertNotIn(token, done.stdout + done.stderr)

    def test_server_refuses_a_short_token_or_an_open_port(self) -> None:
        with self.assertRaises(ValueError):
            make_handler(self.store, token="short")

        def start(host: str, **env: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(BOARD_DIR / "web_server.py"), "--host", host, "--port", "0",
                 "--board-dir", str(self.store.board_dir)],
                env={**os.environ, "AGENT_BOARD_ALLOW_NO_TOKEN": "", **env},
                capture_output=True, text=True, timeout=3,
            )

        self.assertEqual(start("127.0.0.1", AGENT_BOARD_TOKEN="short").returncode, 2)
        self.assertEqual(start("0.0.0.0").returncode, 2)
        # These two keep running, which is what "allowed" means.
        for env in ({"AGENT_BOARD_TOKEN": TOKEN}, {"AGENT_BOARD_ALLOW_NO_TOKEN": "1"}):
            with self.subTest(env=sorted(env)), self.assertRaises(subprocess.TimeoutExpired):
                start("0.0.0.0", **env)


class HistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(self._tmp.name, default_project="repo")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def agents(self, **more):
        return {a["name"] for a in self.store.get_status(**more)["agents"]}

    def test_archiving_an_agent_that_holds_work_needs_force(self) -> None:
        task = self.store.create_task("claude", "review")
        self.store.claim_task("agy-fig", task["id"])
        self.store.lock_resource("agy-fig", "emulator-5554")
        with self.assertRaises(ConflictError):
            self.store.archive_agent("agy-fig")
        released = self.store.archive_agent("agy-fig", force=True)["released"]
        self.assertEqual(len(released), 2)
        self.assertNotIn("agy-fig", self.agents())
        status = self.store.get_status()
        self.assertEqual((status["locks"], status["tasks"][0]["status"], status["archived_count"]), ([], "open", 1))
        self.store.unarchive_agent("agy-fig")
        self.assertIn("agy-fig", self.agents())

    def test_archive_inactive_leaves_busy_agents(self) -> None:
        self.store.heartbeat("gone", status="ended")
        self.store.heartbeat("here")
        self.assertEqual([a["agent"] for a in self.store.archive_inactive()["archived"]], ["gone"])
        self.assertEqual(self.agents(), {"here"})

    def test_runs_stop_end_and_get_lost(self) -> None:
        run = self.store.start_run("agy", "a-task", "A task", "/tmp/x.log")
        self.assertTrue(self.store.stop_run(run["id"])["stop_requested"])
        self.assertTrue(self.store.update_run(run["id"])["stop_requested"])
        ended = self.store.update_run(run["id"], "stopped", -15)
        self.assertEqual((ended["status"], ended["exit_code"]), ("stopped", -15))
        self.assertEqual(self.store.update_run(run["id"], "succeeded")["status"], "stopped")
        with self.assertRaises(ConflictError):
            self.store.stop_run(run["id"])
        quiet = self.store.start_run("copilot")
        with self.store._write_tx() as conn:
            conn.execute("UPDATE runs SET updated_at = updated_at - 600, started_at = started_at - 700")
        self.assertEqual(self.store.list_runs()[0]["status"], "lost")
        self.assertEqual(self.store.list_runs()[0]["id"], quiet["id"])

    def test_activity_counts_what_was_reported(self) -> None:
        name = self.store.register_agent("agy", session="s")["name"]
        task = self.store.create_task("claude", "build")
        self.store.claim_task(name, task["id"])
        self.store.update_task(name, task["id"], "done", commit="abc1234", test_command="t", exit_code=0)
        self.store.send_message(name, "claude", "done")
        self.store.start_run("agy")
        self.store.archive_agent(name)
        report = self.store.activity(hours=24)
        row = next(a for a in report["agents"] if a["agent"] == name)
        self.assertEqual((row["done"], row["tests_passed"], row["messages"], row["archived"]), (1, 1, 1, True))
        tool = next(t for t in report["tools"] if t["tool"] == "agy")
        self.assertEqual((tool["done"], tool["runs"]), (1, 1))


if __name__ == "__main__":
    unittest.main()

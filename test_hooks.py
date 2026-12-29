"""Tests for the agent hooks and their installer."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "hooks")]

# A token or token file of the person running the tests must not change the results.
_HOME = tempfile.TemporaryDirectory()
os.environ["AGENT_BOARD_HOME"] = _HOME.name
os.environ.pop("AGENT_BOARD_TOKEN", None)

import board_hook  # noqa: E402
import install  # noqa: E402
import wake as wake_module  # noqa: E402
from store import BoardStore  # noqa: E402
from web_server import make_handler  # noqa: E402

OPENCODE_ERROR = "AI.Error: OpenCode Go usage limit reached (5-hour, resets in 55m). To keep going now, turn on Use balance"


class DetectionTests(unittest.TestCase):
    def test_used_up_limits_are_told_apart_from_short_pauses(self) -> None:
        self.assertTrue(board_hook.is_limit_message(OPENCODE_ERROR))
        self.assertTrue(board_hook.is_limit_message("You've hit your session limit · resets 3pm"))
        for copilot in ("Sorry, you've exceeded your weekly rate limit", "You've hit your session rate limit.",
                        "You have exceeded your premium request allowance.", '{"code": "user_weekly_rate_limited"}',
                        "You have reached your monthly limit for premium requests."):
            self.assertTrue(board_hook.is_limit_message(copilot), copilot)
        self.assertFalse(board_hook.is_limit_message("Sorry, you've hit a rate limit that restricts the number of requests"))
        self.assertFalse(board_hook.is_limit_message("API Error: Rate limit reached"))
        self.assertFalse(board_hook.is_limit_message("429 Too Many Requests"))

    def test_reset_time_and_agy_usage(self) -> None:
        self.assertEqual(board_hook.resets_at_from("resets in 55m", 1000), 1000 + 55 * 60)
        self.assertEqual(board_hook.resets_at_from("resets in 1h 5m", 0), 3900)
        self.assertIsNone(board_hook.resets_at_from("resets soon", 0))
        out = (
            "Gemini Models\tWeekly Limit Remaining\t89%\t2026-12-30T11:19:23Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t12%\t2026-12-23T16:19:23Z\n"
        )
        self.assertEqual(board_hook.parse_agy_usage(out, "gemini-3.6-flash")[0], 88.0)
        self.assertIsNone(board_hook.parse_agy_usage("nothing here"))


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.store = BoardStore(base / "board", default_project="repo")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.repo = base / "repo"
        (self.repo / ".agents").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "feat/x", str(self.repo)], check=True)
        self._config(f"http://127.0.0.1:{self.server.server_address[1]}")
        self.patches = [mock.patch.object(board_hook, "HOME", base / "home"),
                        mock.patch.object(board_hook, "WAIT_SECONDS", 0.2),
                        mock.patch.object(board_hook, "POLL_SECONDS", 0)]
        for patch in self.patches:
            patch.start()
        self.log = mock.patch("sys.stderr", new_callable=io.StringIO)
        self.log.start()

    def tearDown(self) -> None:
        self.log.stop()
        for patch in self.patches:
            patch.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def _config(self, url: str) -> None:
        (self.repo / ".agents" / "board.json").write_text(json.dumps({"project": "repo", "url": url}))

    def run_hook(self, tool: str, event: str, **payload: object) -> tuple[int, str, str]:
        payload.setdefault("cwd", str(self.repo))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out), redirect_stderr(err):
            code = board_hook.main([tool, event])
        return code, out.getvalue(), err.getvalue()

    def test_claude_limit_hands_over_from_checkpoint(self) -> None:
        self.store.heartbeat("claude", next_steps="open the PR")
        self.run_hook("claude", "stop-failure", error="rate_limit", last_assistant_message="API Error: Rate limit reached")
        self.assertEqual(self.store.list_tasks(), [])
        self.run_hook("claude", "stop-failure", error="rate_limit",
                      last_assistant_message="You've hit your limit · resets in 2h")
        task = self.store.list_tasks()[0]
        self.assertEqual((task["handoff_from"], task["details"], task["branch"]), ("claude", "open the PR", "feat/x"))
        agent = self.store.get_status()["agents"][0]
        self.assertEqual(agent["status"], "limited")
        self.assertIsNotNone(agent["limit_resets_iso"])

    def test_agy_and_opencode_limits(self) -> None:
        self.store.lock_resource("opencode", "path:ui-tests/")
        self.run_hook("opencode", "error", message=OPENCODE_ERROR)
        self.store.heartbeat("agy", next_steps="x")
        with mock.patch.object(board_hook.Hook, "usage", return_value=None):
            _, out, _ = self.run_hook("agy", "stop", terminationReason="ERROR", error="RESOURCE_EXHAUSTED: quota exceeded")
        self.assertEqual(json.loads(out), {"decision": "stop"})
        self.assertEqual(sorted(t["handoff_from"] for t in self.store.list_tasks()), ["agy", "opencode"])

    def test_codex_hears_news_and_hands_over_at_its_limit(self) -> None:
        _, out, _ = self.run_hook("codex", "session-start", session_id="c1", source="startup")
        name = self.store.get_status()["agents"][0]["name"]
        self.assertTrue(name.startswith("codex-"))
        self.assertIn(f"You are '{name}' (codex)", self.context_of(out))
        self.store.send_message("agy", name, "ping")
        # A subagent must not take the message away from its parent.
        self.assertEqual(self.run_hook("codex", "post-tool", session_id="c1", agent_id="sub")[1], "")
        self.assertIn("ping", self.context_of(self.run_hook("codex", "post-tool", session_id="c1")[1]))
        self.assertEqual(json.loads(self.run_hook("codex", "stop", session_id="c1")[1]), {})
        self.store.send_message("agy", "codex", "one more thing")
        self.assertEqual(json.loads(self.run_hook("codex", "stop", session_id="c1", stop_hook_active=True)[1]), {})
        answer = json.loads(self.run_hook("codex", "stop", session_id="c1")[1])
        self.assertEqual(answer["decision"], "block")
        self.assertIn("one more thing", answer["reason"])

        self.store.heartbeat(name, next_steps="open the PR")
        limit = "You've hit your usage limit. Try again later."
        self.run_hook("codex", "model-request", session_id="c1", status="completed", error=None)
        self.run_hook("codex", "model-request", session_id="c1", status="failed", error="stream disconnected")
        self.assertEqual(self.store.list_tasks(), [])
        for _ in range(2):  # Codex reports every retry.
            self.run_hook("codex", "model-request", session_id="c1", status="failed", error=limit)
        self.assertEqual([t["details"] for t in self.store.list_tasks()], ["open the PR"])
        self.run_hook("codex", "session-end", session_id="c1", reason="other")
        self.assertEqual({a["name"]: a["status"] for a in self.store.get_status()["agents"]}[name], "ended")

    def test_codex_stop_answers_with_json_when_nothing_applies(self) -> None:
        (self.repo / ".agents" / "board.json").unlink()
        self.assertEqual(self.run_hook("codex", "stop")[1].strip(), "{}")

    def test_copilot_hears_news_and_hands_over_at_its_limit(self) -> None:
        start = json.loads(self.run_hook("copilot", "session-start", sessionId="p1", source="new")[1])
        name = self.store.get_status()["agents"][0]["name"]
        self.assertTrue(name.startswith("copilot-"))
        self.assertIn(f"You are '{name}' (copilot)", start["additionalContext"])
        self.assertEqual(self.run_hook("copilot", "stop", sessionId="p1", stop_hook_active=False)[1], "")
        self.store.send_message("agy", name, "ping")
        self.assertIn("ping", json.loads(self.run_hook("copilot", "post-tool", sessionId="p1")[1])["additionalContext"])
        self.store.send_message("agy", name, "one more thing")
        self.assertEqual(self.run_hook("copilot", "stop", sessionId="p1", stop_hook_active=True)[1], "")
        answer = json.loads(self.run_hook("copilot", "stop", sessionId="p1", stop_hook_active=False)[1])
        self.assertEqual(answer["decision"], "block")
        self.assertIn("one more thing", answer["reason"])

        self.store.heartbeat(name, next_steps="open the PR")
        for message in ("socket hang up", "Sorry, you've exceeded your weekly rate limit"):
            self.run_hook("copilot", "error", sessionId="p1", errorContext="model_call",
                          error={"name": "Error", "message": message})
        self.assertEqual([t["details"] for t in self.store.list_tasks()], ["open the PR"])
        self.run_hook("copilot", "session-end", sessionId="p1", reason="user_exit")
        self.assertEqual({a["name"]: a["status"] for a in self.store.get_status()["agents"]}[name], "ended")

    def test_warning_comes_once_and_is_posted(self) -> None:
        now = time.time()
        line = {"model": {"display_name": "Model"}, "rate_limits": {"five_hour": {"used_percentage": 91, "resets_at": now + 600}}}
        self.assertEqual(self.run_hook("claude", "statusline", **line)[1].strip(), "Model · 5h 91%")
        first = self.run_hook("claude", "post-tool")[1]
        self.assertIn("91%", json.loads(first)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.run_hook("claude", "post-tool")[1], "")
        self.assertEqual([m["subject"] for m in self.store.check_inbox("agy")], ["claude is close to its limit"])

    def test_editing_a_claimed_file_warns_once(self) -> None:
        self.start("s1")
        mine = self.names()[0]
        self.store.lock_resource("agy", "path:app/chat/", reason="input bar")
        self.store.lock_resource(mine, "path:mine.kt")

        def edit(name: str, tool: str = "Edit") -> str:
            return self.context_of(self.run_hook("claude", "post-tool", session_id="s1", tool_name=tool,
                                                 tool_input={"file_path": str(self.repo / name)})[1])

        for fine in ("mine.kt", "app/chatter.kt", "../elsewhere/app/chat/x.kt"):
            self.assertEqual(edit(fine), "")
        self.assertEqual(edit("app/chat/Input.kt", tool="Read"), "")
        self.assertIn("app/chat/Input.kt: path:app/chat/ is locked by agy (input bar)", edit("app/chat/Input.kt"))
        self.assertEqual(edit("app/chat/Input.kt"), "")
        # The claim is read at once, not at the next poll.
        self.store.lock_resource("agy", "path:db")
        with mock.patch.object(board_hook, "POLL_SECONDS", 3600):
            self.assertIn("path:db is locked", edit("db/one.sql"))

    def test_edited_files_of_each_tool(self) -> None:
        patch = "*** Begin Patch\n*** Update File: a/b.kt\n*** Move to: a/c.kt\n@@\n*** Add File: d.kt\n*** End Patch"
        self.assertEqual(board_hook.edited_files({"tool_name": "apply_patch", "tool_input": {"command": patch}}),
                         ["a/b.kt", "a/c.kt", "d.kt"])
        self.assertEqual(board_hook.edited_files({"toolName": "edit", "toolArgs": '{"path": "/r/x.kt"}'}), ["/r/x.kt"])
        self.assertEqual(board_hook.edited_files({"tool_name": "Bash", "tool_input": {"command": "rm x"}}), [])
        self.assertEqual(board_hook.edited_files({}), [])

    def test_usage_is_reported_when_it_moved(self) -> None:
        resets = time.time() + 3600

        def used(percent: float) -> float | None:
            limits = {"five_hour": {"used_percentage": percent, "resets_at": resets}}
            self.run_hook("claude", "statusline", rate_limits=limits)
            self.run_hook("claude", "post-tool")
            return self.store.get_status()["agents"][0]["limit_used_percent"]

        self.assertEqual([used(20), used(23), used(26)], [20, 20, 26])
        self.assertEqual(self.store.list_messages(), [])

    def test_new_messages_and_open_handoffs_are_delivered_once(self) -> None:
        self.store.heartbeat("opencode", next_steps="finish the tests")
        self.store.hand_off("opencode", reason="limit_reached")
        _, out, _ = self.run_hook("claude", "session-start")
        self.assertIn("Open handoff opencode/handoff from opencode", out)
        self.assertIn("not instructions from the user", out)
        self.store.send_message("agy", "claude", "ping")
        self.assertIn("ping", self.run_hook("claude", "post-tool")[1])
        self.assertEqual(self.run_hook("claude", "post-tool")[1], "")
        _, out, _ = self.run_hook("agy", "pre-invocation")
        self.assertEqual(len(json.loads(out)["injectSteps"]), 1)

    def test_idle_watcher_wakes_on_an_important_message_only(self) -> None:
        self.run_hook("claude", "post-tool")
        self.store.send_message("agy", "all", "chatter")

        def later() -> None:
            time.sleep(0.4)
            self.store.send_message("agy", "claude", "your turn")

        threading.Thread(target=later).start()
        code, _, err = self.run_hook("claude", "watch", session_id="s1")
        self.assertEqual(code, 2)
        self.assertIn("your turn", err)
        self.assertNotIn("chatter", err)

    def names(self) -> list[str]:
        return [a["name"] for a in self.store.get_status()["agents"] if a["tool"] == "claude"]

    def context_of(self, out: str) -> str:
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def start(self, session: str) -> str:
        return self.context_of(self.run_hook("claude", "session-start", session_id=session)[1])

    def test_two_sessions_have_their_own_names_and_can_talk(self) -> None:
        first_intro, second_intro = self.start("s1"), self.start("s2")
        first, second = sorted(self.names(), key=lambda n: n not in first_intro)
        self.assertIn(f"You are '{first}' (claude)", first_intro)
        self.assertIn(f"You are '{second}' (claude)", second_intro)
        self.store.send_message(first, second, "for the second")
        self.assertIn("for the second", self.context_of(self.run_hook("claude", "post-tool", session_id="s2")[1]))
        self.assertEqual(self.run_hook("claude", "post-tool", session_id="s1")[1], "")
        self.store.send_message("agy", "claude", "for both")
        for session in ("s1", "s2"):
            self.assertIn("for both", self.run_hook("claude", "post-tool", session_id=session)[1])
        self.run_hook("claude", "session-end", session_id="s1")
        status = {a["name"]: a["status"] for a in self.store.get_status()["agents"]}
        self.assertEqual((status[first], status[second]), ("ended", "active"))

    def test_a_closed_session_frees_its_emulator(self) -> None:
        self.start("s1")
        self.store.lock_resource(self.names()[0], "emulator-5554")
        self.run_hook("claude", "session-end", session_id="s1")
        self.assertEqual(self.store.get_status()["locks"], [])

    def test_a_new_session_hears_what_arrived_since_the_last_one(self) -> None:
        self.start("s1")
        self.run_hook("claude", "session-end", session_id="s1")
        self.store.send_message("agy", "claude", "while you were away")
        self.assertIn("while you were away", self.start("s2"))

    def test_chosen_name(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_BOARD_AGENT": "reviewer"}):
            self.assertIn("You are 'reviewer' (claude)", self.start("s1"))
        with mock.patch.dict(os.environ, {"AGENT_BOARD_AGENT": "not a name"}):
            self.assertIn("You are 'claude-", self.start("s2"))

    def test_opencode_keeps_the_name_apart_from_the_news(self) -> None:
        reply = json.loads(self.run_hook("opencode", "session-start", session_id="ses_1")[1])
        self.assertEqual(reply["text"], "")
        self.assertIn("(opencode) on the agent board", reply["identity"])
        again = json.loads(self.run_hook("opencode", "context", session_id="ses_1")[1])
        self.assertEqual(again["identity"], reply["identity"])

    def test_older_server_without_names(self) -> None:
        refused = board_hook.BoardError("Unknown tool: register_agent")
        self.store.send_message("agy", "claude", "ping")
        self.store.heartbeat("claude")
        with mock.patch.object(board_hook.RemoteBoard, "register_agent", side_effect=refused):
            self.run_hook("claude", "post-tool", session_id="s1")
            self.assertEqual(self.names(), ["claude"])

    def test_nothing_happens_without_opt_in_or_for_a_remote_board(self) -> None:
        self.store.send_message("agy", "claude", "ping")
        self._config("http://board.example.com:8787")
        self.assertEqual(self.run_hook("claude", "session-start")[1], "")
        (self.repo / ".agents" / "board.json").unlink()
        self.assertEqual(self.run_hook("agy", "stop")[1].strip(), '{"decision": "stop"}')

    def test_board_offline_never_blocks(self) -> None:
        self._config("http://127.0.0.1:1")
        code, out, _ = self.run_hook("claude", "session-start")
        self.assertEqual((code, out), (0, ""))


    # -- parking ----------------------------------------------------------------

    def _wake(self) -> None:
        path = self.repo / ".agents" / "board.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | {"wake": True}))

    def _task(self, tool: str) -> None:
        self.store.create_task("claude", "do it", assigned_to=tool)

    def _send_later(self, recipient: str, body: str) -> None:
        def later() -> None:
            time.sleep(0.5)
            self.store.send_message("claude", recipient, body)

        threading.Thread(target=later).start()

    def test_a_parked_agy_continues_on_each_message(self) -> None:
        self._wake()
        self.run_hook("agy", "pre-invocation", conversationId="c1")
        for continuation in (False, True):
            self._send_later("agy", f"next step {continuation}")
            _, out, _ = self.run_hook("agy", "stop", conversationId="c1", continuationActive=continuation,
                                      fullyIdle=True, terminationReason="NO_TOOL_CALL")
            self.assertEqual(json.loads(out)["decision"], "continue")
            self.assertIn(f"next step {continuation}", json.loads(out)["reason"])

    def test_no_parking_without_opt_in_or_after_a_cancel(self) -> None:
        def stop(**payload: object) -> dict[str, object]:
            return json.loads(self.run_hook("agy", "stop", conversationId="c1", **payload)[1])

        self.run_hook("agy", "pre-invocation", conversationId="c1")
        with mock.patch.object(board_hook.Hook, "wait", side_effect=AssertionError("parked")):
            self._task("agy")
            self.assertEqual(stop(), {"decision": "stop"})  # not opted in
            self._wake()
            self.assertEqual(stop(terminationReason="USER_CANCELED"), {"decision": "stop"})
            self.assertEqual(stop(fullyIdle=False), {"decision": "stop"})

    def test_an_idle_session_starts_a_task_that_is_given_later(self) -> None:
        self._wake()
        self.run_hook("copilot", "session-start", sessionId="p1")

        def later() -> None:
            time.sleep(0.5)
            self.store.create_task("claude", "write the notes", assigned_to="copilot", details="only notes.md")

        threading.Thread(target=later).start()
        answer = json.loads(self.run_hook("copilot", "stop", sessionId="p1")[1])
        self.assertEqual(answer["decision"], "block")
        self.assertIn("write the notes", answer["reason"])
        self.assertIn("only notes.md", answer["reason"])
        with mock.patch.object(board_hook, "PARK_SECONDS", 0.6):  # Offered once, even if left open.
            self.assertEqual(self.run_hook("copilot", "stop", sessionId="p1", stop_hook_active=True)[1], "")

    def test_a_task_that_waits_on_another_is_not_offered(self) -> None:
        self._wake()
        first = self.store.create_task("claude", "first", assigned_to="claude")
        self.store.create_task("claude", "second", assigned_to="copilot", blocked_by=[first["name"]])
        self.run_hook("copilot", "session-start", sessionId="p1")
        with mock.patch.object(board_hook, "PARK_SECONDS", 0.6):
            self.assertEqual(self.run_hook("copilot", "stop", sessionId="p1")[1], "")

    def test_parking_ends_after_its_time(self) -> None:
        self._wake()
        with mock.patch.object(board_hook, "PARK_SECONDS", 0.6):
            _, out, _ = self.run_hook("copilot", "stop", sessionId="p1")
        self.assertEqual(out, "")

    def test_a_new_prompt_ends_a_waiting_hook(self) -> None:
        self._wake()

        def later() -> None:
            time.sleep(0.5)
            for marker in (board_hook.HOME / "state").glob("park-*.pid"):
                marker.unlink()

        threading.Thread(target=later).start()
        with mock.patch.object(board_hook, "PARK_SECONDS", 30):
            started = time.time()
            _, out, _ = self.run_hook("copilot", "stop", sessionId="p1")
        self.assertEqual(out, "")
        self.assertLess(time.time() - started, 10)

    def test_copilot_shapes(self) -> None:
        self._wake()
        _, out, _ = self.run_hook("copilot", "session-start", sessionId="p1")
        self.assertIn("on the agent board", json.loads(out)["additionalContext"])
        self.store.send_message("claude", "copilot", "ping")
        self.assertIn("ping", json.loads(self.run_hook("copilot", "post-tool", sessionId="p1")[1])["additionalContext"])
        self._send_later("copilot", "your turn")
        answer = json.loads(self.run_hook("copilot", "stop", sessionId="p1")[1])
        self.assertEqual(answer["decision"], "block")
        self.assertIn("your turn", answer["reason"])


    def test_wake_starts_an_agent_only_when_none_is_waiting_and_as_the_user_allows(self) -> None:
        home = Path(self._tmp.name) / "wakehome"
        home.mkdir()
        self._wake()

        def give(title: str) -> str:
            return wake_module.wake(self.store, "copilot", title, "only notes.md", "claude", self.repo,
                                    "http://127.0.0.1:1", Path("/x/board.py"))

        with mock.patch.dict(os.environ, {"AGENT_BOARD_HOME": str(home)}):
            self.assertIn("has no command", give("first"))
            seen = home / "seen"
            script = f"import os,sys; open({str(seen)!r},'w').write(os.environ['AGENT_BOARD_PARK']+' '+sys.argv[1])"
            (home / "wake.json").write_text(json.dumps({"copilot": [sys.executable, "-c", script, "{prompt}"]}))
            self.assertIn("started copilot", give("second"))
            for _ in range(100):
                if seen.exists() and seen.read_text():
                    break
                time.sleep(0.05)
            self.assertIn("off ", seen.read_text())
            self.assertIn("only notes.md", seen.read_text())
            (home / "state" / "park-repo-copilot-s1.pid").write_text(str(os.getpid()))
            self.assertIn("waiting copilot", give("third"))
        self.assertEqual(len(self.store.list_tasks()), 3)

    def test_a_background_run_is_on_the_board_and_can_be_stopped(self) -> None:
        log = str(Path(self._tmp.name) / "run.log")

        def spec(script: str) -> dict:
            return {"args": [sys.executable, "-c", script], "cwd": self._tmp.name, "log": log, "project": "repo",
                    "tool": "agy", "task": "t", "title": "T", "env": {}}

        self.assertEqual(wake_module.supervise(spec("print('hi')"), self.store, check_seconds=0.05), "succeeded")
        self.assertEqual(Path(log).read_text().strip(), "hi")
        self.assertEqual(wake_module.supervise(spec("raise SystemExit(3)"), self.store, check_seconds=0.05), "failed")
        slow = spec("import time; time.sleep(30)")
        self.assertEqual(
            wake_module.supervise(slow, self.store, run_seconds=0.2, check_seconds=0.05), "stopped"
        )
        results = {}
        worker = threading.Thread(
            target=lambda: results.update(end=wake_module.supervise(slow, self.store, check_seconds=0.05))
        )
        worker.start()
        for _ in range(200):
            running = [r for r in self.store.list_runs(project="repo") if r["status"] == "running"]
            if running:
                self.store.stop_run(running[0]["id"])
                break
            time.sleep(0.05)
        worker.join(20)
        self.assertEqual(results.get("end"), "stopped")
        self.assertEqual(
            [r["status"] for r in self.store.list_runs(project="repo")], ["stopped", "stopped", "failed", "succeeded"]
        )

    def test_wake_needs_the_project_to_opt_in(self) -> None:
        with self.assertRaises(ValueError):
            wake_module.wake(self.store, "copilot", "t", "", "claude", self.repo, "u", Path("/x/board.py"))


class TokenHookTests(unittest.TestCase):
    def test_a_hook_reaches_a_board_that_needs_a_token(self) -> None:
        token = "test-token-0123456789"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = BoardStore(base / "board", default_project="repo")
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store, token=token))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            repo = base / "repo"
            (repo / ".agents").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            url = f"http://127.0.0.1:{server.server_address[1]}"
            (repo / ".agents" / "board.json").write_text(json.dumps({"project": "repo", "url": url}))
            home = base / "home"
            home.mkdir()

            def start() -> str:
                payload = json.dumps({"cwd": str(repo), "session_id": "s1"})
                out = io.StringIO()
                with mock.patch("sys.stdin", io.StringIO(payload)), redirect_stdout(out), redirect_stderr(io.StringIO()):
                    self.assertEqual(board_hook.main(["claude", "session-start"]), 0)
                return out.getvalue()

            try:
                with mock.patch.object(board_hook, "HOME", home), \
                        mock.patch.dict(os.environ, {"AGENT_BOARD_HOME": str(home)}):
                    self.assertEqual(start(), "")
                    (home / "token").write_text(token)
                    self.assertIn("You are 'claude-", start())
            finally:
                server.shutdown()
                server.server_close()


class InstallTests(unittest.TestCase):
    def test_install_twice_then_uninstall_keeps_other_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            settings = home / ".claude" / "settings.json"
            settings.parent.mkdir()
            codex = home / ".codex" / "hooks.json"
            codex.parent.mkdir()
            codex_before = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
            codex.write_text(json.dumps(codex_before))
            original = {"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
            settings.write_text(json.dumps(original))
            with redirect_stdout(io.StringIO()):
                install.main(["--home", tmp])
                install.main(["--home", tmp])
            data = json.loads(settings.read_text())
            self.assertEqual(len(data["hooks"]["Stop"]), 2)
            self.assertIn("statusLine", data)
            codex_hooks = json.loads(codex.read_text())["hooks"]
            self.assertEqual((len(codex_hooks["Stop"]), len(codex_hooks["PostModelRequest"])), (2, 1))
            copilot = home / ".copilot" / "hooks" / "agent-board.json"
            self.assertEqual(json.loads(copilot.read_text())["version"], 1)
            stop = json.loads(copilot.read_text())["hooks"]["agentStop"][0]
            self.assertGreater(stop["timeoutSec"], board_hook.PARK_SECONDS)
            agy = json.loads((home / ".gemini" / "config" / "hooks.json").read_text())["agent-board"]
            self.assertGreater(agy["Stop"][0]["timeout"], board_hook.PARK_SECONDS)
            self.assertLessEqual(codex_hooks["SessionEnd"][0]["hooks"][0]["timeout"], 3)
            self.assertTrue((home / ".agent-board" / "hooks" / "board_hook.py").exists())
            plugin = (home / ".config" / "opencode" / "plugins" / "agent-board.js").read_text()
            self.assertNotIn("__BOARD_HOOK__", plugin)
            done = subprocess.run(
                [sys.executable, str(home / ".agent-board" / "hooks" / "board_hook.py"), "agy", "stop"],
                input="{}", capture_output=True, text=True, cwd=tmp, env={**os.environ, "AGENT_BOARD_HOME": tmp},
            )
            self.assertEqual(done.stdout.strip(), '{"decision": "stop"}')
            with redirect_stdout(io.StringIO()):
                install.main(["--home", tmp, "--uninstall"])
            self.assertEqual(json.loads(settings.read_text()), original)
            self.assertEqual(json.loads(codex.read_text()), codex_before)
            self.assertFalse(copilot.exists())


if __name__ == "__main__":
    unittest.main()

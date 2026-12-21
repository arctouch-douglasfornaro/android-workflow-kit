"""The live feed (`live_feed.py`): what a driven run shows the developer's terminal and status bar, at no token cost."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import live_feed as live


class LiveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict("os.environ", {"ANDROID_WORKFLOW_LIVE_DIR": str(self.root / "live")})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_describe_claude_tool_calls(self) -> None:
        event = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": ""},
            {"type": "tool_use", "name": "Bash", "input": {"command": "API_TOKEN=abc123 ./gradlew  :app:test"}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/repo/app/LoginViewModel.kt"}},
            {"type": "tool_use", "name": "Grep", "input": {"pattern": "onLogin"}},
            {"type": "tool_use", "name": "mcp__linear__get_issue", "input": {}},
            {"type": "tool_use", "name": "TodoWrite", "input": {}},
            {"type": "text", "text": "Now I edit it."}]}}
        self.assertEqual(live.describe({"type": "assistant", "message": {"content": [{
            "type": "tool_use", "name": "Bash", "input": {"command": "cd /long/ws/app && ./gradlew test"}}]}}),
            ["runs `./gradlew test`"])
        self.assertEqual(live.describe(event), ["runs `API_TOKEN=*** ./gradlew :app:test`", "reads LoginViewModel.kt",
                                                "searches onLogin", "calls linear.get_issue"])
        self.assertEqual(live.describe({"type": "result", "result": "DONE"}), [])

    def test_describe_codex_items(self) -> None:
        started = {"type": "item.started", "item": {"type": "command_execution",
                                                    "command": "/bin/zsh -lc \"./gradlew test\""}}
        self.assertEqual(live.describe(started), ["runs `./gradlew test`"])
        self.assertEqual(live.describe({**started, "type": "item.completed"}), [], "a command shows once")
        changed = {"type": "item.completed", "item": {"type": "file_change",
                                                      "changes": [{"path": "/r/a/Login.kt", "kind": "update"}]}}
        self.assertEqual(live.describe(changed), ["edits Login.kt"])
        self.assertEqual(live.describe({"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}}), [])

    def test_follow_reads_only_complete_new_lines(self) -> None:
        out = self.root / "agent.out"
        line = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {"file_path": "/r/A.kt"}}]}})
        out.write_text(line + "\n" + line[:20], encoding="utf-8")
        seen: list[str] = []
        tail = live.follow(out, seen.append)
        self.assertEqual(seen, ["edits A.kt"])
        with out.open("a", encoding="utf-8") as stream:
            stream.write(line[20:] + "\n")
        live.follow(out, seen.append, tail)
        self.assertEqual(seen, ["edits A.kt", "edits A.kt"])
        live.follow(out, seen.append, tail)
        self.assertEqual(len(seen), 2)

    def test_watch_once_prints_the_history_and_the_current_step(self) -> None:
        feed = live.Feed("AB-1", self.root / "app")
        feed.emit("log", "AB-1: preparing the workspace")
        feed.emit("start", "learns the project", "Setup")
        feed.emit("action", "reads build.gradle.kts", "Setup")
        feed.emit("end", "DONE", "Setup")
        feed.emit("start", "plan", "Planner")
        feed.emit("action", "searches LoginScreen", "Planner")
        out = io.StringIO()
        self.assertEqual(live.watch("AB-1", once=True, out=out), 0)
        text = out.getvalue()
        for part in ("● Setup", "· reads build.gradle.kts", "✓ Setup", "● Planner", "Planner · searches LoginScreen"):
            self.assertIn(part, text)

    def test_watch_with_no_run_says_so(self) -> None:
        out = io.StringIO()
        self.assertEqual(live.watch(None, self.root, once=True, out=out), 1)
        self.assertIn("no workflow run", out.getvalue())

    def test_status_bar_shows_the_run_of_this_folder(self) -> None:
        main, worktree = self.root / "app", self.root / "app-wt"
        feed = live.Feed("AB-2", worktree, main=main)
        feed.emit("start", "", "Implementer")
        feed.emit("action", "runs `./gradlew test`", "Implementer")
        out = io.StringIO()
        live.statusline_main(io.StringIO(json.dumps({"workspace": {"current_dir": str(main / "feature")}})), out)
        self.assertIn("AB-2 Implementer · runs `./gradlew test`", out.getvalue())
        elsewhere = io.StringIO()
        live.statusline_main(io.StringIO(json.dumps({"cwd": str(self.root / "other")})), elsewhere)
        self.assertEqual(elsewhere.getvalue(), "")
        feed.emit("question", "Which plan?")
        self.assertIn("waiting for your answer", live.status_line(live.runs(main)))

    def test_a_run_started_from_a_session_shows_only_in_that_session(self) -> None:
        main = self.root / "app"
        live.Feed("AB-6", self.root / "wt-6", main=main, owner=os.getpid()).emit("start", "", "Device")
        live.Feed("AB-7", self.root / "wt-7", main=main, owner=os.getppid()).emit("start", "", "Planner")
        live.Feed("AB-8", main, main=main, owner=None).emit("start", "", "Reviewer")
        tickets = lambda **kw: sorted(found["ticket"] for found in live.runs(**kw))
        self.assertEqual(tickets(within=main, session=os.getpid()), ["AB-6", "AB-8"])
        self.assertEqual(tickets(within=self.root / "other", session=os.getpid()), ["AB-6"])
        self.assertEqual(tickets(within=main), ["AB-6", "AB-7", "AB-8"])  # `CLI watch`: no session
        live.Feed("AB-6", main=main).emit("finish", "done")  # a Feed without owner keeps the one recorded
        self.assertEqual(live.read_status(live.live_dir() / f"{live.feed_key('AB-6', main)}.json")["owner"], os.getpid())
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"CLAUDE_PID": str(os.getppid())}):
            live.statusline_main(io.StringIO(json.dumps({"cwd": str(main)})), out)
        self.assertIn("AB-7", out.getvalue())
        self.assertNotIn("AB-6", out.getvalue())

    def test_a_run_whose_driver_died_shows_as_ended(self) -> None:
        live.Feed("AB-3", self.root / "app", pid=2 ** 22 + 12345).emit("start", "", "Planner")
        (found,) = live.runs(self.root / "app")
        self.assertEqual(found["state"], "ended")
        self.assertTrue(live.status_line([found]).startswith("✓ AB-3"))

    def test_the_same_ticket_in_two_checkouts_has_two_feeds(self) -> None:
        one = live.Feed("AB-5", self.root / "a", main=self.root / "a")
        two = live.Feed("AB-5", self.root / "b", main=self.root / "b")
        self.assertNotEqual(one.key, two.key)
        one.emit("start", "", "Planner")
        two.emit("start", "", "Reviewer")
        out = io.StringIO()
        live.watch("AB-5", self.root / "b", once=True, out=out)
        self.assertIn("Reviewer", out.getvalue())
        self.assertNotIn("Planner", out.getvalue())

    def test_a_new_run_starts_its_feed_over(self) -> None:
        feed = live.Feed("AB-4")
        feed.emit("start", "", "Planner")
        feed.reset()
        self.assertFalse(feed.events_path.exists())
        self.assertEqual(feed.status(), {})

    def test_live_dir_follows_the_state_home(self) -> None:
        with mock.patch.dict("os.environ", {"ANDROID_WORKFLOW_LIVE_DIR": "", "ANDROID_WORKFLOW_STATE_HOME": "/s"}):
            self.assertEqual(live.live_dir(), Path("/s/live"))
        self.assertTrue(os.environ["ANDROID_WORKFLOW_LIVE_DIR"])


if __name__ == "__main__":
    unittest.main()

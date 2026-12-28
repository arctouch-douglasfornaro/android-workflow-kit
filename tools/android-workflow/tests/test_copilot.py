"""A ticket driven from a GitHub Copilot chat: which host it is, who runs the loop and how it
waits."""

from __future__ import annotations

import os
import time
import unittest
from pathlib import Path
from unittest import mock

import test_decide  # first: it sets the throwaway folders every import reads

from android_workflow import copilot, decide, driver
from android_workflow.cli import agent_host, load_state, read_json, run_lock, save_state

cli = test_decide.cli

HOST_KEYS = ("CLAUDECODE", "CURSOR_AGENT", "CURSOR_TRACE_ID", "GEMINI_CLI", "AI_AGENT", "ANDROID_WORKFLOW_HOST",
             "ANDROID_WORKFLOW_DRIVER_HOST", "ANDROID_WORKFLOW_ORCHESTRATOR_MODE", "ANTIGRAVITY_AGENT")
VSCODE = {"AI_AGENT": "github_copilot_vscode_agent", "COPILOT_CLI": "1", "COPILOT_AGENT_SESSION_ID": "chat-1"}


def shell(**values: str):
    """The environment of a command an agent runs: only `values` say which agent it is."""
    kept = {key: value for key, value in os.environ.items()
            if key not in HOST_KEYS and not key.startswith(("CODEX_", "COPILOT_", "GEMINI_", "ANTIGRAVITY"))}
    return mock.patch.dict(os.environ, {**kept, **values}, clear=True)


class HostTests(unittest.TestCase):
    def host(self, **values: str) -> str | None:
        with shell(**values):
            return agent_host()

    def test_a_copilot_chat_is_recognized_in_vs_code_and_in_copilot_cli(self) -> None:
        self.assertEqual(self.host(**VSCODE), "copilot")
        self.assertEqual(self.host(COPILOT_CLI="1"), "copilot")
        self.assertEqual(self.host(COPILOT_AGENT_SESSION_ID="x"), "copilot")
        self.assertEqual(self.host(AI_AGENT="github_copilot_vscode_agent"), "copilot")
        self.assertIsNone(self.host(COPILOT_HOME="/home/dev/.copilot"))  # a setting, not a chat

    def test_claude_and_codex_inside_vs_code_are_not_copilot(self) -> None:
        self.assertEqual(self.host(CLAUDECODE="1", **VSCODE), "claude")
        self.assertEqual(self.host(CODEX_THREAD_ID="t", **VSCODE), "codex")
        self.assertEqual(self.host(CODEX_CI="1", AI_AGENT="github_copilot_vscode_agent"), "codex")

    def test_an_api_key_of_the_developer_does_not_hide_copilot_and_still_names_codex_alone(self) -> None:
        self.assertEqual(self.host(CODEX_API_KEY="k", **VSCODE), "copilot")
        self.assertEqual(self.host(CODEX_API_KEY="k"), "codex")

    def test_the_forced_host_wins(self) -> None:
        self.assertEqual(self.host(ANDROID_WORKFLOW_HOST="cursor", **VSCODE), "cursor")
        self.assertEqual(self.host(ANDROID_WORKFLOW_HOST="copilot"), "copilot")


class ModeTests(unittest.TestCase):
    def mode(self, configured: dict | None = None, host: str | None = None, **values: str) -> str:
        with shell(**values), mock.patch.object(driver, "config", return_value=configured or {}):
            return driver.mode(Path("/app"), host)

    def test_only_a_copilot_chat_runs_the_loop_itself_by_default(self) -> None:
        self.assertEqual(self.mode(**VSCODE), "llm")
        for values in ({}, {"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}, {"CURSOR_AGENT": "1"}):
            self.assertEqual(self.mode(**values), "driver", values)

    def test_what_the_developer_configured_wins(self) -> None:
        self.assertEqual(self.mode({"mode": "driver"}, **VSCODE), "driver")
        self.assertEqual(self.mode({"mode": "llm"}, CLAUDECODE="1"), "llm")
        self.assertEqual(self.mode(ANDROID_WORKFLOW_ORCHESTRATOR_MODE="driver", **VSCODE), "driver")
        self.assertEqual(self.mode(host="codex", **VSCODE), "driver")
        self.assertEqual(self.mode(ANDROID_WORKFLOW_DRIVER_HOST="claude", **VSCODE), "driver")
        with self.assertRaisesRegex(ValueError, "auto, driver or llm"):
            self.mode({"mode": "other"})


class ChatCase(unittest.TestCase):
    setUp_run, tearDown, rundir, implement, gate, review = (
        getattr(test_decide.RunTests, name) for name in ("setUp", "tearDown", "rundir", "implement", "gate", "review"))

    def setUp(self) -> None:
        self.setUp_run()

    def chat(self, name: str = "chat-1"):
        return shell(**{**VSCODE, "COPILOT_AGENT_SESSION_ID": name})

    def start(self, *extra: str) -> dict:
        return cli("start", "--target", self.target, "--id", "D-1", "--title", "Change ProfileScreen title",
                   "--type", "chore", *extra)

    def next(self, *extra: str) -> dict:
        return cli("next", "--target", self.target, *extra)

    def implementing(self) -> None:
        self.start("--level", "express")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
        self.assertEqual(self.next()["agent"], "aw-implementer")


class WaitTests(ChatCase):
    def test_the_gate_leaves_the_chat_and_is_waited_for_in_short_blocks(self) -> None:
        with self.chat():
            self.implementing()
            self.implement("val a = 1")
            answer = self.next()
            self.assertEqual((answer["next"], answer["command"]), ("checks", "CLI gate --target TARGET --detach"))
            self.assertIn("spawn aw-reviewer", answer["then"])
            self.running_gate()
            self.review("approved")
            answer = self.next()
        self.assertEqual((answer["next"], answer["why"]), ("wait", decide.GATE_RUNNING))
        self.assertEqual(answer["command"], "CLI next --target TARGET --wait --timeout 90")

    def running_gate(self) -> None:
        with run_lock(self.root):
            state = load_state(self.root)
            state["stages"]["T5"] = {"status": "running", "pid": os.getpid()}
            save_state(self.root, state)

    def test_another_host_keeps_its_answers(self) -> None:
        with shell(CLAUDECODE="1"):
            self.implementing()
            self.implement("val a = 1")
            answer = self.next()
            self.assertEqual(answer["command"], "CLI gate --target TARGET")
            self.running_gate()
            self.review("approved")
            answer = self.next()
            self.assertEqual((answer["next"], answer["why"]), ("wait", "the gate and the Reviewer are running"))
            self.assertNotIn("command", answer)
            self.assertFalse(decide.watchable(answer))

    def fix_round(self) -> dict:
        self.implementing()
        self.implement("val a = 1")
        self.next()
        self.gate("failed")
        self.review("approved")
        answer = self.next()
        self.assertEqual((answer["agent"], answer["mode"]), ("aw-implementer", "fix"))
        return answer

    def test_a_fix_round_is_a_new_agent(self) -> None:
        with self.chat():
            answer = self.fix_round()
        self.assertIn("new_agent", answer)
        self.assertNotIn("resume", answer)

    def test_a_fix_round_resumes_the_agent_on_another_host(self) -> None:
        with shell(CLAUDECODE="1"):
            answer = self.fix_round()
        self.assertTrue(answer["resume"])
        self.assertNotIn("new_agent", answer)

    def test_several_agents_are_handed_out_one_at_a_time_and_the_watch_ends_the_turn(self) -> None:
        with self.chat():
            answer = copilot.foreground(self.root, {"next": "checks", "command": "CLI gate --target TARGET",
                                                    "agent": "aw-reviewer", "second": {"agent": "aw-reviewer"},
                                                    "also": ["CLI device build --target TARGET"]})
            self.assertIn("one_at_a_time", answer)
            self.assertIn("also_optional", answer)
            answer = copilot.foreground(self.root, {"next": "watch", "command": "CLI pr wait --target TARGET"})
            self.assertTrue(answer["command"].endswith("--timeout 90"))
            self.assertIn("end the turn", answer["then"])


class DetachedGateTests(ChatCase):
    def test_the_gate_runs_in_its_own_process_and_next_follows_it(self) -> None:
        with self.chat():
            self.implementing()
            self.implement("val a = 1")
            self.next()
            answer = cli("gate", "--target", self.target, "--detach")
            self.assertEqual(answer["status"], "started")
            self.assertNotEqual(answer["pid"], os.getpid())
            deadline = time.monotonic() + 60
            while read_json(self.rundir / "gate-report.json").get("status") == "not_run" and time.monotonic() < deadline:
                time.sleep(0.2)
            self.assertIn(read_json(self.rundir / "gate-report.json").get("status"), {"passed", "failed"},
                          Path(answer["log"]).read_text(encoding="utf-8"))

    def test_a_gate_that_cannot_start_says_so(self) -> None:
        with self.chat():
            self.implementing()
            with mock.patch("android_workflow.cli.sys.executable", "/bin/false"), self.assertRaises(ValueError):
                from android_workflow.cli import detach_gate

                detach_gate(self.root)


if __name__ == "__main__":
    unittest.main()

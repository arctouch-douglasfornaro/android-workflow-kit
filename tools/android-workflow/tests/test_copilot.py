"""A ticket driven from a GitHub Copilot chat: which host it is, who runs the loop, how it waits, and what
happens to a stage whose session died."""

from __future__ import annotations

import os
import shutil
import time
import unittest
from pathlib import Path
from unittest import mock

import test_decide  # first: it sets the throwaway folders every import reads

from android_workflow import copilot, decide, driver, locks
from android_workflow.cli import agent_host, load_state, read_json, run_lock, save_state

cli = test_decide.cli

HOST_KEYS = ("CLAUDECODE", "CURSOR_AGENT", "CURSOR_TRACE_ID", "GEMINI_CLI", "AI_AGENT", "ANDROID_WORKFLOW_HOST",
             "ANDROID_WORKFLOW_DRIVER_HOST", "ANDROID_WORKFLOW_ORCHESTRATOR_MODE", "ANTIGRAVITY_AGENT")
VSCODE = {"AI_AGENT": "github_copilot_vscode_agent", "COPILOT_CLI": "1", "COPILOT_AGENT_SESSION_ID": "chat-1"}
EDITOR = {"pid": 4242, "name": "copilot-runtime"}
OTHER_EDITOR = {"pid": 5353, "name": "copilot-runtime"}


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
        self.editor = EDITOR
        self.alive = {EDITOR["pid"], OTHER_EDITOR["pid"]}
        for patch in (mock.patch.object(copilot, "_runtime_process", side_effect=lambda: self.editor),
                      mock.patch.object(locks, "_host_gone", side_effect=self.gone)):
            patch.start()
            self.addCleanup(patch.stop)

    def gone(self, mark: dict) -> bool:
        return bool(mark.get("pid")) and mark["pid"] not in self.alive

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

    def status(self, stage: str) -> str:
        return load_state(self.root)["stages"][stage]["status"]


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
            self.assertNotIn("session", load_state(self.root)["stages"]["T4"])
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


class DeadSessionTests(ChatCase):
    def test_the_same_chat_goes_on_with_a_new_implementer(self) -> None:
        with self.chat():
            self.implementing()
            answer = self.next()
            self.assertEqual(answer["next"], "wait")
            self.assertIn("CLI start", answer["if_gone"])
            self.start()
            answer = self.next()
        self.assertEqual((answer["next"], answer["agent"]), ("spawn", "aw-implementer"))
        self.assertEqual(self.status("T4"), "started")

    def test_a_new_chat_goes_on_when_the_editor_was_killed_also_with_half_the_change_made(self) -> None:
        with self.chat():
            self.implementing()
        (self.root / "app/src/main/java/com/example/ProfileScreen.kt").write_text(
            "package com.example\nclass ProfileScreen { val half = 1 }\n", encoding="utf-8")
        self.alive.discard(EDITOR["pid"])
        self.editor = OTHER_EDITOR
        with self.chat("chat-2"):
            self.start()
            answer = self.next()
        self.assertEqual((answer["next"], answer["agent"]), ("spawn", "aw-implementer"))
        self.assertIn("finish the change", answer["why"])

    def test_a_stage_that_may_still_have_its_agent_is_never_released_without_the_developer(self) -> None:
        with self.chat():
            self.implementing()
        with self.chat("chat-2"):  # the first chat's editor is still open
            self.start()
            self.assertEqual(self.status("T4"), "started")
            answer = self.next()
            self.assertEqual(answer["next"], "ask_user")
            self.assertIn("Implementer", answer["question"])
            self.assertIn("--take-over", answer["options"]["stopped"])
            self.start("--take-over")
            self.assertEqual(self.next()["agent"], "aw-implementer")

    def test_a_stage_of_another_host_or_of_an_unknown_editor_is_never_released_silently(self) -> None:
        with shell(CLAUDECODE="1"):
            self.implementing()
        with self.chat():
            self.start()
            self.assertEqual(self.status("T4"), "started")
            self.assertEqual(self.next()["next"], "ask_user")
        self.editor = None
        with shell(ANDROID_WORKFLOW_HOST="copilot"):
            self.start("--take-over")
            self.assertEqual(self.next()["agent"], "aw-implementer")
            self.start()
            self.assertEqual(self.status("T4"), "started")
            self.assertEqual(self.next()["next"], "ask_user")

    def test_start_on_another_host_releases_nothing(self) -> None:
        with self.chat():
            self.implementing()
        self.alive.clear()
        for values in ({"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}, {"CURSOR_AGENT": "1"}, {"GEMINI_CLI": "1"}):
            with shell(**values):
                self.start("--take-over")
                self.assertEqual((self.status("T4"), self.next()["next"]), ("started", "wait"), values)

    def test_an_interrupted_fix_round_is_handed_out_again_not_drafted(self) -> None:
        with self.chat():
            self.implementing()
            self.implement("val a = 1")
            self.next()
            self.gate("failed")
            self.review("approved")
            self.assertEqual(self.next()["mode"], "fix")
            time.sleep(0.01)
            self.start()
            answer = self.next()
        self.assertEqual((answer["next"], answer.get("agent"), answer.get("mode")), ("spawn", "aw-implementer", "fix"))

    def test_every_stage_that_stopped_is_handed_out_again(self) -> None:
        with self.chat():
            self.start("--risk", "medium", "--level", "standard")
            self.assertEqual(self.next()["agent"], "aw-planner")
            self.start()
            self.assertEqual(self.next()["agent"], "aw-planner")
            cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
            cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "ready",
                "--tokens", "1")
            self.assertEqual(self.next()["agent"], "aw-implementer")
            self.implement("val a = 1")
            self.assertEqual(self.next()["agent"], "aw-reviewer")
            self.start()
            self.assertEqual(self.status("T6"), "stopped")
            self.assertEqual(self.next()["agent"], "aw-reviewer")

    def test_the_second_reviewer_and_the_render_analyst_are_released_too(self) -> None:
        with self.chat():
            mark = copilot.session()
            state = {"stages": {"T4": {"status": "completed", "slices": {"S1": {"status": "started", "session": mark}}}},
                     "render": {"agent": "started", "session": mark}, "panel": {"second": "started", "session": mark}}
            self.assertEqual(copilot.release(state, self.root), ["slice S1", "Render analyst", "second Reviewer"])
        self.assertEqual((state["render"]["agent"], state["panel"]["second"]), ("stopped", "stopped"))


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
            self.assertTrue(self.ended(answer["pid"], deadline), "the gate is still running")

    def ended(self, pid: int, deadline: float) -> bool:
        """The gate still writes in the run after its report: the folder is removed only once it is over."""
        while time.monotonic() < deadline:
            try:
                if os.waitpid(pid, os.WNOHANG)[0] == pid:
                    return True
            except ChildProcessError:  # already collected by `subprocess`
                return True
            time.sleep(0.1)
        return False

    def test_a_gate_that_cannot_start_says_so(self) -> None:
        with self.chat():
            self.implementing()
            with mock.patch("android_workflow.cli.sys.executable", shutil.which("false")), self.assertRaises(ValueError):
                from android_workflow.cli import detach_gate

                detach_gate(self.root)


class ProcessTests(unittest.TestCase):
    def runtime(self, tree: dict[int, tuple[int, str]], programs: dict[int, str]) -> dict | None:
        with mock.patch.object(locks, "_process", side_effect=tree.get), mock.patch("os.getppid", return_value=10), \
                mock.patch.object(copilot, "_program", side_effect=lambda pid: programs.get(pid, "")):
            return copilot._runtime_process()

    def test_the_editor_process_is_found_above_the_shell(self) -> None:
        self.assertEqual(self.runtime({10: (11, "bash"), 11: (12, "copilot-runtime"), 12: (1, "code")}, {}),
                         {"pid": 11, "name": "copilot-runtime"})
        self.assertEqual(self.runtime({10: (11, "bash"), 11: (1, "MainThread")}, {11: "copilot"}),
                         {"pid": 11, "name": "MainThread"})

    def test_no_copilot_above_the_command_is_no_process(self) -> None:
        self.assertIsNone(self.runtime({10: (11, "bash"), 11: (1, "studio")}, {}))


if __name__ == "__main__":
    unittest.main()

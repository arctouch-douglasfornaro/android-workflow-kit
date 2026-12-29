"""A ticket driven from a GitHub Copilot chat: which host it is, who runs the loop, how it waits, and what
happens to a stage whose session died."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_decide  # first: it sets the throwaway folders every import reads

from android_workflow import copilot, decide, device_jobs, driver, locks
from android_workflow.cli import agent_host, load_state, main, read_json, run_lock, save_state, source_fingerprint
from android_workflow.paths import STATE_HOME_ENV, cache_dir, current_ticket_id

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

    def test_android_studio_is_recognized_by_what_its_agent_sets_and_not_by_the_ide_terminal(self) -> None:
        self.assertEqual(self.host(AI_AGENT="github_copilot_jetbrains_agent"), "copilot")
        # The plugin sets this one in every terminal of the IDE, the developer's own included.
        self.assertIsNone(self.host(COPILOT_CLI_INSTALL_EVENT_DIR="/tmp/events"))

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
    def mode(self, configured: dict | None = None, host: str | None = None, has: tuple[str, ...] = ("claude", "codex"),
             **values: str) -> str:
        with shell(**values), mock.patch.object(driver, "config", return_value=configured or {}), \
                mock.patch("shutil.which", side_effect=lambda name, **_: name if name in has else None):
            return driver.mode(Path("/app"), host)

    def test_only_claude_code_and_codex_start_a_driver_by_default(self) -> None:
        for values in ({"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}):
            self.assertEqual(self.mode(**values), "driver", values)
        for values in (VSCODE, {"CURSOR_AGENT": "1"}, {"GEMINI_CLI": "1"}, {"ANDROID_WORKFLOW_HOST": "other"}, {}):
            self.assertEqual(self.mode(**values), "llm", values)

    def test_what_the_developer_configured_wins(self) -> None:
        self.assertEqual(self.mode({"mode": "driver"}, **VSCODE), "driver")
        self.assertEqual(self.mode({"mode": "llm"}, CLAUDECODE="1"), "llm")
        self.assertEqual(self.mode(ANDROID_WORKFLOW_ORCHESTRATOR_MODE="driver", **VSCODE), "driver")
        self.assertEqual(self.mode(host="codex", **VSCODE), "driver")
        self.assertEqual(self.mode({"host": "codex"}, **VSCODE), "driver")
        self.assertEqual(self.mode({"host": "codex", "mode": "llm"}, **VSCODE), "llm")
        self.assertEqual(self.mode({"mode": "driver"}, ANDROID_WORKFLOW_ORCHESTRATOR_MODE="auto", **VSCODE), "llm")
        self.assertEqual(self.mode(ANDROID_WORKFLOW_DRIVER_HOST="claude", **VSCODE), "driver")
        with self.assertRaisesRegex(ValueError, "auto, driver or llm"):
            self.mode({"mode": "other"})

    def test_a_driver_nobody_asked_for_and_that_cannot_run_leaves_the_loop_to_the_session(self) -> None:
        self.assertEqual(self.mode(has=("codex",), CLAUDECODE="1"), "llm")
        self.assertEqual(self.mode(has=("claude",), CODEX_THREAD_ID="t"), "llm")
        self.assertEqual(self.mode({"mode": "auto"}, has=()), "llm")

    def test_a_driver_that_was_asked_for_is_never_dropped_in_silence(self) -> None:
        for configured, host, values in (
                ({"mode": "driver"}, None, {}), ({"host": "codex"}, None, {}), ({}, "claude", {}),
                ({}, None, {"ANDROID_WORKFLOW_DRIVER_HOST": "codex"}),
                ({}, None, {"ANDROID_WORKFLOW_ORCHESTRATOR_MODE": "driver"})):
            for session in ({}, {"CURSOR_AGENT": "1"}, {"GEMINI_CLI": "1"}, {"CLAUDECODE": "1"}):
                self.assertEqual(self.mode(configured, host, has=(), **session, **values), "driver",
                                 (configured, host, values, session))


class SessionOrDriverTests(unittest.TestCase):
    """What `CLI run` answers, and starts, in each session."""

    setUp, tearDown = test_decide.RunTests.setUp, test_decide.RunTests.tearDown

    def run_ticket(self, *extra: str, has: bool = False, **values: str) -> tuple[int, dict, str]:
        return self.command("--id", "D-1", "--title", "Change the title", *extra, has=has, **values)

    def command(self, *args: str, has: bool = False, **values: str) -> tuple[int, dict, str]:
        out, said = io.StringIO(), io.StringIO()
        with shell(**values), mock.patch.object(driver, "installed", return_value=has), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(said):
            code = main(["run", "--target", self.target, *args])
        return code, json.loads(out.getvalue() or "{}"), said.getvalue()

    def started(self) -> list[Path]:
        return list((self.root / ".ai" / "workflow").glob("driver-*"))

    def test_a_session_of_another_tool_keeps_the_ticket_although_claude_is_installed(self) -> None:
        for values in ({"CURSOR_AGENT": "1"}, {"GEMINI_CLI": "1"}, {}):
            code, answer, _ = self.run_ticket(has=True, **values)
            self.assertEqual((code, answer["status"]), (0, "llm"), values)
            self.assertIn("with its own agents", answer["why"])
            self.assertEqual("note" in answer, not values)  # only where nothing says which chat this is
        self.assertIn("ANDROID_WORKFLOW_HOST=copilot", answer["note"])
        self.assertIn("--host claude", answer["terminal"])
        self.assertEqual(self.started(), [])

    def test_a_claude_chat_without_its_command_keeps_the_ticket(self) -> None:
        code, answer, _ = self.run_ticket(CLAUDECODE="1")
        self.assertEqual((code, answer["status"]), (0, "llm"))
        self.assertIn("`claude` is not on PATH", answer["why"])
        self.assertEqual(self.started(), [])

    def driven(self, **state: object) -> None:
        cli("start", "--target", self.target, "--id", "D-1", "--title", "Change the title")
        folder = self.root / ".ai" / "workflow" / "D-1" / driver.FOLDER
        folder.mkdir(exist_ok=True)
        (folder / driver.STATE_FILE).write_text(json.dumps({"host": "codex", **state}), encoding="utf-8")

    def resumed(self, **values: str) -> tuple[dict, list[str]]:
        """`CLI run --target T` on the run, with the driver it would start."""
        with mock.patch.object(driver, "detach", return_value=7) as detach:
            answer = self.command("--detach", has=True, **values)[1]
        return answer, detach.call_args.args[1] if detach.called else []

    def test_a_driver_that_was_asked_for_is_resumed_on_its_host_without_the_flag(self) -> None:
        self.driven(asked=True, pid=None)
        for values in ({"CURSOR_AGENT": "1"}, {}):
            answer, argv = self.resumed(**values)
            self.assertEqual(answer["status"], "started", values)
            self.assertEqual(argv[argv.index("--host") + 1], "codex")
        self.driven(asked=False, pid=None)  # the default of a Claude Code or Codex chat, now closed
        self.assertEqual(self.resumed(CURSOR_AGENT="1")[0]["status"], "llm")

    def test_a_driver_another_session_started_is_followed_while_it_is_alive(self) -> None:
        self.driven(asked=False, pid=os.getppid())
        answer, argv = self.resumed(CURSOR_AGENT="1")
        self.assertEqual((answer["status"], answer["pid"], argv), ("running", os.getppid(), []))
        self.assertEqual(self.run_ticket("--id", "D-2", has=True, CURSOR_AGENT="1")[1]["status"], "llm")  # another ticket

    def test_reopening_another_ticket_uses_its_driver(self) -> None:
        self.driven(asked=True)
        cli("start", "--target", self.target, "--id", "D-2", "--title", "Another change")
        self.assertEqual(current_ticket_id(self.root), "D-2")
        with mock.patch.object(driver, "detach", return_value=7) as detach:
            code, answer, _ = self.run_ticket("--detach", has=True, CURSOR_AGENT="1")
        self.assertEqual((code, answer["status"], current_ticket_id(self.root)), (0, "started", "D-1"))
        argv = detach.call_args.args[1]
        self.assertEqual(argv[argv.index("--host") + 1], "codex")

    def test_reopening_uses_the_hosts_current_explicit_configuration(self) -> None:
        self.driven(asked=True)
        config = self.root / ".ai" / "android-workflow.json"
        original = read_json(config) if config.is_file() else {}
        config.write_text(json.dumps({**original, "orchestrator": {"host": "claude"}}), encoding="utf-8")
        answer, argv = self.resumed(CURSOR_AGENT="1")
        self.assertEqual(answer["status"], "started")
        self.assertNotIn("--host", argv)  # the child reads the current project config

    def test_the_driver_records_whether_it_was_asked_for(self) -> None:
        self.driven()
        for extra, values, asked in ((["--host", "claude"], {}, True), ([], {}, True),
                                     (["--by-default"], {"CLAUDECODE": "1"}, False)):
            with mock.patch.object(driver.Driver, "drive", autospec=True, side_effect=lambda one: one.save() or {}):
                self.command("--serve", *extra, has=True, **values)
            self.assertIs(driver.driver_state(self.root)["asked"], asked)

    def test_a_driver_that_reloads_keeps_whether_it_was_asked_for(self) -> None:
        self.driven()
        for asked in (True, False):
            before = driver.Driver(self.root, host=driver.host_for(self.root, "claude"), asked=asked)
            argv = before.reload_args()
            with mock.patch.object(driver.Driver, "drive", autospec=True, side_effect=lambda one: one.save() or {}):
                self.command(*argv[argv.index("--serve"):], has=True, CLAUDECODE="1")
            self.assertIs(driver.driver_state(self.root)["asked"], asked)

    def test_a_driver_asked_for_is_an_error_that_says_how_to_go_on(self) -> None:
        for extra, values, asked in (
                (["--host", "codex"], {}, "--host codex"), (["--serve"], {}, "--serve"),
                ([], {"ANDROID_WORKFLOW_ORCHESTRATOR_MODE": "driver"}, "ANDROID_WORKFLOW_ORCHESTRATOR_MODE=driver")):
            code, _, error = self.run_ticket(*extra, **values)
            self.assertEqual(code, 2, asked)
            self.assertIn(f"the driver ({asked})", error)
            self.assertIn("not on PATH: nothing was started", error)
            self.assertIn("`ANDROID_WORKFLOW_ORCHESTRATOR_MODE=llm` before it", error)
            if "--serve" in extra:
                self.assertIn("without `--serve`", error)
            retry_args = [arg for arg in extra if arg != "--serve"]
            code, answer, _ = self.run_ticket(*retry_args, ANDROID_WORKFLOW_ORCHESTRATOR_MODE="llm")
            self.assertEqual((code, answer["status"]), (0, "llm"))
        self.assertEqual(self.started(), [])

    def test_a_missing_driver_configured_in_copilot_is_an_error(self) -> None:
        config = self.root / ".ai" / "android-workflow.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({"orchestrator": {"host": "codex"}}), encoding="utf-8")
        code, _, error = self.run_ticket(**VSCODE)
        self.assertEqual(code, 2)
        self.assertIn("orchestrator.host: codex", error)
        self.assertIn("`codex`, which is not on PATH", error)
        self.assertEqual(self.started(), [])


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


class DeviceWaitTests(ChatCase):
    BUSY = {"next": "wait_device", "why": "every device is in use: emu-1 (T-9)",
            "command": "CLI emulator --target TARGET --wait-free", "then": "CLI next --target TARGET"}
    NO_BASE = {"next": "wait_prebuild", "why": "no base APK yet: build the base for the late before capture",
               "command": "CLI prebuild --target TARGET --force --wait", "then": "CLI next --target TARGET"}
    FOLLOWED = "CLI next --target TARGET --wait --timeout 90"

    def answered(self, answer: dict) -> dict:
        return copilot.foreground(self.root, dict(answer))

    def test_what_has_to_start_is_started_and_what_already_runs_is_followed(self) -> None:
        with self.chat():
            self.assertEqual(self.answered(self.NO_BASE)["command"], "CLI prebuild --target TARGET --force --wait --timeout 90")
            self.assertEqual(self.answered(self.BUSY)["command"], "CLI emulator --target TARGET --wait-free --timeout 90")
            for answer in ({**self.NO_BASE, "why": "the base build is still running; the before capture needs it"},
                           {**self.BUSY, "why": f"{decide.BOOTING}: emulator-5554"}):
                self.assertTrue(decide.watchable(answer))
                self.assertEqual(self.answered(answer)["command"], self.FOLLOWED)

    def test_a_time_limit_of_the_answer_is_replaced_not_repeated(self) -> None:
        with self.chat():
            answer = self.answered({**self.NO_BASE, "command": "CLI prebuild --target TARGET --wait --timeout 900"})
        self.assertEqual(answer["command"], "CLI prebuild --target TARGET --wait --timeout 90")

    def test_the_copilot_chat_keeps_a_shorter_explicit_wait(self) -> None:
        command = self.BUSY["command"] + " --timeout 2.5"
        with self.chat():
            self.assertEqual(self.answered({**self.BUSY, "command": command})["command"], command)

    def test_wait_free_does_not_sleep_past_its_deadline(self) -> None:
        from android_workflow import emulator

        with mock.patch.object(emulator, "claim", return_value={"status": "busy"}), \
                mock.patch.object(emulator.time, "monotonic", side_effect=[10, 10, 12.5]), \
                mock.patch.object(emulator.time, "sleep") as sleep:
            result = emulator.wait_free(self.root, timeout=2.5)
        self.assertEqual(result["status"], "busy")
        sleep.assert_called_once_with(2.5)

    def test_a_gate_queued_for_a_build_slot_is_still_waited_for(self) -> None:
        queued = {"next": "wait", "why": f"{decide.GATE_RUNNING}; gate (app) waits for a build slot (4s so far; held by x)"}
        self.assertTrue(decide.watchable(queued))
        with self.chat():
            self.assertEqual(self.answered(queued)["command"], self.FOLLOWED)

    def test_the_device_build_beside_the_gate_answers_at_once(self) -> None:
        with self.chat():
            answer = self.answered({"next": "checks", "command": "CLI gate --target TARGET",
                                    "also": ["CLI device build --target TARGET (background: the APK)", "CLI emulator --target TARGET"]})
        self.assertEqual(answer["also"], ["CLI device build --target TARGET --detach", "CLI emulator --target TARGET"])

    def test_no_other_host_sees_a_change(self) -> None:
        also = {"next": "checks", "command": "CLI gate --target TARGET", "also": ["CLI device build --target TARGET (background: x)"]}
        for values in ({}, {"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}, {"CURSOR_AGENT": "1"}, {"GEMINI_CLI": "1"}):
            for answer in (self.BUSY, self.NO_BASE, also, {"next": "replay_before", "command": "x", "then": "y"}):
                with shell(**values):
                    self.assertEqual(self.answered(answer), answer, values)

    def test_a_wait_an_agent_asks_for_comes_back_in_time_to_be_repeated(self) -> None:
        limits = []

        def wait_free(target: Path, timeout: float | None = None, need: dict | None = None) -> dict:
            limits.append(timeout)
            return {"status": "busy", "serial": None}

        self.start()
        with mock.patch("android_workflow.emulator.wait_free", side_effect=wait_free):
            with self.chat():
                answer = cli("emulator", "--target", self.target, "--wait-free", "--for", "tablet")
                self.assertEqual(answer["status"], "waiting")
                self.assertIn("again", answer["then"])
                self.assertEqual(cli("emulator", "--target", self.target, "--wait-free", "--timeout", "90")["status"], "busy")
            with shell(CLAUDECODE="1"):
                self.assertEqual(cli("emulator", "--target", self.target, "--wait-free")["status"], "busy")
        self.assertEqual(limits, [90, 90, None])

    def test_the_late_before_waits_for_a_busy_device_then_replays(self) -> None:
        self.start()
        folder = self.rundir / "media" / "flows"
        folder.mkdir(parents=True)
        (folder / "screen.yaml").write_text("appId: com.example.app\n---\n- launchApp\n", encoding="utf-8")
        spec = {"surfaces": ["ui"]}
        busy = {"status": "busy", "reason": "the emulator pool is full"}
        ready = {"status": "ready", "serial": "emu-1"}
        with self.chat(), mock.patch("android_workflow.prebuild.current_status", return_value={"status": "passed"}), \
                mock.patch("android_workflow.emulator.claim", side_effect=[busy, ready, busy]):
            answer = decide._late_before(self.root, self.rundir, spec, load_state(self.root), True)
            self.assertEqual(answer["next"], "wait_device")
            self.assertIn("--wait-free --timeout 90", self.answered(answer)["command"])
            answer = decide._late_before(self.root, self.rundir, spec, load_state(self.root), True)
            self.assertEqual(answer["next"], "replay_before")
            self.assertIn("--serial emu-1 --phase before", answer["command"])
            (self.rundir / decide.DECISIONS_FILE).write_text(
                json.dumps({"next": "wait_device", "at": time.time() - 3600}) + "\n", encoding="utf-8")
            self.assertIsNone(decide._late_before(self.root, self.rundir, spec, {}, True))
            self.assertIn("the emulator pool is full", load_state(self.root)["device_before"])


class DeviceJobTests(ChatCase):
    """`device build` with a real process: its build command waits for a file this test writes."""

    JOB_TIMEOUT = 120

    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.object(copilot, "WAIT_BLOCK", 1)
        patch.start()
        self.addCleanup(patch.stop)
        self.start("--level", "express")
        self.go, self.builds = self.rundir / "go", self.rundir / "builds"
        folder = cache_dir(self.root)
        folder.mkdir(parents=True, exist_ok=True)
        apk = "app/build/outputs/apk/debug"
        self.source = self.root / "app/src/main/java/com/example/ProfileScreen.kt"
        (folder / "project-config.json").write_text(json.dumps({"commands": {"build": (
            f"sh -c 'mkdir -p {apk}; cat {self.source} > {apk}/a.apk; echo x >> {self.builds}; "
            f"while [ ! -f {self.go} ]; do sleep 0.1; done'")}}), encoding="utf-8")

    def tearDown(self) -> None:
        self.finish()  # a build still at work writes in the run's folder
        super().tearDown()

    def finish(self) -> dict:
        self.go.touch()
        deadline = time.monotonic() + self.JOB_TIMEOUT
        while device_jobs._alive(self.record()) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(device_jobs._alive(self.record()), "device build did not finish")
        return self.record()

    def record(self) -> dict:
        return device_jobs._read(self.rundir / device_jobs.FOLDER / "build.json")

    def build(self, *extra: str) -> dict:
        return cli("device", "build", "--target", self.target, *extra)

    def completed_build(self) -> dict:
        deadline = time.monotonic() + self.JOB_TIMEOUT
        with mock.patch.object(copilot, "WAIT_BLOCK", 5):
            while time.monotonic() < deadline:
                answer = self.build()
                if answer.get("status") != "running":
                    return answer
        self.fail("device build did not return its result")

    def test_a_long_build_answers_in_time_and_the_same_command_follows_it_to_its_result(self) -> None:
        with self.chat():
            first = self.build()
            self.assertEqual(first["status"], "running")
            self.assertIn("same command again", first["then"])
            self.assertEqual(self.build()["status"], "running")
            self.finish()
            self.assertEqual(self.completed_build()["status"], "passed")
            self.assertEqual(self.builds.read_text(encoding="utf-8").count("x"), 1)
            self.assertTrue(self.completed_build()["cached"])  # a result is handed over once

    def test_a_result_nobody_asked_for_is_not_the_answer_of_a_later_source(self) -> None:
        with self.chat():
            self.assertEqual(self.build("--detach")["then"], "go on: it runs by itself")
            self.finish()
            self.source.write_text("package com.example\nclass B\n", encoding="utf-8")
            self.assertEqual(self.completed_build()["status"], "passed")
        self.assertEqual(self.builds.read_text(encoding="utf-8").count("x"), 2)

    def test_a_build_edited_while_running_is_not_delivered_for_the_new_source(self) -> None:
        with self.chat():
            self.assertEqual(self.build("--detach")["status"], "running")
            deadline = time.monotonic() + self.JOB_TIMEOUT
            while not self.builds.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(self.builds.is_file(), "the build never read the original source")
            self.source.write_text("package com.example\nclass C\n", encoding="utf-8")
            self.finish()
            answer = self.completed_build()
        self.assertEqual(answer["fingerprint"], source_fingerprint(self.root))
        self.assertEqual(Path(answer["apk"]).read_bytes(), self.source.read_bytes())
        self.assertEqual(self.builds.read_text(encoding="utf-8").count("x"), 2)

    STAMP = "app/src/main/java/com/example/Stamp.kt"

    def stamping_build(self, stamp: str = STAMP) -> None:
        """The build also writes a source file, another content each time."""
        path = cache_dir(self.root) / "project-config.json"
        mark = f"echo x >> {self.builds}"
        command = read_json(path)["commands"]["build"].replace(mark, f"{mark}; cp {self.builds} {stamp}", 1)
        path.write_text(json.dumps({"commands": {"build": command}}), encoding="utf-8")

    def test_a_build_that_rewrites_a_source_answers_its_retry_which_runs_away_from_the_ticket(self) -> None:
        self.stamping_build()
        self.go.touch()
        with self.chat():
            answer = self.completed_build()
        self.assertEqual(answer["status"], "passed")
        self.assertEqual(self.builds.read_text(encoding="utf-8").count("x"), 2)
        self.assertIn(self.STAMP, answer["note"])
        self.assertEqual((self.root / self.STAMP).read_text(encoding="utf-8"), "x\n")  # the first build's, not the retry's

    def test_a_source_of_the_ticket_rewritten_during_both_builds_stops_with_stale_inputs(self) -> None:
        self.stamping_build(str(self.root / self.STAMP))  # in the ticket's checkout, wherever the build runs
        self.go.touch()
        with self.chat():
            answer = self.completed_build()
        self.assertEqual(answer["status"], "stale_inputs")
        self.assertEqual(self.builds.read_text(encoding="utf-8").count("x"), 2)
        self.assertEqual(answer["changed_inputs"], [f"source:{self.STAMP}"])
        self.assertNotIn("apk", answer)

    def test_an_edit_after_a_build_that_rewrites_a_source_is_built(self) -> None:
        path = cache_dir(self.root) / "project-config.json"
        original_config = path.read_text(encoding="utf-8")
        self.stamping_build()
        with self.chat():
            for _ in range(2):  # the first build and its repeat, whose result nobody reads
                self.build("--detach")
                self.finish()
            self.assertTrue(self.record()["again"])
            self.source.write_text("package com.example\nclass D\n", encoding="utf-8")
            path.write_text(original_config, encoding="utf-8")  # the next build no longer rewrites the stamp
            answer = self.completed_build()
        self.assertEqual(answer["status"], "passed")
        self.assertEqual(Path(answer["apk"]).read_bytes(), self.source.read_bytes())
        self.assertEqual(self.builds.read_text(encoding="utf-8").count("x"), 3)

    def test_an_edit_during_the_retry_cannot_report_a_successful_build(self) -> None:
        from android_workflow.cli import main

        self.stamping_build()
        original = self.source.read_bytes()
        with self.chat():
            self.build("--detach")
            self.finish()
            self.go.unlink()
            self.build("--detach")
            self.assertTrue(self.record()["again"])
            deadline = time.monotonic() + self.JOB_TIMEOUT
            while self.builds.read_text(encoding="utf-8").count("x") == 1 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertEqual(self.builds.read_text(encoding="utf-8").count("x"), 2)
            self.source.write_bytes(original + b"\n// edited during the retry\n")
            job = self.finish()
            worker_answer = device_jobs._read(Path(job["out"]))
            self.assertEqual(worker_answer["status"], "stale_inputs")
            self.assertNotIn("apk", worker_answer)
            self.assertEqual((self.rundir / "device-build.apk").read_bytes(), original)
            with mock.patch("builtins.print") as output:
                self.assertEqual(main(["device", "build", "--target", self.target]), 1)
            answer = json.loads(output.call_args.args[0])
        self.assertEqual(answer["status"], "stale_inputs")
        self.assertIn(f"source:{self.source.relative_to(self.root)}", answer["changed_inputs"])
        self.assertNotIn("apk", answer)

    def test_the_job_knows_the_chats_process_it_no_longer_runs_under(self) -> None:
        with self.chat():
            self.build("--detach")
        env = Path(f"/proc/{self.record()['pid']}/environ")
        if not env.is_file():
            self.skipTest("no /proc")
        kept = dict(item.split("=", 1) for item in env.read_text(encoding="utf-8").split("\0") if "=" in item)
        with mock.patch.dict(os.environ, {copilot.JOB_ENV: kept[copilot.JOB_ENV]}):
            self.assertEqual(ProcessTests.real_runtime(), EDITOR)

    def test_a_failure_keeps_its_exit_code_and_a_killed_job_says_so(self) -> None:
        from android_workflow.cli import main

        with self.chat():
            (cache_dir(self.root) / "project-config.json").write_text(json.dumps({"commands": {"build": "false"}}), encoding="utf-8")
            self.build("--detach")
            self.finish()
            with mock.patch("builtins.print"):
                self.assertEqual(main(["device", "build", "--target", self.target]), 1)
            path = self.rundir / device_jobs.FOLDER / "build.json"
            record = device_jobs._read(path)
            device_jobs._write(path, {key: value for key, value in record.items() if key not in {"code", "delivered", "inputs"}})
            with self.assertRaisesRegex(ValueError, "stopped before it ended"):
                device_jobs._follow(self.root, path, self.args(), [], False)

    def args(self):
        from android_workflow.cli import parse_args

        return parse_args(["device", "build", "--target", self.target])

    def test_another_host_and_a_run_a_driver_conducts_build_in_the_call(self) -> None:
        self.go.touch()
        with shell(CLAUDECODE="1"):
            self.assertEqual(self.build()["status"], "passed")
        with self.chat(), mock.patch("android_workflow.conductor.status", return_value={"status": "claimed"}):
            self.assertEqual(self.build()["status"], "passed")
        self.assertEqual(self.record(), {})

    def test_the_before_replay_still_at_work_is_followed_not_skipped(self) -> None:
        path = self.rundir / device_jobs.FOLDER / "device.json"
        path.parent.mkdir()
        record = {"action": "replay", "phase": "before", "serial": "emu-1", "pid": os.getpid(),
                  "name": (locks._process(os.getpid()) or (0, None))[1]}
        state = {"device_before": "late: replaying"}
        device_jobs._write(path, record)
        answer = decide._late_before(self.root, self.rundir, {"surfaces": ["ui"]}, state, False)
        self.assertEqual((answer["next"], "--serial emu-1 --phase before" in answer["command"]), ("replay_before", True))
        device_jobs._write(path, {**record, "code": 0})
        self.assertIsNone(decide._late_before(self.root, self.rundir, {"surfaces": ["ui"]}, state, False))

    def test_editing_a_maestro_helper_invalidates_an_unread_replay_result(self) -> None:
        from android_workflow.cli import parse_args

        folder = self.rundir / "media" / "flows"
        folder.mkdir(parents=True)
        (folder / "screen.yaml").write_text("appId: com.example.app\n---\n- runFlow: _nav.yaml\n", encoding="utf-8")
        helper = folder / "_nav.yaml"
        helper.write_text("- tapOn: Open\n", encoding="utf-8")
        words = ["device", "replay", "--target", self.target]
        args = parse_args(words)
        path = self.rundir / device_jobs.FOLDER / "device.json"
        path.parent.mkdir()
        spec = json.dumps({key: str(value) for key, value in vars(args).items() if key != "detach"}, sort_keys=True)
        out = path.with_suffix(".out")
        out.write_text('{"status":"passed"}', encoding="utf-8")
        device_jobs._write(path, {"text": spec, "action": "replay", "code": 0, "out": str(out),
                                  "inputs": device_jobs._inputs(self.root, args)})
        helper.write_text("- tapOn: Details\n", encoding="utf-8")
        with mock.patch.object(device_jobs, "_start", return_value={"text": spec, "action": "replay",
                                                                   "started_at": time.time(), "log": ""}) as start:
            answer, _ = device_jobs._follow(self.root, path, args, words, detach=True)
        self.assertEqual(answer["status"], "running")
        start.assert_called_once()

    def test_a_repo_file_and_a_maestro_flow_of_the_same_name_both_affect_the_replay(self) -> None:
        from android_workflow.cli import parse_args

        folder = self.rundir / "media" / "flows"
        folder.mkdir(parents=True)
        (folder / "screen.yaml").write_text("appId: com.example.app\n---\n- launchApp\n", encoding="utf-8")
        repo_file = self.root / "flows/screen.yaml"
        repo_file.parent.mkdir()
        repo_file.write_text("initial content\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "flows/screen.yaml"], check=True)
        args = parse_args(["device", "replay", "--target", self.target])
        before = device_jobs._inputs(self.root, args)
        repo_file.write_text("edited content\n", encoding="utf-8")
        self.assertEqual(device_jobs._changed(before, device_jobs._inputs(self.root, args)), ["source:flows/screen.yaml"])


class LeaseTests(unittest.TestCase):
    """A device taken from a Copilot chat goes back when that Copilot process is gone, as with the other hosts."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patch = mock.patch.dict(os.environ, {STATE_HOME_ENV: folder.name})
        patch.start()
        self.addCleanup(patch.stop)
        self.runs = []
        for name in ("A-1", "B-1"):
            run = Path(folder.name) / name
            run.mkdir()
            (run / "run-state.json").write_text(json.dumps({"stages": {"T7": {"status": "started"}}, "updated_at": time.time()}),
                                                encoding="utf-8")
            self.runs.append(run)
        self.editor = subprocess.Popen(["sleep", "60"])
        self.addCleanup(self.editor.wait)
        self.addCleanup(self.editor.kill)

    def lease(self, **values: str) -> dict:
        with shell(**{STATE_HOME_ENV: os.environ[STATE_HOME_ENV]}, **values), \
                mock.patch.object(copilot, "_runtime_process", return_value={"pid": self.editor.pid, "name": "sleep"}):
            return locks.acquire("emu-1", self.runs[0])

    def test_the_next_ticket_gets_the_device_once_the_copilot_process_is_gone(self) -> None:
        self.assertEqual(self.lease(**VSCODE)["host"], {"pid": self.editor.pid, "name": "sleep"})
        self.assertEqual(locks.free_serials(["emu-1"], self.runs[1]), [])
        self.editor.kill()
        self.editor.wait()
        self.assertEqual(locks.free_serials(["emu-1"], self.runs[1]), ["emu-1"])

    def test_no_other_host_takes_the_copilot_process(self) -> None:
        for values in ({"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}, {"CURSOR_AGENT": "1"}, {"GEMINI_CLI": "1"}):
            with mock.patch.object(locks, "_process", return_value=(1, "claude")):
                self.assertEqual(self.lease(**values)["host"]["name"], "claude", values)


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
    real_runtime = staticmethod(copilot._runtime_process)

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

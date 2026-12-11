"""`next --returned` (log the agent that came back and answer in one call) and `next --wait`."""
from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest import mock

import test_decide
from android_workflow import decide
from android_workflow.cli import main, read_json
from android_workflow.paths import run_dir
from test_workflow import AndroidProject, fake_gradle_project

SCREEN = test_decide.SCREEN


def run(*args: str) -> tuple[int, dict, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(list(args))
    text = out.getvalue()
    return code, (json.loads(text[text.index("{"):]) if "{" in text else {}), err.getvalue()


class Run:
    """An express run whose Implementer `next` has just handed out (logged `started`)."""

    def __init__(self) -> None:
        self.project = AndroidProject()

    def __enter__(self) -> "Run":
        self.root = self.project.__enter__()
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen\n", encoding="utf-8")
        fake_gradle_project(self.root, {})
        self.target = str(self.root)
        run("start", "--target", self.target, "--id", "D-1", "--title", "Change ProfileScreen title",
            "--type", "chore", "--level", "express")
        run("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "ui")
        assert run("next", "--target", self.target)[1]["agent"] == "aw-implementer"
        return self

    def __exit__(self, *exc: object) -> None:
        self.project.__exit__(None, None, None)

    @property
    def rundir(self) -> Path:
        return run_dir(self.root)

    def implement(self) -> None:
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen { val a = 1 }\n", encoding="utf-8")
        (self.rundir / "implementation-notes.md").write_text("# Decisions\n\nDone.\n", encoding="utf-8")

    def lines(self, name: str) -> list[str]:
        path = self.rundir / name
        return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


class ReturnedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.device = mock.patch("android_workflow.emulator.status", return_value=test_decide.NO_DEVICE)
        self.device.start()

    def tearDown(self) -> None:
        self.device.stop()

    def test_returned_records_what_log_then_next_records(self) -> None:
        with Run() as one:
            one.implement()
            run("log", "--target", one.target, "--stage", "Implementer", "--status", "completed",
                "--note", "done", "--tokens", "7")
            separate = run("next", "--target", one.target)[1]
            separate_state = read_json(one.rundir / "run-state.json")
            separate_metrics = read_json(one.rundir / "stage-metrics.json")["stages"]["T4"]
            separate_rows = [line.split("|")[2:] for line in one.lines("stage-log.md") if "Implementer" in line]
        with Run() as two:
            two.implement()
            code, together, _ = run("next", "--target", two.target, "--returned", "Implementer",
                                    "--note", "done", "--tokens", "7")
            together_state = read_json(two.rundir / "run-state.json")
            together_metrics = read_json(two.rundir / "stage-metrics.json")["stages"]["T4"]
            together_rows = [line.split("|")[2:] for line in two.lines("stage-log.md") if "Implementer" in line]
        self.assertEqual(code, 0)
        self.assertEqual(together["returned"], {"stage": "Implementer", "status": "completed"})
        self.assertEqual((together["next"], together.get("agent")), (separate["next"], separate.get("agent")))
        for key in ("status", "current_stage"):
            self.assertEqual(together_state.get(key), separate_state.get(key))
        self.assertEqual(together_state["stages"]["T4"], separate_state["stages"]["T4"])
        for key in ("attempts", "tokens", "round_tokens", "status"):
            self.assertEqual(together_metrics.get(key), separate_metrics.get(key), key)
        self.assertEqual(together_rows, separate_rows)  # the same rows (time column left out)

    def test_a_stage_next_is_not_waiting_for_is_refused_and_nothing_moves(self) -> None:
        with Run() as one:
            one.implement()
            before = (one.lines("stage-log.jsonl"), one.lines("decisions.jsonl"))
            code, answer, error = run("next", "--target", one.target, "--returned", "Reviewer", "--tokens", "1")
            after = (one.lines("stage-log.jsonl"), one.lines("decisions.jsonl"))
            setup = run("next", "--target", one.target, "--returned", "Setup")[0]
        self.assertEqual(code, 2)
        self.assertEqual(answer, {})
        self.assertIn("Reviewer is not running", error)
        self.assertEqual(after, before)
        self.assertEqual(setup, 2)

    def test_a_refused_log_stops_before_the_answer(self) -> None:
        with Run() as one:  # the Implementer returned without its notes: `log` refuses, so `next` does not run
            before = one.lines("decisions.jsonl")
            code, answer, _ = run("next", "--target", one.target, "--returned", "Implementer", "--tokens", "1")
            after = one.lines("decisions.jsonl")
            stage = (read_json(one.rundir / "run-state.json").get("stages") or {}).get("T4") or {}
        self.assertEqual(code, 2)
        self.assertEqual(answer, {})
        self.assertEqual(after, before)
        self.assertIn(stage.get("status"), {"started", "running"})

    def test_returned_options_need_returned_and_no_dry_run(self) -> None:
        with Run() as one:
            self.assertEqual(run("next", "--target", one.target, "--note", "x")[0], 2)
            self.assertEqual(run("next", "--target", one.target, "--dry-run", "--returned", "Implementer")[0], 2)
            self.assertEqual(run("next", "--target", one.target, "--dry-run", "--wait")[0], 2)


class WaitTests(unittest.TestCase):
    BUILDING = {"next": "wait_prebuild", "why": "the base build is still running; the before capture needs it"}
    BOOTING = {"next": "wait_device", "why": decide.BOOTING + ": emulator-5556"}

    def setUp(self) -> None:
        self.poll = mock.patch.object(decide, "WAIT_POLL_SECONDS", 0.01)
        self.poll.start()

    def tearDown(self) -> None:
        self.poll.stop()

    @staticmethod
    def decider(answers: list[dict]) -> tuple[list[bool], object]:
        calls: list[bool] = []

        def decide_fn(record: bool) -> dict:
            calls.append(record)
            return dict(answers[min(len(calls) - 1, len(answers) - 1)])
        return calls, decide_fn

    def test_it_blocks_until_the_build_ends_and_records_once(self) -> None:
        calls, fn = self.decider([self.BUILDING, self.BOOTING, {"next": "replay_before"}, {"next": "replay_before"}])
        answer = decide.answer_after(Path("."), fn, wait=30)
        self.assertEqual(answer["next"], "replay_before")
        self.assertEqual(calls, [False, False, False, True])  # only the answer it returns is recorded

    def test_at_the_timeout_it_returns_the_same_wait(self) -> None:
        calls, fn = self.decider([self.BUILDING])
        answer = decide.answer_after(Path("."), fn, wait=0.05)
        self.assertEqual(answer["next"], "wait_prebuild")
        self.assertEqual(calls.count(True), 1)
        self.assertEqual(calls[-1], True)

    def test_an_agent_at_work_or_a_wait_that_needs_its_command_returns_at_once(self) -> None:
        for waiting in ({"next": "wait", "why": "the Implementer is working", "agent": "aw-implementer"},
                        {"next": "wait_prebuild", "why": "no base APK yet: build the base for the late before capture"},
                        {"next": "wait_device", "why": "every device is in use: emulator-5554 (D-2)"},
                        {**self.BUILDING, "also": ["CLI emulator --target TARGET"]}):
            calls, fn = self.decider([waiting])
            with mock.patch.object(decide.time, "sleep") as sleep:
                self.assertEqual(decide.answer_after(Path("."), fn, wait=60)["next"], waiting["next"])
            sleep.assert_not_called()
            self.assertEqual(calls, [False, True])

    def test_the_wait_is_capped_under_the_shell_tool_limit(self) -> None:
        self.assertLess(decide.WAIT_LIMIT_SECONDS, 600)


if __name__ == "__main__":
    unittest.main()

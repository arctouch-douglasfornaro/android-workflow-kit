"""The driver (`driver.py`): `next`'s answers carried out by code, from the Planner to the merge.

The CLI and the agents are fakes: the CLI answers from a script, an agent "runs" by writing the JSON a headless
`claude -p` prints. What is checked is what the driver does with each answer: which agent it starts or resumes,
what it logs, which commands it runs, what it asks the developer, and that it never stops before the merge."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from android_workflow import driver
from android_workflow.paths import set_current, ticket_slug, workflow_root

TICKET = "T-1"


class FakePopen:
    def __init__(self, ticks: int = 0) -> None:
        self.ticks = ticks
        self.pid = None
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.ticks > 0:
            self.ticks -= 1
            return None
        self.returncode = 0
        return 0

    def kill(self) -> None:
        self.ticks = 0


class Agents:
    """Fake headless agents: `replies[agent]` is a list of returns, one per launch."""

    def __init__(self, replies: dict[str, list[str]] | None = None, ticks: dict[str, int] | None = None) -> None:
        self.replies = {key: list(value) for key, value in (replies or {}).items()}
        self.ticks = ticks or {}  # agent → polls it stays running for
        self.launched: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], out: Path, err: Path, cwd: Path, env: dict[str, str]) -> FakePopen:
        if "--agent" in argv:
            agent = argv[argv.index("--agent") + 1]
        elif argv[:2] == ["claude", "-p"]:
            agent = "step"
        else:
            agent = "command:" + " ".join(argv[2:4])
        session = argv[argv.index("--resume") + 1] if "--resume" in argv else None
        prompt = argv[-1]
        self.launched.append({"agent": agent, "resume": session, "prompt": prompt, "env": env.get("AW_STAGE")})
        queue = self.replies.get(agent) or []
        text = queue.pop(0) if queue else ("DONE: ok" if agent == "step" else "READY")
        if agent.startswith("command:"):
            out.write_text(json.dumps({"status": "passed"}), encoding="utf-8")
        else:
            out.write_text(json.dumps({"result": text, "session_id": f"s-{agent}",
                                       "usage": {"input_tokens": 10, "output_tokens": 5}}), encoding="utf-8")
        err.write_text("", encoding="utf-8")
        return FakePopen(self.ticks.get(agent, 0))

    def names(self) -> list[str]:
        return [item["agent"] for item in self.launched]


class Cli:
    """A scripted CLI: `nexts` are `next`'s answers in order; `pr_waits` `pr wait`'s; other commands answer `{}`."""

    def __init__(self, nexts: list[dict[str, Any]], pr_waits: list[dict[str, Any]] | None = None,
                 others: dict[str, dict[str, Any]] | None = None) -> None:
        self.nexts = list(nexts)
        self.pr_waits = list(pr_waits or [])
        self.others = others or {}
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], timeout: float | None) -> tuple[int, dict[str, Any]]:
        self.calls.append(args)
        if args[0] == "next":
            if "--dry-run" in args:
                return 0, self.nexts[0] if self.nexts else {"next": "done", "why": "end"}
            if not self.nexts:
                return 1, {"error": "script ran out"}
            return 0, self.nexts.pop(0)
        if args[:2] == ["pr", "wait"]:
            item = self.pr_waits.pop(0) if self.pr_waits else {"action": "closed"}
            return 0, item() if callable(item) else item
        if args[:2] == ["pr", "finish"]:
            result = self.others.get("pr finish", {"status": "finished"})
            result = result.pop(0) if isinstance(result, list) else result
            result = result() if callable(result) else result
            return (0 if result["status"] in {"finished", "open"} else 1), result
        key = " ".join(args[:2]) if args[0] == "pr" else args[0]
        if key == "deliver" and "--from-artifacts" in args:
            return 0, self.others.get("artifact delivery", {"status": "needs_agent"})
        if "--continue" in args:
            key += " --continue"
        value = self.others.get(key, {})
        value = value.pop(0) if isinstance(value, list) else value
        return (1 if (value.get("gate") or {}).get("status") == "failed" else 0), value

    def named(self, *words: str) -> list[list[str]]:
        return [call for call in self.calls if call[:len(words)] == list(words)]


class DriverTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name)
        set_current(self.target, TICKET)
        self.run_dir = workflow_root(self.target) / ticket_slug(TICKET)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.notices: list[str] = []
        self.answers: list[str] = []
        self.later_notes: list[str] = []  # told at the driver's first wait, as the developer would mid-run
        self.live = mock.patch.dict("os.environ", {"ANDROID_WORKFLOW_LIVE_DIR": str(self.target / "_live")})
        self.live.start()

    def tearDown(self) -> None:
        self.live.stop()
        self.tmp.cleanup()

    def sleep(self, seconds: float) -> None:
        """Each sleep is a chance for the developer to answer the open question, or to add a note."""
        if self.later_notes:
            driver.tell(self.target, self.later_notes.pop(0))
        question = self.run_dir / driver.FOLDER / driver.QUESTION_FILE
        if question.is_file() and self.answers and not (self.run_dir / driver.FOLDER / driver.ANSWER_FILE).is_file():
            driver.answer(self.target, self.answers.pop(0))

    def driver(self, cli: Cli, agents: Agents, owner: int | None = None) -> driver.Driver:
        with mock.patch.object(driver, "permission_mode", return_value="auto"):
            made = driver.Driver(self.target, host=driver.Host(self.target), cli=cli, spawn_process=agents,
                                 sleep=self.sleep, notify=self.notices.append, ticket=TICKET, owner=owner)
        return made

    def drive(self, cli: Cli, agents: Agents, owner: int | None = None) -> dict[str, Any]:
        with mock.patch.object(driver, "permission_mode", return_value="auto"), \
                mock.patch("android_workflow.conductor.hand_back"):
            return self.driver(cli, agents, owner).drive()

    def tell(self, text: str) -> None:
        driver.tell(self.target, text)

    def test_milestones_wake_the_session(self) -> None:
        folder = self.run_dir / driver.FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        (folder / driver.LOG_FILE).write_text("\n".join([
            "10:00:00 Planner: started (strong) — plan", "10:04:00 Planner: DONE. Plan written.",
            "10:04:01 step (sonnet): planner_done", "10:20:00 Default taken for business-1: verify-only",
            "10:30:00 PR open: watching it until it is merged"]) + "\n", encoding="utf-8")
        with mock.patch.object(driver, "pending", return_value={"driver": "running", "pid": 1}):
            got = driver.await_event(self.target, since=0, sleep=lambda _: None)
            self.assertEqual(got["event"], "progress")
            self.assertEqual(got["since"], 5)
            self.assertEqual([line[9:20] for line in got["lines"]],
                             ["Planner: DO", "Default tak", "PR open: wa"])
            self.assertEqual(driver.await_event(self.target, since=5, limit=0, sleep=lambda _: None)["event"],
                             "timeout")
            # No `since`, default `silent`: only a question or the end wakes the session.
            self.assertEqual(driver.await_event(self.target, limit=0, sleep=lambda _: None)["event"], "timeout")
            # `milestones`: the session's cursor (RUN/driver) starts at 0, relays once, then waits.
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_PROGRESS": "milestones"}):
                got = driver.await_event(self.target, limit=0, sleep=lambda _: None)
                self.assertEqual((got["event"], len(got["lines"]), got["skipped"]), ("progress", 3, 0))
                self.assertEqual(driver.await_event(self.target, limit=0, sleep=lambda _: None)["event"], "timeout")

    def test_progress_mode_picks_what_wakes_the_session(self) -> None:
        folder = self.run_dir / driver.FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        (folder / driver.LOG_FILE).write_text("\n".join([
            "10:00:00 Planner: started (strong) — plan", "10:01:00 ended: emulator --target (x", '  "status": "ready"',
            "})", "10:04:00 Planner: DONE. Plan written.", "10:04:01 step (sonnet): planner_done"]) + "\n",
            encoding="utf-8")
        wait = lambda: driver.await_event(self.target, limit=0, sleep=lambda _: None)  # noqa: E731
        with mock.patch.object(driver, "pending", return_value={"driver": "running", "pid": 1}):
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_PROGRESS": "silent"}):
                self.assertEqual(wait()["event"], "timeout")
                self.assertEqual(driver.read_cursor(self.target), 0)
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_PROGRESS": "full"}):
                got = wait()
                self.assertEqual([line[9:16] for line in got["lines"]],
                                 ["Planner", "ended: ", "Planner", "step (s"])
                self.assertEqual(driver.read_cursor(self.target), 6)
                self.assertEqual(wait()["event"], "timeout")
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_PROGRESS": "loud"}):
                with self.assertRaises(ValueError):
                    wait()

    def test_a_default_the_cli_took_goes_in_the_log(self) -> None:
        made = self.driver(Cli([]), Agents({}))
        (self.run_dir / "run-state.json").write_text(json.dumps(
            {"assumed": [{"id": "business-1", "answer": "verify-only"}]}), encoding="utf-8")
        made.report_assumed()
        made.report_assumed()
        log = (self.run_dir / driver.FOLDER / driver.LOG_FILE).read_text(encoding="utf-8")
        self.assertEqual(log.count("Default taken for business-1: verify-only"), 1)

    # ------------------------------------------------------------------ the whole run

    def test_ticket_to_merge(self) -> None:
        cli = Cli([
            {"next": "spawn", "agent": "aw-planner", "stage": "Planner", "level": "standard", "logged": True,
             "also": ["CLI device prebuild --target TARGET (background: the base APK)"]},
            {"next": "wait", "agent": "aw-planner", "if_returned": "…"},
            {"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "level": "standard", "logged": True},
            {"next": "wait", "agent": "aw-implementer"},
            {"next": "checks", "run": ["gate", "reviewer"], "agent": "aw-reviewer", "mode": "full", "stage": "Reviewer",
             "tree": "abc", "command": "CLI gate --target TARGET"},
            {"next": "wait", "why": "the gate and the Reviewer are running"},
            {"next": "wait", "why": "the gate and the Reviewer are running"},
            {"next": "spawn", "agent": "aw-device", "stage": "Device", "mode": "after", "serial": "emulator-5556",
             "logged": True},
            {"next": "wait", "agent": "aw-device"},
            {"next": "finish", "why": "every check passed", "command": "CLI finish --target TARGET"},
            {"next": "spawn", "agent": "aw-delivery", "stage": "Delivery", "logged": True},
            {"next": "wait", "agent": "aw-delivery"},
            {"next": "watch", "command": "CLI pr wait --target TARGET", "also": ["CLI emulator --target TARGET --stop"]},
        ], pr_waits=[{"action": "wait", "waiting_for": ["checks"]}, {"action": "merge", "auto_merge": True},
                     {"action": "merged"}])
        agents = Agents({"aw-planner": ["READY: 3 AC"], "aw-implementer": ["Implemented: 2 files"],
                         "aw-reviewer": ["approved, 0 blocking"], "aw-device": ["PASS"], "aw-delivery": ["PR #12 open"]})
        outcome = self.drive(cli, agents)
        self.assertEqual(outcome["status"], "merged")
        self.assertEqual([name for name in agents.names() if not name.startswith("command:")],
                         ["aw-planner", "aw-implementer", "aw-reviewer", "aw-device", "aw-delivery"])
        self.assertIn("command:gate --target", agents.names())
        returned = [call[call.index("--returned") + 1] for call in cli.named("next") if "--returned" in call]
        self.assertEqual(returned, ["Planner", "Implementer", "Reviewer", "Device", "Delivery"])
        self.assertTrue(all("--conductor" in call for call in cli.named("next")))
        self.assertTrue(cli.named("finish"))
        self.assertTrue(cli.named("emulator", "--target"))
        self.assertTrue(cli.named("pr", "merge"))
        finish = cli.named("pr", "finish")
        self.assertTrue(finish and "--keep-session" in finish[0], "the driver never closes the developer's session")
        self.assertEqual(cli.named("log")[-1][cli.named("log")[-1].index("--note") + 1], "merged")
        prompt = agents.launched[[a["agent"] for a in agents.launched].index("aw-implementer")]["prompt"]
        self.assertIn(f"RUN={self.run_dir}", prompt)
        self.assertIn("AW_STAGE=Implementer", prompt)
        self.assertIn("AW_DRIVER=1", prompt)

    def test_the_live_feed_shows_each_stage_and_what_its_agent_did(self) -> None:
        class Streaming(Agents):
            """Agents that print `claude -p --output-format stream-json`: a tool call, then the result."""

            def __call__(self, argv, out, err, cwd, env):
                popen = super().__call__(argv, out, err, cwd, env)
                if "--agent" in argv:
                    result = json.loads(out.read_text(encoding="utf-8"))
                    tool = {"type": "assistant", "message": {"content": [
                        {"type": "tool_use", "name": "Edit", "input": {"file_path": "/app/src/Login.kt"}},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "./gradlew :app:test"}}]}}
                    out.write_text(json.dumps(tool) + "\n" + json.dumps({"type": "result", **result}) + "\n",
                                   encoding="utf-8")
                return popen

        cli = Cli([{"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "logged": True},
                   {"next": "wait", "agent": "aw-implementer"},
                   {"next": "done", "why": "end"}])
        agents = Streaming({"aw-implementer": ["READY: 2 files"]})
        self.drive(cli, agents)
        from android_workflow import live_feed

        feed = live_feed.Feed(ticket_slug(TICKET), main=self.target)
        events = [json.loads(line) for line in feed.events_path.read_text(encoding="utf-8").splitlines()]
        kinds = [(event["kind"], event.get("role"), event["text"]) for event in events
                 if event["kind"] in {"start", "action", "end", "finish"}]
        self.assertEqual(kinds[0][:2], ("start", "Implementer"))
        self.assertIn(("action", "Implementer", "edits Login.kt"), kinds)
        self.assertIn(("action", "Implementer", "runs `./gradlew :app:test`"), kinds)
        self.assertIn(("end", "Implementer", "READY: 2 files"), kinds)
        self.assertEqual(kinds[-1][0], "finish")
        self.assertFalse([event for event in events if event["kind"] == "log"
                          and event["text"].startswith("Implementer:")], "a start or end is shown once")
        self.assertEqual(feed.status()["state"], "ended")
        self.assertEqual(feed.status()["target"], str(self.target))

    def test_a_fix_round_resumes_the_same_implementer(self) -> None:
        cli = Cli([
            {"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "logged": True},
            {"next": "wait", "agent": "aw-implementer"},
            {"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "mode": "fix", "ids": ["G1", "R2"],
             "resume": True, "logged": True},
            {"next": "wait", "agent": "aw-implementer"},
            {"next": "done", "why": "delivered", "command": "CLI status --target TARGET"},
        ])
        agents = Agents()
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        implementers = [item for item in agents.launched if item["agent"] == "aw-implementer"]
        self.assertIsNone(implementers[0]["resume"])
        self.assertEqual(implementers[1]["resume"], "s-aw-implementer")
        self.assertIn('ids: ["G1", "R2"]', implementers[1]["prompt"])

    def test_a_delivery_with_no_pr_ends_by_saying_what_is_missing(self) -> None:
        why = "the change is committed and pushed, and the PR is not open: run `gh auth login`"
        end = self.drive(Cli([{"next": "done", "why": why, "pr": {"status": "manual", "missing": "run `gh auth login`"}}]), Agents())
        self.assertEqual((end["status"], end["why"]), ("done", why))

    def test_team_slices_are_logged_by_the_driver(self) -> None:
        cli = Cli([
            {"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "slices": ["S1", "S2"],
             "note": "build its slice"},
            {"next": "wait", "agent": "aw-implementer"},
            {"next": "done", "why": "delivered"},
        ])
        agents = Agents()
        self.drive(cli, agents)
        logs = [(call[call.index("--slice") + 1], call[call.index("--status") + 1]) for call in cli.named("log")]
        self.assertEqual(sorted(logs), [("S1", "completed"), ("S1", "started"), ("S2", "completed"), ("S2", "started")])
        self.assertFalse([call for call in cli.named("next") if "--returned" in call])

    # ------------------------------------------------------------------ the developer

    def test_ask_user_runs_the_option_the_developer_picked(self) -> None:
        cli = Cli([
            {"next": "ask_user", "why": "the device check is partial", "question": "Ship it as is?",
             "options": {"accept": 'CLI finish --target TARGET --accept-partial "AC2 on a tablet"',
                         "again": "CLI next --target TARGET"}},
            {"next": "done", "why": "delivered"},
        ])
        self.answers = ["accept"]
        self.drive(cli, Agents())
        finish = cli.named("finish")
        self.assertEqual(finish[0][-2:], ["--accept-partial", "AC2 on a tablet"])
        self.assertFalse((self.run_dir / driver.FOLDER / driver.QUESTION_FILE).exists())

    def test_again_on_the_partial_device_question_runs_with_no_model(self) -> None:
        from android_workflow.decide import PARTIAL_QUESTION, _partial_options

        cli = Cli([
            {"next": "ask_user", "why": "the device check is partial (PR round)", "question": PARTIAL_QUESTION,
             "options": _partial_options(), "then": "CLI next --target TARGET"},
            {"next": "done", "why": "delivered"},
        ])
        self.answers = ["again"]
        agents = Agents()
        self.drive(cli, agents)
        self.assertEqual(cli.named("device")[0][:2], ["device", "again"])
        self.assertFalse([name for name in agents.names() if name == "step"], "no model step for `again`")
        self.assertEqual(driver.anomalies(self.target), [])

    def test_a_business_question_fills_the_answer_in(self) -> None:
        cli = Cli([
            {"next": "ask_user", "why": "a business question is open",
             "question": {"id": "Q1", "question": "Which plan sees the badge?"},
             "then": 'CLI resume --target TARGET --question-id Q1 --answer "…"'},
            {"next": "done", "why": "delivered"},
        ])
        self.answers = ["Only paid plans"]
        self.drive(cli, Agents())
        self.assertEqual(cli.named("resume")[0][-2:], ["--answer", '"Only paid plans"'.strip('"')])

    def test_a_question_carries_the_choices_the_session_offers(self) -> None:
        from android_workflow.decide import _partial_options

        self.assertEqual(driver.choices("How long? (default: 7 days)", None),
                         [{"label": "7 days", "answer": "7 days", "description": "the default"}])
        self.assertEqual(driver.choices("Which plan sees the badge?", None), [])
        self.assertEqual(driver.choices("Rename it?", ["Keep the name"]),
                         [{"label": "Keep the name", "answer": "Keep the name"}])
        partial = driver.choices("Ship it?", _partial_options())
        self.assertEqual([choice["answer"] for choice in partial], ["ready", "draft", "again"])
        self.assertFalse([choice for choice in partial if "description" in choice], "a CLI command is no description")

    def test_a_stuck_loop_offers_retry_and_stop(self) -> None:
        same = {"next": "update_spec", "why": "the same thing", "command": "CLI update-spec --target TARGET"}
        cli = Cli([dict(same) for _ in range(driver.MAX_SAME_ANSWER + 1)])
        self.answers = ["stop"]
        written = []
        original = driver._write_json

        def spy(path: Path, value: dict[str, Any]) -> None:
            if path.name == driver.QUESTION_FILE:
                written.append(value)
            original(path, value)

        with mock.patch.object(driver, "_write_json", side_effect=spy):
            self.drive(cli, Agents({"step": ["DONE: x"] * 10}))
        self.assertEqual([choice["answer"] for choice in written[0]["choices"]], ["retry", "stop"])

    def test_a_business_question_answered_outside_the_driver_is_not_waited_on(self) -> None:
        asked = {"next": "ask_user", "why": "a business question is open",
                 "question": {"id": "Q1", "question": "Which plan sees the badge?"},
                 "then": 'CLI resume --target TARGET --question-id Q1 --answer "…"'}
        cli = Cli([asked, {"next": "done", "why": "delivered"}])
        peeks = iter([asked] * 9 + [{"next": "spawn", "why": "the developer answered the Planner's questions"}])
        original = cli.__call__

        def answers(args: list[str], timeout: float | None) -> tuple[int, dict[str, Any]]:
            if args[0] == "next" and "--dry-run" in args:
                return 0, next(peeks)
            return original(args, timeout)

        self.drive(answers, Agents())  # type: ignore[arg-type]
        self.assertFalse(cli.named("resume"), "the developer already answered with CLI resume")
        self.assertFalse((self.run_dir / driver.FOLDER / driver.QUESTION_FILE).exists())

    def test_needs_decision_asks_and_resumes_the_implementer(self) -> None:
        cli = Cli([
            {"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "logged": True},
            {"next": "wait", "agent": "aw-implementer"},
            {"next": "wait", "agent": "aw-implementer"},
            {"next": "done", "why": "delivered"},
        ])
        agents = Agents({"aw-implementer": ["NEEDS_DECISION: keep the old API or remove it?", "Implemented"]})
        self.answers = ["remove it"]
        self.drive(cli, agents)
        second = [item for item in agents.launched if item["agent"] == "aw-implementer"][1]
        self.assertEqual(second["resume"], "s-aw-implementer")
        self.assertIn("The developer decided: remove it", second["prompt"])

    def test_skipping_the_device_needs_the_developers_own_words(self) -> None:
        cli = Cli([
            {"next": "finish", "why": "every check passed",
             "command": "CLI finish --target TARGET --no-device --developer-said \"<the developer's words asking to "
                        "skip the device, verbatim>\""},
            {"next": "done", "why": "delivered"},
        ])
        self.answers = ["skip the device, I checked it by hand"]
        self.drive(cli, Agents())
        self.assertIn("skip the device, I checked it by hand", cli.named("finish")[0])

    # ------------------------------------------------------------------ judgment goes to one cheap step

    def test_an_answer_with_no_handler_goes_to_one_step_of_the_cheap_model(self) -> None:
        cli = Cli([{"next": "something_new", "why": "a new kind of step"}, {"next": "done", "why": "delivered"}])
        agents = Agents({"step": ["DONE: handled"]})
        self.drive(cli, agents)
        self.assertEqual(agents.names(), ["step"])
        self.assertIn('"something_new"', agents.launched[0]["prompt"])
        self.assertIn("AW_DRIVER=step", agents.launched[0]["prompt"])
        for file, section in ((driver.EXECUTE, "## Execute"), (driver.ORCHESTRATOR, "## The CLI")):
            self.assertIn(str(file), agents.launched[0]["prompt"])
            self.assertIn(section, file.read_text(encoding="utf-8"))

    def test_questions_the_planner_recorded_are_not_recorded_again(self) -> None:
        run_dir = self.run_dir

        class Recording(Agents):
            def __call__(self, argv, out, err, cwd, env):  # type: ignore[no-untyped-def]
                if "aw-planner" in argv:  # the Planner records its questions, as aw-planner.md says
                    (run_dir / "ticket-spec.json").write_text(json.dumps({"business_questions": [
                        {"id": "business-1", "question": "Which label? (default: Star)", "answer": "Star",
                         "at": time.time()}]}), encoding="utf-8")
                return super().__call__(argv, out, err, cwd, env)

        def run(recorded: bool) -> list[str]:
            cli = Cli([{"next": "spawn", "agent": "aw-planner", "stage": "Planner", "logged": True},
                       {"next": "wait", "agent": "aw-planner"},
                       {"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "logged": True},
                       {"next": "done", "why": "end"}])
            kind = Recording if recorded else Agents
            agents = kind({"aw-planner": ["NEEDS_INPUT: Which label? (default: Star)"]})
            (run_dir / "ticket-spec.json").unlink(missing_ok=True)
            self.drive(cli, agents)
            return agents.names()

        self.assertNotIn("step", run(recorded=True))
        self.assertIn("step", run(recorded=False))

    def test_a_step_that_needs_the_developer_asks_then_runs_again(self) -> None:
        cli = Cli([{"next": "update_spec", "why": "express", "command": 'CLI update-spec --target TARGET --acceptance "a|b"'},
                   {"next": "done", "why": "delivered"}])
        agents = Agents({"step": ["ASK: Is the new color for dark mode too?", "DONE: recorded"]})
        self.answers = ["yes, both themes"]
        self.drive(cli, agents)
        self.assertEqual(agents.names(), ["step", "step"])
        self.assertIn("The developer said: yes, both themes", agents.launched[1]["prompt"])

    def test_a_stuck_loop_asks_the_developer(self) -> None:
        same = {"next": "update_spec", "why": "the same thing", "command": "CLI update-spec --target TARGET"}
        cli = Cli([dict(same) for _ in range(driver.MAX_SAME_ANSWER + 1)])
        self.answers = ["stop"]
        outcome = self.drive(cli, Agents({"step": ["DONE: x"] * 10}))
        self.assertEqual(outcome["status"], "stopped")

    def test_a_resume_asked_while_the_agent_still_runs_waits_for_it(self) -> None:
        # `next` saw the stale missing-artifact note and asked for the Planner again while it was still on it:
        # relaunching it looped a resume every few seconds (one Opus call each).
        resume = {"next": "spawn", "agent": "aw-planner", "stage": "Planner", "resume": True, "logged": True,
                  "why": "Planner returned without its artifact"}
        cli = Cli([dict(resume), dict(resume), {"next": "done", "why": "delivered"}])
        agents = Agents(ticks={"aw-planner": 3})
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        self.assertEqual(agents.names().count("aw-planner"), 1)
        returned = [call for call in cli.named("next") if "--returned" in call]
        self.assertEqual(returned[0][returned[0].index("--returned") + 1], "Planner")

    def test_resuming_an_agent_for_the_same_reason_again_and_again_asks_the_developer(self) -> None:
        resume = {"next": "spawn", "agent": "aw-planner", "stage": "Planner", "resume": True, "logged": True,
                  "why": "Planner returned without its artifact"}
        cli = Cli([dict(resume) for _ in range(driver.MAX_SAME_RESUME + 1)])
        self.answers = ["stop"]
        outcome = self.drive(cli, Agents())
        self.assertEqual(outcome["status"], "stopped")
        self.assertEqual(len(cli.named("next")), driver.MAX_SAME_RESUME + 1)

    # ------------------------------------------------------------------ the developer's session and notes

    def test_closing_the_session_that_started_the_run_cancels_it(self) -> None:
        cli = Cli([{"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "logged": True},
                   {"next": "wait", "agent": "aw-implementer"}])
        agents = Agents(ticks={"aw-implementer": 50})
        with mock.patch.object(driver, "_pid_alive", side_effect=lambda pid: pid != 4242):
            outcome = self.drive(cli, agents, owner=4242)
        self.assertEqual(outcome["status"], "cancelled")
        self.assertIn("session", outcome["why"])
        self.assertTrue(cli.named("emulator"))  # the device goes back
        state = json.loads((self.run_dir / driver.FOLDER / driver.STATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(state["procs"], {})

    def test_closing_the_session_after_delivery_keeps_watching_until_cleanup(self) -> None:
        checkout = self.target / "worktree"
        checkout.mkdir()
        set_current(checkout, TICKET)
        run = workflow_root(checkout) / TICKET
        run.mkdir()
        (run / "delivery.json").write_text(json.dumps({"pr": {"url": "https://example.invalid/pull/1"}}))

        def remove_worktree() -> dict:
            shutil.rmtree(checkout)
            return {"status": "finished", "removed": [str(checkout)]}

        cli = Cli([{"next": "watch"}], pr_waits=[{"action": "merged"}],
                  others={"pr finish": [{"status": "unknown"}, remove_worktree]})
        with mock.patch.object(driver, "_pid_alive", side_effect=lambda pid: pid != 4242):
            made = driver.Driver(checkout, host=driver.Host(checkout), cli=cli, owner=4242, sleep=self.sleep)
            made.check_owner()  # Delivery has written the PR, but the watch has not started yet.
            result = made.drive()
        self.assertEqual(result["status"], "merged")
        self.assertIn("worktree was removed", result["why"])
        self.assertEqual(len(cli.named("pr", "finish")), 2)
        self.assertFalse(checkout.exists(), "the driver must not recreate the deleted worktree for its final log")
        self.assertEqual(driver.pending(checkout)["ended"], "merged")

    def test_implementer_blocked_on_its_own_checks_gets_one_autonomous_retry(self) -> None:
        implement = {"next": "spawn", "agent": "aw-implementer", "stage": "Implementer"}
        wait = {"next": "wait", "agent": "aw-implementer"}
        cli = Cli([implement, wait, wait, {"next": "done", "why": "complete"}])
        agents = Agents({"aw-implementer": ["BLOCKED: device video pending", "COMPLETED: ready for Device"]})
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        self.assertEqual(agents.launched[1]["resume"], "s-aw-implementer")
        self.assertFalse(self.notices)

    def test_a_note_while_the_implementer_works_resumes_it_with_the_note(self) -> None:
        cli = Cli([{"next": "spawn", "agent": "aw-implementer", "stage": "Implementer", "logged": True},
                   {"next": "wait", "agent": "aw-implementer"},
                   {"next": "wait", "agent": "aw-implementer"},
                   {"next": "done", "why": "delivered"}])
        agents = Agents(ticks={"aw-implementer": 20})
        self.later_notes = ["the empty state keeps its old text"]
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        implementers = [item for item in agents.launched if item["agent"] == "aw-implementer"]
        self.assertEqual(len(implementers), 2)
        self.assertEqual(implementers[1]["resume"], "s-aw-implementer")
        self.assertIn("the empty state keeps its old text", implementers[1]["prompt"])
        self.assertIn("Change the code", implementers[1]["prompt"])
        returned = [call for call in cli.named("next") if "--returned" in call]
        self.assertEqual(len(returned), 1)  # the stopped round is not logged as a return

    def test_a_note_after_the_code_is_written_gets_one_more_implementer_round(self) -> None:
        (self.run_dir / "run-state.json").write_text(json.dumps({"stages": {"T4": {"status": "completed"}}}),
                                                     encoding="utf-8")
        cli = Cli([{"next": "wait", "agent": "aw-reviewer", "why": "the Reviewer is working"},
                   {"next": "spawn", "agent": "aw-reviewer", "stage": "Reviewer", "logged": True},
                   {"next": "wait", "agent": "aw-reviewer"},
                   {"next": "done", "why": "delivered"}])
        agents = Agents()
        self.tell("log the search query too")
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        self.assertEqual(agents.names()[:2], ["aw-implementer", "aw-reviewer"])
        self.assertIn("log the search query too", agents.launched[0]["prompt"])
        started = [call for call in cli.named("log") if "Implementer" in call and "started" in call]
        self.assertEqual(len(started), 1)
        returned = [call for call in cli.named("next") if "--returned" in call]
        self.assertEqual(returned[0][returned[0].index("--returned") + 1], "Implementer")
        # every later agent reads the note as a requirement
        self.assertIn("log the search query too", agents.launched[1]["prompt"])
        self.assertIn("binding", agents.launched[1]["prompt"])

    def test_a_note_with_no_driver_waits_for_the_next_run(self) -> None:
        told = driver.tell(self.target, "use the existing analytics event")
        self.assertEqual((told["status"], told["driver"]), ("noted", "stopped"))
        with self.assertRaises(ValueError):
            driver.tell(self.target, "  ")

    def test_the_owner_is_the_interactive_session_never_a_headless_one(self) -> None:
        def chain(table: dict[int, str]) -> Any:
            def run(argv: list[str], **_: Any) -> Any:
                return mock.Mock(stdout=table.get(int(argv[-1]), ""))
            return run

        interactive = {100: "  90 /bin/zsh -c python3 cli run", 90: "  80 /usr/local/bin/claude --resume abc",
                       80: "  1 /Applications/iTerm.app/x"}
        with mock.patch.object(driver.subprocess, "run", side_effect=chain(interactive)):
            self.assertEqual(driver.session_owner(100), 90)
        headless = {100: "  90 /bin/zsh -c x", 90: "  80 claude -p --output-format json -- prompt"}
        with mock.patch.object(driver.subprocess, "run", side_effect=chain(headless)):
            self.assertIsNone(driver.session_owner(100))
        node = {100: "  90 node /opt/codex/bin/codex", 90: "  1 launchd"}
        with mock.patch.object(driver.subprocess, "run", side_effect=chain(node)):
            self.assertEqual(driver.session_owner(100), 100)
        with mock.patch.object(driver.subprocess, "run", side_effect=chain({100: "  1 /sbin/launchd"})):
            self.assertIsNone(driver.session_owner(100))

    def test_a_new_driver_takes_over_the_claim_of_a_dead_one(self) -> None:
        from android_workflow import conductor as conductors

        conductors.claim(self.target, "driver-99999999")
        with mock.patch.object(driver, "_pid_alive", side_effect=lambda pid: int(pid or 0) != 99999999):
            self.drive(Cli([{"next": "done", "why": "delivered"}]), Agents())
        self.assertEqual(conductors.status(self.target)["status"], "free")

    # ------------------------------------------------------------------ restart

    def test_a_restarted_driver_logs_the_agent_that_returned_while_it_was_away(self) -> None:
        cli = Cli([
            {"next": "wait", "agent": "aw-reviewer", "if_returned": 'CLI next --target TARGET --returned Reviewer'},
            {"next": "done", "why": "delivered"},
        ])
        agents = Agents()
        self.drive(cli, agents)
        returned = [call for call in cli.named("next") if "--returned" in call]
        self.assertEqual(returned[0][returned[0].index("--returned") + 1], "Reviewer")
        self.assertEqual(agents.launched, [])

    def test_a_restarted_driver_resumes_delivery_that_never_started_an_agent(self) -> None:
        cli = Cli([{"next": "wait", "agent": "aw-delivery", "if_returned": "CLI next --returned Delivery"},
                   {"next": "done"}],
                  others={"artifact delivery": {"sha": "beef", "body_source": "existing"}})
        agents = Agents()
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        self.assertIn("--from-artifacts", cli.named("deliver")[0])
        self.assertEqual([], agents.launched)

    def test_a_restarted_driver_resumes_an_agent_that_had_not_finished(self) -> None:
        folder = self.run_dir / driver.FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        (folder / driver.STATE_FILE).write_text(json.dumps({"sessions": {"aw-implementer": "s-old"}}), encoding="utf-8")
        cli = Cli([{"next": "wait", "agent": "aw-implementer", "why": "the Implementer is working"},
                   {"next": "wait", "agent": "aw-implementer"},
                   {"next": "done", "why": "delivered"}])
        agents = Agents()
        self.drive(cli, agents)
        self.assertEqual(agents.launched[0]["resume"], "s-old")
        self.assertIn("The driver restarted", agents.launched[0]["prompt"])

    # ------------------------------------------------------------------ the PR

    def test_review_comments_become_a_round_pushed_and_answered(self) -> None:
        (self.run_dir / "pr-feedback.json").write_text(json.dumps({
            "changes": [{"id": "PR-1", "items": ["c8"], "what": "rename the flag"}],
            "ask_user": [{"items": ["c9"], "question": "Drop the legacy screen too?", "recommendation": "no"}]}),
            encoding="utf-8")
        cli = Cli([
            {"next": "spawn", "agent": "aw-delivery", "stage": "Delivery"},
            {"next": "watch", "command": "CLI pr wait --target TARGET"},
            {"next": "finish", "command": "CLI finish --target TARGET"},
            {"next": "watch", "command": "CLI pr wait --target TARGET"},
        ], pr_waits=[{"action": "merge", "auto_merge": False},
                     {"action": "respond", "items": [{"id": "c8"}, {"id": "c9"}], "ci": []},
                     lambda: driver.answer(self.target, "no, keep it") and {"action": "wait"},
                     {"action": "wait"}, {"action": "merged"}],
            others={"pr feedback": [{"status": "ok", "changes": 1, "ask_user": 1}, {"status": "ok", "changes": 1}],
                    "artifact delivery": {"sha": "beef", "body_source": "artifacts"},
                    "deliver": {"sha": "f00d", "status": "pushed"}})
        states = iter([{"finished_fingerprint": "old"}, {"finished_fingerprint": "new"}])
        with mock.patch("android_workflow.cli.load_state", side_effect=lambda target: next(states, {})):
            agents = Agents({"aw-pr-watcher": ["triaged: 1 change, 1 question", "replied", "replied"]})
            outcome = self.drive(cli, agents)
        self.assertEqual(outcome["status"], "merged")
        first, deliver = cli.named("deliver")
        self.assertIn("--from-artifacts", first)
        self.assertNotIn("aw-delivery", agents.names())
        self.assertEqual(agents.names().count("aw-implementer"), 1, "an answer does not repeat an earlier fix")
        self.assertEqual(len([call for call in cli.named("next") if "--returned" in call]), 1)
        self.assertIn("--keep-body", deliver)
        self.assertIn("rename the flag", deliver[deliver.index("--subject") + 1])
        watcher_calls = [call for call in cli.named("log") if "PR Watcher" in call]
        self.assertTrue(watcher_calls)
        waits = cli.named("pr", "wait")
        self.assertIn("--stay", waits[2], "the watch goes on while the developer's answer is pending")
        decided = [item for item in agents.launched if "The developer decided on ['c9']: no, keep it" in item["prompt"]]
        self.assertEqual(len(decided), 1, "the answer goes back to the watcher, which replies on the thread")

    def test_a_conflict_goes_to_the_implementer_then_the_gate_then_continue(self) -> None:
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[{"action": "sync", "reason": "conflict"}, {"action": "closed"}],
                  others={"pr sync": {"status": "conflict", "files": ["app/A.kt"]},
                          "pr sync --continue": {"status": "synced"}})
        agents = Agents()
        self.assertEqual(self.drive(cli, agents)["status"], "closed")
        self.assertEqual(agents.names(), ["aw-implementer"])
        self.assertIn('files: ["app/A.kt"]', agents.launched[0]["prompt"])
        order = [call[0] if call[0] != "pr" else " ".join(call[:2]) for call in cli.calls]
        self.assertLess(order.index("gate"), [i for i, name in enumerate(order) if name == "pr sync"][-1])

    def merge_round(self, gates: list[str], first: str = "conflict", waits: int = 1) -> tuple[Cli, Agents]:
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[{"action": "sync", "reason": "conflict"}] * waits + [{"action": "closed"}],
                  others={"pr sync": [{"status": first, "files": ["app/A.kt"]}] + [{"status": "resolved"}] * waits,
                          "gate": [{"gate": {"status": status}} for status in gates],
                          "pr sync --continue": {"status": "synced"}})
        agents = Agents()
        with mock.patch("android_workflow.cli.source_fingerprint", return_value="same"):
            self.assertEqual(self.drive(cli, agents)["status"], "closed")
        return cli, agents

    def continued(self, cli: Cli) -> int:
        return sum("--continue" in call for call in cli.calls)

    def test_a_red_gate_on_the_merge_goes_back_to_the_implementer_before_the_push(self) -> None:
        cli, agents = self.merge_round(["failed", "passed"])
        self.assertEqual(agents.names(), ["aw-implementer", "aw-implementer"])
        self.assertIn("gate failed on it", agents.launched[1]["prompt"])
        self.assertEqual((len(cli.named("gate")), self.continued(cli)), (2, 1))
        self.assertIn("--continue", [call for call in cli.calls if call[0] == "gate" or "--continue" in call][-1])

    def test_a_merge_whose_gate_stays_red_is_never_pushed_and_told_once(self) -> None:
        cli, agents = self.merge_round(["failed"] * 4, waits=3)
        self.assertEqual((len(cli.named("gate")), self.continued(cli)), (4, 0))
        self.assertEqual(len(agents.names()), 4)  # the conflict, then three fix rounds
        self.assertEqual(sum("nothing was pushed" in line for line in self.notices), 1)

    def test_a_merge_already_resolved_only_needs_its_gate_and_push(self) -> None:
        cli, agents = self.merge_round(["passed"], first="resolved")
        self.assertEqual((agents.names(), self.continued(cli)), ([], 1))

    def test_new_captures_on_the_pr_send_the_watcher_to_check_the_description(self) -> None:
        (self.run_dir / "pr-feedback.json").write_text(json.dumps(
            {"changes": [{"id": "c1", "what": "new bar"}], "ask_user": []}), encoding="utf-8")
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}] * 2,
                  pr_waits=[{"action": "respond", "items": 1, "ci": []}, {"action": "merged"}],
                  others={"pr feedback": {"status": "ok", "changes": 1},
                          "deliver": {"sha": "f00d", "description": {"check": True}}})
        states = iter([{"finished_fingerprint": "old"}, {"finished_fingerprint": "new"}])
        with mock.patch("android_workflow.cli.load_state", side_effect=lambda target: next(states, {})):
            agents = Agents()
            self.assertEqual(self.drive(cli, agents)["status"], "merged")
        self.assertEqual(sum("mode: describe" in item["prompt"] for item in agents.launched), 1)

    def test_pr_wait_counts_its_new_items_and_the_driver_takes_the_count(self) -> None:
        """`pr wait` prints its compact form: `items` is a count, `ci` a list. The driver crashed on it."""
        (self.run_dir / "pr-feedback.json").write_text(json.dumps({"changes": [], "ask_user": []}), encoding="utf-8")
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[{"action": "respond", "items": 1, "ci": []}, {"action": "merged"}],
                  others={"pr feedback": {"status": "ok", "changes": 0}})
        agents = Agents({"aw-pr-watcher": ["triaged: an answer only"]})
        self.assertEqual(self.drive(cli, agents)["status"], "merged")
        started = [call for call in cli.named("log") if "PR Watcher" in call and "started" in call]
        self.assertIn("1 comment(s), 0 check(s)", started[0])

    def test_invalid_feedback_never_starts_the_implementer(self) -> None:
        (self.run_dir / "pr-feedback.json").write_text(json.dumps({"changes": [{"id": "PR-1"}],
                                                                "ask_user": [{"question": "Invalid?"}]}))
        cli = Cli([{"next": "watch"}], pr_waits=[{"action": "respond"}, {"action": "closed"}],
                  others={"pr feedback": {"status": "invalid", "changes": 1, "errors": ["missing decision"]}})
        agents = Agents()
        self.assertEqual(self.drive(cli, agents)["status"], "closed")
        self.assertEqual(agents.names(), ["aw-pr-watcher"] * 4)
        self.assertFalse(cli.named("deliver"))

    def test_the_same_comments_again_and_again_stop_starting_the_watcher(self) -> None:
        (self.run_dir / "pr-inbox.json").write_text(json.dumps({"items": [{"id": "c1"}], "ci": []}), encoding="utf-8")
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[{"action": "respond", "items": 1, "ci": []}] * 20 + [{"action": "merged"}],
                  others={"pr feedback": {"status": "ok", "changes": 0}})
        agents = Agents()
        self.assertEqual(self.drive(cli, agents)["status"], "merged")
        self.assertEqual(agents.names().count("aw-pr-watcher"), driver.MAX_SAME_RESUME)
        self.assertEqual(sum("How should the workflow go on" in line for line in self.notices), 1)

    def test_the_answer_about_stuck_comments_goes_to_the_watcher_and_starts_rounds_again(self) -> None:
        (self.run_dir / "pr-inbox.json").write_text(json.dumps({"items": [{"id": "c1"}], "ci": []}), encoding="utf-8")
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[{"action": "respond", "items": 1, "ci": []}] * 6 + [{"action": "merged"}],
                  others={"pr feedback": {"status": "ok", "changes": 0}})
        agents = Agents()
        self.answers = ["keep the old name"]
        self.assertEqual(self.drive(cli, agents)["status"], "merged")
        decided = [i for i, item in enumerate(agents.launched)
                   if "decided on ['c1']: keep the old name" in item["prompt"]]
        self.assertEqual(len(decided), 1)
        self.assertGreater(len(agents.launched), decided[0] + 1, "the same comments get a new round")

    def test_a_note_with_pr_feedback_still_open_does_both_and_replies(self) -> None:
        (self.run_dir / "pr-feedback.json").write_text(json.dumps({"changes": [
            {"id": "PR-1", "items": ["c1"], "what": "rename the flag"},
            {"id": "PR-2", "items": ["c2"], "what": "already answered"},
            {"id": "PR-3", "items": ["ci:abc:lint"], "what": "a check"}]}), encoding="utf-8")
        (self.run_dir / "pr-watch.json").write_text(json.dumps({"handled": {"c2": {}}}), encoding="utf-8")
        self.tell("log the search too")
        cli = Cli([{"next": "watch"}, {"next": "watch"}], pr_waits=[{"action": "merged"}],
                  others={"deliver": {"sha": "f00d"}})
        states = iter([{}, {"stages": {"T4": {"status": "completed"}}}, {"finished_fingerprint": "old"},
                       {"finished_fingerprint": "new"}])
        agents = Agents()
        made = self.driver(cli, agents)
        with mock.patch("android_workflow.cli.load_state", side_effect=lambda target: next(states, {})), \
                mock.patch.object(driver, "permission_mode", return_value="auto"), \
                mock.patch.object(made, "implemented", return_value=True):
            next(states)
            next(states)
            with self.assertRaises(driver.Stop):
                made.watch()
        self.assertEqual(agents.names(), ["aw-implementer", "aw-pr-watcher"])
        self.assertIn("log the search too", agents.launched[0]["prompt"])
        self.assertIn("PR-1", agents.launched[0]["prompt"])
        self.assertNotIn("PR-2", agents.launched[0]["prompt"])
        self.assertIn("mode: reply", agents.launched[1]["prompt"])
        self.assertIn("rename the flag", cli.named("deliver")[0][cli.named("deliver")[0].index("--subject") + 1])

    def ask_open(self) -> Path:
        folder = self.run_dir / driver.FOLDER
        folder.mkdir(parents=True, exist_ok=True)
        (folder / driver.QUESTION_FILE).write_text(json.dumps({"id": "q1", "question": "Which cap?"}), encoding="utf-8")
        return folder

    def test_an_answered_question_is_not_handed_out_again(self) -> None:
        """The driver takes an answer up to a poll later; a wait started in between asked the developer twice."""
        self.ask_open()
        with mock.patch.object(driver, "alive", return_value=1):
            wait = lambda: driver.await_event(self.target, limit=0, sleep=lambda _: None)["event"]  # noqa: E731
            self.assertEqual(wait(), "question")
            driver.answer(self.target, "ok")
            self.assertEqual(wait(), "timeout")

    def test_answer_waits_for_the_next_event(self) -> None:
        from android_workflow.cli import parse_args, run_command

        def run(text: str) -> dict[str, Any]:
            return run_command(parse_args(
                ["run", "--target", str(self.target), "--answer", text, "--limit", "0"]))

        self.assertEqual(run("ok")["status"], "no_question")
        self.ask_open()
        with mock.patch.object(driver, "alive", return_value=1):
            got = run("ok")
        self.assertEqual((got["answered"]["status"], got["event"]), ("answered", "timeout"))

    def test_a_wait_reports_the_merge_after_the_worktree_is_gone(self) -> None:
        from android_workflow.live_feed import Feed

        gone = self.target / "wt-gone"
        with self.assertRaises(FileNotFoundError):
            driver.pending(gone)
        feed = Feed(TICKET, gone, pid=os.getpid())
        feed.emit("start", "", "PR Watcher")
        self.assertEqual(driver.pending(gone)["driver"], "running", "its end is not written yet")
        feed.emit("finish", "merged: the PR is merged")
        got = driver.await_event(gone, sleep=lambda _: None)
        self.assertEqual((got["event"], got["ended"], got["why"]), ("ended", "merged", "the PR is merged"))

    def test_a_kit_update_reloads_the_watching_driver_once_it_settles(self) -> None:
        made = self.driver(Cli([]), Agents(), owner=os.getpid())
        made.deliver_flags = ["--no-pr"]
        with mock.patch.object(made, "_exec") as execute, \
                mock.patch.object(driver, "code_version", return_value="new"):
            made.reload()
            execute.assert_not_called()  # the first look at new code: it may be half written
            made.reload()
            argv = execute.call_args[0][0]
            self.assertIn("--serve", argv)
            self.assertIn("--no-pr", argv)
            self.assertEqual(argv[argv.index("--owner") + 1], str(os.getpid()))
            self.assertNotIn("--id", argv, "an id would start the ticket over")
            made.reload()
            self.assertEqual(execute.call_count, 1)

    def test_a_broken_kit_update_keeps_the_loaded_code(self) -> None:
        made = self.driver(Cli([]), Agents())
        with mock.patch.object(made, "_exec") as execute, mock.patch.object(made, "cli", return_value=(1, {})), \
                mock.patch.object(driver, "code_version", return_value="broken"):
            for _ in range(3):
                made.reload()
            execute.assert_not_called()
            self.assertEqual(made.cli.call_count, 1)

    def test_the_watcher_starts_with_the_authors_go_ahead(self) -> None:
        from android_workflow.watch import AUTHOR_OK

        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[{"action": "respond", "items": 1, "ci": []}, {"action": "merged"}],
                  others={"pr feedback": {"status": "ok", "changes": 0}})
        agents = Agents()
        self.drive(cli, agents)
        self.assertIn(AUTHOR_OK, agents.launched[0]["prompt"])
        case = Path(__file__).resolve().parents[3] / "evals/cases/pr-watcher-ai-comments/prompt.md"
        self.assertIn(AUTHOR_OK, case.read_text(encoding="utf-8"), "the eval gives the prompt the driver gives")

    def test_a_restarted_driver_asks_the_open_question_again(self) -> None:
        (self.run_dir / "pr-feedback.json").write_text(json.dumps({"ask_user": [
            {"items": ["c1"], "question": "Short or long copy?"}, {"items": ["c2"], "question": "Old one?"}]}), encoding="utf-8")
        watch_file = self.run_dir / "pr-watch.json"
        watch_file.write_text(json.dumps({"asked": {"c1": 1, "c2": 1}, "handled": {"c2": {}}}), encoding="utf-8")
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[lambda: driver.answer(self.target, "short") and {"action": "wait"},
                            {"action": "wait"}, {"action": "merged"}],
                  others={"pr feedback": {"status": "ok", "changes": 0}})
        agents = Agents()
        self.assertEqual(self.drive(cli, agents)["status"], "merged")
        self.assertEqual([line for line in self.notices if line.endswith("?")], ["Short or long copy?"])
        self.assertEqual(sum("decided on ['c1']: short" in item["prompt"] for item in agents.launched), 1)
        self.assertNotIn("c1", json.loads(watch_file.read_text(encoding="utf-8"))["asked"])

    def test_a_bug_in_the_driver_ends_the_run_as_crashed_with_its_cause(self) -> None:
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[lambda: (_ for _ in ()).throw(TypeError("boom"))])
        outcome = self.drive(cli, Agents())
        self.assertEqual(outcome["status"], "crashed")
        self.assertIn("TypeError: boom", outcome["why"])
        seen = driver.pending(self.target)
        self.assertEqual((seen["driver"], seen["ended"]), ("ended", "crashed"))
        self.assertIn("TypeError: boom", seen["why"])
        self.assertTrue(any("crashed" in line for line in self.notices))
        self.assertIn("Traceback", (self.run_dir / driver.FOLDER / driver.LOG_FILE).read_text(encoding="utf-8"))

    RENDER_WAIT = {"next": "wait", "agent": "aw-media", "why": "the Render analyst is rendering and judging the UI",
                   "if_returned": "CLI render verdict --target TARGET, then CLI next --target TARGET"}

    def test_the_render_spawn_starts_the_analyst_and_never_runs_its_command_first(self) -> None:
        """The Render spawn names the command the analyst runs after writing its request; the driver ran it
        itself (refused: no request), never started the analyst and logged a fake `--returned Media`."""
        cli = Cli([{"next": "spawn", "agent": "aw-media", "mode": "render", "stage": None,
                    "command": "CLI render run --target TARGET", "done": "CLI render verdict --target TARGET"},
                   dict(self.RENDER_WAIT), {"next": "done", "why": "end"}])
        agents = Agents({"aw-media": ["DONE: 2 AC met in the renders"]})
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        self.assertEqual(agents.names().count("aw-media"), 1)
        self.assertFalse([name for name in agents.names() if name.startswith("command:render")])
        self.assertFalse([call for call in cli.named("next") if "--returned" in call])

    def test_a_render_analyst_that_ends_without_its_file_runs_once_more_then_asks(self) -> None:
        self.answers = ["stop"]
        cli = Cli([{"next": "spawn", "agent": "aw-media", "mode": "render", "command": "CLI render run --target TARGET"},
                   *[dict(self.RENDER_WAIT) for _ in range(6)]])
        agents = Agents({"aw-media": ["DONE: rendered", "DONE: rendered"]})
        outcome = self.drive(cli, agents)
        self.assertEqual(outcome["status"], "stopped")
        self.assertEqual(agents.names().count("aw-media"), 2)
        log = (self.run_dir / driver.FOLDER / driver.LOG_FILE).read_text(encoding="utf-8")
        self.assertIn("ended twice without writing its file", log)
        self.assertFalse([call for call in cli.named("next") if "--returned" in call])

    def test_a_restarted_driver_asks_again_for_a_render_spawn_it_never_saw(self) -> None:
        from android_workflow.cli import load_state, save_state

        save_state(self.target, {"render": {"agent": "started", "started_for": "abc"}})
        cli = Cli([dict(self.RENDER_WAIT),
                   {"next": "spawn", "agent": "aw-media", "mode": "render", "command": "CLI render run --target TARGET"},
                   dict(self.RENDER_WAIT), {"next": "done", "why": "end"}])
        agents = Agents({"aw-media": ["DONE: 2 AC met in the renders"]})
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        self.assertNotIn("agent", (load_state(self.target) or {}).get("render") or {})
        self.assertEqual(agents.names().count("aw-media"), 1)

    def test_auto_merge_off_keeps_watching_until_a_manual_merge(self) -> None:
        ready = {"action": "merge", "auto_merge": False}
        cli = Cli([{"next": "watch"}], pr_waits=[ready, ready, {"action": "merged"}])
        self.assertEqual(self.drive(cli, Agents())["status"], "merged")
        self.assertEqual(3, len(cli.named("pr", "wait")))
        self.assertEqual(1, len([notice for notice in self.notices if "manual merge" in notice]))
        self.assertFalse(cli.named("pr", "merge"))


class HelpersTest(unittest.TestCase):
    def setUp(self) -> None:
        live = tempfile.TemporaryDirectory()
        self.addCleanup(live.cleanup)
        patch = mock.patch.dict("os.environ", {"ANDROID_WORKFLOW_LIVE_DIR": live.name})
        patch.start()
        self.addCleanup(patch.stop)

    def test_command_args(self) -> None:
        target = Path("/app")
        self.assertEqual(driver.command_args("CLI gate --target TARGET", target), ["gate", "--target", "/app"])
        self.assertEqual(driver.command_args("CLI device build --target TARGET (background: the APK)", target),
                         ["device", "build", "--target", "/app"])
        self.assertIsNone(driver.command_args('CLI finish --target TARGET --keep-device "<why>"', target))
        self.assertIsNone(driver.command_args("./gradlew --stop in TARGET", target))
        self.assertIsNone(driver.command_args('CLI update-spec --target TARGET --answer "…"', target))

    def test_split_then(self) -> None:
        self.assertEqual(driver.split_then("CLI approve --target TARGET deliver, then CLI next --target TARGET"),
                         ["CLI approve --target TARGET deliver", "CLI next --target TARGET"])

    def test_a_zombie_driver_is_not_running(self) -> None:
        """A driver started as a session's background task stays a zombie until the session reaps it."""
        child = subprocess.Popen(["true"])
        for _ in range(50):
            stat = subprocess.run(["ps", "-o", "stat=", "-p", str(child.pid)], text=True,
                                  capture_output=True, check=False).stdout.strip()
            if stat.startswith("Z"):
                break
            time.sleep(0.05)
        try:
            self.assertFalse(driver._pid_alive(child.pid))
        finally:
            child.wait()
        self.assertTrue(driver._pid_alive(os.getpid()))

    def test_choose_option(self) -> None:
        options = {"accept": "a", "again": "b", "draft": "c"}
        self.assertEqual(driver.choose_option("2", options), "again")
        self.assertEqual(driver.choose_option("Draft please", options), "draft")
        self.assertIsNone(driver.choose_option("hmm", options))

    def test_the_driver_never_bypasses_permissions(self) -> None:
        with mock.patch.object(driver, "config", return_value={"permission_mode": "bypassPermissions"}):
            with self.assertRaises(ValueError):
                driver.permission_mode(Path("/app"))

    def test_headless_agent_command(self) -> None:
        with mock.patch.object(driver, "permission_mode", return_value="auto"):
            argv = driver.Host(Path("/app")).agent_command("aw-planner", "hi", "strong", None)
            resumed = driver.Host(Path("/app")).agent_command("aw-implementer", "go", "standard", "s1")
        self.assertEqual(argv[:2], ["claude", "-p"])
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", argv)  # `-p` refuses stream-json without it
        self.assertIn("opus", argv)
        self.assertEqual(argv[argv.index("--agent") + 1], "aw-planner")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "auto")
        self.assertEqual(resumed[resumed.index("--resume") + 1], "s1")
        self.assertIn("sonnet", resumed)


    def test_codex_commands_use_sandbox_config(self) -> None:
        host = driver.CodexHost(Path("/app"))
        for argv in (host.agent_command("aw-planner", "hi", "strong", None),
                     host.agent_command("aw-implementer", "go", "standard", "s1"),
                     host.step_command("hi", "x")):
            self.assertNotIn("--full-auto", argv)
            self.assertNotIn("--sandbox", argv)
            self.assertIn('sandbox_mode="workspace-write"', argv)
        resumed = host.agent_command("aw-implementer", "go", "standard", "s1")
        self.assertEqual(resumed[:3], ["codex", "exec", "resume"])
        for argv in (host.agent_command("aw-planner", "hi", "strong", None), resumed, host.step_command("hi", "x")):
            self.assertIn("--json", argv, "the driver reads the agent's events while it works")

    def test_codex_agent_model_and_effort_follow_the_role_even_on_resume(self) -> None:
        host = driver.CodexHost(Path("/app"))
        cases = (("aw-planner", "strong", "gpt-6.2-sol", "high"),
                 ("aw-reviewer", "standard", "gpt-6.2-sol", "high"),
                 ("aw-implementer", "standard", "gpt-6.1-terra", "medium"),
                 ("aw-delivery", "fast", "gpt-6-luna", "low"))
        for role, tier, model, effort in cases:
            for session in (None, "prior-session"):
                with self.subTest(role=role, session=session):
                    argv = host.agent_command(role, "stage input", tier, session)
                    self.assertEqual(argv[argv.index("--model") + 1], model)
                    self.assertIn(f'model_reasoning_effort="{effort}"', argv)
        with self.assertRaisesRegex(ValueError, "no Codex profile"):
            host.agent_command("aw-unknown", "stage input", "strong", None)

    def test_agent_results_from_the_event_streams(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out, err = Path(tmp) / "out", Path(tmp) / "err"
            err.write_text("", encoding="utf-8")
            out.write_text("\n".join(json.dumps(event) for event in [
                {"type": "system", "subtype": "init", "session_id": "s-9"},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {}}]}},
                {"type": "result", "subtype": "success", "result": "DONE: plan", "session_id": "s-9",
                 "usage": {"input_tokens": 4, "output_tokens": 6}, "total_cost_usd": 0.01}]) + "\n", encoding="utf-8")
            got = driver.Host(Path(tmp)).result(out, err, 0)
            self.assertEqual((got.text, got.session, got.tokens, got.ok, got.cost_usd), ("DONE: plan", "s-9", 10, True, 0.01))
            out.write_text("\n".join(json.dumps(event) for event in [
                {"type": "thread.started", "thread_id": "th-1"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "I'll look.", "phase": "commentary"}},
                {"type": "item.started", "item": {"type": "command_execution", "command": "/bin/zsh -lc ls"}},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "READY: 3 AC", "phase": "final_answer"}},
                {"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 7}}]) + "\n", encoding="utf-8")
            got = driver.CodexHost(Path(tmp)).result(out, err, 0)
            self.assertEqual((got.text, got.session, got.tokens, got.ok), ("READY: 3 AC", "th-1", 57, True))

    def test_steps_load_the_mcp_server_of_the_terminal_app_they_run_in(self) -> None:
        def command(**env: str) -> list[str]:
            clean = {key: value for key, value in os.environ.items() if not key.endswith("_HOOK_URL")}
            with mock.patch.object(driver, "config", return_value={}), \
                    mock.patch.dict("os.environ", {**clean, **env}, clear=True):
                return driver.Host(Path("/app")).step_command("hi", "sonnet")

        argv = command(MY_TERM_HOOK_URL="http://127.0.0.1:5000/agent/hook", MY_TERM_MCP_TOKEN="secret")
        server = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["my-term"]
        self.assertEqual(server["url"], "http://127.0.0.1:5000/mcp")
        self.assertEqual(server["headers"]["Authorization"], "Bearer ${MY_TERM_MCP_TOKEN}")
        self.assertFalse(any("secret" in part for part in argv))
        self.assertIn("mcp__my-term__linear__get_issue", argv[argv.index("--allowedTools") + 1])
        self.assertEqual(argv[-2:], ["--", "hi"])
        self.assertNotIn("--mcp-config", command())
        self.assertNotIn("--mcp-config", command(MY_TERM_HOOK_URL="http://127.0.0.1:5000/agent/hook", OTHER_MCP_TOKEN="t"))

    def test_a_token_never_goes_to_an_address_outside_this_machine(self) -> None:
        for url in ("https://hooks.example.com/x", "http://localhost.example.com/x", "http://localhost:80@example.com/x"):
            with mock.patch.dict("os.environ", {"MY_TERM_HOOK_URL": url, "MY_TERM_MCP_TOKEN": "t"}, clear=True):
                self.assertEqual(driver.terminal_mcp_args(), [], url)

    def test_a_ticket_the_tracker_cannot_read_stops_before_start(self) -> None:
        calls: list[list[str]] = []

        def cli(args, timeout=0):
            calls.append(args)
            return 0, {}

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(driver, "fetch_ticket", return_value={"error": "connector unauthorized"}):
            with self.assertRaises(driver.Stop) as stopped:
                driver.prestart(Path(tmp), "AB-1", "Title", cli=cli, host=driver.Host(Path(tmp)), say=lambda _: None)
            self.assertEqual(stopped.exception.status, "blocked")
            self.assertIn("connector unauthorized", stopped.exception.why)
            self.assertIn("--description-file", stopped.exception.why)
            self.assertFalse(any(args[0] == "start" for args in calls))

            def wrote(target, ticket, folder, host, say):
                (folder / "ticket-source.md").write_text("# AB-1\n", encoding="utf-8")
                return {"title": "Title", "summary": "text"}

            with mock.patch.object(driver, "fetch_ticket", side_effect=wrote):
                driver.prestart(Path(tmp), "AB-1", "Title", cli=cli, host=driver.Host(Path(tmp)), say=lambda _: None)
            self.assertTrue(any(args[0] == "start" for args in calls))

    def test_driver_host_follows_the_running_agent(self) -> None:
        with mock.patch.object(driver, "config", return_value={}), \
                mock.patch.dict("os.environ", {"ANDROID_WORKFLOW_DRIVER_HOST": ""}), \
                mock.patch("android_workflow.cli.agent_host", return_value="codex"):
            self.assertEqual(driver.host_for(Path("/app")).name, "codex")
        with mock.patch.object(driver, "config", return_value={}), \
                mock.patch.dict("os.environ", {"ANDROID_WORKFLOW_DRIVER_HOST": ""}), \
                mock.patch("android_workflow.cli.agent_host", return_value="cursor"):
            self.assertEqual(driver.host_for(Path("/app")).name, "claude")
        with mock.patch.object(driver, "config", return_value={"host": "claude"}), \
                mock.patch.dict("os.environ", {"ANDROID_WORKFLOW_DRIVER_HOST": ""}), \
                mock.patch("android_workflow.cli.agent_host", return_value="codex"):
            self.assertEqual(driver.host_for(Path("/app")).name, "claude")


if __name__ == "__main__":
    unittest.main()

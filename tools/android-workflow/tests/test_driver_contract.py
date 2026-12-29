"""The contract between what the CLI answers and what the driver does with it.

Every driver bug a real run met came from an answer the driver's fake CLI never produced: `pr wait` gives
`items` as a count, the Render spawn names the command its analyst runs, the Device "before" spawn logs
itself with `done`, a resume carries `then … --note "<summary>"`. These tests take the answers from the
CLI's own producers (or read every one the code can emit) and require the driver to handle each with no
step off the deterministic path (`RUN/driver/anomalies.jsonl` stays empty).
"""

from __future__ import annotations

import ast
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ["ANDROID_WORKFLOW_NO_USAGE"] = "1"

from android_workflow import decide, driver, panel, render, watch  # noqa: E402
from android_workflow.cli import STAGE_ROLES  # noqa: E402
from android_workflow.paths import set_current, ticket_slug, workflow_root  # noqa: E402
from test_driver import Agents, Cli  # noqa: E402

PACKAGE = Path(driver.__file__).parent
# The modules `next` answers from in the ticket workflow (review.py and triage.py have their own loops).
TICKET_WORKFLOW = ("decide.py", "render.py", "panel.py")
TERMINAL = {"watch", "done"}  # the driver's loop ends on these
TICKET = "T-1"


def _emitted() -> tuple[dict[str, set[str]], set[str]]:
    """`next` values (→ the files emitting them) and `_spawn` fields the ticket workflow can answer."""
    nexts: dict[str, set[str]] = {}
    fields: set[str] = set()
    for name in TICKET_WORKFLOW:
        for node in ast.walk(ast.parse((PACKAGE / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in {"_answer", "_spawn"}:
                if node.func.id == "_answer" and node.args and isinstance(node.args[0], ast.Constant):
                    nexts.setdefault(str(node.args[0].value), set()).add(name)
                if node.func.id == "_spawn":
                    nexts.setdefault("spawn", set()).add(name)
                    fields.update(keyword.arg for keyword in node.keywords if keyword.arg)
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if (isinstance(key, ast.Constant) and key.value == "next" and isinstance(value, ast.Constant)
                            and re.fullmatch(r"[a-z_]+", str(value.value))):
                        nexts.setdefault(str(value.value), set()).add(name)
    return nexts, fields


class StaticContractTest(unittest.TestCase):
    def test_every_next_the_ticket_workflow_emits_has_a_driver_handler(self) -> None:
        nexts, _ = _emitted()
        handled = {name[3:] for name in dir(driver.Driver) if name.startswith("on_")} | TERMINAL
        missing = {value: sorted(files) for value, files in nexts.items() if value not in handled}
        self.assertEqual(missing, {}, "add Driver.on_<next> (or a terminal) for each: a missing one falls to "
                                      "a model step at run time")

    def test_every_spawn_field_is_the_drivers_or_the_agents(self) -> None:
        """A new field must say who acts on it: `command` and `done` meant different things per spawn."""
        _, fields = _emitted()
        with tempfile.TemporaryDirectory() as folder:
            set_current(Path(folder), TICKET)
            (workflow_root(Path(folder)) / ticket_slug(TICKET)).mkdir(parents=True)
            fields |= set(render.render_agent(Path(folder), {}))
        fields |= set(panel.second_spawn("a reason", False))
        unknown = sorted(fields - driver.NOT_INPUT - driver.AGENT_INPUT)
        self.assertEqual(unknown, [], "put each in driver.NOT_INPUT (the driver acts on it) or driver.AGENT_INPUT")
        self.assertFalse(driver.NOT_INPUT & driver.AGENT_INPUT)


class ProducerContractTest(unittest.TestCase):
    """The driver on answers built by the CLI's own code, with fake agents only."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name)
        set_current(self.target, TICKET)
        self.run_dir = workflow_root(self.target) / ticket_slug(TICKET)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        live = mock.patch.dict("os.environ", {"ANDROID_WORKFLOW_LIVE_DIR": str(self.target / "_live")})
        live.start()
        self.addCleanup(live.stop)
        self.addCleanup(self.tmp.cleanup)

    def drive(self, cli: Cli, agents: Agents) -> dict[str, Any]:
        with mock.patch.object(driver, "permission_mode", return_value="auto"), \
                mock.patch("android_workflow.conductor.hand_back"):
            made = driver.Driver(self.target, host=driver.Host(self.target), cli=cli, spawn_process=agents,
                                 sleep=lambda _: None, notify=lambda _: None, ticket=TICKET)
            return made.drive()

    def assertDeterministic(self) -> None:  # noqa: N802 - unittest style
        self.assertEqual(driver.anomalies(self.target), [])

    def test_pr_feedback_from_pr_wait_as_it_prints(self) -> None:
        decision = {"action": "respond", "pr": 7, "url": "u", "items": [{"id": "c1", "kind": "thread"}],
                    "ci": [], "reviewers": {"requested": [], "approved": [], "changes_requested": []}}
        (self.run_dir / "pr-feedback.json").write_text(json.dumps({"changes": [], "ask_user": []}), encoding="utf-8")
        cli = Cli([{"next": "watch", "command": "CLI pr wait --target TARGET"}],
                  pr_waits=[watch._compact(decision), {"action": "merged"}],
                  others={"pr feedback": {"status": "ok", "changes": 0}})
        self.assertEqual(self.drive(cli, Agents())["status"], "merged")
        self.assertDeterministic()

    def test_validated_pr_feedback_starts_implementation_on_a_completed_run(self) -> None:
        watch._write(self.run_dir / "run-state.json", {"status": "completed", "finished_fingerprint": "old"})
        watch._write(self.run_dir / "delivery.json", {"pr": {"number": 7}})
        inbox = {"items": [{"id": "c1", "kind": "thread"}], "ci": []}
        watch._write(self.run_dir / "pr-inbox.json", inbox)
        watch._write(self.run_dir / "pr-feedback.json", {"changes": [
            {"id": "PR-1", "items": ["c1"], "what": "rename the flag"},
        ]})
        feedback, code = watch.check_feedback(self.target)
        self.assertEqual(code, 0, feedback)
        watching = decide.next_action(self.target, record=False)
        self.assertEqual(watching["next"], "watch")

        def finish_round() -> dict[str, str]:
            watch._write(self.run_dir / "run-state.json", {"status": "completed", "finished_fingerprint": "new"})
            return {"status": "completed"}

        class CompletedRunCli(Cli):
            def __call__(self, args: list[str], timeout: float | None) -> tuple[int, dict[str, Any]]:
                if args[0] == "finish":
                    self.calls.append(args)
                    return 0, finish_round()
                if args[0] == "next" and "--returned" not in args:
                    self.calls.append(args)
                    return 0, decide.next_action(self_target, record=False)
                return super().__call__(args, timeout)

        self_target = self.target
        cli = CompletedRunCli([{"next": "finish", "command": "CLI finish --target TARGET"}],
                              pr_waits=[watch._compact({"action": "respond", **inbox}), {"action": "closed"}],
                              others={"pr feedback": feedback, "deliver": {"sha": "f00d", "status": "pushed"}})
        agents = Agents()
        self.assertEqual(self.drive(cli, agents)["status"], "closed")
        self.assertEqual(agents.names(), ["aw-pr-watcher", "aw-implementer", "aw-pr-watcher"])
        self.assertIn('ids: ["PR-1"]', agents.launched[1]["prompt"])
        self.assertIn('read: ["pr-feedback.json"]', agents.launched[1]["prompt"])
        self.assertIn("sha: f00d", agents.launched[2]["prompt"])
        self.assertIn('ids: ["PR-1"]', agents.launched[2]["prompt"])
        self.assertDeterministic()

    def test_the_render_spawn_as_render_builds_it(self) -> None:
        spawn = {"next": "spawn", "why": "render the AC", **render.render_agent(self.target, {"render_ac": ["AC2"]})}
        wait = {"next": "wait", "agent": "aw-media", "why": "the Render analyst is rendering and judging the UI"}
        agents = Agents({"aw-media": ["DONE: AC2 met"]})
        self.assertEqual(self.drive(Cli([spawn, wait, {"next": "done", "why": "end"}]), agents)["status"], "done")
        self.assertEqual(agents.names(), ["aw-media"])
        self.assertDeterministic()

    def test_the_device_before_spawn_logs_itself_with_its_done(self) -> None:
        done = _literal_keyword("decide.py", "_spawn", "done", agent="aw-device")
        cli = Cli([{"next": "spawn", "agent": "aw-device", "stage": "Device", "mode": "before", "done": done},
                   {"next": "wait", "agent": "aw-device", "why": "the Device writes the flows"},
                   {"next": "done", "why": "end"}])
        agents = Agents({"aw-device": ["flows_ready: 2 flows saved and proved on the base build"]})
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        logged = [call for call in cli.named("log") if "flows_ready" in call]
        self.assertEqual(len(logged), 1)
        self.assertIn("flows_ready: 2 flows saved", logged[0][logged[0].index("--note") + 1])
        self.assertFalse([call for call in cli.named("next") if "--returned" in call])
        self.assertDeterministic()

    def test_a_resume_for_a_missing_file_as_decide_builds_it(self) -> None:
        from android_workflow.decide import missing_artifact_step

        stages = {"T6": {"status": "started", "missing_artifact": "review.json was not written"}}
        spawn = missing_artifact_step(self.target, self.run_dir, stages, record=False)
        self.assertIn("<summary>", spawn["then"])
        agents = Agents({"aw-reviewer": ["approved: nothing blocking"]})
        cli = Cli([spawn, {"next": "wait", "agent": "aw-reviewer", "why": "the Reviewer writes review.json"},
                   {"next": "done", "why": "end"}])
        self.assertEqual(self.drive(cli, agents)["status"], "done")
        returned = [call for call in cli.named("next") if "--returned" in call]
        self.assertEqual([call[call.index("--returned") + 1] for call in returned], [STAGE_ROLES["T6"]])
        self.assertFalse([name for name in agents.names() if name == "step"], "no model step to fill a note")
        self.assertDeterministic()


def _literal_keyword(module: str, function: str, keyword: str, agent: str) -> str:
    """The literal `keyword=` of the `function(agent, …)` call in `module`: the exact text the CLI answers."""
    for node in ast.walk(ast.parse((PACKAGE / module).read_text(encoding="utf-8"))):
        if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == function and node.args
                and isinstance(node.args[0], ast.Constant) and node.args[0].value == agent):
            for item in node.keywords:
                if item.arg == keyword and isinstance(item.value, ast.Constant):
                    return str(item.value.value)
    raise AssertionError(f"no {function}({agent!r}, {keyword}=…) in {module}")


if __name__ == "__main__":
    unittest.main()

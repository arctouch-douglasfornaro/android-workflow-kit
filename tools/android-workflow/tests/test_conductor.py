"""The conductor subagent: `orchestrator.model`, the `conductor` offer at start and the claim on `next`."""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

import test_decide
from android_workflow import conductor
from android_workflow.decide import answer_after
from test_returned import Run, run


def set_model(root, value: str) -> None:
    path = root / ".ai" / "android-workflow.json"
    config = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    config["orchestrator"] = {"model": value}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config), encoding="utf-8")


class ConductorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.device = mock.patch("android_workflow.emulator.status", return_value=test_decide.NO_DEVICE)
        self.device.start()
        self.env = mock.patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop("ANDROID_WORKFLOW_ORCHESTRATOR_MODEL", None)

    def tearDown(self) -> None:
        self.env.stop()
        self.device.stop()

    def test_inherit_by_default_and_no_offer(self) -> None:
        with Run() as one:
            self.assertEqual(conductor.model(one.root), "inherit")
            self.assertIsNone(conductor.offer(one.root, "android-workflow"))
            started = run("start", "--target", one.target, "--id", "D-2", "--title", "Change ProfileScreen title",
                          "--type", "chore", "--take-over")[1]
        self.assertTrue(started)
        self.assertNotIn("conductor", started)

    def test_a_model_in_the_config_makes_start_offer_a_conductor(self) -> None:
        with Run() as one:
            set_model(one.root, "sonnet")
            started = run("start", "--target", one.target, "--id", "D-2", "--title", "Change ProfileScreen title",
                          "--type", "chore", "--take-over")[1]
            set_model(one.root, "gpt")
            with self.assertRaises(ValueError):
                conductor.model(one.root)
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_ORCHESTRATOR_MODEL": "haiku"}):
                self.assertEqual(conductor.model(one.root), "haiku")
        self.assertEqual(started["conductor"]["model"], "sonnet")
        self.assertEqual(started["conductor"]["skill"], "android-workflow")
        self.assertTrue(started["conductor"]["id"])

    def test_while_a_conductor_drives_nobody_else_records_a_next(self) -> None:
        with Run() as one:
            code, first, _ = run("next", "--target", one.target, "--conductor", "c1")
            before = one.lines("decisions.jsonl")
            session = run("next", "--target", one.target)
            other = run("next", "--target", one.target, "--conductor", "c2")
            returned = run("next", "--target", one.target, "--conductor", "c2", "--returned", "Implementer")
            after = one.lines("decisions.jsonl")
            dry = run("next", "--target", one.target, "--dry-run")[0]  # reading never needs the claim
            status = run("conductor", "--target", one.target)[1]
            released = run("conductor", "--target", one.target, "--release")[1]
            again = run("next", "--target", one.target)[0]
        self.assertEqual(code, 0)
        self.assertEqual(first["next"], "wait")
        self.assertEqual((session[0], other[0], returned[0]), (2, 2, 2))
        self.assertIn("conductor c1 drives this run", session[2])
        self.assertIn("SendMessage", session[2])
        self.assertIn("two conductors", other[2])
        self.assertEqual(after, before)
        self.assertEqual(dry, 0)
        self.assertEqual((status["status"], status["conductor"]), ("claimed", "c1"))
        self.assertEqual(released, {"status": "released", "conductor": "c1"})
        self.assertEqual(again, 0)

    def test_a_dead_conductor_claim_expires(self) -> None:
        with Run() as one:
            run("next", "--target", one.target, "--conductor", "c1")
            claim = one.rundir / conductor.CLAIM_FILE
            claim.write_text(json.dumps({"id": "c1", "at": time.time() - conductor.CLAIM_SECONDS - 1}), encoding="utf-8")
            self.assertEqual(run("conductor", "--target", one.target)[1]["status"], "expired")
            self.assertEqual(run("next", "--target", one.target, "--conductor", "c2")[0], 0)
            self.assertEqual(json.loads(claim.read_text(encoding="utf-8"))["id"], "c2")

    def test_the_claim_ends_with_the_run(self) -> None:
        with Run() as one:
            answer = answer_after(one.root, lambda record: {"next": "done", "why": "delivered"}, conductor="c1")
            self.assertEqual(answer["next"], "done")
            self.assertFalse((one.rundir / conductor.CLAIM_FILE).exists())
            answer_after(one.root, lambda record: {"next": "wait", "why": "x"}, conductor="c1")
            self.assertTrue((one.rundir / conductor.CLAIM_FILE).exists())

    def test_a_hand_back_notifies_and_shows_the_run_waiting_until_the_conductor_runs_again(self) -> None:
        from android_workflow import alerts

        with Run() as one:
            run("next", "--target", one.target, "--conductor", "c1")
            with mock.patch("android_workflow.alerts.notify", return_value=True) as notify:
                code, answer, _ = run("conductor", "--target", one.target, "--handback", "BLOCKED",
                                      "--why", "the gate fails on\n a Gradle cache fault")
            self.assertEqual((code, answer["notified"]), (0, True))
            self.assertIn("BLOCKED: the gate fails on a Gradle cache fault", notify.call_args[0][2])
            waiting = alerts.needs_you(one.rundir, {"status": "running"})
            self.assertEqual(waiting["why"], "BLOCKED: the gate fails on a Gradle cache fault")
            run("next", "--target", one.target, "--conductor", "c1")  # resumed with the answer
            self.assertFalse((one.rundir / conductor.HANDBACK_FILE).exists())


if __name__ == "__main__":
    unittest.main()

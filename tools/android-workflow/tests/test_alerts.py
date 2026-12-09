"""When a run waits for the developer: what counts as waiting, the one notification per new question, the config."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import alerts


def decision(run: Path, at: float, next_step: str, why: str, name: str = "decisions.jsonl") -> None:
    with (run / name).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": at, "next": next_step, "why": why}) + "\n")


class NeedsYouTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "T-1"
        self.run_dir.mkdir()

    def test_a_planner_question_or_a_last_ask_user_is_a_wait_and_a_later_answer_clears_it(self) -> None:
        self.assertIsNone(alerts.needs_you(self.run_dir, {"status": "running"}))
        self.assertEqual(alerts.needs_you(self.run_dir, {"status": "paused", "pending_question": {"question": "Which plan?"},
                                                          "updated_at": 5})["why"], "Which plan?")
        decision(self.run_dir, 1, "spawn", "the Planner")
        decision(self.run_dir, 2, "ask_user", "the device check is partial")
        self.assertEqual(alerts.needs_you(self.run_dir, {"status": "running"}), {"why": "the device check is partial", "since": 2})
        decision(self.run_dir, 3, "finish", "every check passed")  # the developer answered, the run moved on
        self.assertIsNone(alerts.needs_you(self.run_dir, {"status": "running"}))

    def test_review_and_triage_decisions_count_and_a_finished_run_waits_on_no_one(self) -> None:
        decision(self.run_dir, 1, "ask_user", "post the review?", "review-decisions.jsonl")
        with (self.run_dir / "review-decisions.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": 2, "edit": {"dropped": []}}) + "\n")  # not an answer of `next`
        self.assertEqual(alerts.needs_you(self.run_dir, {"status": "running"})["why"], "post the review?")
        decision(self.run_dir, 3, "spawn", "the Device", "triage-decisions.jsonl")
        self.assertIsNone(alerts.needs_you(self.run_dir, {"status": "running"}))
        decision(self.run_dir, 4, "ask_user", "show the draft", "triage-decisions.jsonl")
        self.assertIsNone(alerts.needs_you(self.run_dir, {"status": "completed"}))

    def test_a_new_question_notifies_once_and_the_same_one_again_stays_quiet(self) -> None:
        with mock.patch.object(alerts, "notify", return_value=True) as sent:
            self.assertFalse(alerts.on_decision(None, self.run_dir, {"next": "spawn", "why": "x"}))
            self.assertTrue(alerts.on_decision(None, self.run_dir, {"next": "ask_user", "why": "partial", "question": "Accept?"}))
            decision(self.run_dir, 1, "ask_user", "partial")
            self.assertFalse(alerts.on_decision(None, self.run_dir, {"next": "ask_user", "why": "partial"}))  # `next` again
            self.assertTrue(alerts.on_decision(None, self.run_dir, {"next": "ask_user", "why": "another question"}))
            self.assertTrue(alerts.on_decision(None, self.run_dir, {"next": "ask_user", "why": "a business question is open",
                                                                    "question": {"id": "b-1", "question": "Keep the pin?"}}))
        self.assertEqual([call.args[1:] for call in sent.call_args_list],
                         [("T-1", "Accept?"), ("T-1", "another question"), ("T-1", "Keep the pin?")])

    def test_office_alerts_config_turns_the_sound_or_the_notification_off(self) -> None:
        target = Path(self.tmp.name) / "app"
        (target / ".ai").mkdir(parents=True)
        self.assertEqual(alerts.settings(target), {"sound": True, "notify": True})
        (target / ".ai/android-workflow.json").write_text(json.dumps({"office": {"alerts": {"notify": False}}}))
        self.assertEqual(alerts.settings(target), {"sound": True, "notify": False})
        with mock.patch.object(alerts, "_quiet", return_value=False), mock.patch.object(alerts.subprocess, "run") as run:
            self.assertFalse(alerts.notify(target, "T-1", "Accept?"))
            run.assert_not_called()

    def test_a_notification_runs_osascript_with_the_text_quoted(self) -> None:
        with mock.patch.object(alerts, "_quiet", return_value=False), mock.patch.object(alerts.subprocess, "run") as run:
            self.assertTrue(alerts.notify(None, "T-1", 'Open "draft"?'))
        script = run.call_args.args[0][2]
        self.assertIn('display notification "Open \\"draft\\"?"', script)
        self.assertIn('with title "T-1 needs you"', script)

    def test_tests_never_post_a_real_notification(self) -> None:
        self.assertTrue(alerts._quiet())


if __name__ == "__main__":
    unittest.main()

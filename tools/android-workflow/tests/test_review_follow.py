"""The detached follower of a PR we reviewed (review_follow.py)."""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", tempfile.mkdtemp(prefix="aw-state-"))

import unittest
from pathlib import Path
from unittest import mock

from android_workflow import follow, review_follow, review_inbox

MAIN = Path(tempfile.mkdtemp(prefix="aw-follow-main-"))


def posted(event: str, head: str = "A", at: float = 1_000.0) -> dict:
    return {"posted": [{"event": event, "head": head, "at": at}]}


class StepTests(unittest.TestCase):
    def setUp(self) -> None:
        review_follow.state_path(MAIN, 7).unlink(missing_ok=True)

    def step(self, review_state: dict, pr: dict, now: float = 5_000.0) -> dict:
        with mock.patch.object(review_follow, "_review_state", return_value=(None, review_state)):
            return review_follow.step(MAIN, 7, now=now, fetch=lambda *_: pr)

    def test_no_new_commits_waits(self) -> None:
        self.assertEqual(self.step(posted("REQUEST_CHANGES"), {"state": "OPEN", "headRefOid": "A"})["action"], "wait")

    def test_a_polling_session_keeps_the_new_round(self) -> None:
        state = {**posted("COMMENT"), "watch": {"last_poll": 4_900.0}}
        with mock.patch.object(review_inbox, "launch") as launch:
            result = self.step(state, {"state": "OPEN", "headRefOid": "B"})
        self.assertEqual((result["action"], result["why"]), ("wait", "a session is following the PR"))
        launch.assert_not_called()

    def test_new_commits_after_changes_requested_start_one_new_round(self) -> None:
        state = {**posted("REQUEST_CHANGES"), "watch": {"last_poll": 1_000.0}}
        with mock.patch.object(review_inbox, "session_pid", return_value=4242), \
                mock.patch.object(follow, "developer_wrote", return_value=False), \
                mock.patch.object(review_inbox, "stop_session") as stop, \
                mock.patch.object(review_follow.time, "sleep"), \
                mock.patch.object(review_inbox, "launch", return_value={"status": "launched"}) as launch:
            first = self.step(state, {"state": "OPEN", "headRefOid": "B"})
            again = self.step(state, {"state": "OPEN", "headRefOid": "B"})
        self.assertEqual((first["action"], first["stopped_session"]), ("launched", 4242))
        stop.assert_called_once_with(4242, 0)
        launch.assert_called_once_with(MAIN, "7", force=True)
        self.assertEqual(again["action"], "wait")  # one launch per head

    def test_a_session_the_developer_wrote_in_is_never_stopped(self) -> None:
        with mock.patch.object(review_inbox, "session_pid", return_value=4242), \
                mock.patch.object(follow, "developer_wrote", return_value=None), \
                mock.patch.object(review_inbox, "stop_session") as stop, \
                mock.patch.object(review_inbox, "launch", return_value={"status": "launched"}):
            result = self.step(posted("COMMENT"), {"state": "OPEN", "headRefOid": "B"})
        self.assertEqual(result["action"], "launched")
        stop.assert_not_called()

    def test_an_approval_removes_the_worktree_after_the_grace(self) -> None:
        with mock.patch.object(review_inbox, "finish", return_value={"status": "finished"}) as finish:
            early = self.step(posted("APPROVE", at=4_950.0), {"state": "OPEN", "headRefOid": "A"})
            late = self.step(posted("APPROVE", at=1_000.0), {"state": "OPEN", "headRefOid": "A"})
        self.assertEqual((early["action"], late["action"], late["why"]), ("wait", "finished", "approved"))
        finish.assert_called_once_with(MAIN, 7, "PR", approved=True)

    def test_a_merged_pr_finishes(self) -> None:
        with mock.patch.object(review_inbox, "finish", return_value={"status": "finished"}) as finish:
            result = self.step(posted("REQUEST_CHANGES"), {"state": "MERGED", "headRefOid": "B"})
        self.assertEqual(result["action"], "finished")
        finish.assert_called_once_with(MAIN, 7, "PR")

    def test_github_offline_waits(self) -> None:
        self.assertEqual(self.step(posted("COMMENT"), {})["action"], "wait")

    def test_start_is_off_under_tests_and_idempotent_otherwise(self) -> None:
        with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_NO_REVIEW_FOLLOW": "1"}):
            self.assertEqual(review_follow.start(MAIN, 7)["status"], "off")
        with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_NO_REVIEW_FOLLOW": "", "ANDROID_WORKFLOW_NO_WATCH": ""}), \
                mock.patch.object(review_follow, "_main", return_value=MAIN), \
                mock.patch.object(review_follow, "running", return_value=99):
            self.assertEqual(review_follow.start(MAIN, 7), {"status": "running", "pr": 7, "pid": 99})


if __name__ == "__main__":
    unittest.main()

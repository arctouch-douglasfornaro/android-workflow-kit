"""The pilot drives a local review through the draft without invoking publication."""
import fcntl
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import conductor, review
from android_workflow.driver import Host
from android_workflow.review_driver import ReviewDriver
from test_driver import FakePopen
import test_review as fixture


class ReviewDriverTests(unittest.TestCase):
    def setUp(self):
        project = fixture.Project(fixture.FlowTests.CHANGE)
        self.project = project.__enter__()
        self.addCleanup(project.__exit__, None, None, None)
        started = self.project.start()
        self.worktree = Path(started["worktree_path"])
        self.run = Path(started["run"])
        self.launched = []
        fetch = mock.patch.object(review, "fetch_pr", return_value=fixture.fake_pr(self.project.head))
        post = mock.patch.object(review, "post")
        setup = mock.patch("android_workflow.review_driver.run_setup", return_value={"status": "ready"})
        for patch in (fetch, post, setup):
            self.addCleanup(patch.stop)
        self.fetch = fetch.start()
        self.post = post.start()
        setup.start()
        fixture.write_profile(self.worktree)

    def spawn(self, argv, out, err, cwd, env):
        if argv[0] == "claude":
            agent = argv[argv.index("--agent") + 1]
            self.launched.append(agent)
            if agent == "aw-planner":
                review._write(self.run / review.SPEC_FILE,
                              {"status": "ready", "intent": "Load once", "acceptance": []})
            else:
                review._write(self.run / "review.json", {"status": "approved", "blocking": [], "acceptance": []})
            review._write(out, {"result": "READY", "usage": {"output_tokens": 10}})
        else:
            self.assertEqual(argv[2:4], ["review", "ci"])
            review.ci(self.worktree)
        return FakePopen()

    def driver(self):
        return ReviewDriver(self.worktree, host=Host(self.worktree), no_device=True,
                            spawn_process=self.spawn, sleep=lambda _: None)

    def test_full_post_policy_still_stops_at_a_local_draft_and_reuses_checks(self):
        review._write(self.worktree / ".ai/android-workflow.json", {"review": {"post_mode": "full"}})
        first = self.driver().drive()
        self.assertEqual(first["status"], "drafted", first)
        self.assertEqual(first["event"], "APPROVE")
        value = review._read(self.run / review.DRAFT_FILE)
        self.assertNotIn("shown", value)
        self.assertNotIn("asked", value)
        second = self.driver().drive()
        self.assertEqual(second["status"], "drafted", second)
        self.assertEqual(self.launched, ["aw-planner", "aw-reviewer"])
        self.assertEqual(conductor.status(self.worktree)["status"], "free")
        self.post.assert_not_called()

    def test_resumes_a_dispatched_planner_without_launching_it_twice(self):
        interrupted = self.driver()
        interrupted.head = self.project.head
        decision = review.next_action(self.worktree, no_device=True, preview_only=True)
        interrupted.pending = decision
        interrupted.start_checks(decision)
        result = self.driver().drive()
        self.assertEqual(result["status"], "drafted", result)
        self.assertEqual(self.launched, ["aw-planner", "aw-reviewer"])

    def test_moved_head_requires_a_new_round_and_checks_only_the_delta(self):
        self.assertEqual(self.driver().drive()["status"], "drafted")
        head = fixture.push_fix(self.project)
        self.fetch.return_value = fixture.fake_pr(head)
        result = self.driver().drive()
        self.assertEqual(result["status"], "head_changed", result)
        self.assertEqual(self.launched, ["aw-planner", "aw-reviewer"])
        self.project.start(fixture.fake_pr(head))
        result = self.driver().drive()
        self.assertEqual(result["status"], "drafted", result)
        self.assertEqual(result["head"], head)
        self.assertEqual(self.launched, ["aw-planner", "aw-reviewer", "aw-reviewer"])
        self.post.assert_not_called()

    def test_same_head_with_new_claims_does_not_return_the_old_draft(self):
        self.assertEqual(self.driver().drive()["status"], "drafted")
        self.fetch.return_value = fixture.fake_pr(self.project.head, body="Changes the acceptance criteria")
        result = self.driver().drive()
        self.assertEqual(result["status"], "inputs_changed", result)
        self.post.assert_not_called()

    def test_two_worktrees_cannot_drive_the_same_review_at_once(self):
        started = review.start(self.project.main, "7", worktree=self.project.root / "pilot")
        other = Path(started["worktree_path"])
        lock = self.project.main / ".git" / f"android-workflow-review-{self.run.name}.lock"
        with lock.open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = ReviewDriver(other, host=Host(other), no_device=True).drive()
        self.assertEqual(result["status"], "busy", result)

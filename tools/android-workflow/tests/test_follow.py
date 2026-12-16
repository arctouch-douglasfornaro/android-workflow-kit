"""The supervisor follows open PRs itself (follow.py): one read per pass, a tab only for agent work, and a
session hands its watch over (`release`, `handoff`) instead of polling GitHub turn after turn."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
os.environ.pop("ANDROID_WORKFLOW_HOST", None)

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import autopilot, follow, pr_inbox, review, review_inbox, watch, work_inbox
from android_workflow.paths import current_pointer


def point(checkout: Path, ticket: str) -> None:
    pointer = current_pointer(checkout)
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(json.dumps({"ticket_id": ticket}))


class FollowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.main = (Path(self.tmp.name) / "app").resolve()
        (self.main / ".ai").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.main)], check=True)
        subprocess.run(["git", "-C", str(self.main), "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q",
                        "--allow-empty", "-m", "init"], check=True)
        # follow.py runs only with the opt-in `autopilot.follow: supervisor` (the default is `tabs`)
        (self.main / ".ai" / "android-workflow.json").write_text(json.dumps({"autopilot": {"follow": "supervisor"}}))
        self.launched: list[tuple] = []
        self.finished: list[tuple] = []

        def launch_review(main, ref, agent=None, dry_run=False, force=False):
            self.launched.append(("review", int(ref), agent))
            return {"status": "launched"}

        def launch_watch(main, number, agent=None, dry_run=False, force=False):
            self.launched.append(("watch", number, agent))
            return {"status": "launched"}

        def finish(target, number, kind="PR", hand_session=True):
            self.assertFalse(hand_session)  # the supervisor never hunts for a session started by hand
            self.finished.append((kind, number))
            return {"status": "finished"}

        for patch in (mock.patch.object(review_inbox, "launch", side_effect=launch_review),
                      mock.patch.object(pr_inbox, "launch", side_effect=launch_watch),
                      mock.patch.object(review_inbox, "finish", side_effect=finish),
                      mock.patch.object(review_inbox, "session_alive", return_value=False)):
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def review_run(self, number: int, posted: bool = True) -> tuple[Path, Path]:
        worktree = self.main.parent / f"wt-review-PR-{number}"
        subprocess.run(["git", "-C", str(self.main), "worktree", "add", "-q", "--detach", str(worktree)], check=True)
        run = worktree / ".ai" / "workflow" / f"PR-{number}"
        run.mkdir(parents=True)
        state = {"pr": number, "posted": [{"event": "APPROVE"}] if posted else []}
        (run / "review-state.json").write_text(json.dumps(state))
        point(worktree, f"PR-{number}")
        old = time.time() - 3600
        os.utime(run / "review-state.json", (old, old))
        return worktree, run

    def own_run(self, number: int) -> Path:
        checkout = self.main.parent / f"wt-own-{number}"
        run = checkout / ".ai" / "workflow" / "T-1"
        run.mkdir(parents=True)
        (run / "run-state.json").write_text(json.dumps({"status": "done"}))
        point(checkout, "T-1")
        old = time.time() - 3600
        os.utime(run / "run-state.json", (old, old))
        return checkout


class ReviewFollowTest(FollowTest):
    def test_a_quiet_pr_is_only_read_and_marked(self) -> None:
        _, run = self.review_run(7)
        with mock.patch.object(review, "wait", return_value={"status": "timed_out"}) as wait:
            report = follow.pass_once(self.main, "codex", [], set())
        self.assertEqual(report["reviews"][7], {"action": "wait"})
        self.assertTrue(wait.call_args.kwargs["stay"])
        self.assertEqual(wait.call_args.kwargs["timeout"], 0)
        self.assertTrue((run / follow.MARK_FILE).is_file())
        self.assertEqual(self.launched, [])

    def test_replies_or_new_commits_open_one_review_tab_and_not_again_right_away(self) -> None:
        self.review_run(7)
        with mock.patch.object(review, "wait", return_value={"status": "replies", "count": 1}):
            first = follow.pass_once(self.main, "codex", [], set())
            again = follow.pass_once(self.main, "codex", [], set())
        self.assertEqual(first["reviews"][7]["launch"], "launched")
        self.assertEqual(again["reviews"][7]["launch"], "later")
        self.assertEqual(self.launched, [("review", 7, "codex")])

    def test_a_merged_pr_is_finished_once(self) -> None:
        self.review_run(7)
        with mock.patch.object(review, "wait", return_value={"status": "merged"}):
            follow.pass_once(self.main, "codex", [], set())
            follow.pass_once(self.main, "codex", [], set())
        self.assertEqual(self.finished, [("PR", 7)])

    def test_an_unposted_review_or_a_session_at_work_is_left_alone(self) -> None:
        self.review_run(7, posted=False)
        _, run = self.review_run(8)
        (run / "stage-log.md").write_text("a session is writing\n")  # newer than any mark
        with mock.patch.object(review, "wait", return_value={"status": "replies"}) as wait:
            report = follow.pass_once(self.main, "codex", [], set())
        self.assertNotIn(7, report["reviews"])
        self.assertEqual(report["reviews"][8]["action"], "session")
        wait.assert_not_called()

    def test_its_own_reads_never_make_a_pr_look_busy(self) -> None:
        _, run = self.review_run(7)

        def writes(target, timeout=0, stay=False):
            (run / "review-state.json").write_text(json.dumps({"pr": 7, "posted": [{}], "watch": {"started_at": 1}}))
            return {"status": "timed_out"}

        with mock.patch.object(review, "wait", side_effect=writes):
            follow.pass_once(self.main, "codex", [], set())
            second = follow.pass_once(self.main, "codex", [], set())
        self.assertEqual(second["reviews"][7], {"action": "wait"})

    def test_one_pass_opens_at_most_a_few_tabs(self) -> None:
        for number in range(1, 6):
            self.review_run(number)
        with mock.patch.object(review, "wait", return_value={"status": "new_commits"}):
            follow.pass_once(self.main, "codex", [], set())
        self.assertEqual(len(self.launched), follow.LAUNCHES_PER_PASS)


class OwnFollowTest(FollowTest):
    def own(self, checkout: Path) -> list[dict]:
        return [{"number": 11, "checkout": str(checkout)}]

    def test_merge_sync_and_finish_run_without_an_agent(self) -> None:
        checkout = self.own_run(11)
        with mock.patch.object(watch, "status", return_value={"action": "merge", "auto_merge": True}), \
                mock.patch.object(watch, "merge", return_value=({"status": "merged"}, 0)) as merge:
            report = follow.pass_once(self.main, "codex", self.own(checkout), set())
        merge.assert_called_once()
        self.assertEqual(report["own"][11], {"action": "merge", "result": "merged"})
        with mock.patch.object(watch, "status", return_value={"action": "sync", "reason": "behind"}), \
                mock.patch.object(watch, "sync", return_value=({"status": "synced"}, 0)) as sync:
            report = follow.pass_once(self.main, "codex", self.own(checkout), set())
        sync.assert_called_once()
        self.assertEqual(report["own"][11]["result"], "synced")
        with mock.patch.object(watch, "status", return_value={"action": "merged"}), \
                mock.patch("android_workflow.cli.log_stage") as logged:
            follow.pass_once(self.main, "codex", self.own(checkout), set())
        logged.assert_called_once()
        self.assertEqual(self.finished, [("WATCH", 11)])
        self.assertEqual(self.launched, [])

    def test_comments_failing_checks_or_a_conflict_open_the_watch_tab(self) -> None:
        checkout = self.own_run(11)
        with mock.patch.object(watch, "status", return_value={"action": "sync", "reason": "behind"}), \
                mock.patch.object(watch, "sync", return_value=({"status": "conflict", "files": ["A.kt"]}, 1)):
            report = follow.pass_once(self.main, "codex", self.own(checkout), set())
        self.assertEqual((report["own"][11]["action"], report["own"][11]["launch"]), ("conflict", "launched"))
        self.assertEqual(self.launched, [("watch", 11, "codex")])

    def test_ready_without_auto_merge_is_told_once_and_needs_user_stops_following(self) -> None:
        checkout = self.own_run(11)
        with mock.patch.object(watch, "status", return_value={"action": "merge", "auto_merge": False}):
            first = follow.pass_once(self.main, "codex", self.own(checkout), set())
            second = follow.pass_once(self.main, "codex", self.own(checkout), set())
        self.assertIn("tell", first["own"][11])
        self.assertNotIn("tell", second["own"][11])
        with mock.patch.object(watch, "status", return_value={"action": "needs_user", "reason": "watched for 8 hours"}):
            follow.pass_once(self.main, "codex", self.own(checkout), set())
        with mock.patch.object(watch, "status") as status:
            report = follow.pass_once(self.main, "codex", self.own(checkout), set())
        status.assert_not_called()
        self.assertEqual(report["own"][11]["action"], "handed_over")

    def test_a_pr_its_ticket_session_still_builds_or_with_no_run_here(self) -> None:
        checkout = self.own_run(11)
        with mock.patch.object(watch, "status") as status:
            report = follow.pass_once(self.main, "codex", self.own(checkout), {11})
        status.assert_not_called()
        self.assertEqual(report["own"][11]["action"], "session")
        bare = self.main.parent / "wt-bare"
        bare.mkdir()
        report = follow.pass_once(self.main, "codex", [{"number": 12, "checkout": str(bare)}], set())
        self.assertEqual((report["own"][12]["action"], report["own"][12]["launch"]), ("no_run", "launched"))


class HandoffTest(FollowTest):
    def test_the_review_wait_reads_once_and_hands_over_when_the_autopilot_follows(self) -> None:
        worktree, run = self.review_run(7)
        (run / "pr-context.json").write_text(json.dumps({"number": 7, "head": "abc"}))
        with mock.patch.object(follow, "active", return_value=True), \
                mock.patch.object(review, "fetch_pr", return_value={"state": "OPEN", "headRefOid": "abc"}), \
                mock.patch("android_workflow.watch._remote", return_value=("github.com", "o/r")), \
                mock.patch("android_workflow.watch.github_env", return_value={}), \
                mock.patch.object(review, "_write_inbox", return_value=[]):
            handed = review.wait(worktree, timeout=300)
            with mock.patch("android_workflow.watch.time.sleep") as sleep:
                kept = review.wait(worktree, timeout=0, stay=True)
        self.assertEqual(handed["status"], "handoff")
        self.assertIn("CLI review release", handed["next"])
        self.assertEqual(kept["status"], "timed_out")
        sleep.assert_not_called()

    def test_the_pr_wait_hands_over_only_when_nothing_is_to_do(self) -> None:
        with mock.patch.object(follow, "active", return_value=True), \
                mock.patch.object(watch, "status", return_value={"action": "wait", "waiting_for": ["checks running"]}):
            handed = watch.wait(self.main, 11)
        self.assertEqual(handed["action"], "handoff")
        self.assertIn("pr release", watch.next_step(handed, self.main))
        with mock.patch.object(follow, "active", return_value=True), \
                mock.patch.object(watch, "status", return_value={"action": "respond", "items": [], "ci": []}):
            self.assertEqual(watch.wait(self.main, 11)["action"], "respond")

    def test_release_keeps_the_watch_without_the_autopilot_and_closes_only_a_launched_tab(self) -> None:
        checkout = self.own_run(11)
        with mock.patch.object(follow, "active", return_value=False):
            self.assertEqual(follow.release(checkout, 11, "WATCH")["status"], "kept")
        with mock.patch.object(follow, "active", return_value=True), \
                mock.patch.object(follow, "_launched_pid", return_value=None), \
                mock.patch.object(review_inbox, "stop_session") as stop:
            by_hand = follow.release(checkout, 11, "WATCH")
        stop.assert_not_called()
        self.assertEqual((by_hand["status"], by_hand["session"]["stopped"]), ("released", False))
        self.assertTrue((checkout / ".ai" / "workflow" / "T-1" / follow.MARK_FILE).is_file())
        with mock.patch.object(follow, "active", return_value=True), \
                mock.patch.object(follow, "_launched_pid", return_value=4242), \
                mock.patch.object(follow, "developer_wrote", return_value=False), \
                mock.patch.object(review_inbox, "stop_session") as stop:
            launched = follow.release(checkout, 11, "WATCH")
        stop.assert_called_once()
        self.assertEqual(stop.call_args.args[0], 4242)
        self.assertTrue(launched["session"]["stopped"])
        for wrote in (True, None):  # the developer talked in it, or it cannot be told: never closed
            with mock.patch.object(follow, "active", return_value=True), \
                    mock.patch.object(follow, "_launched_pid", return_value=4243), \
                    mock.patch.object(follow, "developer_wrote", return_value=wrote), \
                    mock.patch.object(review_inbox, "stop_session") as stop:
                kept = follow.release(checkout, 11, "WATCH")
            stop.assert_not_called()
            self.assertFalse(kept["session"]["stopped"])
        mark = json.loads((checkout / ".ai" / "workflow" / "T-1" / follow.MARK_FILE).read_text())
        self.assertEqual(mark["released_pid"], 4243)

    def test_a_tab_left_open_after_release_is_followed_and_a_new_tab_starts_beside_it(self) -> None:
        checkout = self.own_run(11)
        follow.mark(checkout / ".ai" / "workflow" / "T-1", released_pid=os.getpid())
        with mock.patch.object(watch, "status", return_value={"action": "respond", "items": [1], "ci": []}), \
                mock.patch.object(follow, "developer_wrote", return_value=True), \
                mock.patch.object(review_inbox, "stop_session") as stop, \
                mock.patch.object(pr_inbox, "launch", return_value={"status": "launched"}) as launch:
            report = follow.pass_once(self.main, "codex", [{"number": 11, "checkout": str(checkout)}], {11})
        stop.assert_not_called()
        self.assertEqual(report["own"][11]["launch"], "launched")
        self.assertTrue(launch.call_args.kwargs["force"])
        log = checkout / ".ai" / "workflow" / "T-1" / "stage-log.md"
        log.write_text("the developer works in the open tab again\n")
        later = time.time() + 10
        os.utime(log, (later, later))
        self.assertFalse(follow.released(checkout))
        self.assertIsNotNone(follow.busy(self.main, checkout, 11, review=False))

    def test_developer_wrote_reads_the_codex_transcript(self) -> None:
        path = Path(self.tmp.name) / "rollout.jsonl"

        def row(text):
            return json.dumps({"payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}})

        path.write_text("\n".join([row("<environment_context>x</environment_context>"), row("# AGENTS.md instructions"),
                                    row("Use the android-workflow skill: /android-workflow T-1 --watch --pr 11")]))
        with mock.patch.object(review_inbox, "_comm", return_value="/usr/local/bin/codex"), \
                mock.patch.object(follow, "_codex_transcripts", return_value=[path]):
            self.assertFalse(follow.developer_wrote(1))
            path.write_text(path.read_text() + "\n" + row("Responda o comentário e continue"))
            self.assertTrue(follow.developer_wrote(1))
        with mock.patch.object(review_inbox, "_comm", return_value="claude"):
            self.assertIsNone(follow.developer_wrote(1))

    def test_active_needs_a_running_supervisor_and_follow_supervisor(self) -> None:
        with mock.patch.object(autopilot, "supervisor_pid", return_value=None):
            self.assertFalse(follow.active(self.main))
        with mock.patch.object(autopilot, "supervisor_pid", return_value=99):
            self.assertFalse(follow.active(self.main))  # started before follow.py: it never follows
            autopilot.update_state(self.main, capabilities=["follow"])
            self.assertTrue(follow.active(self.main))
            (self.main / ".ai" / "android-workflow.json").write_text(json.dumps({"autopilot": {"follow": "tabs"}}))
            self.assertFalse(follow.active(self.main))
            (self.main / ".ai" / "android-workflow.json").write_text(json.dumps({}))
            self.assertFalse(follow.active(self.main))  # the default: each PR keeps its own session


class SupervisorFollowTest(FollowTest):
    def test_the_supervisor_follows_instead_of_opening_a_watch_tab_per_pr(self) -> None:
        supervisor = autopilot.Supervisor(self.main, "codex")
        checkout = self.own_run(11)
        prs = {11: {"headRefName": "feat", "title": "t"}, 12: {"headRefName": "skip", "title": "s", "isDraft": True}}
        with mock.patch.object(supervisor, "env", return_value=({}, "o/r")), \
                mock.patch.object(pr_inbox, "search", return_value=prs), \
                mock.patch.object(pr_inbox, "skip_reason", side_effect=lambda pr, _s: "draft" if pr.get("isDraft") else None), \
                mock.patch.object(pr_inbox, "checkout_for", return_value=checkout), \
                mock.patch.object(work_inbox, "session_alive", return_value=True), \
                mock.patch.object(follow, "pass_once", return_value={"reviews": {}, "own": {}}) as passed:
            supervisor.follow(autopilot.settings(self.main), {"T-9": {"pr": 13}})
        main, agent, own, building = passed.call_args.args
        self.assertEqual((agent, own, building), ("codex", [{"number": 11, "checkout": str(checkout)}], {13}))


class DriveTest(unittest.TestCase):
    def test_drive_drafts_posts_and_gives_the_device_back_then_answers_the_rest(self) -> None:
        target = Path("/tmp/wt")
        answers = iter([{"next": "post", "draft_id": "d1"}, {"next": "done", "also": ["CLI emulator --stop"]}])
        from android_workflow import emulator

        with mock.patch.object(review, "draft", return_value={"draft_id": "d1", "event": "APPROVE"}), \
                mock.patch.object(review, "shown") as shown, \
                mock.patch.object(review, "post", return_value={"status": "posted", "url": "u", "event": "APPROVE"}), \
                mock.patch("android_workflow.retro.auto_capture"), \
                mock.patch.object(review, "next_action", side_effect=lambda *_a, **_k: next(answers)), \
                mock.patch.object(emulator, "stop", return_value={"status": "stopped"}):
            result = review.drive(target, {"next": "draft"})
        shown.assert_called_once_with(target, "d1")
        self.assertEqual(result["next"], "done")
        self.assertEqual([step["step"] for step in result["drove"]], ["draft", "post", "device_back"])
        self.assertNotIn("also", result)
        self.assertEqual(result["show"], f"RUN/{review.DRAFT_MD}")

    def test_drive_stops_at_what_needs_the_agent_or_a_refused_post(self) -> None:
        spawn = {"next": "spawn", "agent": "aw-reviewer"}
        self.assertEqual(review.drive(Path("/tmp/wt"), spawn), spawn)
        with mock.patch.object(review, "shown"), \
                mock.patch.object(review, "post", return_value={"status": "refused", "reason": "head_moved"}):
            result = review.drive(Path("/tmp/wt"), {"next": "post", "draft_id": "d1"})
        self.assertEqual((result["next"], result["post"]["reason"]), ("post", "head_moved"))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import os

# Commands start the office watcher for a live run; tests never leave background processes behind.
os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
# The one office every app publishes to: a throwaway folder, never the developer's own.
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
# The developer's own emulator may be connected; tests never ask adb.
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
# Machine-wide state (build slots, device leases, base checkouts): a throwaway folder, never the developer's.
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import copy
import json
import tempfile
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import delivery, watch
from android_workflow.cli import main
from android_workflow.paths import run_dir
from tests.test_delivery_prebuild import finished_run, git
from tests.test_workflow import AndroidProject

NOW = 1_800_000_000.0
OLD = "2026-01-01T00:00:00Z"
ME = "dev"


def stamp(seconds_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - seconds_ago))


def user(login: str) -> dict:
    return {"__typename": "User", "login": login}


def bot(login: str) -> dict:
    return {"__typename": "Bot", "login": login}


def check(name: str, conclusion: str = "SUCCESS", required: bool = True, completed: str = OLD) -> dict:
    status = "COMPLETED" if conclusion else "IN_PROGRESS"
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion or None,
            "detailsUrl": f"https://github.com/o/r/actions/runs/7/job/{abs(hash(name)) % 1000}",
            "isRequired": required, "completedAt": completed}


def pull_request(**changes) -> dict:
    pr = {
        "id": "PR_1", "number": 5, "url": "https://github.com/o/r/pull/5", "title": "D-1: Change", "state": "OPEN",
        "isDraft": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "APPROVED",
        "createdAt": OLD, "headRefName": "user/D-1-change", "headRefOid": "abc123def4567890", "baseRefName": "main",
        "reviewRequests": {"nodes": []},
        "latestOpinionatedReviews": {"nodes": [{"author": user("ana"), "state": "APPROVED", "submittedAt": OLD}]},
        "reviews": {"nodes": []}, "reviewThreads": {"nodes": []}, "comments": {"nodes": []},
        "commits": {"nodes": [{"commit": {"oid": "abc123def4567890", "committedDate": OLD,
                                          "statusCheckRollup": {"contexts": {"nodes": [check("build")]}}}}]},
    }
    for key, value in changes.items():
        pr[key] = value
    return pr


def thread(*comments: tuple[str, dict, str], resolved: bool = False) -> dict:
    return {"id": "T_1", "isResolved": resolved, "isOutdated": False, "path": "app/Main.kt", "line": 3,
            "comments": {"nodes": [{"id": cid, "author": author, "body": body, "createdAt": OLD, "url": "u"}
                                   for cid, author, body in comments]}}


def fresh_watch(**changes) -> dict:
    state = {"posted": [], "handled": {}, "ci": {}, "rounds": 0}
    state.update(changes)
    return state


CONFIG = dict(watch.DEFAULT_WATCH)


def decide(pr: dict, state: dict | None = None, **config) -> dict:
    return watch.assess(pr, ME, state or fresh_watch(), {**CONFIG, **config}, NOW)


class AssessTests(unittest.TestCase):
    def test_a_merged_or_closed_pr_ends_the_watch(self) -> None:
        self.assertEqual(decide(pull_request(state="MERGED"))["action"], "merged")
        self.assertEqual(decide(pull_request(state="CLOSED"))["action"], "closed")

    def test_approved_and_green_is_ready_to_merge(self) -> None:
        result = decide(pull_request())
        self.assertEqual(result["action"], "merge")
        self.assertTrue(result["auto_merge"])

    def test_a_reviewer_comment_in_a_thread_is_work(self) -> None:
        result = decide(pull_request(reviewThreads={"nodes": [thread(("C1", user("ana"), "Rename this"))]}))
        self.assertEqual(result["action"], "respond")
        self.assertEqual(result["items"][0]["id"], "C1")
        self.assertEqual(result["items"][0]["thread"], "T_1")
        self.assertEqual(result["items"][0]["path"], "app/Main.kt")

    def test_a_thread_whose_last_word_is_ours_waits_for_the_reviewer(self) -> None:
        ours = thread(("C1", user("ana"), "Rename this"), ("C2", user(ME), "Done in abc123"))
        self.assertEqual(decide(pull_request(reviewThreads={"nodes": [ours]}), fresh_watch(posted=["C2"]))["action"], "merge")

    def test_the_developers_own_review_comment_is_work(self) -> None:
        by_hand = thread(("C1", user(ME), "This should use the shared dialog"))
        result = decide(pull_request(reviewThreads={"nodes": [by_hand]}))
        self.assertEqual([item["id"] for item in result["items"]], ["C1"])
        self.assertTrue(result["items"][0]["own"])

    def test_a_new_reviewer_reply_after_ours_is_work_again(self) -> None:
        convo = thread(("C1", user("ana"), "Rename"), ("C2", user(ME), "Done"), ("C3", user("ana"), "Also the test"))
        result = decide(pull_request(reviewThreads={"nodes": [convo]}), fresh_watch(posted=["C2"], handled={"C1": {}}))
        self.assertEqual([item["id"] for item in result["items"]], ["C3"])
        self.assertTrue(result["items"][0]["conversation"][1]["ours"])

    def test_resolved_and_handled_threads_are_not_work(self) -> None:
        resolved = thread(("C1", user("ana"), "Rename"), resolved=True)
        self.assertEqual(decide(pull_request(reviewThreads={"nodes": [resolved]}))["action"], "merge")
        handled = thread(("C1", user("ana"), "Nit"))
        self.assertEqual(decide(pull_request(reviewThreads={"nodes": [handled]}), fresh_watch(handled={"C1": {}}))["action"], "merge")

    def test_bot_review_threads_and_own_comments_count_but_bot_summaries_do_not(self) -> None:
        comments = {"nodes": [
            {"id": "IC1", "author": bot("codecov"), "body": "Coverage report", "url": "u"},
            {"id": "IC2", "author": user(ME), "body": "cc @ana", "url": "u"},
            {"id": "IC3", "author": user("ana"), "body": "Can you add a screenshot?", "url": "u"},
        ]}
        pr = pull_request(comments=comments, reviewThreads={"nodes": [thread(("C1", bot("cursor"), "Bug: race"))]})
        result = decide(pr)
        self.assertEqual(sorted(item["id"] for item in result["items"]), ["C1", "IC2", "IC3"])
        self.assertTrue(next(item for item in result["items"] if item["id"] == "C1")["bot"])
        self.assertTrue(next(item for item in result["items"] if item["id"] == "IC2")["own"])
        self.assertEqual(len(decide(pr, bots=["codecov"])["items"]), 4)
        self.assertEqual(len(decide(pr, fresh_watch(posted=["IC2"]))["items"]), 2)

    def test_a_comment_signed_by_an_ai_is_ai_whoever_posted_it(self) -> None:
        for body, ai in (("Rename this\n\n🤖 Generated with Claude Code", True), ("Nit\n\n_Generated by Codex_", True),
                         ("Nit\n<sub>🤖 Reviewed by SomeTool</sub>", True), ("Rename this", False),
                         ("> 🤖 Generated with Claude Code\n\nI disagree with this one", False),
                         ("This file is generated with buildSrc", False), ("Generated by the Gradle plugin", False)):
            with self.subTest(body=body):
                item = decide(pull_request(reviewThreads={"nodes": [thread(("C1", user("ana"), body))]}))["items"][0]
                self.assertEqual((item["ai"], item["bot"]), (ai, False))
        item = decide(pull_request(reviewThreads={"nodes": [thread(("C1", bot("cursor"), "Bug"))]}))["items"][0]
        self.assertTrue(item["ai"])

    def test_a_comment_already_asked_about_is_not_work_but_holds_the_merge(self) -> None:
        asked = fresh_watch(asked={"C1": 1.0})
        result = decide(pull_request(reviewThreads={"nodes": [thread(("C1", user("ana"), "Which copy?"))]}), asked)
        self.assertEqual(result["action"], "wait")
        self.assertIn("the developer's answer on 1 comment(s)", result["waiting_for"][0])
        again = thread(("C1", user("ana"), "Which copy?"), ("C2", user("ana"), "Use the short one"))
        result = decide(pull_request(reviewThreads={"nodes": [again]}), asked)
        self.assertEqual([item["id"] for item in result["items"]], ["C2"])

    def test_a_review_body_with_changes_requested_is_work(self) -> None:
        reviews = {"nodes": [{"id": "R1", "author": user("ana"), "state": "CHANGES_REQUESTED", "body": "Use the shared dialog", "url": "u"},
                             {"id": "R2", "author": user("ana"), "state": "APPROVED", "body": "LGTM", "url": "u"}]}
        result = decide(pull_request(reviews=reviews))
        self.assertEqual([item["id"] for item in result["items"]], ["R1"])

    def test_a_failing_check_is_work_once_per_head(self) -> None:
        failing = pull_request(commits={"nodes": [{"commit": {"oid": "abc123def4567890", "committedDate": OLD,
                                                              "statusCheckRollup": {"contexts": {"nodes": [check("lint", "FAILURE")]}}}}]})
        result = decide(failing)
        self.assertEqual(result["action"], "respond")
        self.assertEqual(result["ci"][0]["id"], "ci:abc123def456:lint")
        after = decide(failing, fresh_watch(ci={"ci:abc123def456:lint": "ours"}))
        self.assertEqual(after["action"], "wait")
        self.assertIn("failing checks: lint", after["waiting_for"][0])

    def test_an_optional_check_failing_without_this_change_does_not_block(self) -> None:
        contexts = [check("build"), check("mobile-security", "FAILURE", required=False)]
        pr = pull_request(mergeStateStatus="UNSTABLE", commits={"nodes": [{"commit": {
            "oid": "abc123def4567890", "committedDate": OLD, "statusCheckRollup": {"contexts": {"nodes": contexts}}}}]})
        self.assertEqual(decide(pr, fresh_watch(ci={"ci:abc123def456:mobile-security": "unrelated"}))["action"], "merge")

    def test_a_required_check_called_unrelated_still_blocks(self) -> None:
        pr = pull_request(commits={"nodes": [{"commit": {"oid": "abc123def4567890", "committedDate": OLD,
                                                         "statusCheckRollup": {"contexts": {"nodes": [check("build", "FAILURE")]}}}}]})
        self.assertEqual(decide(pr, fresh_watch(ci={"ci:abc123def456:build": "unrelated"}))["action"], "wait")

    def test_a_check_that_fails_again_after_its_rerun_comes_back(self) -> None:
        key = "ci:abc123def456:flaky"
        rerun_at = NOW - 600
        def pr_with(completed: str) -> dict:
            return pull_request(commits={"nodes": [{"commit": {"oid": "abc123def4567890", "committedDate": OLD,
                "statusCheckRollup": {"contexts": {"nodes": [check("flaky", "FAILURE", completed=completed)]}}}}]})
        state = fresh_watch(ci={key: "rerun"}, ci_at={key: rerun_at})
        self.assertEqual(decide(pr_with(stamp(900)), state)["action"], "wait")  # the old failure, rerun still queued
        self.assertEqual(decide(pr_with(stamp(60)), state)["action"], "respond")

    def test_running_checks_wait_but_an_optional_one_stops_blocking_after_the_grace(self) -> None:
        contexts = [check("build"), check("bugbot", "", required=False)]
        def pr_pushed(ago: float) -> dict:
            return pull_request(commits={"nodes": [{"commit": {"oid": "abc123def4567890", "committedDate": stamp(ago),
                                                              "statusCheckRollup": {"contexts": {"nodes": contexts}}}}]})
        self.assertEqual(decide(pr_pushed(60))["action"], "wait")
        self.assertEqual(decide(pr_pushed(3600))["action"], "merge")
        required = pull_request(commits={"nodes": [{"commit": {"oid": "x", "committedDate": OLD, "statusCheckRollup": {
            "contexts": {"nodes": [check("build", "")]}}}}]})
        self.assertIn("checks running: build", decide(required)["waiting_for"][0])

    def test_every_requested_reviewer_must_approve(self) -> None:
        pending = pull_request(reviewRequests={"nodes": [{"requestedReviewer": user("bob")}]}, reviewDecision="REVIEW_REQUIRED")
        result = decide(pending)
        self.assertEqual(result["action"], "wait")
        self.assertIn("review from bob", result["waiting_for"])
        changes = pull_request(latestOpinionatedReviews={"nodes": [
            {"author": user("ana"), "state": "APPROVED"}, {"author": user("bob"), "state": "CHANGES_REQUESTED"}]})
        self.assertIn("re-review from bob", decide(changes)["waiting_for"])

    def test_an_approved_pr_merges_although_another_requested_reviewer_has_not_answered(self) -> None:
        pending = pull_request(reviewRequests={"nodes": [{"requestedReviewer": user("bob")}]})  # ana approved
        self.assertEqual(decide(pending)["action"], "merge")
        held = decide(pending, wait_for_requested_reviewers=True)
        self.assertEqual(held["action"], "wait")
        self.assertIn("review from bob", held["waiting_for"])

    def test_without_reviewers_it_merges_only_after_the_pr_has_been_open_a_while(self) -> None:
        nobody = {"latestOpinionatedReviews": {"nodes": []}, "reviewDecision": None}
        young = decide(pull_request(createdAt=stamp(300), **nobody), require_review=False)
        self.assertEqual(young["action"], "wait")
        self.assertIn("a reviewer may still be added", young["waiting_for"][0])
        self.assertEqual(decide(pull_request(createdAt=stamp(3600), **nobody), require_review=False)["action"], "merge")
        unreviewed = decide(pull_request(createdAt=stamp(3600), **nobody))  # the default waits for an approval
        self.assertEqual(unreviewed["action"], "wait")
        self.assertIn("an approving review (watch.require_review)", unreviewed["waiting_for"])

    def test_a_stacked_pr_never_merges_into_the_lower_branch(self) -> None:
        stacked = decide(pull_request(baseRefName="ana/lower-pr"), fresh_watch(default_branch="main"))
        self.assertEqual(stacked["action"], "wait")
        self.assertIn("the lower PR merges first", stacked["waiting_for"][0])
        self.assertEqual(decide(pull_request(), fresh_watch(default_branch="main"))["action"], "merge")

    def test_the_repository_rules_still_decide(self) -> None:
        self.assertEqual(decide(pull_request(mergeStateStatus="BLOCKED"))["action"], "wait")
        self.assertEqual(decide(pull_request(reviewDecision="REVIEW_REQUIRED", latestOpinionatedReviews={"nodes": []}))["action"], "wait")

    def test_behind_or_conflicting_asks_for_a_sync(self) -> None:
        self.assertEqual(decide(pull_request(mergeStateStatus="BEHIND"))["reason"], "behind")
        conflict = decide(pull_request(mergeable="CONFLICTING", mergeStateStatus="DIRTY"))
        self.assertEqual((conflict["action"], conflict["reason"]), ("sync", "conflict"))

    def test_a_conflict_is_never_hidden_by_open_comments_or_failing_checks(self) -> None:
        pr = pull_request(mergeable="CONFLICTING", mergeStateStatus="DIRTY",
                          reviewThreads={"nodes": [thread(("C1", user("ana"), "Rename this"))]})
        first = decide(pr)
        self.assertEqual((first["action"], first["reason"]), ("sync", "conflict"))
        # Work not committed yet goes out first: `sync` never merges over it. The answer still says it conflicts.
        dirty = watch.assess(pr, ME, fresh_watch(), CONFIG, NOW, uncommitted=True)
        self.assertEqual((dirty["action"], dirty["conflict"]), ("respond", True))
        self.assertTrue(watch._compact(dirty)["conflict"])
        self.assertIn("conflicts with its base", watch._summary(dirty))
        behind = pull_request(mergeStateStatus="BEHIND", reviewThreads=pr["reviewThreads"])
        self.assertEqual(decide(behind)["action"], "respond")  # only behind: the comments still go first

    def test_a_draft_never_merges(self) -> None:
        result = decide(pull_request(isDraft=True))
        self.assertEqual(result["action"], "wait")
        self.assertIn("draft", result["waiting_for"][0])

    def test_too_many_rounds_hands_it_to_the_developer_only_with_a_limit(self) -> None:
        pr = pull_request(reviewThreads={"nodes": [thread(("C9", user("ana"), "One more"))]})
        self.assertEqual(decide(pr, fresh_watch(rounds=6), max_rounds=6)["action"], "needs_user")
        self.assertEqual(decide(pr, fresh_watch(rounds=60))["action"], "respond")  # default: no limit

    def test_max_hours_zero_never_hands_over(self) -> None:
        self.assertFalse(watch.over_max_hours(NOW - 1000 * 3600, CONFIG, NOW))
        self.assertTrue(watch.over_max_hours(NOW - 73 * 3600, {**CONFIG, "max_hours": 72}, NOW))


class StatusTests(unittest.TestCase):
    def run_status(self, root: Path, pr: dict) -> dict:
        data = {"viewer": {"login": ME}, "repository": {"squashMergeAllowed": True, "mergeCommitAllowed": True,
                                                        "rebaseMergeAllowed": False, "pullRequest": pr}}
        with mock.patch.object(watch, "github_env", return_value={}), \
                mock.patch.object(watch, "_remote", return_value=("github.com", "o/r")), \
                mock.patch.object(watch, "_graphql", return_value=copy.deepcopy(data)), \
                mock.patch.object(watch, "_ci_log", return_value=None):
            return watch.status(root, 5)

    def test_status_writes_the_inbox_and_returns_no_comment_text(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            pr = pull_request(reviewThreads={"nodes": [thread(("C1", user("ana"), "Secret detail of the review"))]})
            result = self.run_status(root, pr)
            inbox = json.loads((run_dir(root) / "pr-inbox.json").read_text())
            state = json.loads((run_dir(root) / "pr-watch.json").read_text())
            log = (run_dir(root) / "stage-log.md").read_text()
            again = self.run_status(root, pr)
            rounds = json.loads((run_dir(root) / "pr-watch.json").read_text())["rounds"]
            desk = json.loads((run_dir(root) / "run-state.json").read_text())["stages"].get("T10")
        self.assertEqual(result["action"], "respond")
        self.assertEqual(result["items"], 1)
        self.assertNotIn("Secret detail", json.dumps(result))
        self.assertEqual(inbox["items"][0]["body"], "Secret detail of the review")
        self.assertEqual(state["pr"]["number"], 5)
        self.assertEqual(state["merge_methods"], ["squash", "merge"])
        self.assertIn("| PR Watcher | respond | cli | 1 new comment(s) |", log)
        self.assertEqual(again["action"], "respond")
        self.assertEqual(rounds, 1)  # the same batch read twice is one round
        self.assertIsNone(desk)  # an agent is about to work on it: the desk is lit by its `started`

    def test_waiting_marks_the_desk(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            result = self.run_status(root, pull_request(mergeStateStatus="BLOCKED"))
            desk = json.loads((run_dir(root) / "run-state.json").read_text())["stages"]["T10"]
        self.assertEqual(result["action"], "wait")
        self.assertEqual(desk["status"], "watching")


    def test_a_pr_marked_ready_by_hand_gets_the_team_once(self) -> None:
        from android_workflow import pr_team

        with AndroidProject() as root:
            finished_run(root)
            with mock.patch.object(pr_team, "configured", return_value=True), \
                    mock.patch.object(pr_team, "apply", return_value={"status": "added", "reviewers": ["ana"],
                                                                      "assignees": []}) as applied:
                self.run_status(root, pull_request(isDraft=True, mergeStateStatus="BLOCKED"))
                self.assertFalse(applied.called)  # a draft gets nobody
                ready = self.run_status(root, pull_request(mergeStateStatus="BLOCKED"))
                self.run_status(root, pull_request(mergeStateStatus="BLOCKED"))
            self.assertEqual(applied.call_count, 1)
            self.assertEqual(ready["team"]["reviewers"], ["ana"])

class ReplyTests(unittest.TestCase):
    def inbox(self, root: Path) -> None:
        watch._write(run_dir(root) / "pr-watch.json", {"pr": {"number": 5, "repo": "o/r", "node": "PR_1"}})
        watch._write(run_dir(root) / "pr-inbox.json", {"items": [
            {"id": "C1", "kind": "thread", "thread": "T_1", "author": "ana", "body": "Rename this"},
            {"id": "IC3", "kind": "comment", "author": "ana", "body": "Can you add a screenshot?\nThanks"},
        ], "ci": [{"id": "ci:abc:lint", "name": "lint", "required": True, "url": "https://circleci.com/x"},
                  {"id": "ci:abc:unit", "name": "unit", "required": True,
                   "url": "https://github.com/o/r/actions/runs/77/job/1"}]})

    def test_a_thread_reply_goes_to_its_thread_and_is_remembered(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.inbox(root)
            posted = {"addPullRequestReviewThreadReply": {"comment": {"id": "C2", "url": "u2"}}}
            with mock.patch.object(watch, "github_env", return_value={}), \
                    mock.patch.object(watch, "_graphql", return_value=posted) as call:
                result = watch.reply(root, "C1", body="Renamed in abc123.\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)")
            state = watch.load_watch(run_dir(root))
        self.assertEqual(result["status"], "replied")
        self.assertEqual(call.call_args.kwargs["thread"], "T_1")
        self.assertNotIn("Claude", call.call_args.kwargs["body"])
        self.assertEqual(state["posted"], ["C2"])
        self.assertEqual(state["handled"]["C1"]["how"], "replied")

    def test_a_reply_is_signed_with_the_project_footer_when_attribution_is_on(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.inbox(root)
            config = root / ".ai" / "android-workflow.json"
            current = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
            config.write_text(json.dumps({**current, "attribution": {"enabled": True}}), encoding="utf-8")
            posted = {"addPullRequestReviewThreadReply": {"comment": {"id": "C2", "url": "u2"}}}
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_HOST": "claude"}), \
                    mock.patch.object(watch, "github_env", return_value={}), \
                    mock.patch.object(watch, "_graphql", return_value=posted) as call:
                watch.reply(root, "C1", body="Renamed in abc123.\n\n🤖 Generated with [Cursor](https://cursor.com)")
        self.assertEqual(call.call_args.kwargs["body"],
                         "Renamed in abc123.\n\n🤖 Generated with Claude Code")

    def test_a_top_level_comment_is_answered_with_a_quote_and_a_mention(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.inbox(root)
            posted = {"addComment": {"commentEdge": {"node": {"id": "IC9", "url": "u"}}}}
            with mock.patch.object(watch, "github_env", return_value={}), \
                    mock.patch.object(watch, "_graphql", return_value=posted) as call:
                watch.reply(root, "IC3", body="Added to the description.")
        body = call.call_args.kwargs["body"]
        self.assertTrue(body.startswith("> Can you add a screenshot?\n\n@ana Added"))
        self.assertEqual(call.call_args.kwargs["subject"], "PR_1")

    def test_post_replies_off_holds_the_answer_until_the_developer_approves(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.inbox(root)
            config = root / ".ai" / "android-workflow.json"
            current = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
            config.write_text(json.dumps({**current, "watch": {"post_replies": False}}), encoding="utf-8")
            posted = {"addPullRequestReviewThreadReply": {"comment": {"id": "C2", "url": "u2"}}}
            with mock.patch.object(watch, "github_env", return_value={}), \
                    mock.patch.object(watch, "_graphql", return_value=posted) as call:
                held = watch.reply(root, "C1", body="Renamed in abc123.")
                call.assert_not_called()
                self.assertEqual(held["status"], "held")
                self.assertIn("--approved", held["ask"])
                with self.assertRaises(ValueError):
                    watch.reply(root, "IC3", approved=True)  # nothing held for it
                done = watch.reply(root, "C1", approved=True)
            state = watch.load_watch(run_dir(root))
        self.assertEqual(done["status"], "replied")
        self.assertEqual(call.call_args.kwargs["body"], "Renamed in abc123.")
        self.assertEqual(state["held"], {})

    def test_skip_marks_it_handled_without_posting(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.inbox(root)
            with mock.patch.object(watch, "_graphql") as call:
                watch.reply(root, "IC3", skip="thanks only")
            state = watch.load_watch(run_dir(root))
        call.assert_not_called()
        self.assertEqual(state["handled"]["IC3"]["reason"], "thanks only")

    def test_a_persons_review_comment_is_answered_never_skipped(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.inbox(root)
            with self.assertRaises(ValueError) as raised:
                watch.reply(root, "C1", skip="the author keeps it as is")
            state = watch.load_watch(run_dir(root))
        self.assertIn("answer it on its thread", str(raised.exception))
        self.assertNotIn("C1", state["handled"])

    def test_release_finds_the_pr_of_this_run_without_pr(self) -> None:
        from android_workflow import follow

        with AndroidProject() as root:
            finished_run(root)
            self.inbox(root)
            args = mock.Mock(action="release", pr=None)
            with mock.patch.object(follow, "release", return_value={"status": "kept"}) as release:
                result, code = watch.dispatch(root, args)
        self.assertEqual((result["status"], code), ("kept", 0))
        self.assertEqual(release.call_args.args[2], "WATCH")

    def test_a_check_is_rerun_once_and_only_on_github_actions(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.inbox(root)
            ok = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.object(watch, "github_env", return_value={}), mock.patch.object(watch, "_gh", return_value=ok) as gh:
                watch.ci(root, "unit", "rerun")
                with self.assertRaises(ValueError):
                    watch.ci(root, "unit", "rerun")
                with self.assertRaises(ValueError) as raised:
                    watch.ci(root, "lint", "rerun")
            state = watch.load_watch(run_dir(root))
        self.assertEqual(gh.call_args_list[0].args[0][:4], ["run", "rerun", "77", "--failed"])
        self.assertIn("circleci", str(raised.exception))
        self.assertEqual(state["ci"]["ci:abc:unit"], "rerun")


class FeedbackCheckTests(unittest.TestCase):
    def setup(self, root: Path, feedback: dict, handled: dict | None = None, ci: dict | None = None) -> None:
        watch._write(run_dir(root) / "pr-watch.json", {"pr": {"number": 5, "repo": "o/r", "node": "PR_1"},
                                                       "handled": handled or {}, "ci": ci or {}})
        watch._write(run_dir(root) / "pr-inbox.json", {"items": [
            {"id": "C1", "kind": "thread", "author": "ana", "body": "Hoist this to a val"},
            {"id": "C2", "kind": "thread", "author": "ana", "body": "Why not a sealed class?"},
            {"id": "C3", "kind": "thread", "author": "ana", "body": "Should disabled rows still open the game?"},
        ], "ci": [{"id": "ci:abc:lint", "name": "lint"}]})
        watch._write(run_dir(root) / "pr-feedback.json", feedback)

    def test_a_complete_triage_passes(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.setup(root, {
                "changes": [{"id": "PR-1", "items": ["C1", "ci:abc:lint"], "what": "hoist the filter", "files": ["A.kt"]}],
                "answered": ["C2"],
                "ask_user": [{"items": ["C3"], "reason": "product", "recommendation": "keep it enabled, as the design",
                              "question": "Disabled rows: open the game or not?"}],
            }, handled={"C2": {"how": "replied"}}, ci={"ci:abc:lint": "ours"})
            result, code = watch.check_feedback(root)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["ask_user"], 1)

    def test_nits_sent_to_the_developer_without_a_reason_are_refused(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.setup(root, {
                "changes": [], "answered": [],
                "fixed_reply_pending": [{"items": ["C2"]}],
                "ask_user": [{"items": ["C1"], "question": "nit: hoist it?"},
                             {"items": ["C3"], "reason": "scope", "question": "agree?"}],
            })
            result, code = watch.check_feedback(root)
        errors = "\n".join(result["errors"])
        self.assertEqual(code, 1)
        self.assertIn("fixed_reply_pending", errors)
        self.assertIn("C2 (ana) has no decision", errors)
        self.assertIn("`reason` must be one of", errors)
        self.assertIn("`recommendation` is missing", errors)
        self.assertIn("check lint has no verdict", errors)

    def test_answered_means_posted(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.setup(root, {"changes": [{"id": "PR-1", "items": ["C1", "C3"], "what": "x"}], "answered": ["C2"]},
                       ci={"ci:abc:lint": "unrelated"})
            result, code = watch.check_feedback(root)
        self.assertEqual(code, 1)
        self.assertIn("C2 is `answered` but nothing was posted", result["errors"][0])

    def test_an_ask_is_one_question_and_never_a_repo_rule_against_replying(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.setup(root, {
                "changes": [], "answered": [],
                "ask_user": [
                    {"items": ["C1"], "reason": "product", "recommendation": "hoist it"},
                    {"items": ["C2"], "reason": "product", "recommendation": "sealed class",
                     "question": "Sealed class? And should the rows still open the game?"},
                    {"items": ["C3"], "reason": "product", "recommendation": "AGENTS.md says never auto-reply to a human",
                     "question": "May I answer ana on the PR?"},
                ],
            }, ci={"ci:abc:lint": "unrelated"})
            result, code = watch.check_feedback(root)
        errors = "\n".join(result["errors"])
        self.assertEqual(code, 1)
        self.assertIn("['C1']: `question` is missing", errors)
        self.assertIn("['C2']: `question` asks more than one thing", errors)
        self.assertIn("['C3']: a repo rule against auto-replying is not a reason to ask", errors)
        self.assertNotIn("['C2']: a repo rule", errors)

    def test_an_ai_comment_never_goes_to_the_developer(self) -> None:
        ask = {"items": ["C3"], "reason": "product", "recommendation": "keep it enabled", "question": "Open the game or not?"}
        with AndroidProject() as root:
            finished_run(root)
            self.setup(root, {"changes": [{"id": "PR-1", "items": ["C1", "C2"], "what": "x"}], "ask_user": [ask]},
                       ci={"ci:abc:lint": "unrelated"})
            self.assertEqual(watch.check_feedback(root)[1], 0)
            self.assertEqual(list(watch.load_watch(run_dir(root))["asked"]), ["C3"])
            inbox = json.loads((run_dir(root) / "pr-inbox.json").read_text(encoding="utf-8"))
            inbox["items"][2]["ai"] = True
            watch._write(run_dir(root) / "pr-inbox.json", inbox)
            result, code = watch.check_feedback(root)
        self.assertEqual(code, 1)
        self.assertIn("ask_user ['C3']: an AI wrote it", "\n".join(result["errors"]))

    def test_asking_how_to_handle_human_feedback_is_refused(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.setup(root, {"changes": [], "ask_user": [{
                "items": ["C1", "C2", "C3"], "reason": "product",
                "recommendation": "Review the human-authored feedback before any response or code action.",
                "question": "How would you like to address these human review threads?"}]},
                ci={"ci:abc:lint": "unrelated"})
            result, code = watch.check_feedback(root)
        self.assertEqual(code, 1)
        self.assertIn("is not a reason to ask", "\n".join(result["errors"]))

    def test_a_change_that_waits_on_a_decision_is_refused(self) -> None:
        for what in ("Pin the 4 new fields (types depend on the date-format decision)",
                     "Share one steps function once we decide the order", "Ints or strings?", "Rename it, TBD"):
            with self.subTest(what=what), AndroidProject() as root:
                finished_run(root)
                self.setup(root, {"changes": [{"id": "PR-1", "items": ["C1", "C2", "C3", "ci:abc:lint"], "what": what}]},
                           ci={"ci:abc:lint": "ours"})
                result, code = watch.check_feedback(root)
            self.assertEqual(code, 1, what)
            self.assertIn("PR-1 waits on a decision", "\n".join(result["errors"]))
            self.assertIn("never pass them to the developer", result["then"])

    def test_an_ok_triage_with_changes_tells_the_host_to_start_the_fix_round_without_asking(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.setup(root, {"changes": [{"id": "PR-1", "items": ["C1", "C2", "C3", "ci:abc:lint"],
                                           "what": "pin the 4 fields as ints, as web logs them"}]},
                       ci={"ci:abc:lint": "ours"})
            result, code = watch.check_feedback(root)
        self.assertEqual(code, 0, result)
        self.assertIn("no confirmation", result["then"])
        self.assertIn("never relay a question", result["then"])


class NextStepTests(unittest.TestCase):
    def test_status_and_wait_end_with_the_command_that_keeps_the_loop_going(self) -> None:
        target = Path("/app")
        wait_cmd = "`python3 ~/.ai/bin/android-workflow pr wait --target /app`"
        self.assertEqual(watch.next_step({"action": "wait"}, target), wait_cmd)
        self.assertTrue(watch.next_step({"action": "respond"}, target).endswith(wait_cmd))
        self.assertIn("pr feedback", watch.next_step({"action": "respond"}, target))
        self.assertTrue(watch.next_step({"action": "sync"}, target).endswith(wait_cmd))
        self.assertIn("pr merge", watch.next_step({"action": "merge", "auto_merge": True}, target))
        self.assertIn("stop", watch.next_step({"action": "merged"}, target))
        args = mock.Mock(action="status", pr=None)
        with mock.patch.object(watch, "status", return_value={"action": "wait", "waiting_for": ["checks running"]}):
            result, code = watch.dispatch(target, args)
        self.assertEqual((code, list(result)[-1], result["then"]), (0, "then", wait_cmd))


class SyncTests(unittest.TestCase):
    def prepare(self, root: Path, base_change: str, path: str = "app/src/main/java/com/example/ProfileScreen.kt") -> Path:
        finished_run(root)
        remote = root.parent / f"{root.name}-remote.git"
        base = git(root, "rev-parse", "--abbrev-ref", "origin/HEAD").split("/", 1)[1]
        delivery.deliver(root, subject="D-1: Change", no_pr=True)
        watch._write(run_dir(root) / "pr-watch.json", {"pr": {"number": 5, "repo": "o/r", "base": base,
                                                              "head_branch": "user/D-1-change"}})
        other = root.parent / f"{root.name}-other"
        subprocess.run(["git", "clone", "-q", "-b", base, str(remote), str(other)], check=True)
        (other / path).parent.mkdir(parents=True, exist_ok=True)
        (other / path).write_text(base_change, encoding="utf-8")
        git(other, "add", "-A")
        git(other, "commit", "-qm", "base moves on")
        git(other, "push", "-q", "origin", base)
        return remote

    def gate(self, root: Path, status: str = "passed") -> None:
        """The merge round's gate, as `CLI gate` records it for the code as it is now."""
        from android_workflow.cli import source_fingerprint

        path = run_dir(root) / "gate-report.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps({**report, "status": status, "fingerprint": source_fingerprint(root)}),
                        encoding="utf-8")

    def test_a_resolved_merge_is_never_pushed_on_a_red_or_outdated_gate(self) -> None:
        with AndroidProject() as root:
            remote = self.prepare(root, "package com.example\n\nfun ProfileScreen() = 42\n")
            before = git(remote, "rev-parse", "user/D-1-change")
            watch.sync(root)
            path = root / "app/src/main/java/com/example/ProfileScreen.kt"
            path.write_text("package com.example\n\nfun ProfileScreen() = 43\n", encoding="utf-8")
            outdated, code = watch.sync(root, resume=True)
            self.assertEqual((code, outdated["status"]), (1, "gate_red"))
            self.assertIn("not run", outdated["reason"])
            self.gate(root, "failed")
            red, code = watch.sync(root, resume=True)
            self.assertEqual((code, red["status"]), (1, "gate_red"))
            self.assertEqual(git(remote, "rev-parse", "user/D-1-change"), before)
            self.gate(root)
            path.write_text("package com.example\n\nfun ProfileScreen() = 44\n", encoding="utf-8")
            self.assertEqual(watch.sync(root, resume=True)[0]["status"], "gate_red")  # edited after the gate
            self.gate(root)
            self.assertEqual(watch.sync(root, resume=True)[0]["status"], "synced")
            self.assertNotEqual(git(remote, "rev-parse", "user/D-1-change"), before)

    def test_the_base_comes_in_as_a_merge_and_is_pushed(self) -> None:
        with AndroidProject() as root:
            remote = self.prepare(root, "class Other\n", "app/src/main/java/com/example/Other.kt")
            result, code = watch.sync(root)
            merged_in = (root / "app/src/main/java/com/example/Other.kt").is_file()
            pushed = git(remote, "log", "-1", "--format=%P", "user/D-1-change").split()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "synced")
        self.assertEqual(len(pushed), 2)  # a merge commit, never a rewritten history
        self.assertTrue(merged_in)

    def test_a_conflict_is_left_open_and_continue_finishes_it(self) -> None:
        with AndroidProject() as root:
            remote = self.prepare(root, "package com.example\n\nfun ProfileScreen() = 42\n")
            result, code = watch.sync(root)
            self.assertEqual((code, result["status"]), (1, "conflict"), result)
            self.assertIn("app/src/main/java/com/example/ProfileScreen.kt", result["files"])
            again, code = watch.sync(root, resume=True)
            self.assertEqual((code, again["status"]), (1, "conflict"))  # markers still there
            path = root / "app/src/main/java/com/example/ProfileScreen.kt"
            path.write_text("package com.example\n\nfun ProfileScreen() = 42\n", encoding="utf-8")
            self.assertEqual(main(["gate", "--target", str(root)]), 0)  # the real gate, with the merge open
            done, code = watch.sync(root, resume=True)
            pushed = git(remote, "log", "-1", "--format=%P", "user/D-1-change").split()
            message = git(remote, "log", "-1", "--format=%B", "user/D-1-change")
        self.assertEqual((code, done["status"]), (0, "synced"))
        self.assertEqual(len(pushed), 2)
        self.assertTrue(message.startswith("Merge "), message)
        self.assertNotIn("# Conflicts", message)  # git's commented hints never reach the commit

    def test_continue_commits_the_rounds_fix_to_a_file_without_a_conflict(self) -> None:
        with AndroidProject() as root:
            remote = self.prepare(root, "package com.example\n\nfun ProfileScreen() = 42\n")
            watch.sync(root)
            path = root / "app/src/main/java/com/example/ProfileScreen.kt"
            path.write_text("package com.example\n\nfun ProfileScreen() = 42\n", encoding="utf-8")
            other = next(name for name in git(root, "ls-files").splitlines()
                         if not name.startswith(".ai/") and name != "app/src/main/java/com/example/ProfileScreen.kt")
            (root / other).write_text((root / other).read_text(encoding="utf-8") + "\n// fixed by the round\n",
                                      encoding="utf-8")
            (root / "app/src/main/java/com/example/NewTest.kt").write_text("class NewTest\n", encoding="utf-8")
            refused, code = watch.sync(root, resume=True)
            self.assertEqual((code, refused["status"]), (1, "untracked"), refused)
            self.assertIn("app/src/main/java/com/example/NewTest.kt", refused["files"])
            (root / "app/src/main/java/com/example/NewTest.kt").unlink()
            self.gate(root)
            done, code = watch.sync(root, resume=True)
            shipped = git(remote, "show", f"user/D-1-change:{other}")
        self.assertEqual((code, done["status"]), (0, "synced"), done)
        self.assertIn("// fixed by the round", shipped)

    def test_a_merge_an_ended_session_left_open_is_picked_up_again(self) -> None:
        with AndroidProject() as root:
            self.prepare(root, "package com.example\n\nfun ProfileScreen() = 42\n")
            first, _ = watch.sync(root)
            again, code = watch.sync(root)
            self.assertEqual((code, again["status"], again["files"]), (1, "conflict", first["files"]))
            git(root, "add", "-A", "app")
            self.assertEqual(watch.sync(root)[0]["status"], "resolved")

    def test_uncommitted_work_is_never_merged_over(self) -> None:
        with AndroidProject() as root:
            self.prepare(root, "package com.example\n\nfun ProfileScreen() = 1\n")
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text("dirty\n", encoding="utf-8")
            with self.assertRaises(ValueError) as raised:
                watch.sync(root)
        self.assertIn("uncommitted", str(raised.exception))


class MergeTests(unittest.TestCase):
    def test_merge_refuses_when_not_ready_and_uses_the_checked_head(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            watch._write(run_dir(root) / "pr-watch.json", {"pr": {"number": 5, "repo": "o/r", "url": "u"},
                                                           "merge_methods": ["squash", "merge"]})
            with mock.patch.object(watch, "status", return_value={"action": "wait", "waiting_for": ["review from bob"]}):
                result, code = watch.merge(root)
            self.assertEqual((code, result["status"]), (1, "not_ready"))
            ok = subprocess.CompletedProcess([], 0, "", "")
            with mock.patch.object(watch, "status", return_value={"action": "merge", "local": {}}), \
                    mock.patch.object(watch, "github_env", return_value={}), \
                    mock.patch.object(watch, "_graphql", return_value={"repository": {"pullRequest": {"headRefOid": "abc"}}}), \
                    mock.patch.object(watch, "_gh", return_value=ok) as gh:
                result, code = watch.merge(root)
            state = watch.load_watch(run_dir(root))
        self.assertEqual((code, result["method"]), (0, "squash"))
        self.assertEqual(gh.call_args.args[0], ["pr", "merge", "5", "--squash", "--match-head-commit", "abc"])
        self.assertNotIn("--admin", gh.call_args.args[0])
        self.assertEqual(state["ended"], "merged")


class DeliverKeepBodyTests(unittest.TestCase):
    def test_a_feedback_round_pushes_without_touching_the_pr_description(self) -> None:
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps({
                "state": "OPEN", "isDraft": False, "url": "https://github.com/o/r/pull/5", "body": "## S\nedited on GitHub\n"}), "")

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch("android_workflow.delivery.shutil.which", return_value="/bin/gh"), \
                mock.patch("android_workflow.watch.github_env", return_value={}), \
                mock.patch("android_workflow.delivery.subprocess.run", side_effect=fake_run):
            body = Path(folder) / "pr-description.md"
            body.write_text("## S\nthe workflow's older text\n", encoding="utf-8")
            result = delivery.open_pull_request(Path("."), "github", "git@github.com:o/r.git", "b", "main", "s",
                                                body, timeout=5, keep_body=True)
            local = body.read_text(encoding="utf-8")
        self.assertEqual(result, {"status": "updated", "url": "https://github.com/o/r/pull/5", "body": "kept"})
        self.assertFalse(any("edit" in call for call in calls))
        self.assertEqual(local, "## S\nedited on GitHub\n")  # the local copy follows the PR


class RerequestTests(unittest.TestCase):
    def test_only_reviewers_who_commented_or_asked_for_changes_and_did_not_approve_are_asked_again(self) -> None:
        pr = pull_request(
            author=user(ME),
            reviewRequests={"nodes": [{"requestedReviewer": user("caio")}]},
            latestOpinionatedReviews={"nodes": [{"author": user("ana"), "state": "APPROVED", "submittedAt": OLD},
                                                {"author": user("bia"), "state": "CHANGES_REQUESTED", "submittedAt": OLD}]},
            reviews={"nodes": [
                {"id": "R1", "author": user("ana"), "state": "COMMENTED", "body": "", "submittedAt": OLD, "url": "u"},
                {"id": "R2", "author": user("bia"), "state": "CHANGES_REQUESTED", "body": "x", "submittedAt": OLD, "url": "u"},
                {"id": "R3", "author": user("duda"), "state": "COMMENTED", "body": "nit", "submittedAt": OLD, "url": "u"},
                {"id": "R4", "author": user("caio"), "state": "COMMENTED", "body": "?", "submittedAt": OLD, "url": "u"},
                {"id": "R5", "author": user(ME), "state": "COMMENTED", "body": "self", "submittedAt": OLD, "url": "u"},
                {"id": "R6", "author": bot("lint-bot"), "state": "COMMENTED", "body": "b", "submittedAt": OLD, "url": "u"},
            ]})
        self.assertEqual(watch.reviewers_to_rerequest(pr, ME), ["bia", "duda"])

    def test_a_pushed_feedback_round_re_requests_them_and_a_failure_only_warns(self) -> None:
        pr = pull_request(author=user(ME), reviews={"nodes": [
            {"id": "R1", "author": user("bia"), "state": "COMMENTED", "body": "x", "submittedAt": OLD, "url": "u"}]})
        data = {"viewer": {"login": ME}, "repository": {"pullRequest": pr}}
        with AndroidProject() as root:
            finished_run(root)
            with mock.patch.object(watch, "_env", return_value={}), \
                    mock.patch.object(watch, "_remote", return_value=("github.com", "o/r")), \
                    mock.patch.object(watch, "_graphql", return_value=data), \
                    mock.patch.object(watch, "_gh", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as gh:
                shown: dict = {"url": "https://github.com/o/r/pull/5", "status": "updated"}
                warnings: list[str] = []
                delivery.rerequest_reviewers(root, shown, warnings)
            with mock.patch.object(watch, "rerequest_after_push", side_effect=ValueError("403")):
                failed: list[str] = []
                delivery.rerequest_reviewers(root, {"url": "https://github.com/o/r/pull/5"}, failed)
        self.assertEqual(gh.call_args.args[0],
                         ["api", "-X", "POST", "repos/o/r/pulls/5/requested_reviewers", "-f", "reviewers[]=bia"])
        self.assertEqual((shown["rerequested"], warnings), (["bia"], []))
        self.assertIn("403", failed[0])


BODY = """## Summary
Shows the promo banner.

## Analytics events
| Event | How to trigger |
|---|---|
| promo_shown | open Home |

### Notes
old note

## Screenshots
<img src="https://github.com/user-attachments/assets/added-by-hand.png" width="300">

```md
## Analytics events
inside a fence: not a heading
```

🤖 Generated with [Claude Code](https://claude.com/claude-code)
"""


class PrBodySectionTests(unittest.TestCase):
    def test_only_the_named_section_changes_up_to_the_next_heading_of_its_level(self) -> None:
        new = "## Analytics events\n| Event | How to trigger |\n|---|---|\n| promo_shown | open Home |\n| promo_closed | tap X |\n"
        out = watch.replace_section(BODY, "## Analytics events", new)
        self.assertIn("| promo_closed | tap X |\n\n## Screenshots", out)
        self.assertNotIn("old note", out)  # a sub-heading belongs to its section
        self.assertEqual(out.count("## Analytics events"), 2)  # the heading once, plus the fenced copy
        self.assertIn("added-by-hand.png", out)
        self.assertTrue(out.startswith("## Summary\nShows the promo banner.\n\n## Analytics events\n\n| Event"))
        self.assertTrue(out.endswith("```\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)\n"))

    def test_section_text_that_runs_into_later_sections_never_duplicates_them(self) -> None:
        # An agent copied the rest of the body after the section: only the section's own text is used.
        tail = BODY[BODY.index("## Screenshots"):]
        new = "## Analytics events\n| Event | How |\n|---|---|\n| promo_closed | tap X |\n\n### Notes\nnew note\n\n" + tail
        out = watch.replace_section(BODY, "## Analytics events", new)
        self.assertEqual(out.count("## Screenshots"), 1)
        self.assertEqual(out.count("added-by-hand.png"), 1)
        self.assertEqual(out.count("Generated with"), 1)
        self.assertIn("| promo_closed | tap X |\n\n### Notes\nnew note\n\n## Screenshots", out)

    def test_a_bare_title_matches_and_a_missing_section_is_added_above_the_footer(self) -> None:
        out = watch.replace_section(BODY, "summary", "Shows the banner and logs it.")
        self.assertTrue(out.startswith("## Summary\n\nShows the banner and logs it.\n\n## Analytics events"))
        added = watch.replace_section(BODY, "## Follow-up / out of scope", "- dark mode: APP-12")
        self.assertTrue(added.endswith("```\n\n## Follow-up / out of scope\n\n- dark mode: APP-12\n\n"
                                       "🤖 Generated with [Claude Code](https://claude.com/claude-code)\n"))
        self.assertEqual(watch.replace_section("", "Notes", "x"), "## Notes\n\nx\n")

    def test_a_replaced_section_keeps_a_persons_image_but_not_the_workflows_rows_or_a_template_tip(self) -> None:
        asset = "https://github.com/user-attachments/assets/"
        body = ("### Screenshots\n\nScreen | Before | After\n---|---|---\n"
                f"home-list | — | ![home-list after]({asset}old)\n"
                f'home-flow | <video src="{asset}clip" controls></video> | —\n\n'
                f"![my own shot]({asset}mine)\n\n"
                '<!-- TIP\n<video src="video url here"/>\n-->\n\n### Notes\nKeep.\n')
        text = watch.replace_section(body, "### Screenshots", "New UI only.")
        self.assertIn(f"![my own shot]({asset}mine)", text)
        for gone in ("home-list", "home-flow", "video url here"):
            self.assertNotIn(gone, text)
        self.assertIn("### Notes\nKeep.", text)

    def test_the_command_edits_the_live_body_and_the_local_copy(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            watch._write(run_dir(root) / "pr-watch.json", {"pr": {"number": 5, "repo": "o/r", "node": "PR_1"}})
            (run_dir(root) / "pr-description.md").write_text("## Summary\nold\n", encoding="utf-8")
            section = root / "section.md"
            section.write_text("new summary\n", encoding="utf-8")
            calls = []

            def fake_gh(args, env=None, stdin=None, timeout=120, cwd=None):
                calls.append((args, stdin))
                return subprocess.CompletedProcess(args, 0, "## Summary\nold\n\n![shot](x.png)\n" if "view" in args else "", "")

            with mock.patch.object(watch, "github_env", return_value={}), mock.patch.object(watch, "_gh", side_effect=fake_gh):
                result, code = watch.dispatch(root, mock.Mock(action="body", section="## Summary", file=section, pr=None))
            local = (run_dir(root) / "pr-description.md").read_text(encoding="utf-8")
        self.assertEqual((code, result["status"]), (0, "updated"))
        self.assertEqual(calls[1][0][:4], ["pr", "edit", "5", "--body-file"])
        self.assertEqual(calls[1][1], "## Summary\n\nnew summary\n\n![shot](x.png)\n")
        self.assertEqual(local, "## Summary\n\nnew summary\n\n![shot](x.png)\n")  # mirrors the PR, edits there included

    def test_merging_keeps_sections_edited_on_the_pr_and_applies_the_workflows_own_changes(self) -> None:
        posted = "Intro.\n\n## Summary\nA\n\n## Testing\nT1\n\n## Notes\nN\n"
        live = "Intro.\n\n## Summary\nA, rewritten on GitHub\n\n## Testing\nT1\n\n## Added by hand\nH\n"
        new = "Intro v2.\n\n## Summary\nA2\n\n## Testing\nT2\n\n## Notes\nN\n\n## Follow-up\nF\n"
        body, applied, kept = watch.merge_body(live, posted, new)
        self.assertIn("A, rewritten on GitHub", body)  # edited on the PR: theirs wins over the workflow's A2
        self.assertNotIn("A2", body)
        self.assertIn("T2", body)  # only the workflow changed Testing
        self.assertIn("## Added by hand\nH", body)
        self.assertNotIn("## Notes", body)  # removed on the PR after the post: stays removed
        self.assertIn("## Follow-up\n\nF", body)
        self.assertTrue(body.startswith("Intro v2."))
        self.assertEqual(kept, ["## Summary"])  # Notes: the workflow left it as posted, the PR removed it
        self.assertEqual(applied, ["(intro)", "## Testing", "## Follow-up"])

    def test_merging_without_edits_on_the_pr_publishes_the_new_body_and_without_a_record_keeps_the_pr(self) -> None:
        self.assertEqual(watch.merge_body("## S\nA\n", "## S\nA\n", "## S\nB\n")[0], "## S\nB\n")
        body, applied, kept = watch.merge_body("## S\nA on PR\n", None, "## S\nB\n\n## New\nN\n")
        self.assertIn("A on PR", body)
        self.assertNotIn("\nB\n", body)
        self.assertEqual((applied, kept), (["## New"], ["## S"]))


if __name__ == "__main__":
    unittest.main()


class KeepDeviceTests(unittest.TestCase):
    def test_a_feedback_round_keeps_an_earlier_device_pass_only_when_there_was_one(self) -> None:
        from android_workflow.cli import finish_run, main, run
        from tests.test_workflow import approve_review, finish_verified, implement

        with AndroidProject() as root:
            run(root, {"id": "V-9", "title": "Change ProfileScreen button", "type": "chore"})
            implement(root)
            approve_review(root)
            with self.assertRaises(ValueError) as raised:
                finish_verified(root, keep_device="only a test changed")
            (run_dir(root) / "device-report.md").write_text(
                "# Status\n\nPASS\n\n# Device\n\nPixel 8\n\n# Scenarios\n\n" + "- AC1: ok.\n" * 12
                + "\n# Evidence\n\n- media/after/p.png\n\n# Not verified\n\n- None.\n", encoding="utf-8")
            after = run_dir(root) / "media/after"
            after.mkdir(parents=True)
            (after / "p.png").write_bytes(b"png")
            main(["log", "--target", str(root), "--stage", "T7", "--status", "completed"])
            implement(root, "fun empty() = 3\n")  # the PR feedback round: device verdict now stale
            approve_review(root)
            with self.assertRaises(ValueError):
                finish_verified(root)
            state = finish_verified(root, keep_device="renamed a private function")
            log = (run_dir(root) / "stage-log.md").read_text()
        self.assertIn("--keep-device needs an earlier device PASS", str(raised.exception))
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["stages"]["T7"]["kept"], "renamed a private function")
        self.assertIn("earlier PASS kept: renamed a private function", log)


    def test_a_pr_round_without_visible_changes_ships_without_an_earlier_device_pass(self) -> None:
        import json

        from android_workflow.cli import run
        from tests.test_workflow import approve_review, finish_verified, implement

        with AndroidProject() as root:
            run(root, {"id": "V-8", "title": "Change ProfileScreen button", "type": "chore"})
            implement(root)
            approve_review(root)
            finish_verified(root, draft="the device check never ran")  # opened as a draft, no device PASS
            implement(root, "fun empty() = 3\n")
            approve_review(root)
            feedback = run_dir(root) / "pr-feedback.json"
            feedback.write_text(json.dumps({"changes": [{"id": "PR-1", "what": "rename", "items": ["t1"],
                                                         "device": True}]}), encoding="utf-8")
            with self.assertRaises(ValueError) as visible:
                finish_verified(root, keep_device="renamed a private function")
            feedback.write_text(json.dumps({"changes": [{"id": "PR-1", "what": "rename", "items": ["t1"],
                                                         "device": False}]}), encoding="utf-8")
            state = finish_verified(root, keep_device="renamed a private function")
        self.assertIn("PR-1 have `device: true`", str(visible.exception))
        self.assertEqual(state["status"], "completed")
        self.assertIsNone(state["draft"])
        self.assertEqual(state["stages"]["T7"]["status"], "skipped")
        self.assertIn("nothing visible on the device", state["stages"]["T7"]["reason"])


class PrCommandTests(unittest.TestCase):
    def watched(self, root: Path, **pr: object) -> Path:
        finished_run(root)
        agent_dir = run_dir(root)
        watch._write(agent_dir / "pr-watch.json", {"pr": {"number": 5, "repo": "o/r", "author": ME, "base": "main",
                                                          "url": "https://github.com/o/r/pull/5", **pr},
                                                   "handled": {"C_1": {"how": "replied", "reply": "R_1"}},
                                                   "posted": ["R_1"]})
        watch._write(agent_dir / "pr-inbox.json", {"items": [{"id": "C_1", "kind": "thread", "thread": "T_1",
                                                              "author": "ana", "body": "why?"}]})
        return agent_dir

    def test_edit_rewrites_the_reply_already_posted(self) -> None:
        with AndroidProject() as root:
            self.watched(root)
            calls: list[dict] = []

            def fake(_env, query, **variables):
                calls.append({"query": query, **variables})
                return {"updatePullRequestReviewComment": {"pullRequestReviewComment": {"url": "https://x/r1"}}}

            with mock.patch.object(watch, "_graphql", side_effect=fake), \
                    mock.patch.object(watch, "_env", return_value={}):
                result = watch.reply(root, "C_1", body="Because of the cache.", edit=True)
                with self.assertRaises(ValueError):
                    watch.reply(root, "C_9", body="x", edit=True)
        self.assertEqual(result["status"], "edited")
        self.assertEqual(calls[0]["id"], "R_1")
        self.assertIn("updatePullRequestReviewComment", calls[0]["query"])

    def test_base_retargets_the_pr_and_the_gate_follows_it(self) -> None:
        from android_workflow.cli import pr_base_ref

        with AndroidProject() as root:
            agent_dir = self.watched(root)
            git(root, "push", "-q", "origin", "HEAD:refs/heads/ana/lower")
            ran: list[list[str]] = []
            with mock.patch.object(watch, "_gh", side_effect=lambda args, **_: ran.append(args) or
                                   subprocess.CompletedProcess(args, 0, "", "")), \
                    mock.patch.object(watch, "_env", return_value={}):
                result = watch.set_base(root, "origin/ana/lower")
            recorded = watch.load_watch(agent_dir)["pr"]["base"]
            ref = pr_base_ref(root)
        self.assertEqual(ran[0], ["pr", "edit", "5", "--base", "ana/lower"])
        self.assertEqual((result["base"], result["was"], recorded, ref), ("ana/lower", "main", "ana/lower", "origin/ana/lower"))

    def test_gh_runs_with_the_pr_authors_account(self) -> None:
        with AndroidProject() as root:
            self.watched(root)
            with mock.patch.object(watch, "_gh", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as gh, \
                    mock.patch.object(watch, "_env", return_value={"GH_TOKEN": "t"}):
                result, code = watch.gh_passthrough(root, ["--", "pr", "view", "5"])
        self.assertEqual((code, result["stdout"]), (0, "{}"))
        self.assertEqual(gh.call_args.args[0], ["pr", "view", "5"])
        self.assertEqual(gh.call_args.kwargs["env"], {"GH_TOKEN": "t"})


class ResumeDeliveredTests(unittest.TestCase):
    def test_start_on_a_delivered_run_with_an_open_pr_keeps_its_state(self) -> None:
        from android_workflow.cli import delivered_pr_open, read_json, resumable, save_state, load_state

        with AndroidProject() as root:
            finished_run(root)
            agent_dir = run_dir(root)
            self.assertFalse(resumable(agent_dir))  # completed, no PR: a new start is a new run
            watch._write(agent_dir / "pr-watch.json", {"pr": {"number": 5}})
            self.assertTrue(delivered_pr_open(agent_dir))
            self.assertTrue(resumable(agent_dir))
            watch._write(agent_dir / "pr-watch.json", {"pr": {"number": 5}, "ended": "merged"})
            self.assertFalse(resumable(agent_dir))


class OfflineTests(unittest.TestCase):
    def test_a_network_failure_is_waited_out_and_never_called_a_login_problem(self) -> None:
        calls = {"n": 0}

        def step():
            calls["n"] += 1
            if calls["n"] == 1:
                raise watch.GitHubUnreachable("GitHub is unreachable (network): dial tcp: i/o timeout")
            return True, {"action": "respond"}, "k"

        with mock.patch.object(watch.time, "sleep"):
            result, timed_out = watch.poll(step, timeout=600, interval=15)
        self.assertEqual((result, timed_out, calls["n"]), ({"action": "respond"}, False, 2))

    def test_github_env_tells_network_from_login(self) -> None:
        offline = subprocess.CompletedProcess([], 1, "", "error connecting to api.github.com")
        with AndroidProject() as root, \
                mock.patch.object(watch, "_remote", return_value=("github.com", "o/r")), \
                mock.patch.object(watch, "_accounts", return_value=[]), \
                mock.patch.object(watch, "_gh", return_value=offline), \
                mock.patch.dict("os.environ", {"GH_TOKEN": "", "GITHUB_TOKEN": ""}):
            with self.assertRaises(watch.GitHubUnreachable):
                watch.github_env(root)
            with mock.patch.object(watch, "_gh", return_value=subprocess.CompletedProcess([], 1, "", "HTTP 404")):
                with self.assertRaises(ValueError) as login:
                    watch.github_env(root)
        self.assertIn("gh auth login", str(login.exception))


class AccountTests(unittest.TestCase):
    def test_the_pr_authors_account_is_used_even_when_another_is_active(self) -> None:
        tokens = {"work": "t-work", "personal": "t-personal"}

        def fake_gh(args, env=None, **kwargs):
            if args[:2] == ["auth", "status"]:
                return subprocess.CompletedProcess(args, 0, "account personal (keyring)\naccount work (keyring)\n", "")
            if args[:2] == ["auth", "token"]:
                return subprocess.CompletedProcess(args, 0, tokens[args[-1]] + "\n", "")
            return subprocess.CompletedProcess(args, 0, "o/r\n", "")  # both accounts can see the repository

        with AndroidProject() as root:
            finished_run(root)
            with mock.patch.object(watch, "_remote", return_value=("github.com", "o/r")), \
                    mock.patch.object(watch, "_gh", side_effect=fake_gh):
                as_author = watch.github_env(root, prefer="work")
                fallback = watch.github_env(root, prefer="someone-not-logged-in")
        self.assertEqual(as_author, {"GH_TOKEN": "t-work"})
        self.assertEqual(fallback, {"GH_TOKEN": "t-work"})  # remembered for this repository

    def test_two_word_roles_bind_live_tokens(self) -> None:
        from android_workflow.usage import _marker

        self.assertEqual(_marker("RUN=/x AW_STAGE=PR Watcher\n"), ("T10", None))
        self.assertEqual(_marker("AW_STAGE=Tech Lead "), ("T4L", None))
        self.assertEqual(_marker("AW_STAGE=Implementer/S2 "), ("T4", "S2"))


class CiTriageTests(unittest.TestCase):
    """Failing checks the code can classify never reach the PR Watcher agent."""

    def test_classify_from_evidence_only(self) -> None:
        item = {"name": "build", "conclusion": "FAILURE"}
        self.assertEqual(watch.classify_ci({"conclusion": "TIMED_OUT"}, "", [])["verdict"], "rerun")
        self.assertEqual(watch.classify_ci(item, "e: app/src/Main.kt:3 Unresolved", ["app/src/Main.kt"])["verdict"], "ours")
        self.assertEqual(watch.classify_ci(item, "fatal: unable to access: Could not resolve host: github.com", [])["verdict"],
                         "rerun")
        self.assertIsNone(watch.classify_ci(item, "Test FooTest > bar FAILED", ["app/src/Main.kt"]))

    def test_a_file_this_pr_touched_wins_over_a_network_line(self) -> None:
        hint = watch.classify_ci({"conclusion": "FAILURE"}, "Read timed out\ne: Main.kt:3 error", ["app/Main.kt"])
        self.assertEqual(hint["verdict"], "ours")

    def run_status(self, root: Path, pr: dict, log: str, rerun_code: int = 0) -> tuple[dict, list]:
        data = {"viewer": {"login": ME}, "repository": {"squashMergeAllowed": True, "mergeCommitAllowed": True,
                                                        "rebaseMergeAllowed": False, "pullRequest": pr}}
        (run_dir(root) / "pr-ci").mkdir(exist_ok=True)
        (run_dir(root) / "pr-ci/build.log").write_text(log, encoding="utf-8")
        calls = []

        def gh(args, **_kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, rerun_code, "", "boom" if rerun_code else "")

        with mock.patch.object(watch, "github_env", return_value={}), \
                mock.patch.object(watch, "_remote", return_value=("github.com", "o/r")), \
                mock.patch.object(watch, "_graphql", return_value=copy.deepcopy(data)), \
                mock.patch.object(watch, "_ci_log", return_value="pr-ci/build.log"), \
                mock.patch.object(watch, "_gh", side_effect=gh):
            return watch.status(root, 5), calls

    def failing(self) -> dict:
        commits = {"nodes": [{"commit": {"oid": "abc123def4567890", "committedDate": OLD,
                                         "statusCheckRollup": {"contexts": {"nodes": [check("build", "FAILURE")]}}}}]}
        return pull_request(commits=commits)

    def test_an_infrastructure_failure_is_re_run_by_code_and_the_agent_is_not_called(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            result, calls = self.run_status(root, self.failing(), "Error: The runner has received a shutdown signal")
            state = json.loads((run_dir(root) / "pr-watch.json").read_text())
            log = (run_dir(root) / "stage-log.md").read_text()
        self.assertEqual(result["action"], "wait")
        self.assertIn("re-run of build", result["waiting_for"][0])
        self.assertTrue(any(args[:2] == ["run", "rerun"] for args in calls))
        self.assertEqual(state["rounds"], 0)
        self.assertIn("auto: infrastructure", json.dumps(state["ci_reasons"]))
        self.assertIn("re-ran: build", log)

    def test_a_failed_re_run_hands_the_check_to_the_agent_with_the_hint(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            result, _ = self.run_status(root, self.failing(), "connect timed out", rerun_code=1)
            inbox = json.loads((run_dir(root) / "pr-inbox.json").read_text())
        self.assertEqual(result["action"], "respond")
        self.assertEqual(result["ci"][0]["hint"], "rerun")
        self.assertEqual(inbox["ci"][0]["hint"]["rerun_error"], "boom")

    def test_a_cancelled_check_is_left_to_the_agent(self) -> None:
        self.assertIsNone(watch.classify_ci({"conclusion": "CANCELLED"}, "", []))

    def test_a_build_file_name_in_a_log_does_not_blame_the_pr(self) -> None:
        hint = watch.classify_ci({"conclusion": "FAILURE"}, "> Configure build.gradle.kts\nRead timed out", ["app/build.gradle.kts"])
        self.assertEqual(hint["verdict"], "rerun")

    def test_one_actions_run_is_re_run_once_and_never_with_a_check_of_ours(self) -> None:
        def two(ours: bool) -> dict:
            nodes = [check("build", "FAILURE"), check("lint", "FAILURE")]
            for node in nodes:
                node["detailsUrl"] = "https://github.com/o/r/actions/runs/7/job/1"
            commits = {"nodes": [{"commit": {"oid": "abc123def4567890", "committedDate": OLD,
                                             "statusCheckRollup": {"contexts": {"nodes": nodes}}}}]}
            return pull_request(commits=commits)

        with AndroidProject() as root:
            finished_run(root)
            result, calls = self.run_status(root, two(False), "Error: The runner has received a shutdown signal")
        self.assertEqual(result["action"], "wait")
        self.assertEqual(sum(args[:2] == ["run", "rerun"] for args in calls), 1)

        with AndroidProject() as root:
            finished_run(root)
            with mock.patch.object(watch, "classify_ci", side_effect=[{"verdict": "rerun", "evidence": "x"}, None]):
                result, calls = self.run_status(root, two(True), "whatever")
        self.assertEqual(result["action"], "respond")
        self.assertFalse(any(args[:2] == ["run", "rerun"] for args in calls))
        self.assertEqual(len(result["ci"]), 2)

    def test_an_unclear_failure_goes_to_the_agent_without_a_hint(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            result, calls = self.run_status(root, self.failing(), "FooTest > bar FAILED")
        self.assertEqual(result["action"], "respond")
        self.assertNotIn("hint", result["ci"][0])
        self.assertFalse(any(args[:2] == ["run", "rerun"] for args in calls))


class StringsUnionTests(unittest.TestCase):
    BASE = '<resources>\n    <string name="a">A</string>\n</resources>\n'

    def conflicted(self, ours: str, theirs: str) -> Path:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        g = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main"]
        run = lambda *args: subprocess.run(["git", "-C", str(root), *g, *args], capture_output=True, text=True)
        run("init", "-q")
        path = root / "app/src/main/res/values/strings.xml"
        path.parent.mkdir(parents=True)
        path.write_text(self.BASE, encoding="utf-8")
        run("add", "-A"); run("commit", "-qm", "base")
        run("checkout", "-qb", "feature")
        path.write_text(self.BASE.replace("</resources>", ours + "</resources>"), encoding="utf-8")
        run("commit", "-qam", "ours")
        run("checkout", "-q", "main")
        path.write_text(self.BASE.replace("</resources>", theirs + "</resources>"), encoding="utf-8")
        run("commit", "-qam", "theirs")
        run("checkout", "-q", "feature")
        self.assertNotEqual(run("merge", "main").returncode, 0)
        return root

    def test_both_sides_adding_their_own_strings_merge_by_code(self) -> None:
        root = self.conflicted('    <string name="b">B</string>\n', '    <string name="c">C</string>\n')
        self.assertTrue(watch._union_strings(root, "app/src/main/res/values/strings.xml"))
        text = (root / "app/src/main/res/values/strings.xml").read_text(encoding="utf-8")
        self.assertEqual([name for name in ("a", "b", "c") if f'name="{name}"' in text], ["a", "b", "c"])
        self.assertNotIn("<<<<<<<", text)

    def test_the_same_name_on_both_sides_stays_a_conflict(self) -> None:
        root = self.conflicted('    <string name="b">B</string>\n', '    <string name="b">Other</string>\n')
        self.assertFalse(watch._union_strings(root, "app/src/main/res/values/strings.xml"))


class CoverageCheckTests(unittest.TestCase):
    def test_a_patch_coverage_failure_is_ours_and_never_annotated_away(self) -> None:
        hint = watch.classify_ci({"name": "codecov/patch", "conclusion": "FAILURE"}, "", [])
        self.assertEqual(hint["verdict"], "ours")
        self.assertIn("never add a coverage-ignore", hint["fix"])


class RemoteTests(unittest.TestCase):
    def test_the_configured_origin_wins_over_an_insteadof_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "remote", "add", "origin", "https://github.com/org/app.git"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "url.git@github-work:.insteadOf", "https://github.com/"], check=True)
            self.assertEqual(("github.com", "org/app"), watch._remote(root))

    def test_a_company_host_is_watched_when_gh_is_logged_in_there(self) -> None:
        from android_workflow import hosts

        def gh(args, **_kwargs):
            return subprocess.CompletedProcess(args, 0 if args[:4] == ["auth", "token", "--hostname", logged] else 1, "t\n", "")

        self.addCleanup(hosts._SEEN.clear)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(watch, "_gh", side_effect=gh), \
                mock.patch.object(hosts, "request", return_value=(404, {}, b"")):
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "remote", "add", "origin", "ssh://git@scm.example.test:22/org/app.git"],
                           check=True)
            logged = "scm.example.test"
            self.assertEqual(("scm.example.test", "org/app"), watch._remote(root))
            hosts._SEEN.clear()
            logged = None
            with self.assertRaisesRegex(ValueError, "GitHub only: scm.example.test is not GitHub"):
                watch._remote(root)

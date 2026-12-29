"""A PR review driven from a GitHub Copilot chat: one step at a time, short waits, and what a
chat that died was working on is handed out again. Every other host keeps its answers."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest import mock

from test_copilot import OTHER_EDITOR, ChatCase, shell  # first: it sets the throwaway folders every import reads

from android_workflow import copilot, panel, review, review_follow
from android_workflow.cli import log_stage, read_json, write_json
from test_copilot_reviewers import APPROVED
from test_decide import cli
from test_review import REPO, Project, fake_pr, write_profile

CLAUDE = {"CLAUDECODE": "1"}
SCREEN_CHANGE = {REPO: "package com.example\n\n@Composable\nfun Profile() {}\n"}
SPEC = {"schema_version": 1, "status": "ready", "intent": "load once",
        "acceptance": [{"id": "AC1", "text": "Profile loads once", "source": "pr_body", "evidence": "test"}]}
REVIEWED = {**APPROVED, "acceptance": [{"id": "AC1", "status": "met", "evidence": "ProfileRepositoryTest"}]}


class ReviewCase(ChatCase):
    """A PR that changes a screen, has an attachment and gets two Reviewers of the chat's own tool."""

    def setUp(self) -> None:
        super().setUp()
        project = Project(SCREEN_CHANGE)
        self.repo = project.__enter__()
        self.addCleanup(project.__exit__)
        self.pr = fake_pr(self.repo.head, body="![a](https://github.com/user-attachments/assets/1a2b-3c)")
        for name, value in (("fetch_pr", lambda *_: self.pr), ("signed_media", lambda *_: {}),
                            ("download_media", lambda *_: [{"status": "downloaded", "file": "1.png"}])):
            patch = mock.patch.object(review, name, side_effect=value)
            patch.start()
            self.addCleanup(patch.stop)
        (self.repo.main / ".ai").mkdir()
        write_json(self.repo.main / ".ai/android-workflow.json", {"review": {"panel": "always"}})

    def open(self, *extra: str) -> dict:
        """What a chat runs first, whether the review is new or was left halfway."""
        result = cli("review", "start", "--target", str(self.repo.main), "--pr", "7", *extra)
        self.worktree, self.agent_dir = Path(result["worktree_path"]), Path(result["run"])
        write_profile(self.worktree)
        (self.agent_dir / review.TICKET_DIR).mkdir(exist_ok=True)
        (self.agent_dir / review.TICKET_DIR / "APP-12.md").write_text("# APP-12\n", encoding="utf-8")
        return result

    def ask(self, *extra: str) -> dict:
        return cli("review", "next", "--target", str(self.worktree), *extra)

    def reopen(self, name: str) -> dict:
        """The editor was closed with an agent at work; another one opens the review again."""
        self.alive.discard(self.editor["pid"])
        self.editor = {**OTHER_EDITOR, "pid": self.editor["pid"] + 1}
        self.alive.add(self.editor["pid"])
        patch = self.chat(name)
        patch.start()
        self.addCleanup(patch.stop)
        return self.open()

    def write(self, name: str, value: dict) -> None:
        (self.agent_dir / name).write_text(json.dumps(value), encoding="utf-8")

    def planned(self) -> None:
        self.open()
        self.assertEqual(self.ask()["agent"], "aw-planner")
        self.write(review.SPEC_FILE, SPEC)

    def state(self) -> dict:
        return read_json(self.agent_dir / review.STATE_FILE)

    def agents(self, answer: dict) -> list[tuple]:
        return [(entry["agent"], entry.get("role")) for entry in answer.get("run") or []]


class ReviewStepTests(ReviewCase):
    def test_the_checks_are_handed_out_one_agent_at_a_time(self) -> None:
        with self.chat():
            self.planned()
            first = self.ask("--returned", "Planner", "--note", "spec")
            self.assertEqual((first["next"], self.agents(first)), ("checks", [("aw-reviewer", None)]))
            self.assertIn("run each of `commands`, then spawn aw-reviewer and wait for it, then "
                          "CLI review next --target TARGET --returned Reviewer", first["then"])
            self.assertTrue(first["run"][0]["focus"])
            self.assertIn("CLI device build --target TARGET --detach", first["also"])
            self.assertEqual((self.state()["panel"]["second"], self.state().get("media_agent")), ("queued", None))
            cli("review", "ci", "--target", str(self.worktree))
            self.write("review.json", REVIEWED)

            second = self.ask("--returned", "Reviewer", "--note", "approved")
            self.assertEqual(self.agents(second), [("aw-reviewer", "second")])
            self.assertTrue(second["then"].endswith("then CLI review next --target TARGET"))
            self.assertNotIn("also", second)
            self.write(panel.SECOND_FILE, REVIEWED)

            third = self.ask()
            self.assertEqual(self.agents(third), [("aw-media", None)])
            self.assertEqual(self.state()["panel"]["second"], "merged")
            self.write(review.MEDIA_FILE, {"findings": []})
            self.assertNotIn(self.ask()["next"], {"checks", "wait"})

    def test_another_host_gets_them_all_at_once_and_nothing_else_changes(self) -> None:
        with shell(**CLAUDE):
            self.planned()
            answer = self.ask("--returned", "Planner", "--note", "spec")
            self.assertEqual(self.agents(answer), [("aw-reviewer", "second"), ("aw-reviewer", None), ("aw-media", None)])
            self.assertEqual((answer["why"], answer["also"]), (
                "independent checks, all at once", ["CLI prebuild --target TARGET", "CLI device build --target TARGET"]))
            self.assertNotIn("then", answer)
            self.assertEqual((self.state()["panel"]["second"], self.state()["media_agent"]), ("started", "started"))
            self.assertNotIn("session", self.state())
            self.assertNotIn("handed_out_again", self.open("--take-over"))
            cli("review", "ci", "--target", str(self.worktree))
            waiting = self.ask()
            self.assertEqual((waiting["next"], waiting["agents"]), ("wait", ["aw-reviewer", "aw-media"]))
            self.assertNotIn("if_gone", waiting)

    def test_after_the_post_the_chat_looks_once_and_ends_its_turn(self) -> None:
        with self.chat():
            self.planned()
            self.write(review.STATE_FILE, {**self.state(), "posted": [
                {"head": self.repo.head, "event": "COMMENT", "draft_id": "d1", "at": 1}]})
            done = self.ask()
            self.assertIn("CLI review wait --target TARGET --timeout 90", done["then"])
            self.assertIn("end the turn", done["then"])
            self.assertIn("/android-review 7", done["tell"])
            with mock.patch.object(review, "wait", return_value={"status": "timed_out", "next": "again"}) as waited:
                answer = cli("review", "wait", "--target", str(self.worktree))
            self.assertEqual(waited.call_args.kwargs["timeout"], copilot.WAIT_BLOCK)
            self.assertIn("end the turn", answer["next"])
            self.write(review.STATE_FILE, {**self.state(), "posted": [
                {"head": self.repo.head, "event": "APPROVE", "draft_id": "d1", "at": 1}]})
            self.assertIn(f"CLI review finish --target {self.repo.main} --pr 7 --approved", self.ask()["then"])

    def test_no_follower_opens_a_tab_of_another_tool(self) -> None:
        with mock.patch.object(review_follow, "start", return_value={"status": "started"}) as follower:
            with self.chat():
                self.assertEqual(review._start_follow(self.repo.main, 7)["status"], "off")
            follower.assert_not_called()
            with shell(**CLAUDE):
                self.assertEqual(review._start_follow(self.repo.main, 7)["status"], "started")


class ReviewDeadSessionTests(ReviewCase):
    def test_a_new_chat_goes_on_from_the_agent_that_was_at_work(self) -> None:
        with self.chat():
            self.planned()
            (self.agent_dir / review.SPEC_FILE).unlink()  # the chat was closed before the Planner wrote it
            self.assertEqual(self.reopen("chat-2")["handed_out_again"], ["Planner"])
            self.assertEqual(self.ask()["agent"], "aw-planner")
            self.write(review.SPEC_FILE, SPEC)

            self.assertEqual(self.agents(self.ask("--returned", "Planner", "--note", "spec")), [("aw-reviewer", None)])
            cli("review", "ci", "--target", str(self.worktree))
            self.assertEqual(self.reopen("chat-3")["handed_out_again"], ["Reviewer"])
            again = self.ask()
            self.assertEqual(self.agents(again), [("aw-reviewer", None)])
            self.assertTrue(again["run"][0]["focus"])  # still the first of two
            self.write("review.json", REVIEWED)

            self.assertEqual(self.agents(self.ask("--returned", "Reviewer", "--note", "ok")), [("aw-reviewer", "second")])
            self.assertEqual(self.reopen("chat-4")["handed_out_again"], ["second Reviewer"])
            self.assertEqual(self.agents(self.ask()), [("aw-reviewer", "second")])
            self.write(panel.SECOND_FILE, REVIEWED)

            self.assertEqual(self.agents(self.ask()), [("aw-media", None)])
            self.assertEqual(self.reopen("chat-5")["handed_out_again"], ["Media analyst"])
            self.assertEqual(self.agents(self.ask()), [("aw-media", None)])
            self.write(review.MEDIA_FILE, {"findings": []})
            self.assertNotIn("handed_out_again", self.reopen("chat-6"))
            self.assertNotIn(self.ask()["next"], {"checks", "wait"})

    def test_the_same_chat_is_told_how_to_go_on_when_its_agent_is_gone(self) -> None:
        with self.chat():
            self.planned()
            (self.agent_dir / review.SPEC_FILE).unlink()
            waiting = self.ask()
            self.assertEqual(waiting["if_gone"], "no agent of yours is at work: CLI review start --target "
                             f"{self.repo.main} --pr 7, then CLI review next --target TARGET")
            self.open()
            self.assertEqual(self.ask()["agent"], "aw-planner")

    def test_a_chat_that_may_still_be_open_is_asked_about(self) -> None:
        with self.chat():
            self.planned()
            self.ask("--returned", "Planner", "--note", "spec")
            cli("review", "ci", "--target", str(self.worktree))
            self.write("review.json", REVIEWED)
            self.ask("--returned", "Reviewer", "--note", "ok")
        with self.chat("chat-2"):
            self.assertNotIn("handed_out_again", self.open())
            answer = self.ask()
            self.assertEqual(answer["next"], "ask_user")
            self.assertIn("second Reviewer of this review", answer["question"])
            self.assertTrue(answer["options"]["stopped"].startswith(
                f"CLI review start --target {self.repo.main} --pr 7 --take-over"))
            self.assertEqual(self.open("--take-over")["handed_out_again"], ["second Reviewer"])
            self.assertEqual(self.agents(self.ask()), [("aw-reviewer", "second")])

    def test_a_reviewer_reading_new_comments_is_asked_that_again_not_the_whole_review(self) -> None:
        with self.chat():
            self.planned()
            log_stage(self.worktree, "Planner", "completed", "spec", "host")
            self.write("review.json", REVIEWED)
            log_stage(self.worktree, "Reviewer", "started", "", "cli")
            log_stage(self.worktree, "Reviewer", "completed", "ok", "host")
            self.write(review.STATE_FILE, {**self.state(), "media_agent": "kept", "reread": {
                "head": self.repo.head, "rounds": 1, "pending": True}})
            asked = self.ask()["run"][0]
            self.assertIn("people commented", asked["note"])
            self.assertIn("new_agent", asked)
            self.assertNotIn("resume", asked)
            self.reopen("chat-2")
            self.assertIn("people commented", self.ask()["run"][0]["note"])


if __name__ == "__main__":
    unittest.main()

"""A PR review and a bug triage driven from a GitHub Copilot chat: one step at a time, short waits, and what a
chat that died was working on is handed out again. Every other host keeps its answers."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from test_copilot import OTHER_EDITOR, ChatCase, shell  # first: it sets the throwaway folders every import reads

from android_workflow import decide, follow, panel, review, review_follow, triage
from android_workflow.cli import load_state, log_stage, main, read_json, run_lock, save_state, write_json
from android_workflow.paths import current_ticket_id, run_dir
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
            self.assertIn("CLI review wait --target TARGET --timeout 0", done["then"])
            self.assertIn("end the turn", done["then"])
            self.assertIn("/android-review 7", done["tell"])
            before = review.fetch_pr.call_count
            with mock.patch.object(follow, "active", return_value=True):
                answer = cli("review", "wait", "--target", str(self.worktree), "--timeout", "90")
            self.assertEqual(review.fetch_pr.call_count - before, 1)
            self.assertEqual(answer["status"], "timed_out")
            self.assertIn("end the turn", answer["next"])
            self.write(review.STATE_FILE, {**self.state(), "posted": [
                {"head": self.repo.head, "event": "APPROVE", "draft_id": "d1", "at": 1}]})
            self.assertIn(f"CLI review finish --target {self.repo.main} --pr 7 --approved", self.ask()["then"])

    def test_a_copilot_post_is_left_to_the_chat_by_both_background_watchers(self) -> None:
        with self.chat():
            self.planned()
            self.write("review.json", REVIEWED)
            draft_id = review.draft(self.worktree)["draft_id"]
            review.shown(self.worktree, draft_id)
            with mock.patch("android_workflow.watch._gh", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({"id": 1}), "")):
                self.assertEqual(review.post(self.worktree, draft_id)["status"], "posted")
            self.assertEqual(follow.review_runs(self.repo.main), [])
            with mock.patch.object(review_follow, "_review_state", return_value=(self.agent_dir, self.state())):
                fetch = mock.Mock(return_value=self.pr)
                self.assertEqual(review_follow.step(self.repo.main, 7, fetch=fetch)["action"], "stop")
                fetch.assert_not_called()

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


class TriageCase(ChatCase):
    def setUp(self) -> None:
        super().setUp()
        (self.root / ".ai").mkdir(exist_ok=True)
        (self.root / ".ai/project-profile.md").write_text("# Profile\n", encoding="utf-8")

    def open(self, *extra: str) -> dict:
        return cli("triage", "start", "--target", self.target, *extra)

    def ask(self, *extra: str, build: str = "passed", device: tuple = ("emulator-5554", None, "")) -> dict:
        with mock.patch("android_workflow.prebuild.current_status", return_value={"status": build}), \
                mock.patch.object(decide, "_device_for", return_value=device):
            return cli("triage", "next", "--target", self.target, *extra)

    def reproduced(self) -> None:
        (run_dir(self.root) / triage.REPRO_FILE).write_text("## Status: REPRODUCED\n\nCrashes.\n", encoding="utf-8")


class TriageStepTests(TriageCase):
    REPORT = ("--input", "The save button does nothing on the editor")

    def test_no_cause_is_looked_for_in_code_that_holds_another_tickets_forced_scenario(self) -> None:
        left = run_dir(self.root, "D-9") / "scenario-applied.json"
        write_json(left, {"name": "empty", "patch": "", "ticket": "D-9"})
        for host in (self.chat(), shell(**CLAUDE)):
            with host:
                self.open(*self.REPORT)
                said = io.StringIO()
                with contextlib.redirect_stderr(said):
                    self.assertEqual(main(["triage", "next", "--target", self.target]), 2)
                self.assertRegex(said.getvalue(), "forced scenario `empty` of D-9 .*--revert")
        left.unlink()
        with self.chat():
            self.assertEqual(self.ask()["agent"], "aw-device")

    def test_the_base_build_is_waited_for_in_short_blocks(self) -> None:
        with self.chat():
            self.open(*self.REPORT)
            answer = self.ask(build="not_started")
            self.assertEqual((answer["next"], answer["command"]),
                             ("prebuild", "CLI prebuild --target TARGET --wait --timeout 90"))
            self.assertTrue(answer["then"].startswith("CLI triage next --target TARGET, also when it answers `running`"))
            self.assertEqual(self.ask(build="running")["command"], "CLI prebuild --target TARGET --wait --timeout 90")

    def test_another_host_keeps_its_long_wait(self) -> None:
        with shell(**CLAUDE):
            self.open(*self.REPORT)
            answer = self.ask(build="not_started")
            self.assertEqual((answer["command"], answer["then"]), (
                "CLI prebuild --target TARGET --wait --timeout 1800", "CLI triage next --target TARGET"))
            self.assertEqual(self.ask()["agent"], "aw-device")
            self.open("--take-over")
            self.assertNotIn("if_gone", self.ask())

    def test_a_new_chat_goes_on_from_the_agent_that_was_at_work(self) -> None:
        with self.chat():
            started = self.open(*self.REPORT)
            cli("triage", "add", "--target", self.target, "--input", "Only with an empty title")
            self.assertEqual(self.ask()["agent"], "aw-device")
            waiting = self.ask()
            self.assertEqual(waiting["if_gone"], "no agent of yours is at work: CLI triage start --target TARGET, "
                                                 "then CLI triage next --target TARGET")
        with self.chat("chat-2"):
            self.assertEqual(self.ask()["next"], "ask_user")  # the first chat may still be open
            self.alive.clear()
            again = self.open()
            self.assertEqual((again["id"], again["resumed"]), (started["id"], True))
            self.assertEqual(self.ask()["agent"], "aw-device")
            self.assertIn("Only with an empty title", read_json(run_dir(self.root) / triage.BUG_FILE)["text"])
            self.reproduced()
            self.assertEqual(self.ask()["agent"], "aw-planner")
        self.alive = {self.editor["pid"], OTHER_EDITOR["pid"]}
        self.editor = OTHER_EDITOR
        with self.chat("chat-3"):
            self.assertIn("The Planner of this triage was started in another chat", self.ask()["question"])
            self.alive = {OTHER_EDITOR["pid"]}
            self.open("--id", started["id"])
            self.assertEqual((self.ask()["agent"], load_state(self.root)["mode"]), ("aw-planner", "triage"))

    def test_retry_belongs_to_the_chat_that_requested_it(self) -> None:
        with self.chat("first"):
            self.open(*self.REPORT)
            self.assertEqual(self.ask()["agent"], "aw-device")
            (run_dir(self.root) / triage.REPRO_FILE).write_text("## Status: BLOCKED\n", encoding="utf-8")
        self.alive.discard(self.editor["pid"])
        self.editor = OTHER_EDITOR
        self.alive.add(self.editor["pid"])
        with self.chat("second"):
            self.open()
            cli("triage", "repro", "--target", self.target, "--again")
            self.assertEqual(self.ask()["agent"], "aw-device")
            self.assertEqual(load_state(self.root)["stages"]["T7"]["session"]["id"], "second")
        with self.chat("third"):
            self.open()
            self.assertIn("Device of this triage", self.ask()["question"])

    def test_takeover_does_not_switch_away_from_another_live_run(self) -> None:
        with self.chat("first"):
            old = self.open(*self.REPORT)["id"]
        with self.chat("second"):
            current = self.open("--input", "Sharing a note shows an empty link")["id"]
            self.assertEqual(self.ask()["agent"], "aw-device")
        with self.chat("third"):
            with self.assertRaisesRegex(ValueError, "still running in this checkout"):
                triage.go_on(self.root, old, take_over=True)
            with self.assertRaisesRegex(ValueError, "still running in this checkout"):
                triage.start(self.root, self.REPORT[1], take_over=True)
            self.assertEqual(current_ticket_id(self.root), current)
            self.assertEqual(self.open("--id", current, "--take-over")["id"], current)
            self.assertEqual(self.ask()["agent"], "aw-device")

    def test_with_no_report_and_no_triage_start_says_what_it_needs(self) -> None:
        with self.assertRaisesRegex(ValueError, "no triage in this checkout: start one with --input"):
            triage.go_on(self.root)
        with self.assertRaisesRegex(ValueError, "no triage BUG-1 in this checkout"):
            triage.go_on(self.root, "BUG-1")

    def test_an_answer_for_the_planner_goes_to_a_new_agent(self) -> None:
        with self.chat():
            self.open(*self.REPORT)
            with run_lock(self.root):
                save_state(self.root, {**load_state(self.root), "status": "paused",
                                       "pending_question": {"id": "Q1", "question": "Which one?"}})
            self.assertTrue(self.ask()["then"].endswith("then CLI triage next --target TARGET"))
        with shell(**CLAUDE):
            self.assertIn("resume aw-planner", self.ask()["then"])


if __name__ == "__main__":
    unittest.main()

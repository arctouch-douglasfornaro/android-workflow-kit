"""Who reviews in a GitHub Copilot chat: one Reviewer unless the developer configures a second one, on another
model of Copilot or in another tool, and a warning whenever that one could not run as configured."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

import test_copilot  # first: it sets the throwaway folders every import reads
from test_copilot import ChatCase, shell

from android_workflow import copilot, panel
from android_workflow.cli import read_json

cli = test_copilot.cli
RISKY = "@Entity\nclass Row\n@Module\nobject Graph\nval scope = GlobalScope\n"
APPROVED = {"schema_version": 1, "status": "approved", "blocking": [], "concerns": [], "suggestions": []}


class ReviewersCase(ChatCase):
    def setUp(self) -> None:
        super().setUp()
        self.installed: set[str] = set()
        which = panel.shutil.which
        patch = mock.patch.object(panel.shutil, "which", side_effect=lambda name, *args, **kwargs: (
            (f"/bin/{name}" if name in self.installed else None) if name in panel.RUNNERS else which(name, *args, **kwargs)))
        patch.start()
        self.addCleanup(patch.stop)

    def configure(self, **review: object) -> None:
        path = self.root / ".ai" / "android-workflow.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({**(read_json(path) if path.is_file() else {}), "review": review}), encoding="utf-8")

    def checks(self, code: str = "val a = 1", **review: object) -> dict:
        if review:
            self.configure(**review)
        self.implementing()
        self.implement(code)
        answer = self.next()
        self.assertEqual(answer["next"], "checks")
        return answer

    def reviewed(self, **fields: object) -> dict:
        """The first Reviewer returned and the gate passed: what `next` answers."""
        self.gate("passed")
        (self.rundir / "review.json").write_text(json.dumps({**APPROVED, **fields}), encoding="utf-8")
        cli("log", "--target", self.target, "--stage", "Reviewer", "--status", "completed", "--note", "approved")
        return self.next()

    def second_review(self) -> None:
        (self.rundir / panel.SECOND_FILE).write_text(json.dumps(APPROVED), encoding="utf-8")

    def request(self, **changes: object) -> dict:
        path = self.rundir / panel.REQUEST_FILE
        if changes:
            path.write_text(json.dumps({**read_json(path), **changes}), encoding="utf-8")
        return read_json(path)

    def log(self) -> str:
        return (self.rundir / "stage-log.md").read_text(encoding="utf-8")


class HowManyTests(ReviewersCase):
    def test_a_risky_diff_gets_one_reviewer_and_an_unsure_one_calls_nobody(self) -> None:
        with self.chat():
            answer = self.checks(RISKY)
            self.assertNotIn("second", answer)
            self.assertIn("one Reviewer is the default in GitHub Copilot", answer["panel"])
            answer = self.reviewed(second_opinion=True, second_opinion_reason="the flow")
        self.assertEqual(answer["next"], "finish")

    def test_the_same_diff_still_gets_two_on_another_host(self) -> None:
        for name, value in (("CLAUDECODE", "1"), ("CODEX_THREAD_ID", "t"), ("CURSOR_AGENT", "1"), ("GEMINI_CLI", "1")):
            with self.subTest(name), shell(**{name: value}):
                base = subprocess.run(["git", "-C", self.target, "rev-parse", "HEAD"], capture_output=True, text=True,
                                      check=True).stdout.strip()
                self.implement_only(RISKY)
                self.assertEqual(panel.decide(self.root, base)["size"], 2)

    def implement_only(self, code: str) -> None:
        (self.root / test_copilot.test_decide.SCREEN).write_text(f"package com.example\n{code}", encoding="utf-8")

    def test_an_explicit_panel_wins_over_a_configured_second_reviewer(self) -> None:
        for review, code, second in (({"panel": "single", "second_model": "m"}, RISKY, False),
                                     ({"panel": "auto", "second_model": "m"}, "val a = 1", False),
                                     ({"panel": "auto"}, RISKY, True),
                                     ({"panel": "always"}, "val a = 1", True)):
            with self.subTest(review), self.chat():
                self.implement_only(code)
                self.configure(**review)
                self.assertEqual(panel.decide(self.root, "HEAD")["size"], 2 if second else 1)


class OtherModelTests(ReviewersCase):
    def test_a_second_model_alone_is_a_second_copilot_reviewer_on_that_model(self) -> None:
        with self.chat():
            answer = self.checks(second_model="gpt-x")
            second = answer["second"]
            self.assertEqual((second["agent"], second["role"], second["model"]), ("aw-reviewer", "second", "gpt-x"))
            self.assertIn("--refused", second["note"])
            self.assertIn("spawn the `second` one", answer["then"])
            self.assertNotIn("warning", answer)
            self.assertEqual(answer["panel"], "review.second_model set")
            self.second_review()
            answer = self.reviewed()
            self.assertEqual(answer["next"], "finish")
            self.assertIn("second review: GitHub Copilot, gpt-x", answer["reviewed_by"])
            self.assertNotIn("reviewed_by", self.next())  # said once
        self.assertEqual(read_json(self.rundir / "review.json")["panel"]["second_by"], {"engine": "copilot", "model": "gpt-x"})

    def test_a_refused_model_is_named_and_the_chats_model_reviews(self) -> None:
        with self.chat():
            self.checks(second_model="gpt-x")
            said = 'Model "gpt-x" is not available.'
            recorded = cli("review", "second", "--target", self.target, "--refused", said)
            self.assertEqual(recorded["status"], "recorded")
            self.assertIn("--returned Reviewer", recorded["then"])  # a plain `next` would wait for the first one
            answer = self.reviewed()
            self.assertEqual((answer["next"], answer["agent"], answer["role"]), ("spawn", "aw-reviewer", "second"))
            self.assertNotIn("model", answer)
            for part in ("`gpt-x`", said.rstrip("."), "on GitHub Copilot instead, on the chat's model"):
                self.assertIn(part, answer["warning"])
            self.assertEqual(self.next()["next"], "wait")  # handed out once
            self.second_review()
            answer = self.next()
        self.assertIn("GitHub Copilot, the chat's model, instead of GitHub Copilot gpt-x", answer["reviewed_by"])
        self.assertIn("| warning | cli | GitHub Copilot did not take the model `gpt-x`", self.log())

    def test_a_chat_that_died_hands_the_second_reviewer_out_again_on_the_same_model(self) -> None:
        with self.chat():
            self.checks(second_model="gpt-x")
            self.assertEqual(self.reviewed()["next"], "wait")
            self.start()
            answer = self.next()
        self.assertEqual((answer["next"], answer["role"], answer["model"]), ("spawn", "second", "gpt-x"))


class OtherToolTests(ReviewersCase):
    def test_a_tool_that_is_not_installed_is_named_with_who_reviews_instead(self) -> None:
        for engine, named in (("codex", "`codex` is not installed"), ("claude", "`claude` is not installed"),
                              ("other", "neither `codex` nor `claude` is installed"), ("gemini", '"gemini"')):
            with self.subTest(engine), self.chat():
                self.configure(second_engine=engine, second_model="m")
                entry = panel.remote(self.root, self.root, {"agent": "aw-reviewer"}, write=False)
                self.assertEqual(entry["agent"], "aw-reviewer")
                self.assertNotIn("model", entry)  # `m` was meant for the other tool
                self.assertIn(named, entry["warning"])
                self.assertIn("on GitHub Copilot instead", entry["warning"])

    def test_the_warning_is_at_the_top_of_the_answer_and_in_the_log(self) -> None:
        with self.chat():
            answer = self.checks(second_engine="codex")
            self.assertIn("`codex` is not installed", answer["warning"])
            self.assertNotIn("warning", answer["second"])
            self.second_review()
            self.assertIn("instead of Codex (`codex` is not installed", self.reviewed()["reviewed_by"])
        self.assertIn("| warning | cli | review.second_engine", self.log())

    def test_other_is_the_first_of_codex_and_claude_code_that_is_installed(self) -> None:
        self.configure(second_engine="other")
        for installed, engine, model in (({"codex", "claude"}, "codex", "gpt-6.2-sol"), ({"claude"}, "claude", "opus")):
            self.installed = installed
            with self.subTest(engine), self.chat():
                entry = panel.remote(self.root, self.root, {"agent": "aw-reviewer"}, write=False)
                self.assertEqual((entry["engine"], entry["model"]), (engine, model))
                self.assertNotIn("agent", entry)

    def test_the_run_leaves_the_chat_and_is_waited_for_in_short_blocks(self) -> None:
        self.installed = {"codex"}
        with self.chat():
            answer = self.checks(second_engine="codex")
            self.assertEqual(answer["second"]["command"], "CLI review second --target TARGET --detach")
            self.assertTrue(answer["then"].startswith("run `second.command`"))
            self.assertNotIn("one_at_a_time", answer)
            answer = self.reviewed()  # nobody ran the command yet
            self.assertEqual((answer["next"], answer["command"]), ("wait", panel.DETACH))
            self.request(status="running", pid=os.getpid())
            self.second_review()  # written, not checked yet
            answer = self.next()
            self.assertEqual((answer["next"], answer["why"]), ("wait", panel.SECOND_RUNNING))
            self.assertEqual(answer["command"], f"CLI next --target TARGET --wait --timeout {copilot.WAIT_BLOCK}")
            self.start()  # a chat that comes back never starts a second run of it
            self.assertEqual(self.next()["why"], panel.SECOND_RUNNING)
            started = time.monotonic()
            self.next("--wait", "--timeout", "1")
            self.assertGreaterEqual(time.monotonic() - started, 1)

    def test_a_run_that_died_is_named_and_its_half_review_is_dropped(self) -> None:
        self.installed = {"codex"}
        with self.chat():
            self.checks(second_engine="codex")
            ended = subprocess.Popen(["true"])
            ended.wait()
            self.request(status="running", pid=ended.pid)
            self.second_review()
            answer = self.reviewed()
        self.assertEqual((answer["next"], answer["agent"]), ("spawn", "aw-reviewer"))
        self.assertIn("the second review on Codex (gpt-6.2-sol) failed", answer["warning"])
        self.assertFalse((self.rundir / panel.SECOND_FILE).exists())

    def test_detach_runs_the_installed_tool_and_answers_at_once(self) -> None:
        self.installed = {"codex"}
        with self.chat():
            self.checks(second_engine="codex")
        tools = self.root.parent / f"{self.root.name}-bin"
        tools.mkdir()
        fake = tools / "codex"
        fake.write_text(f"#!/bin/sh\nsleep 2\necho '{json.dumps(APPROVED)}' > '{self.rundir}/{panel.SECOND_FILE}'\n",
                        encoding="utf-8")
        fake.chmod(0o755)
        self.addCleanup(shutil.rmtree, tools)
        with self.chat(), mock.patch.dict(os.environ, {"PATH": f"{tools}:{os.environ['PATH']}"}):
            started = cli("review", "second", "--target", self.target, "--detach")
            self.assertEqual(started["status"], "started")
            self.assertEqual(self.request()["status"], "running")
            self.assertEqual(self.reviewed()["why"], panel.SECOND_RUNNING)
            answer = self.next("--wait", "--timeout", "30")
        self.assertEqual(answer["next"], "finish")
        self.assertIn("second review: Codex, gpt-6.2-sol", answer["reviewed_by"])


class PullRequestTests(ReviewersCase):
    """android-review in a Copilot chat follows the same rules."""

    def test_a_pr_review_warns_and_waits_for_a_detached_run(self) -> None:
        from android_workflow import review
        from android_workflow.cli import log_stage
        from test_review import REPO, Project, fake_pr, write_profile

        change = {REPO: "package com.example\n\nclass ProfileRepository {\n  fun load() = 2\n}\n"}
        self.installed = {"codex"}
        with self.chat(), Project(change) as project:
            result = project.start()
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])

            def ask() -> dict:
                return cli("review", "next", "--target", str(worktree))

            ask()
            write_profile(worktree)
            path = worktree / ".ai" / "android-workflow.json"
            path.write_text(json.dumps({**(read_json(path) if path.is_file() else {}), "review": {"second_engine": "codex"}}))
            ask()
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({
                "schema_version": 1, "status": "ready", "intent": "load once",
                "acceptance": [{"id": "AC1", "text": "Profile loads once", "source": "pr_body", "evidence": "test"}]}))
            log_stage(worktree, "Planner", "completed", "1 AC", "host")
            entry = next(item for item in ask()["run"] if item.get("role") == "second")
            self.assertEqual(entry["command"], panel.DETACH)
            (agent_dir / "review.json").write_text(json.dumps({
                **APPROVED, "acceptance": [{"id": "AC1", "status": "met", "evidence": "ProfileRepositoryTest"}]}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)):
                review.ci(worktree)
            self.assertEqual((ask()["next"], ask()["command"]), ("wait", panel.DETACH))
            request = agent_dir / panel.REQUEST_FILE
            request.write_text(json.dumps({**read_json(request), "status": "running", "pid": os.getpid()}))
            self.assertEqual(ask()["command"], "CLI review next --target TARGET --wait --timeout 90")
            request.write_text(json.dumps({**read_json(request), "status": "failed", "error": "not logged in"}))
            answer = ask()
            self.assertEqual([item["role"] for item in answer["run"]], ["second"])
            self.assertIn("Codex (gpt-6.2-sol) failed (not logged in)", answer["warning"])


if __name__ == "__main__":
    unittest.main()

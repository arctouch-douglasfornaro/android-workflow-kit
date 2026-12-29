"""The review panel: one Reviewer or two, decided by code from the diff, an escalation, and the merge."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from android_workflow import panel
from android_workflow.cli import read_json
from android_workflow.review import verdict
import test_decide
from test_decide import SCREEN, cli


MODULE = "app/src/main/java/com/example/di/AppModule.kt"
MIGRATION = "app/src/main/java/com/example/data/Migration2.kt"
RISKY = {
    MODULE: "package com.example.di\n@Module\nobject AppModule { @Provides fun repo() = Repo() }\n",
    MIGRATION: "package com.example.data\nval MIGRATION_2 = object : Migration(1, 2) {}\n",
}


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout


class RiskTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.email", "t@example.com")
        git(self.root, "config", "user.name", "t")
        (self.root / "app/src/main/java/com/example").mkdir(parents=True)
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "base")
        self.base = git(self.root, "rev-parse", "HEAD").strip()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, files: dict[str, str]) -> None:
        for path, text in files.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text, encoding="utf-8")

    def test_a_trivial_diff_gets_one_reviewer(self) -> None:
        self.write({SCREEN: "package com.example\nclass ProfileScreen { val title = \"Hi\" }\n"})
        decision = panel.decide(self.root, self.base)
        self.assertEqual((decision["size"], decision["score"]), (1, 0))
        self.assertIn("small diff, no risky area", decision["reason"])

    def test_risky_areas_and_subtle_patterns_get_two_reviewers(self) -> None:
        # Untracked files count too: the workflow reviews the working tree before anything is committed.
        self.write({**RISKY, SCREEN: "package com.example\nclass ProfileScreen { val s = MutableStateFlow(0) }\n"})
        decision = panel.decide(self.root, self.base)
        self.assertEqual(decision["size"], 2)
        self.assertEqual(decision["areas"], ["di", "persistence"])
        self.assertGreaterEqual(decision["score"], 4)
        self.assertTrue(any("subtle patterns: flows" in signal for signal in decision["signals"]))

    def test_committed_head_and_a_removed_public_declaration(self) -> None:
        self.write({SCREEN: "package com.example\nclass Other\n"})
        git(self.root, "commit", "-qam", "rename")
        found = panel.risk(self.root, self.base, git(self.root, "rev-parse", "HEAD").strip())
        self.assertIn("public API changed: 1 declaration(s)", found["signals"])

    def test_config_single_always_and_threshold(self) -> None:
        self.write(RISKY)
        (self.root / ".ai").mkdir()
        settings = self.root / ".ai" / "android-workflow.json"
        settings.write_text(json.dumps({"review": {"panel": "single"}}), encoding="utf-8")
        self.assertEqual(panel.decide(self.root, self.base)["size"], 1)
        settings.write_text(json.dumps({"review": {"panel": "auto", "panel_threshold": 99}}), encoding="utf-8")
        self.assertEqual(panel.decide(self.root, self.base)["size"], 1)
        (self.root / MODULE).unlink()
        (self.root / MIGRATION).unlink()
        settings.write_text(json.dumps({"review": {"panel": "always"}}), encoding="utf-8")
        self.assertEqual(panel.decide(self.root, self.base)["size"], 2)
        settings.write_text(json.dumps({"review": {"panel": "nonsense"}}), encoding="utf-8")
        self.assertEqual(panel.config(self.root)["mode"], "auto")


class EscalationAndMergeTests(unittest.TestCase):
    def test_escalation_reasons(self) -> None:
        self.assertIsNone(panel.escalation({"status": "approved", "blocking": []}))
        self.assertIn("second opinion", panel.escalation({"second_opinion": True, "second_opinion_reason": "Flow"}))
        self.assertIn("B1", panel.escalation({"blocking": [{"id": "B1", "inferred": True}]}))
        self.assertIn("di", panel.escalation({"unverified_risk": [{"area": "di", "why": "no binding found"}]}))
        self.assertIsNone(panel.escalation({"second_opinion": True}, mode="single"))

    def test_merge_confirms_adds_and_takes_the_higher_severity(self) -> None:
        first = {"schema_version": 1, "status": "approved", "reviewed_tree": "t1",
                 "blocking": [],
                 "concerns": [{"id": "C1", "file": SCREEN, "line": 10, "problem": "the collector leaks after onStop"}],
                 "suggestions": [{"id": "S1", "file": SCREEN, "line": 40, "problem": "rename foo"}],
                 "acceptance": [{"id": "AC1", "status": "met", "evidence": "Test"},
                                {"id": "AC2", "status": "unverified"}],
                 "verified": ["callers checked"]}
        second = {"status": "changes_requested",
                  "blocking": [{"id": "B1", "file": SCREEN, "line": 12, "problem": "collector leaks: no repeatOnLifecycle after onStop"}],
                  "concerns": [{"id": "C1", "file": MODULE, "line": 3, "problem": "binding scope is wrong"}],
                  "suggestions": [],
                  "acceptance": [{"id": "AC1", "status": "unmet", "evidence": "Screen.kt:9"},
                                 {"id": "AC2", "status": "met", "evidence": "Test2"}],
                  "verified": ["callers checked", "DI graph read"]}
        merged = panel.merge(first, second, {"size": 2, "reason": "risk 5"})
        self.assertEqual(merged["status"], "changes_requested")
        self.assertEqual(merged["reviewed_tree"], "t1")
        self.assertEqual([(i["id"], i["raised_by"]) for i in merged["blocking"]], [("C1", 2)])  # promoted
        self.assertEqual([(i["id"], i["reviewer"]) for i in merged["concerns"]], [("R2-C1", "second")])
        self.assertEqual([i["id"] for i in merged["suggestions"]], ["S1"])
        self.assertEqual([row["status"] for row in merged["acceptance"]], ["unmet", "met"])
        self.assertEqual(merged["verified"], ["callers checked", "DI graph read"])
        self.assertEqual((merged["panel"]["confirmed"], merged["panel"]["added_by_second"]), (1, 1))

    def test_different_problems_on_near_lines_stay_apart(self) -> None:
        a = {"file": SCREEN, "line": 10, "problem": "the string is hardcoded"}
        b = {"file": SCREEN, "line": 11, "problem": "missing contentDescription for accessibility"}
        self.assertFalse(panel.same_problem(a, b))
        self.assertTrue(panel.same_problem(a, {"file": f"{SCREEN}:12", "problem": "hardcoded string here"}))
        self.assertFalse(panel.same_problem(a, {"file": SCREEN, "line": 20, "problem": "the string is hardcoded"}))

    def test_a_confirmed_concern_never_approves_by_itself(self) -> None:
        concern = {"severity": "concern", "confirmed": False}
        self.assertEqual(verdict([concern], None, [], {}, True, approve_with_concerns=True)[0], "APPROVE")
        event, reasons = verdict([{**concern, "confirmed": True}], None, [], {}, True, approve_with_concerns=True)
        self.assertEqual(event, "COMMENT")
        self.assertIn("both reviewers raised", reasons[0])


class SecondEngineTests(unittest.TestCase):
    """`review.second_engine`: the second Reviewer on another provider, run headless by `CLI review second`."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name)
        self.run = self.target / "run"
        self.run.mkdir()
        (self.target / ".ai").mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def configure(self, **review: str) -> None:
        (self.target / ".ai" / "android-workflow.json").write_text(json.dumps({"review": review}), encoding="utf-8")

    def entry(self) -> dict:
        return {**panel.second_spawn("review.panel is always", escalated=False), "mode": "full", "tree": "t1"}

    def test_config_and_which_provider(self) -> None:
        from unittest import mock

        self.assertEqual(panel.config(self.target)["second_engine"], "same")
        self.configure(second_engine="other", second_model="gpt-x")
        self.assertEqual((panel.config(self.target)["second_engine"], panel.config(self.target)["second_model"]),
                         ("other", "gpt-x"))
        with mock.patch.object(panel.shutil, "which", return_value="/bin/x"):
            self.assertEqual(panel.second_engine(self.target, "claude"), "codex")
            self.assertEqual(panel.second_engine(self.target, "codex"), "claude")
            self.assertIsNone(panel.second_engine(self.target, "cursor"))  # no other provider to pick
            self.configure(second_engine="codex")
            self.assertIsNone(panel.second_engine(self.target, "codex"))  # the host itself: its own subagent
            self.configure(second_engine="bogus")
            self.assertIsNone(panel.second_engine(self.target, "claude"))
        self.configure(second_engine="codex")
        with mock.patch.object(panel.shutil, "which", return_value=None):
            self.assertIsNone(panel.second_engine(self.target, "claude"))  # its CLI is not installed

    def test_a_worktree_reads_keys_its_copy_lacks_from_the_main_checkout(self) -> None:
        main = self.target / "main"
        main.mkdir()
        git(main, "init", "-q")
        git(main, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
        (main / ".ai").mkdir()
        (main / ".ai" / "android-workflow.json").write_text(json.dumps({"review": {"panel": "always", "second_engine": "other"}}))
        tree = self.target / "tree"
        git(main, "worktree", "add", "-q", str(tree))
        (tree / ".ai").mkdir()
        (tree / ".ai" / "android-workflow.json").write_text(json.dumps({"review": {"post_mode": "full", "panel": "auto"}}))
        settings = panel.config(tree)
        self.assertEqual((settings["mode"], settings["second_engine"]), ("auto", "other"))

    def test_remote_names_a_command_and_writes_the_request(self) -> None:
        from unittest import mock

        self.assertEqual(panel.remote(self.target, self.run, self.entry(), host="claude"), self.entry())
        self.configure(second_engine="other")
        with mock.patch.object(panel.shutil, "which", return_value="/bin/codex"):
            dry = panel.remote(self.target, self.run, self.entry(), host="claude", write=False)
            self.assertFalse((self.run / panel.REQUEST_FILE).exists())
            answer = panel.remote(self.target, self.run, self.entry(), host="claude")
        self.assertEqual(dry, answer)
        self.assertNotIn("agent", answer)
        self.assertEqual((answer["engine"], answer["model"], answer["command"]),
                         ("codex", "gpt-6.2-sol", "CLI review second --target TARGET"))
        self.assertEqual(answer["role"], "second")
        request = read_json(self.run / panel.REQUEST_FILE)
        self.assertEqual((request["status"], request["tree"], request["effort"]), ("requested", "t1", "high"))
        prompt = panel.second_prompt(self.target, self.run, request)
        self.assertIn("agents/aw-reviewer.md", prompt)
        self.assertIn(f"{self.run}/{panel.SECOND_FILE}", prompt)
        self.assertNotIn('"RUN/', prompt)

    def test_run_second_checks_the_review_and_falls_back_once(self) -> None:
        from unittest import mock

        self.configure(second_engine="codex")
        with mock.patch.object(panel.shutil, "which", return_value="/bin/codex"):
            panel.remote(self.target, self.run, self.entry(), host="claude")
        calls = []

        (self.run / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))

        def writes(command, **kwargs):
            calls.append((command, kwargs))
            (self.run / panel.SECOND_FILE).write_text(json.dumps({"status": "approved", "blocking": []}))
            # A `next` while the provider is still running must not merge the unchecked, unstamped review.
            self.assertIsNone(panel.merge_files(self.run, {"size": 2}))
            return subprocess.CompletedProcess(command, 0, "", "")

        done = panel.run_second(self.target, self.run, runner=writes)
        self.assertEqual((done["status"], done["engine"], done["verdict"]), ("done", "codex", "approved"))
        command, kwargs = calls[0]
        self.assertEqual(command[:2], ["codex", "exec"])
        self.assertIn("gpt-6.2-sol", command)
        self.assertEqual(kwargs["env"]["ANDROID_WORKFLOW_HOST"], "codex")
        self.assertNotIn("CLAUDECODE", kwargs["env"])
        self.assertEqual(read_json(self.run / panel.SECOND_FILE)["reviewed_by"],
                         {"engine": "codex", "model": "gpt-6.2-sol"})
        merged = panel.merge_files(self.run, {"size": 2})
        self.assertEqual(merged["panel"]["second_by"]["engine"], "codex")
        (self.run / "review.json").unlink()
        self.assertIn("second on codex gpt-6.2-sol", panel.summary(merged))

        def nothing(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, "", "model not found")

        failed = panel.run_second(self.target, self.run, runner=nothing)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("model not found", failed["error"])
        self.assertFalse((self.run / panel.SECOND_FILE).exists())
        self.assertTrue(panel.remote_failed(self.run))
        with mock.patch.object(panel.shutil, "which", return_value="/bin/codex"):
            fallback = panel.remote(self.target, self.run, self.entry(), host="claude")
        self.assertEqual(fallback["agent"], "aw-reviewer")  # the host's own subagent now
        self.assertIn("failed", fallback["note"])
        panel.mark_fallback(self.target, self.run)
        self.assertFalse(panel.remote_failed(self.run))
        self.assertEqual(panel.run_second(self.target, self.run / "missing")["status"], "error")


class PanelRunTests(unittest.TestCase):
    """The workflow end to end: `next` spawns, waits for, escalates and merges the second Reviewer."""

    setUp = test_decide.RunTests.setUp
    tearDown = test_decide.RunTests.tearDown
    rundir = test_decide.RunTests.rundir
    start = test_decide.RunTests.start
    next = test_decide.RunTests.next
    implement = test_decide.RunTests.implement
    gate = test_decide.RunTests.gate
    review = test_decide.RunTests.review

    def checked(self, files: dict[str, str] | None = None) -> dict:
        self.start("--level", "express")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
        self.next()
        for path, text in (files or {}).items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text, encoding="utf-8")
        self.implement("val a = 1")
        return self.next()

    def second(self, review: dict) -> None:
        (self.rundir / panel.SECOND_FILE).write_text(json.dumps(review), encoding="utf-8")

    def log(self) -> str:
        return (self.rundir / "stage-log.md").read_text(encoding="utf-8")

    def test_a_risky_diff_runs_two_reviewers_and_merges_them(self) -> None:
        answer = self.checked(RISKY)
        self.assertEqual((answer["next"], answer["mode"]), ("checks", "full"))
        self.assertEqual((answer["second"]["role"], answer["second"]["writes"]), ("second", f"RUN/{panel.SECOND_FILE}"))
        self.assertIn("RUN/review.json", answer["second"]["never_read"])
        self.assertEqual(answer["focus"], panel.FOCUS["first"])
        self.assertIn("| panel | cli | 2 reviewer(s): risk", self.log())
        self.gate("passed")
        self.review("approved")
        waiting = self.next()
        self.assertEqual((waiting["next"], waiting["role"]), ("wait", "second"))
        self.second({"status": "changes_requested", "concerns": [], "suggestions": [],
                     "blocking": [{"id": "B1", "file": MODULE, "line": 3, "problem": "the binding is unscoped"}]})
        fix = self.next()
        self.assertEqual((fix["next"], fix["agent"], fix["ids"]), ("spawn", "aw-implementer", ["R2-B1"]))
        self.assertTrue((self.rundir / panel.FIRST_FILE).is_file())
        self.assertEqual(read_json(self.rundir / "review.json")["panel"]["added_by_second"], 1)
        self.assertIn("| merged | cli | panel of 2", self.log())

    def test_a_trivial_diff_runs_one_reviewer_that_can_escalate(self) -> None:
        answer = self.checked()
        self.assertNotIn("second", answer)
        self.assertIn("1 reviewer(s)", self.log())
        self.gate("passed")
        (self.rundir / "review.json").write_text(json.dumps({
            "schema_version": 1, "status": "approved", "blocking": [], "concerns": [], "suggestions": [],
            "second_opinion": True, "second_opinion_reason": "the flow's cancellation path"}), encoding="utf-8")
        cli("log", "--target", self.target, "--stage", "Reviewer", "--status", "completed", "--note", "approved")
        escalated = self.next()
        self.assertEqual((escalated["next"], escalated["agent"], escalated["role"]), ("spawn", "aw-reviewer", "second"))
        self.assertTrue(escalated["escalated"])
        self.assertEqual(self.next()["next"], "wait")
        self.second({"status": "approved", "blocking": [], "concerns": [], "suggestions": []})
        self.assertEqual(self.next()["next"], "finish")
        self.assertEqual(read_json(self.rundir / "review.json")["status"], "approved")

    def test_a_second_reviewer_on_another_provider_is_a_command_and_falls_back(self) -> None:
        from unittest import mock

        (self.root / ".ai").mkdir(exist_ok=True)
        config_path = self.root / ".ai" / "android-workflow.json"
        config = read_json(config_path) if config_path.is_file() else {}
        config["review"] = {**(config.get("review") or {}), "panel": "always", "second_engine": "other"}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_HOST": "claude"}), \
                mock.patch.object(panel.shutil, "which", return_value="/bin/codex"):
            answer = self.checked()
            second = answer["second"]
            self.assertEqual((second["engine"], second["command"]), ("codex", "CLI review second --target TARGET"))
            self.assertNotIn("agent", second)
            self.gate("passed")
            self.review("approved")
            self.assertEqual(self.next()["next"], "wait")
            request = read_json(self.rundir / panel.REQUEST_FILE)
            (self.rundir / panel.REQUEST_FILE).write_text(json.dumps({**request, "status": "failed", "error": "boom"}))
            fallback = self.next()
            self.assertEqual((fallback["next"], fallback["agent"], fallback["role"]), ("spawn", "aw-reviewer", "second"))
            self.assertNotIn("command", fallback)
            self.assertEqual(self.next()["next"], "wait")  # the fallback is named once
            self.second({"status": "approved", "blocking": [], "concerns": [], "suggestions": []})
            self.assertEqual(self.next()["next"], "finish")

    def test_a_plain_approval_finishes_with_no_second_reviewer(self) -> None:
        self.checked()
        self.gate("passed")
        self.review("approved")
        self.assertEqual(self.next()["next"], "finish")
        self.assertFalse((self.rundir / panel.SECOND_FILE).exists())


class ReviewPanelTests(unittest.TestCase):
    """android-review: a risky PR gets two Reviewers in the `checks` run; the draft waits for the merge."""

    def test_a_risky_pr_runs_two_reviewers_and_drafts_from_the_merge(self) -> None:
        from android_workflow import review
        from android_workflow.cli import log_stage
        from test_review import REPO, Project, fake_pr, write_profile
        from unittest import mock

        change = {**RISKY, REPO: "package com.example\n\nclass ProfileRepository {\n  fun load() = 2\n}\n"}
        with Project(change) as project:
            result = project.start()
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
            review.next_action(worktree)
            write_profile(worktree)
            review.next_action(worktree)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({
                "schema_version": 1, "status": "ready", "intent": "load once",
                "acceptance": [{"id": "AC1", "text": "Profile loads once", "source": "pr_body", "evidence": "test"}]}))
            log_stage(worktree, "Planner", "completed", "1 AC", "host")
            checks = review.next_action(worktree)
            reviewers = [item for item in checks["run"] if item["agent"] == "aw-reviewer"]
            self.assertEqual([item.get("role") for item in reviewers], ["second", None])
            self.assertEqual(reviewers[1]["focus"], panel.FOCUS["first"])
            self.assertNotIn("tier", reviewers[1])  # two Reviewers: never the standard tier
            self.assertNotIn("RUN/review.json", reviewers[0]["read"])
            (agent_dir / "review.json").write_text(json.dumps({
                "schema_version": 1, "status": "approved", "blocking": [], "suggestions": [],
                "concerns": [{"id": "C1", "file": MODULE, "line": 3, "problem": "the repo binding is unscoped"}],
                "acceptance": [{"id": "AC1", "status": "met", "evidence": "ProfileRepositoryTest"}]}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)):
                review.ci(worktree)
            waiting = review.next_action(worktree)
            self.assertEqual((waiting["next"], waiting["agents"]), ("wait", ["aw-reviewer (second)"]))
            (agent_dir / panel.SECOND_FILE).write_text(json.dumps({
                "status": "approved", "blocking": [], "suggestions": [],
                "concerns": [{"id": "C1", "file": MODULE, "line": 3, "problem": "binding unscoped: a new repo per injection"}]}))
            self.assertEqual(review.next_action(worktree)["next"], "draft")
            merged = read_json(agent_dir / "review.json")
            self.assertEqual(merged["concerns"][0]["raised_by"], 2)
            self.assertEqual(review.draft(worktree)["event"], "COMMENT")  # a confirmed concern never approves alone


if __name__ == "__main__":
    unittest.main()

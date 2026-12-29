"""A build that rewrites a file git tracks: the gate and the review end for edits, never for the build."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import difflib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import base, build_writes, scenario
from android_workflow.delivery import stage_plan
from android_workflow.paths import STATE_HOME_ENV, cache_dir, run_dir
from android_workflow.replay import build_current
from test_decide import cli
from test_workflow import AndroidProject, approve_review, fake_gradle_project, implement, pass_gate

STAMP = "app/src/main/java/com/example/BuildStamp.kt"
SCREEN = "app/src/main/java/com/example/ProfileScreen.kt"
APK = "app/build/outputs/apk/debug"


class BuildWritesTests(unittest.TestCase):
    def setUp(self) -> None:
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        for patch in (mock.patch.dict(os.environ, {STATE_HOME_ENV: state.name}),
                      mock.patch("android_workflow.emulator.status", return_value={"status": "no_device", "reason": "none"})):
            patch.start()
            self.addCleanup(patch.stop)
        project = AndroidProject()
        self.root = project.__enter__()
        self.addCleanup(project.__exit__, None, None, None)
        (self.root / STAMP).write_text("const val BUILT_AT = 0\n", encoding="utf-8")
        fake_gradle_project(self.root, {})
        cli("start", "--target", str(self.root), "--id", "D-1", "--title", "Change ProfileScreen title", "--type", "chore",
            "--level", "express", "--acceptance", "The title is bold", "--surfaces", "ui")
        implement(self.root)
        self.command(f"date +%s%N > {STAMP}")

    def command(self, body: str) -> None:
        """The app's build: `body`, then an APK that holds the screen's source."""
        folder = cache_dir(self.root)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "project-config.json").write_text(json.dumps({"commands": {
            "build": f"sh -c '{body}; mkdir -p {APK}; cat {SCREEN} > {APK}/app-debug.apk'"}}), encoding="utf-8")

    def seen(self) -> None:
        """An earlier base build of this repository wrote the stamp in the base checkout."""
        config = json.loads((cache_dir(self.root) / "project-config.json").read_text(encoding="utf-8"))
        self.assertEqual(base.build(self.root, config["commands"]["build"], config)["status"], "passed")
        self.assertEqual(build_writes.known(self.root), [STAMP])

    def approve(self) -> None:
        pass_gate(self.root)
        self.assertEqual(approve_review(self.root), 0)
        self.assertEqual(self.next(), "finish")

    def next(self) -> str:
        """`finish` while the gate and the review stand (this run has no device), `checks` when both are asked again."""
        return cli("next", "--target", str(self.root), "--dry-run")["next"]

    def stamp(self) -> str:
        return (self.root / STAMP).read_text(encoding="utf-8")

    def test_a_build_that_rewrites_a_tracked_file_keeps_the_gate_and_the_review(self) -> None:
        self.seen()
        self.approve()
        built = build_current(self.root)
        self.assertEqual(self.next(), "finish")
        self.assertIn(STAMP, built["note"])
        self.assertIn("fun empty()", Path(built["apk"]).read_text(encoding="utf-8"))  # the ticket's change, not the base
        self.assertEqual(self.stamp(), "const val BUILT_AT = 0\n")
        self.assertNotIn(STAMP, stage_plan(self.root)[0])
        self.assertTrue(build_current(self.root)["cached"])

    def test_the_previous_base_apk_is_not_reused_for_a_build_that_writes_none(self) -> None:
        self.seen()
        config = {"commands": {"build": "true"}}
        (cache_dir(self.root) / "project-config.json").write_text(json.dumps(config), encoding="utf-8")
        built = build_current(self.root)
        self.assertEqual(built["status"], "failed")
        self.assertIn("wrote no APK", built["reason"])
        self.assertNotIn("apk", built)

    def test_an_edit_of_that_same_file_during_the_build_asks_for_both_again(self) -> None:
        self.command(f"date +%s%N > {STAMP}; echo edited > {self.root / STAMP}")  # someone edits the ticket meanwhile
        self.seen()
        (self.root / STAMP).write_text("const val BUILT_AT = 0\n", encoding="utf-8")
        self.approve()
        self.assertIn("the ticket's files were edited during the build", build_current(self.root)["note"])
        self.assertEqual(self.next(), "checks")
        self.assertEqual(self.stamp(), "edited\n")
        self.assertIn(STAMP, stage_plan(self.root)[0])
        self.assertNotIn("cached", build_current(self.root))

    def test_the_first_build_seen_writing_a_file_asks_once_and_the_next_does_not(self) -> None:
        self.approve()
        first = build_current(self.root)
        self.assertEqual(self.next(), "checks")
        self.approve()
        reviewed = self.stamp()
        build_current(self.root)
        self.assertEqual(self.next(), "finish")
        self.assertIn(f"{STAMP}: written by the build or edited meanwhile, the kit cannot tell", first["note"])
        self.assertEqual(self.stamp(), reviewed)

    def test_an_edit_taken_for_a_build_that_writes_nothing_costs_one_build_apart(self) -> None:
        self.command("true")
        build_writes.learn(base.repository(self.root)["id"], [SCREEN], alone=False)
        self.assertNotIn("note", build_current(self.root))
        self.assertEqual(build_writes.known(self.root), [])

    def test_a_build_that_fails_in_the_base_checkout_runs_in_the_ticket(self) -> None:
        self.seen()
        self.command(f"test {self.root} = $(pwd) || exit 1")
        built = build_current(self.root)
        self.assertEqual(built["status"], "passed")
        self.assertIn("the build in the base checkout failed (exit 1", built["note"])

    def test_the_ticket_s_new_files_leave_the_base_checkout_with_the_next_base(self) -> None:
        self.seen()
        new = "app/src/main/java/com/example/New.kt"
        (self.root / new).write_text("class New\n", encoding="utf-8")
        build_current(self.root)
        repo = base.repository(self.root)
        self.assertTrue((base.checkout_path(repo["id"]) / new).is_file())
        base.prepare_checkout(self.root, repo, base.base_commit(self.root))
        self.assertFalse((base.checkout_path(repo["id"]) / new).exists())
        self.assertEqual(subprocess.run(["git", "-C", str(self.root), "status", "--porcelain", new],
                                        capture_output=True, text=True, check=True).stdout, f"?? {new}\n")

    def forced(self, path: str, before: str, after: str) -> dict:
        """The scenario of a patch that puts `after` in place of `before` in `path` (a new file with no `before`)."""
        old = (self.root / path).read_text(encoding="utf-8") if before else ""
        diff = difflib.unified_diff(old.splitlines(True), (old.replace(before, after, 1) if before else after).splitlines(True),
                                    f"a/{path}" if before else "/dev/null", f"b/{path}")
        patch = run_dir(self.root) / "forced.patch"
        patch.write_text("".join(diff), encoding="utf-8")
        return scenario.build(self.root, "forced-state", patch)

    def assert_the_ticket_never_had_the_patch(self, built: dict, before: str) -> None:
        self.assertEqual(built["status"], "built")
        self.assertEqual(scenario.tree_state(self.root), before)
        self.assertIsNone(scenario.applied(self.root))
        self.assertEqual(scenario.apk_for(self.root, "forced-state")["status"], "ok")
        self.assertEqual(self.next(), "finish")

    def test_a_forced_scenario_of_a_build_that_writes_a_new_value_every_time(self) -> None:
        self.seen()
        self.approve()
        before = scenario.tree_state(self.root)
        built = self.forced(SCREEN, "fun empty()", "fun forced()")
        self.assert_the_ticket_never_had_the_patch(built, before)
        self.assertIn("fun forced()", Path(built["apk"]).read_text(encoding="utf-8"))
        self.assertNotIn("fun forced()", Path(build_current(self.root)["apk"]).read_text(encoding="utf-8"))

    def test_a_forced_scenario_of_a_build_that_always_writes_the_same_value(self) -> None:
        self.command(f"echo 7 > {STAMP}")
        self.seen()
        self.approve()
        build_current(self.root)
        before = scenario.tree_state(self.root)
        self.assert_the_ticket_never_had_the_patch(self.forced(SCREEN, "fun empty()", "fun forced()"), before)

    def test_a_forced_scenario_next_to_the_line_the_build_writes(self) -> None:
        self.command(f"date +%s%N | cat - {STAMP} > stamp.tmp; mv stamp.tmp {STAMP}")
        self.seen()
        self.approve()
        before = scenario.tree_state(self.root)
        self.assert_the_ticket_never_had_the_patch(self.forced(STAMP, "BUILT_AT = 0\n", "BUILT_AT = 0\nval forced = 1\n"), before)
        self.assertNotIn("forced", self.stamp())

    def test_a_file_a_forced_scenario_creates_is_in_no_later_build(self) -> None:
        self.seen()
        new = "app/src/main/java/com/example/Forced.kt"
        self.assertEqual(self.forced(new, "", "class Forced\n")["status"], "built")
        checkout = base.checkout_path(base.repository(self.root)["id"])
        self.assertTrue((checkout / new).is_file())
        build_current(self.root)
        self.assertFalse((checkout / new).exists())
        self.assertFalse((self.root / new).exists())

    def test_a_forced_scenario_that_does_not_build_leaves_the_ticket_as_it_was(self) -> None:
        self.command(f"date +%s%N > {STAMP}; if grep -q forced {SCREEN}; then exit 3; fi")
        self.seen()
        self.approve()
        self.assertFalse((run_dir(self.root) / "device-build.apk").exists())
        before = scenario.tree_state(self.root)
        failed = self.forced(SCREEN, "fun empty()", "fun forced()")
        self.assertEqual(failed["status"], "failed")
        self.assertIn("exit 3", failed["reason"])
        self.assertEqual(scenario.tree_state(self.root), before)
        self.assertIsNone(scenario.applied(self.root))
        self.assertEqual(self.next(), "finish")


if __name__ == "__main__":
    unittest.main()

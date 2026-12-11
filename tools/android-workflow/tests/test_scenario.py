"""Forced scenarios: a patch only the device build carries, never left in the checkout or a commit."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
os.environ["ANDROID_WORKFLOW_NO_OPEN"] = "1"

import contextlib
import io
import json
import subprocess
import unittest
from pathlib import Path

from android_workflow import scenario
from android_workflow.cli import main, run
from android_workflow.paths import run_dir
from tests.test_workflow import AndroidProject, fake_gradle_project

SCREEN = "app/src/main/java/com/example/ProfileScreen.kt"


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args], check=True,
                   capture_output=True)


def cli(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = main(list(args))
    return code, out.getvalue()


class ScenarioTests(unittest.TestCase):
    def prepared(self, root: Path) -> None:
        fake_gradle_project(root, {})
        script = root / "build.sh"
        script.write_text("#!/bin/sh\nmkdir -p app/build/outputs/apk/debug\n"
                          f"cp {SCREEN} app/build/outputs/apk/debug/app-debug.apk\n", encoding="utf-8")
        script.chmod(0o755)
        (root / ".ai/android-workflow.json").write_text(json.dumps({"commands": {"build": str(script)}}),
                                                        encoding="utf-8")
        git(root, "init", "-q")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "base")
        run(root, {"id": "S-1", "title": "Change the profile title", "type": "chore", "surfaces": ["ui"]})
        screen = root / SCREEN
        screen.write_text(screen.read_text(encoding="utf-8") + "\n// the ticket's change\n", encoding="utf-8")

    def patch(self, root: Path, path: str = SCREEN) -> Path:
        """A unified diff of the working copy of `path` with one line forced, as the Device writes it."""
        import difflib

        original = (root / path).read_text(encoding="utf-8").splitlines(keepends=True)
        forced = [*original, "val forcedState = true\n"]
        patch = run_dir(root) / "forced.patch"
        patch.write_text("".join(difflib.unified_diff(original, forced, f"a/{path}", f"b/{path}")), encoding="utf-8")
        return patch

    def test_the_apk_carries_the_patch_and_the_checkout_is_restored(self) -> None:
        with AndroidProject() as root:
            self.prepared(root)
            before = scenario.tree_state(root)
            screen_before = (root / SCREEN).read_text(encoding="utf-8")
            result = scenario.build(root, "forced-state", self.patch(root))
            self.assertEqual(result["status"], "built")
            self.assertIn("val forcedState = true", Path(result["apk"]).read_text(encoding="utf-8"))
            self.assertEqual((root / SCREEN).read_text(encoding="utf-8"), screen_before)
            self.assertEqual(scenario.tree_state(root), before)
            self.assertIsNone(scenario.applied(root))
            self.assertEqual(scenario.apk_for(root, "forced-state")["status"], "ok")
            screen = root / SCREEN
            screen.write_text(screen.read_text(encoding="utf-8") + "// another edit\n", encoding="utf-8")
            self.assertEqual(scenario.apk_for(root, "forced-state")["status"], "stale")  # built for another source

    def test_a_patch_left_applied_blocks_every_commit_path_until_reverted(self) -> None:
        with AndroidProject() as root:
            self.prepared(root)
            before = scenario.tree_state(root)
            patch = self.patch(root)
            (run_dir(root) / scenario.APPLIED_FILE).write_text(
                json.dumps({"name": "forced-state", "patch": str(patch), "before": before}), encoding="utf-8")
            git(root, "apply", str(patch))  # the call died between apply and revert
            for args in (("next",), ("finish",), ("deliver",), ("gate",)):
                code, out = cli(*args, "--target", str(root))
                self.assertNotEqual(code, 0, args)
                self.assertIn("still applied", out, args)
            code, out = cli("device", "scenario", "--target", str(root), "--revert")
            self.assertEqual(code, 0, out)
            self.assertEqual(scenario.tree_state(root), before)
            self.assertIsNone(scenario.refusal(root))

    def test_a_patch_on_tests_or_one_that_does_not_apply_is_refused(self) -> None:
        with AndroidProject() as root:
            self.prepared(root)
            bad = run_dir(root) / "tests.patch"
            bad.write_text("--- a/app/src/test/java/X.kt\n+++ b/app/src/test/java/X.kt\n@@ -1 +1 @@\n-a\n+b\n",
                           encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "never touches tests"):
                scenario.build(root, "forced-state", bad)
            stale = run_dir(root) / "stale.patch"
            stale.write_text(f"--- a/{SCREEN}\n+++ b/{SCREEN}\n@@ -1 +1 @@\n-not in the file\n+x\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not apply"):
                scenario.build(root, "forced-state", stale)
            with self.assertRaisesRegex(ValueError, "--name"):
                scenario.build(root, "Bad Name", stale)
            self.assertIsNone(scenario.applied(root))

    def test_a_scenario_replay_needs_its_flows(self) -> None:
        with AndroidProject() as root:
            self.prepared(root)
            code, out = cli("device", "replay", "--target", str(root), "--scenario", "forced-state")
        self.assertNotEqual(code, 0)
        self.assertIn("--flow", out)


if __name__ == "__main__":
    unittest.main()

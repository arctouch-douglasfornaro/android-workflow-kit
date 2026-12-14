import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from android_workflow import gradle_cache  # noqa: E402


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


class SharedBuildCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.main, self.worktree = root / "main", root / "wt"
        self.main.mkdir()
        git(self.main, "init", "-q")
        (self.main / "settings.gradle").write_text("rootProject.name = 'x'\n")
        git(self.main, "add", ".")
        git(self.main, "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init")
        git(self.main, "worktree", "add", "-q", str(self.worktree), "HEAD")
        self.home = mock.patch.object(Path, "home", return_value=root / "home")
        self.home.start()

    def tearDown(self) -> None:
        self.home.stop()
        self.tmp.cleanup()

    def test_a_gradle_run_in_a_worktree_points_at_the_main_checkout(self) -> None:
        parts, env = gradle_cache.wrap(["./gradlew", "assembleDebug"], self.worktree)
        self.assertEqual(parts[:3], ["./gradlew", "--init-script", str(gradle_cache.init_script())])
        self.assertEqual(parts[3:], ["assembleDebug"])
        self.assertEqual(env[gradle_cache.ROOT_ENV], str(self.main))
        self.assertIn("settingsEvaluated", gradle_cache.init_script().read_text())

    def test_the_main_checkout_another_program_or_the_switch_leave_the_command_alone(self) -> None:
        self.assertEqual(gradle_cache.wrap(["./gradlew", "help"], self.main), (["./gradlew", "help"], None))
        self.assertEqual(gradle_cache.wrap(["adb", "install"], self.worktree), (["adb", "install"], None))
        with mock.patch.dict(os.environ, {gradle_cache.ENV: "0"}):
            self.assertEqual(gradle_cache.wrap(["./gradlew", "help"], self.worktree), (["./gradlew", "help"], None))


if __name__ == "__main__":
    unittest.main()


class KspSnapshotFaultTests(unittest.TestCase):
    """A stale KSP snapshot fails the build with no fault in the code: the checkout is marked and the build
    reruns once with `-Pksp.incremental=false`, the fix that worked by hand."""

    FAULT = "> Number of loaded files in snapshots differs. Reported changed files: [/x/output.bin]\n"

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_only_the_fault_marks_the_checkout_and_only_once(self) -> None:
        self.assertFalse(gradle_cache.note_ksp_fault(self.root, "e: Unresolved reference: foo\n"))
        self.assertTrue(gradle_cache.note_ksp_fault(self.root, self.FAULT))
        self.assertFalse(gradle_cache.note_ksp_fault(self.root, self.FAULT))  # already off: a real failure now
        parts, _ = gradle_cache.wrap(["./gradlew", "assembleDebug"], self.root)
        self.assertEqual(parts, ["./gradlew", "assembleDebug", gradle_cache.KSP_OFF])
        self.assertEqual(gradle_cache.wrap(["adb", "install"], self.root)[0], ["adb", "install"])

    def test_a_build_that_hits_the_fault_reruns_once_without_incremental_ksp(self) -> None:
        from android_workflow import base

        gradlew = self.root / "gradlew"
        gradlew.write_text("#!/bin/sh\ncase \"$*\" in *ksp.incremental=false*) echo BUILD OK; exit 0;; esac\n"
                           f"printf '{self.FAULT.strip()}\\n'; exit 1\n")
        gradlew.chmod(0o755)
        log = self.root / "build.log"
        self.assertEqual(base._run("./gradlew assembleDebug", self.root, log, 30), 0)
        text = log.read_text()
        self.assertIn("snapshots differs", text)  # the first attempt stays in the log
        self.assertIn("BUILD OK", text)

    def test_the_gate_retries_the_fault_as_gradle_infrastructure(self) -> None:
        from android_workflow import cli

        log = self.root / "gate.log"
        log.write_text("> Task :feature:kspDebugKotlin FAILED\n" + self.FAULT)
        step = {"command": "./gradlew :feature:check", "exit_code": 1, "outcome": "failed", "log": str(log)}
        self.assertIn("snapshots differs", cli.gradle_infra_failure([step]) or "")

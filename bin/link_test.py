"""link.sh and the launchers, run for real on a copy of the kit with a temporary HOME.

Run: python3 bin/link_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]


class KitCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # macOS temp folders sit behind a link (/var → /private/var); link.sh records real paths.
        self.home = Path(temporary.name).resolve() / "home"
        self.home.mkdir()
        self.ai = self.home / ".ai"

    def copy_kit(self, *parts: str) -> Path:
        kit = self.home.joinpath(*parts)
        shutil.copytree(KIT, kit, symlinks=True, ignore=shutil.ignore_patterns(".git", "evals", "tests", "__pycache__"))
        return kit

    def run_in_home(self, *command: object) -> subprocess.CompletedProcess:
        return subprocess.run([str(item) for item in command], text=True, capture_output=True, stdin=subprocess.DEVNULL,
                              env={**os.environ, "HOME": str(self.home)})

    def cli_usage(self, kit: Path) -> str:
        done = self.run_in_home(sys.executable, kit / "bin" / "android-workflow", "options", "--help")
        return done.stdout if done.returncode == 0 else f"exit {done.returncode}: {done.stderr}"


class LauncherTests(KitCopyTest):
    def test_the_cli_runs_from_any_folder_before_link_sh(self) -> None:
        self.assertIn("usage: android-workflow options", self.cli_usage(self.copy_kit("My Projects", "the kit")))

    def test_a_second_copy_runs_its_own_code(self) -> None:
        self.copy_kit(".ai")
        second = self.copy_kit("second")
        package = second / "tools" / "android-workflow" / "android_workflow"
        (package / "cli.py").write_text("print('second copy')\n", encoding="utf-8")
        self.assertEqual(self.cli_usage(second), "second copy\n")
        (package / "live_feed.py").write_text("def statusline_main():\n    print('second bar')\n", encoding="utf-8")
        self.assertEqual(self.run_in_home(sys.executable, second / "bin" / "aw-statusline").stdout, "second bar\n")


if __name__ == "__main__":
    unittest.main()

"""Today's base: every new branch of the day starts from one pinned commit (one base APK for all of them),
and the pin moves forward only when a ticket needs what was merged after it."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import daily_base, prebuild
from android_workflow.paths import run_dir
from test_live_team_emulator import start

ISOLATED = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=ISOLATED, check=False)
    if done.returncode:
        raise AssertionError(f"git {' '.join(args)}: {done.stderr}")
    return done.stdout.strip()


class DailyBaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.env = mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_STATE_HOME": str(root / "state"),
                                                daily_base.ENV: ""})
        self.env.start()
        self.origin, self.work, self.other = root / "origin.git", root / "work", root / "other"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        git(root, "init", "-q", "-b", "main", str(self.work))
        for key, value in (("user.email", "me@example.com"), ("user.name", "Me")):
            git(self.work, "config", key, value)
        self.commit(self.work, "features/list/src/main/kotlin/ListScreen.kt", "v1", "base")
        git(self.work, "remote", "add", "origin", str(self.origin))
        git(self.work, "push", "-q", "-u", "origin", "main")
        git(self.work, "remote", "set-head", "origin", "main")
        git(root, "clone", "-q", str(self.origin), str(self.other))
        for key, value in (("user.email", "you@example.com"), ("user.name", "You")):
            git(self.other, "config", key, value)

    def tearDown(self) -> None:
        self.env.stop()
        self.temp.cleanup()

    def commit(self, repo: Path, path: str, text: str, message: str) -> str:
        file = repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text + "\n", encoding="utf-8")
        git(repo, "add", path)
        git(repo, "commit", "-qm", message)
        return git(repo, "rev-parse", "HEAD")

    def merged_on_main(self, path: str, message: str) -> str:
        """Someone else's PR lands on main after the pin."""
        git(self.other, "pull", "-q")
        sha = self.commit(self.other, path, message, message)
        git(self.other, "push", "-q", "origin", "main")
        git(self.work, "fetch", "-q", "origin")
        return sha


class StartPointTests(DailyBaseCase):
    def test_the_second_ticket_of_the_day_starts_from_the_first_ones_base(self) -> None:
        first = daily_base.start_point(self.work, "origin/main", "ABC-1", today="2026-12-15")
        self.merged_on_main("features/other/Other.kt", "OTHER-9 unrelated change")
        second = daily_base.start_point(self.work, "origin/main", "ABC-2", today="2026-12-15")
        self.assertEqual(second["sha"], first["sha"])
        self.assertFalse(second["moved"])
        self.assertIn("today's base", second["reason"])

    def test_a_commit_naming_the_ticket_moves_the_pin_to_the_tip(self) -> None:
        first = daily_base.start_point(self.work, "origin/main", "ABC-1", today="2026-12-15")
        tip = self.merged_on_main("features/list/Part1.kt", "ABC-3 part 1: the data layer")
        third = daily_base.start_point(self.work, "origin/main", "ABC-3", today="2026-12-15")
        self.assertEqual(third["sha"], tip)
        self.assertTrue(third["moved"])
        self.assertIn("names ABC-3", third["reason"])
        self.assertEqual(daily_base.read_pin(self.work)["history"][-1]["sha"], first["sha"])
        # the pin moved for everyone: the next ticket of the day starts there too
        self.assertEqual(daily_base.start_point(self.work, "origin/main", "ABC-4", today="2026-12-15")["sha"], tip)

    def test_a_new_day_pins_the_tip(self) -> None:
        daily_base.start_point(self.work, "origin/main", "ABC-1", today="2026-12-15")
        tip = self.merged_on_main("features/other/Other.kt", "OTHER-9 change")
        found = daily_base.start_point(self.work, "origin/main", "ABC-2", today="2026-12-16")
        self.assertEqual((found["sha"], found["reason"]), (tip, "first new branch of the day"))

    def test_off_starts_from_the_tip_and_keeps_no_pin(self) -> None:
        with mock.patch.dict(os.environ, {daily_base.ENV: "0"}):
            found = daily_base.start_point(self.work, "origin/main", "ABC-1")
        self.assertEqual(found["sha"], git(self.work, "rev-parse", "origin/main"))
        self.assertEqual(daily_base.read_pin(self.work), {})


class CatchUpTests(DailyBaseCase):
    def ticket(self, plan: str) -> Path:
        git(self.work, "checkout", "-q", "-b", "me/ABC-5-x")
        start(self.work, "ABC-5")
        agent_dir = run_dir(self.work)
        (agent_dir / "plan.md").write_text(plan, encoding="utf-8")
        return agent_dir

    def test_a_planned_file_changed_on_main_moves_the_checkout_and_the_pin(self) -> None:
        daily_base.start_point(self.work, "origin/main", "ABC-5", today=daily_base._today())
        agent_dir = self.ticket("# Steps\n\n1. Edit `ListScreen.kt` to show the empty state.\n")
        tip = self.merged_on_main("features/list/src/main/kotlin/ListScreen.kt", "OTHER-2 list screen rewrite")
        with mock.patch("android_workflow.prebuild.start_prebuild", return_value={"status": "running"}) as build:
            result = daily_base.catch_up(self.work, agent_dir)
        self.assertEqual(result["status"], "moved")
        self.assertEqual(result["overlap"], ["features/list/src/main/kotlin/ListScreen.kt"])
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), tip)
        self.assertEqual(daily_base.read_pin(self.work)["sha"], tip)
        build.assert_called_once()
        self.assertIn("base moved", (agent_dir / "stage-log.md").read_text(encoding="utf-8"))
        self.assertIsNone(daily_base.catch_up(self.work, agent_dir))  # once per run

    def test_a_plan_that_names_nothing_changed_stays_on_todays_base(self) -> None:
        agent_dir = self.ticket("# Steps\n\n1. Edit `ListScreen.kt`.\n")
        self.merged_on_main("features/other/Other.kt", "OTHER-3 elsewhere")
        before = git(self.work, "rev-parse", "HEAD")
        result = daily_base.catch_up(self.work, agent_dir)
        self.assertEqual((result["status"], result["overlap"]), ("skipped", []))
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), before)

    def test_refresh_refuses_a_branch_with_commits_of_its_own(self) -> None:
        self.ticket("plan")
        self.commit(self.work, "features/list/Mine.kt", "mine", "ABC-5 mine")
        self.merged_on_main("features/other/Other.kt", "OTHER-4 elsewhere")
        result = daily_base.refresh(self.work, "asked")
        self.assertEqual(result["status"], "refused")
        self.assertIn("CLI pr sync", result["reason"])


class StalePrebuildTests(unittest.TestCase):
    def test_a_prebuild_of_another_base_commit_is_not_the_current_one(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)
            with mock.patch.object(prebuild, "read_record", return_value={"status": "passed", "sha": "old"}), \
                    mock.patch("android_workflow.base.base_commit", return_value="new"):
                found = prebuild.current_status(target)
        self.assertEqual(found, {"status": "not_started", "stale_sha": "old", "sha": "new"})


if __name__ == "__main__":
    unittest.main()

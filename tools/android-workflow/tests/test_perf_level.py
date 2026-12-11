"""Performance level: the CLI decides how much a ticket measures (0, 1, 2 or nothing), the Planner can
change it with a reason, a spent budget drops it by one, and a run from before levels keeps the old rule."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from android_workflow import perf, perf_level
from android_workflow.cli import main, read_json
from android_workflow.flows import _compose_checks, _perf_ticket
from android_workflow.paths import run_dir
from test_live_team_emulator import GitProject

COMPOSE = "package com.example\nimport androidx.compose.runtime.Composable\n@Composable fun ProfileScreen() {}\n"


def start(root: Path, title: str, *extra: str) -> None:
    with contextlib.redirect_stdout(io.StringIO()):
        main(["start", "--target", str(root), "--id", "K-1", "--title", title, *extra])


def spec_perf(root: Path) -> dict:
    return read_json(run_dir(root) / "ticket-spec.json").get("perf") or {}


class ComputeTests(unittest.TestCase):
    def test_each_level_from_ticket_text_and_code(self) -> None:
        cases = [
            # (ticket text, diff lines, plan.md, touched files) → level
            ("Measure cold start with a Macrobenchmark", "", "", "", 2),
            ("Startup time regressed: report the startup time numbers", "", "", "", 2),
            ("Scrolling the feed drops below 60 fps", "", "", "", 2),
            ("The notes list janks when scrolling", "", "", "", 1),
            ("Opening the settings screen is slow", "", "", COMPOSE, 1),
            ("Refactor the row model", "LazyColumn { items(rows) { Row(it) } }", "", COMPOSE, 1),
            ("Show the cover", "AsyncImage(model = url, contentDescription = null)", "", COMPOSE, 1),
            ("Fade the banner in", "val alpha by animateFloatAsState(if (shown) 1f else 0f)", "", COMPOSE, 1),
            ("Swipe between onboarding pages", "", "1. Wrap the steps in a HorizontalPager", "", 1),
            # Generic UI, navigation or interaction alone: 0 when Compose is touched, else nothing.
            ("Show an empty state on the profile screen", "Text(\"Nothing yet\")", "", COMPOSE, 0),
            ("Tapping Save navigates back to the list", "onSave = { navController.popBackStack() }", "", COMPOSE, 0),
            ("Add a confirmation dialog", "", "", COMPOSE, 0),
            ("Rename the button label", "<string name=\"save\">Save</string>", "", "<resources/>", None),
            ("Rename a repository method", "fun load() = 1", "", "class Repo", None),
            ("Send the purchase analytics event", "", "", "", None),
        ]
        for text, diff, plan, touched, expected in cases:
            level, reason = perf_level.compute(text, diff, plan, touched)
            self.assertEqual(level, expected, (text, reason))
            self.assertTrue(reason)

    def test_the_planners_frame_metrics_in_the_ac_never_make_level_two(self) -> None:
        ac = "Typing a query does not make frame p90 or janky frames worse than on the base build"
        level, _ = perf_level.compute("The list janks while typing | " + ac, asked="The list janks while typing")
        self.assertEqual(level, 1)

    def test_a_lazy_list_in_a_touched_file_but_outside_the_diff_is_not_level_one(self) -> None:
        screen = COMPOSE + "@Composable fun Rows() { LazyColumn {} }\n"
        self.assertEqual(perf_level.compute("Change the header text", "Text(\"Hi\")", "", screen)[0], 0)

    def test_level_two_is_capped_until_a_preflight_exists(self) -> None:
        perf = perf_level.resolve({"computed": {"level": 2, "reason": "the ticket names Macrobenchmark"}})
        self.assertEqual(perf["level"], 1)
        self.assertIn("no preflight yet", perf["reason"])
        self.assertIn("no preflight yet", perf["cap"])

    def test_budget_per_level_from_config(self) -> None:
        self.assertEqual(perf_level.budget_seconds({}, 1), 10 * 60)
        self.assertEqual(perf_level.budget_seconds({"perf": {"budget_minutes": [1, 2, 3]}}, 2), 180)
        self.assertIsNone(perf_level.budget_seconds({"perf": {"budget_minutes": [5, 0, 5]}}, 1))  # 0 = no limit
        self.assertEqual(perf_level.budget_seconds({"perf": {"budget_minutes": 4}}, 0), 240)


class RunTests(unittest.TestCase):
    def test_an_ordinary_ui_ticket_gets_level_zero_and_no_device_measuring(self) -> None:
        with GitProject() as root:
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text(COMPOSE, encoding="utf-8")
            start(root, "Show an empty state on ProfileScreen", "--surfaces", "ui", "--type", "feature")
            perf = spec_perf(root)
            picked = read_json(run_dir(root) / "skills.json")
            measures = _perf_ticket(run_dir(root))
            checks = _compose_checks(run_dir(root))
        self.assertEqual(perf["level"], 0)
        self.assertNotIn("read", picked["perf"])
        self.assertFalse(measures)
        self.assertTrue(checks)  # stability and one traced replay per flow

    def test_a_diff_with_a_lazy_list_gets_level_one_and_agents_get_the_instructions(self) -> None:
        with GitProject() as root:
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text(COMPOSE, encoding="utf-8")
            git_commit(root)
            start(root, "Show the profile's posts", "--surfaces", "ui", "--type", "feature")
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text(
                COMPOSE + "@Composable fun Posts() { LazyColumn {} }\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                main(["log", "--target", str(root), "--stage", "Implementer", "--status", "started"])
            perf = spec_perf(root)
            picked = read_json(run_dir(root) / "skills.json")
            measures = _perf_ticket(run_dir(root))
        self.assertEqual(perf["level"], 1)
        self.assertIn("LazyColumn", perf["reason"])
        self.assertEqual(picked["perf"]["level"], 1)
        self.assertTrue(Path(picked["perf"]["read"]).is_file())
        self.assertTrue(measures)

    def test_a_ticket_with_no_compose_and_no_ui_signal_costs_nothing(self) -> None:
        with GitProject() as root:
            start(root, "Rename a repository method", "--surfaces", "domain", "--type", "chore")
            perf = spec_perf(root)
            picked = read_json(run_dir(root) / "skills.json")
            measures = _perf_ticket(run_dir(root))
            checks = _compose_checks(run_dir(root))
            stability = perf_module_stability(root)
        self.assertIsNone(perf["level"])
        self.assertNotIn("perf", picked)
        self.assertFalse(measures or checks)
        self.assertEqual(stability["status"], "skipped")

    def test_update_spec_answers_the_level_its_surfaces_settle(self) -> None:
        with GitProject() as root:
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text(COMPOSE, encoding="utf-8")
            start(root, "Show when the profile was edited", "--type", "feature")
            before = spec_perf(root)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                main(["update-spec", "--target", str(root), "--surfaces", "ui", "--acceptance",
                      "Scrolling the profile stays as smooth as on the base build"])
            answer = json.loads(out.getvalue())
        self.assertEqual(before["level"], 0)  # only the likely files' @Composable so far
        self.assertEqual(answer["perf"]["level"], 1)
        self.assertTrue(answer["perf"]["read"].endswith("performance.md"))

    def test_a_compose_change_alone_is_level_zero_with_no_instructions(self) -> None:
        with GitProject() as root:
            start(root, "Extract a helper", "--surfaces", "domain", "--type", "chore")
            (root / "app/src/main/java/com/example/Old.kt").write_text(COMPOSE.replace("ProfileScreen", "Helper"),
                                                                        encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                main(["log", "--target", str(root), "--stage", "Implementer", "--status", "started"])
            perf = spec_perf(root)
            picked = read_json(run_dir(root) / "skills.json")
            measures = _perf_ticket(run_dir(root))
        self.assertEqual(perf["level"], 0)
        self.assertEqual(picked["perf"], {"level": 0, "reason": perf["reason"]})
        self.assertFalse(measures)

    def test_the_planner_raises_or_lowers_the_level_with_a_reason_and_refreshes_keep_it(self) -> None:
        with GitProject() as root:
            start(root, "Rename a repository method", "--surfaces", "domain", "--type", "chore")
            with contextlib.redirect_stdout(io.StringIO()):
                refused = main(["update-spec", "--target", str(root), "--perf-level", "1"])
                main(["update-spec", "--target", str(root), "--perf-level", "2", "--perf-reason",
                      "the ticket's linked doc asks for startup numbers"])
            raised = spec_perf(root)
            with contextlib.redirect_stdout(io.StringIO()):
                main(["update-spec", "--target", str(root), "--surfaces", "ui"])  # a refresh keeps the override
            kept = spec_perf(root)
            with contextlib.redirect_stdout(io.StringIO()):
                main(["update-spec", "--target", str(root), "--perf-level", "none", "--perf-reason",
                      "a copy change: nothing to measure"])
            lowered = spec_perf(root)
            measures = _perf_ticket(run_dir(root))
        self.assertNotEqual(refused, 0)
        self.assertEqual(raised["level"], 1)  # 2 asked, capped: no preflight yet
        self.assertIn("set by the Planner", raised["reason"])
        self.assertIn("no preflight yet", raised["reason"])
        self.assertEqual(kept["override"]["level"], 2)
        self.assertEqual(kept["level"], 1)
        self.assertIsNone(lowered["level"])
        self.assertFalse(measures)

    def test_a_spent_budget_drops_the_level_once_with_the_reason_for_the_pr(self) -> None:
        with GitProject() as root:
            start(root, "The profile janks when it opens", "--surfaces", "ui", "--type", "feature")
            agent = run_dir(root)
            config = {"perf": {"budget_minutes": [1, 1, 1]}}
            self.assertIsNone(perf_level.over_budget(agent, config))
            perf_level.spend(agent, 61)
            why = perf_level.over_budget(agent, config)
            perf_level.drop(agent, why)
            dropped = spec_perf(root)
            measures = _perf_ticket(agent)
            report = perf.report(agent)
            text = (agent / perf.REPORT_FILE).read_text(encoding="utf-8")
            perf_level.drop(agent, "again")
            floor = spec_perf(root)
        self.assertIn("budget", why)
        self.assertEqual(dropped["level"], 0)
        self.assertEqual(dropped["drops"][0]["from"], 1)
        self.assertIn("dropped 1 → 0", dropped["reason"])
        self.assertFalse(measures)
        self.assertEqual(report["status"], "none")
        self.assertIn("Performance level 0", text)
        self.assertIn("budget", text)
        self.assertEqual(len(floor["drops"]), 1)  # never below 0

    def test_the_pr_line_ends_with_one_period_when_the_reason_has_its_own(self) -> None:
        import json as _json
        import tempfile as _tempfile

        from android_workflow import perf_level as _pl

        with _tempfile.TemporaryDirectory() as tmp:
            agent = Path(tmp)
            (agent / "ticket-spec.json").write_text(_json.dumps({"perf": {"level": 0, "reason": "set by the Planner: no budget."}}))
            self.assertEqual(_pl.line(agent), "Performance level 0: set by the Planner: no budget.")

    def test_only_a_measuring_level_asks_for_a_gpu_device(self) -> None:
        from android_workflow.emulator import run_need

        with tempfile.TemporaryDirectory() as folder:
            agent = Path(folder)
            for computed, expected in ((0, None), (None, None), (1, {"perf": True}), (2, {"perf": True})):
                perf = perf_level.resolve({"computed": {"level": computed, "reason": "x"}})
                (agent / "ticket-spec.json").write_text(json.dumps({"perf": perf}), encoding="utf-8")
                self.assertEqual(run_need(agent), expected, computed)

    def test_a_run_from_before_levels_keeps_the_skill_rule(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            agent = Path(folder)
            (agent / "ticket-spec.json").write_text(json.dumps({"type": "feature"}), encoding="utf-8")
            (agent / "skills.json").write_text(json.dumps({"implementer": [
                {"name": "compose-performance", "topics": ["compose-performance"]}]}), encoding="utf-8")
            with_skill = perf_level.current(agent)
            measures = _perf_ticket(agent)
            (agent / "skills.json").write_text(json.dumps({"implementer": [
                {"name": "compose-android", "topics": ["compose"]}]}), encoding="utf-8")
            without = _perf_ticket(agent)
            budget = perf_level.over_budget(agent, {"perf": {"budget_minutes": [0.001, 0.001, 0.001]}})
        self.assertTrue(with_skill["legacy"])
        self.assertEqual(with_skill["level"], 1)
        self.assertTrue(measures)
        self.assertFalse(without)
        self.assertIsNone(budget)  # an older run is never cut short by a budget it never had


def git_commit(root: Path) -> None:
    import subprocess

    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "screen"],
                   check=True, capture_output=True)


def perf_module_stability(root: Path) -> dict:
    return perf.stability(root)


if __name__ == "__main__":
    unittest.main()

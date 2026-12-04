"""Performance ticket checks: Compose recompositions from an atrace, stability from the compiler reports."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import json
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from android_workflow import perf

TRACE = """\
# tracer: nop
          <...>-3552  ( 3552) [001] ...1  100.000000: tracing_mark_write: B|3552|Choreographer#doFrame
          <...>-3552  ( 3552) [001] ...1  100.001000: tracing_mark_write: B|3552|Recomposer:recompose
          <...>-3552  ( 3552) [001] ...1  100.002000: tracing_mark_write: B|3552|Compose:recompose
          <...>-3552  ( 3552) [001] ...1  100.007000: tracing_mark_write: E|3552
          <...>-3552  ( 3552) [001] ...1  100.007500: tracing_mark_write: B|3552|Compose:applyChanges
          <...>-3552  ( 3552) [001] ...1  100.008500: tracing_mark_write: E|3552
          <...>-3552  ( 3552) [001] ...1  100.009000: tracing_mark_write: E|3552
          <...>-3552  ( 3552) [001] ...1  100.010000: tracing_mark_write: E|3552
    RenderThread-3570 ( 3552) [002] ...1  100.003000: tracing_mark_write: B|3552|DrawFrame
 notes.app.debug-3552  ( 3552) [001] ...1  100.020000: tracing_mark_write: B|3552|Compose:recompose
    RenderThread-3570 ( 3552) [002] ...1  100.021000: tracing_mark_write: E
 notes.app.debug-3552  ( 3552) [001] ...1  100.023000: tracing_mark_write: E|3552
"""

CLASSES = """\
unstable class com.x.NotesListState {
  stable val query: String
  unstable val notes: List<Note>
  <runtime stability> = Unstable
}
stable class com.x.Note {
  stable val id: String
  <runtime stability> = Stable
}
"""

COMPOSABLES = """\
restartable skippable scheme("[androidx.compose.ui.UiComposable]") fun com.x.NotesListScreen(
  unstable state: NotesListState
  stable onQueryChange: Function1<String, Unit>
)
restartable skippable scheme("[androidx.compose.ui.UiComposable]") fun com.x.NoteRow(
  stable note: Note
  stable modifier: Modifier? = @static Companion
)
"""


class TraceTests(unittest.TestCase):
    def test_sections_are_paired_per_thread_and_summed(self) -> None:
        stats = perf.compose_stats(TRACE)
        self.assertEqual(stats["recompositions"], 2)
        self.assertAlmostEqual(stats["recompose_ms"], 8.0, places=1)  # 5 ms + 3 ms, the other thread's E ignored
        self.assertAlmostEqual(stats["apply_ms"], 1.0, places=1)
        self.assertEqual(stats["recomposer_passes"], 1)
        self.assertNotIn("Choreographer#doFrame", stats["sections"])  # only Compose's own sections
        self.assertFalse(stats["per_composable"])

    def test_atrace_z_output_is_decoded(self) -> None:
        raw = b"capturing trace... done\nTRACE:\n" + zlib.compress(TRACE.encode())
        self.assertEqual(perf.decode_trace(raw), TRACE)
        self.assertEqual(perf.decode_trace(TRACE.encode()), TRACE)

    def test_base_vs_new_build(self) -> None:
        before = {"recompositions": 40, "recompose_ms": 200.0, "apply_ms": 20.0, "recomposer_passes": 50}
        after = {"recompositions": 10, "recompose_ms": 50.0, "apply_ms": 20.0, "recomposer_passes": 12}
        result = perf.compare(before, after)
        self.assertEqual(result["recompositions"], {"before": 40, "after": 10, "change_percent": -75.0})
        self.assertEqual(result["apply_ms"]["change_percent"], 0.0)
        self.assertIsNone(perf.compare(None, after))

    def test_trace_stop_writes_the_trace_and_its_numbers(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="aw-trace-"))
        calls = []

        def run(command, **_):
            calls.append(command[4:])
            out = b"TRACE:\n" + zlib.compress(TRACE.encode()) if "-z" in command else b""
            return mock.Mock(returncode=0, stdout=out)

        with mock.patch("subprocess.run", side_effect=run):
            tracer = perf.ComposeTrace("emulator-5554", "com.notes.app.debug", adb="adb")
            self.assertTrue(tracer.start())
            stats = tracer.stop(folder)
        self.assertEqual(calls[1], ["atrace", "--async_start", "-b", "32768", "-a", "com.notes.app.debug", "view", "gfx", "am"])
        self.assertEqual(stats["recompositions"], 2)
        self.assertEqual(perf.read_compose(folder)["recompositions"], 2)
        self.assertTrue((folder / perf.TRACE_FILE).is_file())


class StabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="aw-stab-"))

    def reports(self, name: str, classes: str, composables: str, metrics: dict) -> Path:
        folder = self.dir / name / "feature_notes"
        (folder / "debug").mkdir(parents=True)
        (folder / "notes_debug-classes.txt").write_text(classes, encoding="utf-8")
        (folder / "notes_debug-composables.txt").write_text(composables, encoding="utf-8")
        (folder / "debug" / "notes_debug-module.json").write_text(json.dumps(metrics), encoding="utf-8")
        return self.dir / name

    def test_parse(self) -> None:
        self.assertEqual(perf.parse_classes(CLASSES), {"com.x.NotesListState": "unstable", "com.x.Note": "stable"})
        funs = perf.parse_composables(COMPOSABLES)
        self.assertEqual(funs["com.x.NotesListScreen"]["params"], {"state": "unstable", "onQueryChange": "stable"})
        self.assertTrue(funs["com.x.NoteRow"]["skippable"])
        self.assertEqual(funs["com.x.NoteRow"]["params"]["modifier"], "stable")

    def test_diff_names_what_got_worse(self) -> None:
        base = perf.read_reports(self.reports("base", CLASSES, COMPOSABLES,
                                              {"skippableComposables": 2, "featureFlags": {"StrongSkipping": True}}))
        worse_classes = CLASSES.replace("stable class com.x.Note {", "unstable class com.x.Note {")
        worse_funs = COMPOSABLES.replace("restartable skippable scheme(\"[androidx.compose.ui.UiComposable]\") fun com.x.NoteRow(",
                                         "restartable scheme(\"[androidx.compose.ui.UiComposable]\") fun com.x.NoteRow(") \
            .replace("  stable note: Note", "  unstable note: Note")
        head = perf.read_reports(self.reports("head", worse_classes, worse_funs,
                                              {"skippableComposables": 1, "featureFlags": {"StrongSkipping": True}}))
        result = perf.diff_reports(base, head)
        kinds = sorted((c["kind"], c["name"]) for c in result["changes"])
        self.assertEqual(kinds, [("class_unstable", "com.x.Note"), ("not_skippable", "com.x.NoteRow"),
                                 ("param_unstable", "com.x.NoteRow")])
        self.assertEqual(result["metrics"]["feature_notes"]["skippableComposables"], {"before": 2, "after": 1})
        self.assertTrue(result["strong_skipping"])
        same = perf.diff_reports(base, base)
        self.assertEqual((same["changes"], same["metrics"]), ([], {}))

    def test_locate_points_at_the_declaration(self) -> None:
        source = self.dir / "feature/notes/src/main/kotlin/Row.kt"
        source.parent.mkdir(parents=True)
        source.write_text("package x\n\n@Composable\nfun NoteRow(note: Note) {}\n\ndata class Note(val id: String)\n",
                          encoding="utf-8")
        changes = [{"kind": "not_skippable", "name": "com.x.NoteRow"}, {"kind": "class_unstable", "name": "com.x.Note"}]
        perf.locate(self.dir, changes, ["feature/notes/src/main/kotlin/Row.kt"])
        self.assertEqual([c["location"] for c in changes],
                         ["feature/notes/src/main/kotlin/Row.kt:4", "feature/notes/src/main/kotlin/Row.kt:6"])

    def test_variant_from_the_install_command(self) -> None:
        self.assertEqual(perf._variant({"commands": {"install": "./gradlew :app:installDevDebug"}}), "DevDebug")
        self.assertEqual(perf._variant({}), "Debug")

    def test_skipped_outside_a_performance_ticket(self) -> None:
        with mock.patch("android_workflow.paths.run_dir", return_value=self.dir), \
                mock.patch("android_workflow.flows._perf_ticket", return_value=False):
            result = perf.stability(self.dir)
        self.assertEqual(result["status"], "skipped")
        self.assertFalse((self.dir / perf.STABILITY_FILE).exists())


DATA = Path(__file__).resolve().parent / "data"


class ChangedModulesTests(unittest.TestCase):
    def test_absolute_recorded_paths_become_gradle_paths_and_test_modules_are_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for module, build in (("features/list", 'plugins { id("com.android.library") }\n'),
                                  ("baselineprofile", 'plugins { id("com.android.test") }\n')):
                (root / module / "src/main/kotlin").mkdir(parents=True)
                (root / module / "build.gradle.kts").write_text(build, encoding="utf-8")
            recorded = [str(root / "features/list/src/main/kotlin/ListScreen.kt"),
                        str(root / "baselineprofile/src/main/kotlin/ListBenchmark.kt")]
            with mock.patch("android_workflow.cli.fingerprint_paths", return_value=recorded), \
                    mock.patch("android_workflow.perf.subprocess.run") as run:
                run.return_value.stdout = "features/list/src/main/kotlin/ListScreen.kt\n"
                modules, _ = perf.changed_modules(root, "base")
        self.assertEqual(modules, [":features:list"])


class MeasureTests(unittest.TestCase):
    def test_framestats_splits_ui_and_render_thread_and_skips_flagged_frames(self) -> None:
        stats = perf.framestats((DATA / "framestats.txt").read_text())
        self.assertEqual(stats["frames"], 3)  # 5 rows, 2 with Flags 1 (first draw)
        self.assertEqual(stats["janky"], 1)  # one frame took 322 ms from its intended vsync
        self.assertGreater(stats["p99_ms"], stats["p50_ms"])
        self.assertGreater(stats["ui_thread_ms"], 0)
        self.assertGreater(stats["render_thread_ms"], 0)
        self.assertIsNone(perf.framestats("no frames"))

    def test_memory_from_any_meminfo_shape(self) -> None:
        self.assertEqual(perf.memory_pss_kb("App Summary\n               TOTAL:    57081      TOTAL SWAP (KB):        0\n"), 57081)
        self.assertEqual(perf.memory_pss_kb("           TOTAL PSS:    61234            TOTAL RSS:   90000\n"), 61234)
        self.assertIsNone(perf.memory_pss_kb("nothing"))

    def test_activity_launches_from_async_slices(self) -> None:
        text = ("    Binder:387_4-640   (  387) [003] .... 107563.249712: tracing_mark_write: S|387|launching: com.notes.app.debug|0\n"
                "           <...>-437   (  387) [000] .... 107563.585927: tracing_mark_write: F|387|launching: com.notes.app.debug|0\n")
        self.assertEqual(perf.launches(text), [{"name": "com.notes.app.debug", "ms": 336.2}])

    def test_screen_open_is_create_to_first_frame_and_skips_the_flows_own_launch(self) -> None:
        def mark(t: str, kind: str, name: str = "") -> str:
            return f" notes.app.debug-18764 (18764) [003] ...1  {t}: tracing_mark_write: {kind}|18764|{name}\n" if kind == "B" \
                else f" notes.app.debug-18764 (18764) [003] ...1  {t}: tracing_mark_write: E|18764\n"
        launch = (mark("10.000000", "B", "activityStart") + mark("10.050000", "E") + mark("10.060000", "B", "activityResume")
                  + mark("10.070000", "E") + mark("10.100000", "B", "Choreographer#doFrame") + mark("10.300000", "E"))
        detail = (mark("20.000000", "B", "activityStart") + mark("20.020000", "E") + mark("20.030000", "B", "activityResume")
                  + mark("20.040000", "E") + mark("20.050000", "B", "Choreographer#doFrame") + mark("20.120000", "E"))
        self.assertEqual(perf.screen_opens(launch + detail), [300.0, 120.0])
        metrics = perf.run_metrics(None, launch + detail, None, None)
        self.assertEqual((metrics["screen_open_ms"], metrics["screens_opened"]), (120.0, 1))
        self.assertNotIn("screen_open_ms", perf.run_metrics(None, launch, None, None))

    def test_aggregate_takes_the_median(self) -> None:
        runs = [{"recompositions": 10, "frame_p90_ms": 20.0}, {"recompositions": 12}, {"recompositions": 30, "frame_p90_ms": 40.0}]
        result = perf.aggregate(runs)
        self.assertEqual(result["recompositions"], {"median": 12, "min": 10, "max": 30, "runs": 3})
        self.assertEqual(result["frame_p90_ms"]["median"], 30.0)

    def test_run_metrics_flattens_one_run(self) -> None:
        metrics = perf.run_metrics({"recompositions": 3, "recompose_ms": 4.0}, "", (DATA / "framestats.txt").read_text(),
                                   "       TOTAL:    50000\n")
        self.assertEqual((metrics["recompositions"], metrics["memory_pss_kb"], metrics["frame_frames"]), (3, 50000, 3))

    def test_cold_starts(self) -> None:
        outputs = iter(["com.notes.app.debug/com.notes.app.MainActivity\n", "TotalTime: 300\n", "", "TotalTime: 200\n", "",
                        "TotalTime: 250\n", ""])

        def run(command, **_):
            return mock.Mock(returncode=0, stdout=next(outputs))

        with mock.patch("subprocess.run", side_effect=run):
            result = perf.cold_starts("emulator-5554", "com.notes.app.debug", 3, adb="adb")
        self.assertEqual(result["component"], "com.notes.app.debug/com.notes.app.MainActivity")
        self.assertEqual(result["cold_start_ms"]["median"], 250.0)


class ComparisonTests(unittest.TestCase):
    def test_replay_writes_base_vs_new_once_both_phases_traced(self) -> None:
        from android_workflow import replay

        agent_dir = Path(tempfile.mkdtemp(prefix="aw-cmp-"))
        compose = {"recompositions": 20, "recompose_ms": 100.0, "apply_ms": 10.0, "recomposer_passes": 25}
        (agent_dir / "replay.json").write_text(json.dumps({"flows": [{"flow": "scroll.sh", "compose": compose}]}))
        self.assertIsNone(replay._compose_comparison(agent_dir))  # no base yet
        base = {**compose, "recompositions": 80}
        (agent_dir / "replay-before.json").write_text(json.dumps({"flows": [{"flow": "scroll.sh", "compose": base}]}))
        found = replay._compose_comparison(agent_dir)
        self.assertEqual(found["scroll.sh"]["recompositions"]["change_percent"], -75.0)
        self.assertIn("perf_vs_before", json.loads((agent_dir / "replay.json").read_text()))

    def test_measured_medians_win_over_the_evidence_run_and_cold_start_compares(self) -> None:
        from android_workflow import replay

        agent_dir = Path(tempfile.mkdtemp(prefix="aw-cmp-"))
        def item(median: float, start: float) -> dict:
            return {"flows": [{"flow": "scroll.yaml", "compose": {"recompositions": 999},
                               "perf": {"runs": 5, "metrics": {"recompositions": {"median": median, "min": 1, "max": 2, "runs": 5}}}}],
                    "cold_start": {"component": "x/y", "cold_start_ms": {"median": start, "min": 1, "max": 2, "runs": 5}}}
        (agent_dir / "replay-before.json").write_text(json.dumps(item(40, 400)))
        (agent_dir / "replay.json").write_text(json.dumps(item(10, 300)))
        found = replay._compose_comparison(agent_dir)
        self.assertEqual(found["scroll.yaml"]["recompositions"], {"before": 40, "after": 10, "change_percent": -75.0,
                                                                  "before_range": [1, 2], "after_range": [1, 2]})
        self.assertEqual(found["_cold_start"]["cold_start_ms"]["change_percent"], -25.0)

    def test_a_failed_or_other_device_base_never_feeds_the_comparison(self) -> None:
        from android_workflow import replay

        agent_dir = Path(tempfile.mkdtemp(prefix="aw-cmp-"))
        def run(serial: str, numbers: dict, statuses: dict) -> dict:
            metric = lambda value: {"median": value, "min": value, "max": value, "runs": 5}
            return {"serial": serial,
                    "flows": [{"flow": name, "status": status, "serial": serial,
                               "perf": {"runs": 5, "metrics": {"recompositions": metric(numbers[name])}}}
                              for name, status in statuses.items()],
                    "cold_start": {"cold_start_ms": metric(numbers["start"])}}
        after = run("emulator-5554", {"open.yaml": 50, "scroll.yaml": 50, "list.yaml": 50, "start": 300},
                    {"open.yaml": "passed", "scroll.yaml": "passed", "list.yaml": "passed"})
        before = run("emulator-5554", {"open.yaml": 10, "scroll.yaml": 10, "list.yaml": 10, "start": 100},
                     {"open.yaml": "passed", "scroll.yaml": "failed", "list.yaml": "passed"})
        before["flows"][2]["serial"] = "emulator-5556"  # kept from an earlier base replay on another device
        (agent_dir / "replay-before.json").write_text(json.dumps(before))
        (agent_dir / "replay.json").write_text(json.dumps(after))
        found = replay._compose_comparison(agent_dir)
        self.assertEqual(set(found), {"open.yaml", "_cold_start"})
        written = json.loads((agent_dir / "replay.json").read_text())
        self.assertEqual(written["perf_no_base"], {"scroll.yaml": "base flow failed",
                                                   "list.yaml": "base from another device"})

    def test_a_base_replay_on_another_device_has_no_base_at_all(self) -> None:
        before = {"serial": "tablet-1", "flows": [{"flow": "open.yaml", "status": "passed"}], "cold_start": {"x": {}}}
        after = {"serial": "phone-1", "flows": [{"flow": "open.yaml", "status": "passed"}], "cold_start": {"x": {}}}
        self.assertEqual(perf.base_problems(before, after), {"open.yaml": "base from another device",
                                                              "_cold_start": "base from another device"})
        self.assertEqual(perf.base_problems({**before, "serial": "phone-1"}, after), {})


if __name__ == "__main__":
    unittest.main()


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="aw-report-")) / "run"
        self.dir.mkdir()

    def write(self, comparison: dict, measured: bool = True) -> None:
        flows = [{"flow": "scroll.yaml", "perf": {"runs": 5, "metrics": {"recompositions": {"median": 40}}}}] if measured else []
        (self.dir / "replay.json").write_text(json.dumps({"flows": flows, "perf_vs_before": comparison,
                                                           "perf_device": {"serial": "emulator-5554", "kind": "emulator"}}))

    def test_a_regression_needs_the_limit_and_separate_ranges(self) -> None:
        limits = perf.thresholds({})
        clear = {"scroll.yaml": {"recompositions": {"before": 10, "after": 40, "change_percent": 300.0,
                                                    "before_range": [9, 11], "after_range": [38, 41]}}}
        self.assertEqual([r["metric"] for r in perf.regressions(clear, limits)], ["recompositions"])
        noisy = {"scroll.yaml": {"recompositions": {**clear["scroll.yaml"]["recompositions"], "before_range": [9, 45]}}}
        self.assertEqual(perf.regressions(noisy, limits), [])
        small = {"scroll.yaml": {"recompositions": {"before": 10, "after": 14, "change_percent": 40.0}}}  # under +5
        self.assertEqual(perf.regressions(small, limits), [])
        janky = {"_cold_start": {"cold_start_ms": {"before": 500, "after": 700, "change_percent": 40.0}}}
        self.assertEqual(perf.regressions(janky, limits)[0]["flow"], "app")
        frames = {"scroll.sh": {"frame_frames": {"before": 6, "after": 6},
                                "frame_p99_ms": {"before": 20.0, "after": 190.0, "change_percent": 850.0}}}
        self.assertEqual(perf.regressions(frames, limits), [])  # 6 frames: percentiles say nothing
        custom = perf.thresholds({"perf_thresholds": {"cold_start_ms": {"percent": 50}}})
        self.assertEqual(perf.regressions(janky, custom), [])

    def test_report_table_flags_and_pr_section(self) -> None:
        self.write({"scroll.yaml": {"recompositions": {"before": 10, "after": 40, "change_percent": 300.0},
                                    "memory_pss_kb": {"before": 60000, "after": 61000, "change_percent": 1.7}}})
        result = perf.report(self.dir, {})
        self.assertEqual(result["status"], "regressions")
        self.assertIn("| scroll | Recompositions | 10 | 40 ⚠️ | +300% |", result["markdown"])
        self.assertIn("| scroll | Memory PSS (MB) | 58.6 | 59.6 | +1.7% |", result["markdown"])
        self.assertIn("an emulator", result["markdown"])
        body = "## What\nText\n\n### Performance\nold table\n\n### Notes\nKeep me.\n"
        filled = perf.pr_section(body, self.dir)
        self.assertNotIn("old table", filled)
        self.assertIn("| scroll | Recompositions |", filled)
        self.assertTrue(filled.rstrip().endswith("Keep me."))
        self.assertEqual(perf.pr_section(filled, self.dir), filled)
        self.assertIn("### Performance", perf.pr_section("## What\nText\n", self.dir))

    def test_a_flow_without_a_valid_base_shows_no_base_and_never_regresses(self) -> None:
        self.write({"scroll.yaml": {"recompositions": {"before": 10, "after": 40, "change_percent": 300.0}}})
        (self.dir / "replay-before.json").write_text(json.dumps({"serial": "emulator-5554", "flows": [
            {"flow": "scroll.yaml", "status": "failed", "cause": "step"}]}))
        result = perf.report(self.dir, {})
        self.assertEqual(result["status"], "ok")
        self.assertIn("| scroll | Recompositions | — | 40 | no valid base: base flow failed |", result["markdown"])
        self.assertNotIn("Regressions past the limits", result["markdown"])
        self.assertNotIn("No base run yet", result["markdown"])
        self.assertEqual(perf.device_regressions(self.dir), [])

    def test_nothing_measured_says_so(self) -> None:
        self.assertEqual(perf.report(self.dir, {})["status"], "none")
        self.assertFalse((self.dir / perf.REPORT_FILE).exists())
        self.write({}, measured=True)
        self.assertIn("No base run yet", perf.report(self.dir, {})["markdown"])

    def test_a_regression_makes_a_device_pass_partial(self) -> None:
        from android_workflow.cli import recorded_verdict

        (self.dir / "device-report.md").write_text("## Status: PASS\n\n## Device\nx\n\n## Scenarios\n- AC1: PASS\n\n"
                                                   "## Evidence\nx\n\n## Not verified\nNone.\n\n## Anomalies\nNone.\n")
        self.write({"scroll.yaml": {"recompositions": {"before": 10, "after": 12, "change_percent": 20.0}}})
        self.assertEqual(recorded_verdict(self.dir, "T7"), "pass")
        self.write({"scroll.yaml": {"recompositions": {"before": 10, "after": 40, "change_percent": 300.0}}})
        self.assertEqual(recorded_verdict(self.dir, "T7"), "partial")

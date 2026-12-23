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

    def stability_of_a_review(self, source: str) -> tuple[dict, mock.Mock]:
        """`perf stability` in a PR review run, whose spec carries no level; the compile is not run."""
        (self.dir / "ticket-spec.json").write_text('{"mode": "review", "perf": {"level": null}}', encoding="utf-8")
        (self.dir / "Row.kt").write_text(source, encoding="utf-8")
        compile_reports = mock.Mock(return_value=(False, "stopped here"))
        with mock.patch("android_workflow.paths.run_dir", return_value=self.dir), \
                mock.patch("android_workflow.paths.cache_dir", return_value=self.dir), \
                mock.patch("android_workflow.live.live_changes", return_value=[{"path": "Row.kt", "status": "M"}]), \
                mock.patch("android_workflow.base.repository", return_value={"id": "r"}), \
                mock.patch("android_workflow.base.base_commit", return_value="abc"), \
                mock.patch.object(perf, "changed_modules", return_value=([":app"], ["Row.kt"])), \
                mock.patch("android_workflow.locks.build_slot"), \
                mock.patch.object(perf, "compile_reports", compile_reports):
            return perf.stability(self.dir), compile_reports

    def test_a_pr_review_compares_when_a_changed_file_has_composables(self) -> None:
        result, compiled = self.stability_of_a_review("@Composable\nfun Row() {}\n")
        self.assertEqual((result["status"], result["phase"]), ("failed", "head"))
        compiled.assert_called_once()

    def test_a_pr_review_with_no_composable_is_skipped_before_any_build(self) -> None:
        result, compiled = self.stability_of_a_review("class Repository\n")
        self.assertEqual(result["status"], "skipped")
        self.assertIn("no file this PR changes", result["reason"])
        compiled.assert_not_called()

    def test_skipped_without_a_compose_change(self) -> None:
        with mock.patch("android_workflow.paths.run_dir", return_value=self.dir), \
                mock.patch("android_workflow.flows._compose_checks", return_value=False):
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

    def test_api_31_plus_counts_jank_against_each_frames_deadline(self) -> None:
        # A real scroll on an API 37 emulator on the host GPU: a frame completes ~17 ms after its vsync (the
        # renderer is pipelined), inside its 33 ms deadline; gfxinfo itself says "Janky frames: 2 (1.52%)".
        text = (DATA / "framestats-api37.txt").read_text()
        self.assertIn("Janky frames: 2", text)
        stats = perf.framestats(text)
        self.assertGreater(stats["p50_ms"], perf.FRAME_BUDGET_MS)  # over one 60 Hz frame, yet not janky
        self.assertLessEqual(stats["janky"], 2)
        self.assertLess(stats["janky_percent"], 5)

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


RENDERER = DATA / "renderer"


def _config(name: str) -> dict:
    lines = (RENDERER / name).read_text().splitlines()
    return {key: value for key, _, value in (line.partition("=") for line in lines) if _}


class RendererTests(unittest.TestCase):
    """Software or GPU rendering, from real getprop / SurfaceFlinger / config.ini outputs of an API 29 and
    an API 37 emulator (host GPU); the software samples are synthetic (no software AVD to capture from)."""

    def test_real_emulators_on_the_host_gpu_are_gpu(self) -> None:
        for api in ("29", "37"):
            props = perf.parse_props((RENDERER / f"getprop-emulator-gpu-api{api}.txt").read_text())
            gles = perf.gles_line((RENDERER / f"surfaceflinger-gles-gpu-api{api}.txt").read_text())
            found = perf.renderer_from(props, gles)
            self.assertEqual(found["renderer"], "gpu", api)
            self.assertIn("Apple", found["why"])
            self.assertEqual(props["ro.build.version.sdk"], api)
            self.assertEqual(props["ro.hardware.egl"], "emulation")  # says nothing about the host's renderer

    def test_swiftshader_in_the_gles_line_is_software(self) -> None:
        gles = perf.gles_line("junk\n" + (RENDERER / "surfaceflinger-gles-synthetic-software.txt").read_text())
        props = perf.parse_props((RENDERER / "getprop-emulator-gpu-api29.txt").read_text())
        self.assertEqual(perf.renderer_from(props, gles)["renderer"], "software")

    def test_getprop_alone_and_the_config_when_the_device_says_nothing(self) -> None:
        self.assertEqual(perf.renderer_from({"ro.hardware.egl": "swiftshader"})["renderer"], "software")
        self.assertEqual(perf.renderer_from({"ro.kernel.qemu": "1", "ro.kernel.qemu.gles": "0"})["renderer"], "software")
        emulator_props = {"ro.kernel.qemu": "1", "ro.hardware.egl": "emulation"}
        self.assertEqual(perf.renderer_from(emulator_props, "", _config("config-gpu-auto-api29.ini"))["renderer"], "unknown")
        self.assertEqual(perf.renderer_from(emulator_props, "", _config("config-synthetic-software-api29.ini"))["renderer"],
                         "software")
        self.assertEqual(perf.renderer_from({}, "", {"hw.gpu.enabled": "no"})["renderer"], "software")
        self.assertEqual(perf.renderer_from({}, "", {"hw.gpu.mode": "host"})["renderer"], "gpu")
        self.assertEqual(perf.renderer_from({"ro.hardware": "qcom"})["renderer"], "gpu")  # a phone

    def test_device_renderer_reads_getprop_and_surfaceflinger(self) -> None:
        outputs = {"getprop": (RENDERER / "getprop-emulator-gpu-api37.txt").read_text(),
                   "SurfaceFlinger": "Display 0\n" + (RENDERER / "surfaceflinger-gles-gpu-api37.txt").read_text()}

        def run(command, **_):
            return mock.Mock(stdout=outputs[command[-1]])

        with mock.patch.object(perf.subprocess, "run", side_effect=run):
            found = perf.device_renderer("emulator-5554", "adb")
        self.assertEqual((found["renderer"], found["api"], found["avd"]), ("gpu", 37, "Phone_API_37"))


class SoftwareFramesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="aw-soft-")) / "run"
        self.dir.mkdir()

    def write(self, before: str, after: str) -> None:
        frames = {"frame_frames": {"before": 300, "after": 300},
                  "frame_janky_percent": {"before": 0.0, "after": 23.8, "change_percent": None},
                  "frame_p90_ms": {"before": 10.0, "after": 40.0, "change_percent": 300.0}}
        compose = {"recompositions": {"before": 10, "after": 40, "change_percent": 300.0}}
        flows = [{"flow": "scroll.yaml", "serial": "emulator-5554", "status": "passed",
                  "perf": {"runs": 5, "metrics": {"recompositions": {"median": 40}}}}]
        device = lambda renderer: {"serial": "emulator-5554", "kind": "emulator", "renderer": renderer, "api": 29}
        (self.dir / "replay-before.json").write_text(json.dumps({"serial": "emulator-5554", "flows": flows,
                                                                  "perf_device": device(before)}))
        (self.dir / "replay.json").write_text(json.dumps({"serial": "emulator-5554", "flows": flows,
                                                           "perf_vs_before": {"scroll.yaml": {**frames, **compose}},
                                                           "perf_device": device(after)}))

    def test_software_rendering_drops_frames_but_keeps_recompositions(self) -> None:
        self.write("software", "software")
        result = perf.report(self.dir, {})
        self.assertEqual([r["metric"] for r in result["regressions"]], ["recompositions"])
        self.assertIn("No frames: software rendering", result["markdown"])
        self.assertNotIn("Janky frames", result["markdown"])
        self.assertIn("| scroll | Recompositions | 10 | 40 ⚠️ | +300% |", result["markdown"])
        self.assertEqual([r["metric"] for r in perf.device_regressions(self.dir)], ["recompositions"])

    def test_different_renderers_never_compare_frames(self) -> None:
        self.write("gpu", "software")
        self.assertIn("No frames: software rendering", perf.report(self.dir, {})["markdown"])
        self.assertIsNone(perf.frame_problem({"perf_device": {"renderer": "gpu"}}, {"perf_device": {"renderer": "unknown"}}))

    def test_gpu_on_both_sides_compares_frames(self) -> None:
        self.write("gpu", "gpu")
        result = perf.report(self.dir, {})
        self.assertNotIn("No frames", result["markdown"])
        self.assertIn("frame_janky_percent", [r["metric"] for r in result["regressions"]])
        self.assertIn("GPU rendering, API 29", result["markdown"])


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

    def level(self, value) -> None:
        (self.dir / "ticket-spec.json").write_text(json.dumps({"perf": {"level": value, "reason": "r"}}))

    def test_level_zero_flags_a_rise_as_a_warning_and_never_a_partial(self) -> None:
        from android_workflow.cli import recorded_verdict

        self.level(0)
        (self.dir / "device-report.md").write_text("## Status: PASS\n\n## Device\nx\n\n## Scenarios\n- AC1: PASS\n\n"
                                                   "## Evidence\nx\n\n## Not verified\nNone.\n\n## Anomalies\nNone.\n")
        self.write({"list.yaml": {"recompositions": {"before": 10, "after": 40, "change_percent": 300.0}}}, measured=False)
        result = perf.report(self.dir, {})
        self.assertEqual(result["status"], "regressions")  # the checklist row stays unticked
        self.assertIn("one traced run per flow", result["markdown"])
        self.assertIn("a warning for the review; it does not block", result["markdown"])
        self.assertNotIn("Medians of", result["markdown"])
        self.assertEqual(perf.device_regressions(self.dir), [])
        self.assertEqual(recorded_verdict(self.dir, "T7"), "pass")

    def test_level_zero_is_ok_only_with_a_comparison_and_no_stability_loss(self) -> None:
        self.level(0)
        self.write({"list.yaml": {"recompositions": {"before": 10, "after": 11, "change_percent": 10.0}}}, measured=False)
        self.assertEqual(perf.report(self.dir, {})["status"], "ok")
        (self.dir / perf.STABILITY_FILE).write_text(json.dumps({"status": "ok", "changes": [
            {"kind": "not_skippable", "name": "com.x.Row"}]}))
        self.assertEqual(perf.report(self.dir, {})["status"], "partial")
        self.write({}, measured=False)
        (self.dir / perf.STABILITY_FILE).write_text(json.dumps({"status": "ok", "changes": []}))
        self.assertEqual(perf.report(self.dir, {})["status"], "partial")  # stability alone is no recomposition count

    def test_the_trace_plan_per_level(self) -> None:
        from android_workflow.replay import trace_plan

        app = "com.notes.app.debug"
        self.assertEqual(trace_plan(False, True, app, {}), (app, 0))        # level 0: one traced run
        self.assertEqual(trace_plan(True, True, app, {}), (app, 5))         # level 1: medians of 5 more
        self.assertEqual(trace_plan(False, False, app, {}), (None, 0))      # no level: nothing
        self.assertEqual(trace_plan(False, True, None, {}), (None, 0))      # no application id
        self.assertEqual(trace_plan(False, True, app, {"perf_trace": False}), (None, 0))

    def test_a_regression_makes_a_device_pass_partial(self) -> None:
        from android_workflow.cli import recorded_verdict

        (self.dir / "device-report.md").write_text("## Status: PASS\n\n## Device\nx\n\n## Scenarios\n- AC1: PASS\n\n"
                                                   "## Evidence\nx\n\n## Not verified\nNone.\n\n## Anomalies\nNone.\n")
        self.write({"scroll.yaml": {"recompositions": {"before": 10, "after": 12, "change_percent": 20.0}}})
        self.assertEqual(recorded_verdict(self.dir, "T7"), "pass")
        self.write({"scroll.yaml": {"recompositions": {"before": 10, "after": 40, "change_percent": 300.0}}})
        self.assertEqual(recorded_verdict(self.dir, "T7"), "partial")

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
        self.assertIn("compose_vs_before", json.loads((agent_dir / "replay.json").read_text()))


if __name__ == "__main__":
    unittest.main()

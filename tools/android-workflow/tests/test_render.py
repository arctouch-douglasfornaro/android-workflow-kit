"""JVM renders: generated outside the repo, decided by code, off unless a module passed its probe."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import render
from android_workflow.cli import load_state, read_json, source_fingerprint
from android_workflow.delivery import pull_request_disclosures
from android_workflow.paths import run_dir
from test_decide import NO_DEVICE, SCREEN, cli
from test_workflow import AndroidProject, fake_gradle_project

# Stands in for `./gradlew :app:testDebugUnitTest --tests … --init-script …`: reads the generated test the
# init script points at and writes one PNG per state, plus the JUnit XML a real run leaves in build/.
FAKE_RENDER = r'''
import re, sys, pathlib
args = sys.argv[1:]
script = pathlib.Path(args[args.index("--init-script") + 1]).read_text()
source = pathlib.Path(re.search(r'new File\("([^"]+)"\)', script).group(1))
test = next(source.rglob("*.kt")).read_text()
out = pathlib.Path(re.search(r'private val out = File\("([^"]+)"\)', test).group(1))
out.mkdir(parents=True, exist_ok=True)
for name in re.findall(r'shot\("([a-z0-9-]+)"', test):
    if "broken" not in name:
        (out / f"{name}.png").write_bytes(b"\x89PNG fake")
results = pathlib.Path("app/build/test-results/testDebugUnitTest")
results.mkdir(parents=True, exist_ok=True)
(results / "TEST-aw.render.ZzAwRenderTest.xml").write_text(
    '<testsuite><testcase name="state1"/><testcase name="state2"><failure message="boom"/></testcase></testsuite>')
pathlib.Path("render-calls.log").open("a").write(" ".join(args) + "\n")
'''

# Stands in for `android preview render <module> --fqn=… --component-tree --daemon -f json -o DIR`: one image
# and tree per @Preview (Light and Dark for a "Multi" one), a blank image and an ERROR issue for a "Hilt" one.
FAKE_ANDROID = r'''
import json, re, sys, pathlib
args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1])
results = []
if "--init-script" in args:
    script = pathlib.Path(args[args.index("--init-script") + 1]).read_text()
    source = next(pathlib.Path(re.search(r'new File\("([^"]+)"\)', script).group(1)).rglob("*.kt")).read_text()
    pathlib.Path(__file__).with_name("generated.kt").write_text(source)
    if "NoTooling" in source:
        print("e: file:///x/ZzAwPreview.kt:3:37 Unresolved reference 'Preview'.\nBUILD FAILED"); sys.exit(1)
    if "Typo(" in source:
        print("e: file:///x/ZzAwPreview.kt:12:5 Unresolved reference 'Typo'.\nBUILD FAILED"); sys.exit(1)
for fqn in [a.split("=", 1)[1] for a in args if a.startswith("--fqn=")]:
    if fqn.endswith("Missing"):
        continue
    for variant in (["Light_b29dc7a7", "Dark_d19fbf1f"] if "Multi" in fqn else ["1a2b3c4d"]):
        folder = out / fqn.replace(".", "/")
        folder.mkdir(parents=True, exist_ok=True)
        png, tree = folder / f"{variant}_0.png", folder / f"{variant}_0.json"
        png.write_bytes(b"\x89PNG" + (b"x" * (10 if "Hilt" in fqn else 400)))
        tree.write_text(json.dumps({"components": [{"name": "Column", "bounds": {"left": 0, "top": 0, "right": 10, "bottom": 5},
            "children": [{"name": "Text", "semantics": {"text": "Profile", "testTag": "title"},
                          "bounds": {"left": 1, "top": 1, "right": 9, "bottom": 4}}]}]}))
        item = {"previewId": f"{fqn}_{variant}", "methodFqn": fqn, "imagePath": str(png), "componentTreePath": str(tree)}
        if "Hilt" in fqn:
            item["issues"] = [{"severity": "ERROR", "message": "does not implement GeneratedComponent"}]
        results.append(item)
pathlib.Path(__file__).with_name("preview-calls.log").open("a").write(pathlib.Path.cwd().name + " " + " ".join(args) + "\n")
print("Building...")
print(json.dumps({"success": all("issues" not in r for r in results), "results": results}))
sys.exit(0 if all("issues" not in r for r in results) else 1)
'''


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.project = AndroidProject()
        self.root = self.project.__enter__()
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen\n", encoding="utf-8")
        fake_gradle_project(self.root, {})
        (self.root / "fake_render.py").write_text(FAKE_RENDER, encoding="utf-8")
        with (self.root / ".gitignore").open("a", encoding="utf-8") as handle:
            handle.write("fake_render.py\nrender-calls.log\n")
        overrides = read_json(self.root / ".ai/android-workflow.json")
        overrides["module_commands"] = {"unit_tests": f"{sys.executable} fake_render.py {{module}}"}
        (self.root / ".ai/android-workflow.json").write_text(json.dumps(overrides), encoding="utf-8")
        self.target = str(self.root)
        self.device = mock.patch("android_workflow.emulator.status", return_value=NO_DEVICE)
        self.device.start()
        # The machine's own Android CLI never reaches a test: a test that wants one uses `self.android()`.
        self.no_cli = mock.patch("android_workflow.android_cli.info",
                                 return_value={"installed": False, "path": None, "version": None, "commands": {}})
        self.no_cli.start()
        self.addCleanup(self.no_cli.stop)

    def tearDown(self) -> None:
        self.device.stop()
        self.project.__exit__(None, None, None)

    @property
    def rundir(self) -> Path:
        return run_dir(self.root)

    def probed(self, seconds: float = 40, ok: bool = True) -> None:
        overrides = read_json(self.root / ".ai/android-workflow.json")
        overrides["render"] = {"modules": {":app": {"ok": ok, "seconds": seconds}}}
        (self.root / ".ai/android-workflow.json").write_text(json.dumps(overrides), encoding="utf-8")

    def ready(self, proofs: str | None, acceptance: str = "Title reads Profile") -> None:
        cli("start", "--target", self.target, "--id", "R-1", "--title", "Change ProfileScreen title", "--type", "chore",
            "--level", "express")
        args = ["update-spec", "--target", self.target, "--acceptance", acceptance, "--surfaces", "ui"]
        cli(*args, *(["--proofs", proofs] if proofs else []))
        cli("next", "--target", self.target)
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen { val a = 1 }\n", encoding="utf-8")
        (self.rundir / "implementation-notes.md").write_text("# Decisions\n\nDone.\n", encoding="utf-8")
        cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")
        gate = read_json(self.rundir / "gate-report.json")
        gate.update({"status": "passed", "fingerprint": source_fingerprint(self.root),
                     "steps": [{"command": "./gradlew test", "outcome": "passed"}]})
        (self.rundir / "gate-report.json").write_text(json.dumps(gate), encoding="utf-8")
        (self.rundir / "review.json").write_text(json.dumps({"schema_version": 1, "status": "approved", "blocking": [],
                                                         "concerns": [], "suggestions": []}), encoding="utf-8")
        cli("log", "--target", self.target, "--stage", "Reviewer", "--status", "completed", "--tokens", "1")

    def request(self, *names: str) -> None:
        (self.rundir / render.REQUEST_FILE).write_text(json.dumps({
            "module": ":app", "imports": ["com.example.ProfileScreen"],
            "states": [{"name": name, "ac": ["AC1"], "dark": name.endswith("dark"),
                        "content": "ProfileScreen(title = \"Profile\")"} for name in names]}), encoding="utf-8")

    # --- generation and validation -----------------------------------------------------------------

    def test_the_generated_test_draws_each_state_with_native_graphics(self) -> None:
        self.probed()
        overrides = read_json(self.root / ".ai/android-workflow.json")
        overrides["render"]["theme"] = {"wrap": "AppTheme(dark = $DARK) { $CONTENT }", "imports": ["com.example.AppTheme"]}
        (self.root / ".ai/android-workflow.json").write_text(json.dumps(overrides), encoding="utf-8")
        source = render.test_source(self.root, {"module": ":app", "imports": ["com.example.ProfileScreen"], "states": [
            {"name": "light", "content": "ProfileScreen()"},
            {"name": "dark-rtl", "dark": True, "qualifiers": "+ldrtl", "font_scale": 2, "width_dp": 360,
             "content": "ProfileScreen()"}]}, Path("/tmp/out"))
        self.assertIn("@GraphicsMode(GraphicsMode.Mode.NATIVE)", source)
        self.assertIn("@RunWith(AndroidJUnit4::class)", source)  # no base class configured: the generic rule
        self.assertIn('AppTheme(dark = false) { ProfileScreen() }', source)
        self.assertIn('@Config(qualifiers = "+night+ldrtl")', source)
        self.assertIn('show(2.0f, 360)', source)
        self.assertIn('shot("dark-rtl")', source)
        script = render.init_script(":app", Path("/tmp/src"))
        self.assertIn('p.path == ":app"', script)
        self.assertIn("sourceSets.test.java.srcDir", script)
        self.assertIn("upToDateWhen { false }", script)  # never restored from the build cache without images

    def test_a_request_is_refused_outside_a_probed_module_or_past_the_limits(self) -> None:
        errors = render.validate_request(self.root, {"module": ":app", "states": [{"name": "a", "content": "X()"}]})
        self.assertTrue(any("render probe" in e for e in errors))
        self.probed()
        errors = render.validate_request(self.root, {"module": ":app", "states": [
            {"name": "Bad Name", "content": "X("}, *[{"name": f"s{i}", "content": "X()"} for i in range(7)]]})
        self.assertTrue(any("at most 6" in e for e in errors))
        self.assertTrue(any("lowercase slug" in e for e in errors))
        self.assertTrue(any("balanced" in e for e in errors))
        self.probed(seconds=900)  # slower than the budget: renders stay off in this module
        self.assertEqual(render.usable_modules(self.root), {})

    def test_an_interaction_state_runs_its_steps_and_captures_a_frame_per_capture_step(self) -> None:
        self.probed()
        state = {"name": "save", "ac": ["AC1"], "content": "NoteEditor(viewModel = NoteEditorViewModel(FakeNotes()))",
                 "steps": [{"do": "capture", "name": "empty"},
                           {"do": "input", "tag": "title", "value": "Milk $5"},
                           {"do": "click", "text": "Save"},
                           {"do": "advance", "ms": 400},
                           {"do": "swipe", "desc": "Note row", "direction": "left"},
                           {"do": "assert_shown", "text": "Saved", "substring": True},
                           {"do": "capture", "name": "saved"}]}
        request = {"module": ":app", "states": [state], "declarations": "class FakeNotes : Notes { override fun all() = emptyList<Note>() }"}
        self.assertEqual(render.validate_request(self.root, request), [])
        self.assertEqual(render.frames(state), ["save-empty", "save-saved"])
        source = render.test_source(self.root, request, Path("/tmp/out"))
        self.assertIn('composeTestRule.onNodeWithTag("title").performTextInput("Milk \\$5")', source)
        self.assertIn('composeTestRule.onNodeWithText("Save").performClick()', source)
        self.assertIn("composeTestRule.mainClock.advanceTimeBy(400L)", source)
        self.assertIn('onNodeWithContentDescription("Note row").performTouchInput { swipeLeft() }', source)
        self.assertIn('onNodeWithText("Saved", substring = true).assertIsDisplayed()', source)
        self.assertIn("import androidx.compose.ui.test.performTextInput", source)
        self.assertNotIn("import androidx.compose.ui.test.performScrollTo", source)  # only what a step uses
        self.assertLess(source.index('shot("save-empty")'), source.index('shot("save-saved")'))
        self.assertNotIn('shot("save")', source)  # the capture steps name the frames
        self.assertTrue(source.rstrip().endswith("emptyList<Note>() }"))  # the fakes sit after the test class

    def test_interaction_steps_and_declarations_are_validated(self) -> None:
        self.probed()
        bad = {"module": ":app", "declarations": "import x.Y\nclass A", "states": [{"name": "a", "content": "X()", "steps": [
            {"do": "rotate"}, {"do": "click"}, {"do": "click", "tag": "a", "text": "b"}, {"do": "swipe", "tag": "a"},
            {"do": "advance", "ms": 0}, {"do": "input", "tag": "a"}, {"do": "capture", "name": "x"},
            {"do": "capture", "name": "x"}]}]}
        errors = " ".join(render.validate_request(self.root, bad))
        for expected in ("do is one of", "exactly one of tag, text, desc", "direction left", "ms between",
                         "value is the text", "unique lowercase slug", "declarations:"):
            self.assertIn(expected, errors)

    # --- the route ---------------------------------------------------------------------------------

    def test_interaction_ac_are_rendered_and_a_runtime_surface_keeps_the_device(self) -> None:
        spec = {"route": ["T7"], "surfaces": ["ui"], "acceptance_criteria": ["a", "b"], "proofs": ["interaction", "render"]}
        self.assertEqual(render.route(self.root, spec)["mode"], "device")  # no probe: the device proves them
        self.probed()
        decided = render.route(self.root, spec)
        self.assertEqual((decided["mode"], decided["render_ac"], decided["interaction_ac"]), ("render", ["AC1", "AC2"], ["AC1"]))
        self.assertIn("within one screen", decided["reason"])
        self.assertEqual(render.route(self.root, {**spec, "surfaces": ["ui", "navigation"]})["mode"], "both")
        self.assertEqual(render.route(self.root, {**spec, "proofs": ["interaction", "device"]})["device_ac"], ["AC2"])

    def test_the_route_is_the_device_unless_a_probe_and_the_proofs_say_otherwise(self) -> None:
        spec = {"route": ["T7"], "surfaces": ["ui"], "acceptance_criteria": ["a", "b"], "proofs": ["render", "unit"]}
        self.assertEqual(render.route(self.root, spec)["mode"], "device")  # no probe on record
        self.probed()
        self.assertEqual(render.route(self.root, spec)["mode"], "render")
        self.assertEqual(render.route(self.root, {**spec, "proofs": ["render", "device"]})["mode"], "both")
        self.assertEqual(render.route(self.root, {**spec, "surfaces": ["ui", "navigation"]})["mode"], "both")
        self.assertEqual(render.route(self.root, {**spec, "proofs": []})["mode"], "device")
        self.assertEqual(render.route(self.root, spec, {"render": {"prefer": "device"}})["mode"], "device")

    def test_with_no_proofs_from_the_planner_the_ac_text_picks_render_or_device(self) -> None:
        cases = {
            "In dark mode the hint text keeps its contrast": "render",
            "Long titles are truncated with an ellipsis at 200% font scale": "render",
            "Opening note 1 shows Edited on Nov 14, 2023": "device",
            "Tapping Save shows a toast": "device",
            "One tap logs one event": "device",
        }
        for text, proof in cases.items():
            self.assertEqual(render.infer_proof(text), proof, text)
        spec = {"route": ["T7"], "surfaces": ["ui"],
                "acceptance_criteria": ["Tapping the row expands it", "In dark mode the row uses the dark surface color"]}
        self.assertEqual(render.route(self.root, spec)["mode"], "device")  # no probe: the device, as before
        self.probed()
        decided = render.route(self.root, spec)
        self.assertEqual((decided["mode"], decided["render_ac"], decided["device_ac"]), ("both", ["AC2"], ["AC1"]))
        self.assertEqual(decided["inferred"], ["device", "render"])
        self.assertEqual(render.route(self.root, {**spec, "proofs": ["device", "device"]})["mode"], "device")

    def test_the_modules_a_visible_change_touches_are_probed_once(self) -> None:
        feature = self.root / "features/notes"
        feature.mkdir(parents=True)
        (feature / "build.gradle.kts").write_text("", encoding="utf-8")
        folder = self.root / "run"
        folder.mkdir()
        (folder / "change-set-map.json").write_text(json.dumps({"candidate_files": [
            {"path": "features/notes/src/main/kotlin/NotesScreen.kt"},
            {"path": "features/notes/src/test/kotlin/NotesTest.kt"},
            {"path": "app/src/main/java/com/example/ProfileScreen.kt"}]}), encoding="utf-8")
        spec = {"surfaces": ["ui"]}
        self.assertEqual(render.probes_wanted(self.root, folder, spec), [":features:notes", ":app"])
        self.probed()  # :app has a probe on record
        self.assertEqual(render.probes_wanted(self.root, folder, spec), [":features:notes"])
        self.assertEqual(render.probes_wanted(self.root, folder, {"surfaces": ["domain"]}), [])

    def test_proofs_must_match_the_ac(self) -> None:
        cli("start", "--target", self.target, "--id", "R-2", "--title", "t", "--type", "chore", "--level", "express")
        from android_workflow.cli import main

        with mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            code = main(["update-spec", "--target", self.target, "--acceptance", "a|b", "--proofs", "render"])
        self.assertNotEqual(code, 0)
        self.assertNotIn("proofs", read_json(self.rundir / "ticket-spec.json"))
        cli("update-spec", "--target", self.target, "--acceptance", "a|b", "--proofs", "render|unit")
        self.assertEqual(read_json(self.rundir / "ticket-spec.json")["proofs"], ["render", "unit"])

    def test_evidence_must_match_the_ac_and_a_behavior_marked_still_warns(self) -> None:
        cli("start", "--target", self.target, "--id", "R-3", "--title", "t", "--type", "chore", "--level", "express")
        from android_workflow.cli import main

        with mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            code = main(["update-spec", "--target", self.target, "--acceptance", "a|b", "--evidence", "video"])
        self.assertNotEqual(code, 0)
        result = cli("update-spec", "--target", self.target, "--acceptance", "Tapping Save closes the sheet|Title is bold",
                     "--evidence", "still|still")
        self.assertEqual(read_json(self.rundir / "ticket-spec.json")["evidence"], ["still", "still"])
        self.assertEqual(len(result["evidence_warnings"]), 1)
        cli("update-spec", "--target", self.target, "--acceptance", "x|y")
        self.assertNotIn("evidence", read_json(self.rundir / "ticket-spec.json"))  # new AC: inferred again

    # --- running -----------------------------------------------------------------------------------

    def test_a_render_leaves_the_repository_untouched_and_reports_each_state(self) -> None:
        self.probed()
        self.ready("render")
        self.request("title", "broken")
        before = subprocess.run(["git", "-C", self.target, "status", "--porcelain"], capture_output=True, text=True).stdout
        result = cli("render", "run", "--target", self.target)
        after = subprocess.run(["git", "-C", self.target, "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertEqual(before, after)
        self.assertEqual(result["status"], "partial")
        report = read_json(self.rundir / render.REPORT_FILE)
        self.assertEqual([c["status"] for c in report["captures"]], ["rendered", "failed"])
        self.assertEqual(report["captures"][1]["error"], "boom")  # read from the JUnit XML before it is scrubbed
        self.assertFalse((self.root / "app/build/test-results/testDebugUnitTest/TEST-aw.render.ZzAwRenderTest.xml").exists())
        self.assertIn("--tests aw.render.ZzAwRenderTest --init-script", (self.root / "render-calls.log").read_text())
        self.assertFalse(any((self.root / "app/src").rglob("ZzAwRender*")))

    # --- @Preview states through the Android CLI ----------------------------------------------------

    def android(self) -> mock._patch:
        script = self.root / "fake_android.py"
        script.write_text(FAKE_ANDROID, encoding="utf-8")
        launcher = self.root / "android"
        launcher.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n", encoding="utf-8")
        launcher.chmod(0o755)
        with (self.root / ".gitignore").open("a", encoding="utf-8") as handle:
            handle.write("fake_android.py\nandroid\npreview-calls.log\ngenerated.kt\n")
        info = {"installed": True, "path": str(launcher), "version": "1.1", "commands": {"preview": ["list", "render"]}}
        return mock.patch("android_workflow.android_cli.info", return_value=info)

    def test_a_preview_state_is_validated_and_needs_the_cli(self) -> None:
        self.probed()
        good = {"module": ":app", "states": [{"name": "title", "ac": ["AC1"], "preview": "com.example.ProfileKt.TitlePreview"}]}
        with mock.patch("android_workflow.android_cli.info", return_value={"installed": False, "commands": {}}):
            self.assertTrue(any("not installed" in e for e in render.validate_request(self.root, good)))
        with self.android():
            self.assertEqual([], render.validate_request(self.root, good))
            bad = {"module": ":app", "states": [{"name": "a", "preview": "TitlePreview"},
                                                {"name": "b", "preview": "com.example.ProfileKt.TitlePreview", "dark": True,
                                                 "steps": [{"do": "idle"}]}]}
            errors = render.validate_request(self.root, bad)
        self.assertTrue(any("FQN" in e for e in errors))
        self.assertTrue(any("drop steps, dark" in e for e in errors))

    def test_previews_and_composed_states_render_in_one_report_without_touching_the_repo(self) -> None:
        self.probed()
        self.ready("render")
        (self.rundir / render.REQUEST_FILE).write_text(json.dumps({
            "module": ":app", "imports": ["com.example.ProfileScreen"], "states": [
                {"name": "title", "ac": ["AC1"], "content": "ProfileScreen(title = \"Profile\")"},
                {"name": "themes", "ac": ["AC1"], "preview": "com.example.ProfileKt.MultiPreview"},
                {"name": "hilt", "ac": ["AC1"], "preview": "com.example.ProfileKt.HiltPreview"},
                {"name": "gone", "ac": ["AC1"], "preview": "com.example.ProfileKt.Missing"}]}), encoding="utf-8")
        before = subprocess.run(["git", "-C", self.target, "status", "--porcelain"], capture_output=True, text=True).stdout
        with self.android():
            result = cli("render", "run", "--target", self.target)
        after = subprocess.run(["git", "-C", self.target, "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertEqual(before, after)
        self.assertEqual(result["status"], "partial")
        report = read_json(self.rundir / render.REPORT_FILE)
        by_name = {c["name"]: c for c in report["captures"]}
        self.assertEqual(["title", "themes-light", "themes-dark", "hilt", "gone"], [c["name"] for c in report["captures"]])
        self.assertEqual("rendered", by_name["title"]["status"])  # the Robolectric run still drew its state
        self.assertEqual("rendered", by_name["themes-dark"]["status"])
        self.assertTrue(Path(by_name["themes-dark"]["path"]).is_file())
        self.assertEqual([{"name": "Text", "text": "Profile", "testTag": "title", "bounds": [1, 1, 9, 4]}],
                         by_name["themes-light"]["semantics"])
        self.assertIn("GeneratedComponent", by_name["hilt"]["error"])  # a blank layoutlib image is a failure
        self.assertEqual("failed", by_name["gone"]["status"])
        calls = (self.root / "preview-calls.log").read_text()
        self.assertIn("preview render :app --fqn=com.example.ProfileKt.MultiPreview", calls)
        self.assertIn("--component-tree --daemon -f json", calls)
        self.assertIn("@Preview functions through `android preview render`", render.device_report(
            report, {"status": "pass", "acceptance": []}))

    def test_before_draws_the_same_previews_on_the_base_commit(self) -> None:
        self.probed()
        self.ready("render")
        (self.rundir / render.REQUEST_FILE).write_text(json.dumps({
            "module": ":app", "before": True, "states": [
                {"name": "themes", "ac": ["AC1"], "preview": "com.example.ProfileKt.MultiPreview"},
                {"name": "added", "ac": ["AC1"], "preview": "com.example.ProfileKt.Missing"}]}), encoding="utf-8")
        with self.android():
            result = cli("render", "run", "--target", self.target)
        before = result["before"]
        self.assertEqual("partial", before["status"])
        self.assertEqual({"themes-light": "rendered", "themes-dark": "rendered", "added": "new"},
                         {c["name"]: c["status"] for c in before["captures"]})
        self.assertTrue(Path(before["captures"][0]["path"]).is_file())
        self.assertTrue(str(before["captures"][0]["path"]).startswith(str(self.rundir / "render-base")))
        self.assertTrue((self.root / "preview-calls.log").read_text().splitlines()[-1].startswith("checkout "))

    def test_static_content_states_draw_as_generated_previews_and_interaction_stays_on_robolectric(self) -> None:
        self.probed()
        self.ready("render")
        overrides = read_json(self.root / ".ai/android-workflow.json")
        overrides["render"]["theme"] = {"wrap": "AppTheme(dark = $DARK) { $CONTENT }", "imports": ["com.example.AppTheme"]}
        (self.root / ".ai/android-workflow.json").write_text(json.dumps(overrides), encoding="utf-8")
        (self.rundir / render.REQUEST_FILE).write_text(json.dumps({
            "module": ":app", "imports": ["com.example.ProfileScreen"], "states": [
                {"name": "dark-big", "ac": ["AC1"], "dark": True, "font_scale": 2, "width_dp": 360,
                 "content": "ProfileScreen(title = \"Profile\")"},
                {"name": "rtl", "ac": ["AC1"], "qualifiers": "+ldrtl", "content": "ProfileScreen(title = \"Profile\")"},
                {"name": "weight", "ac": ["AC1"], "engine": "robolectric", "content": "ProfileScreen(title = \"Profile\")"},
                {"name": "tap", "ac": ["AC1"], "content": "ProfileScreen(title = \"Profile\")",
                 "steps": [{"do": "click", "tag": "save"}, {"do": "capture", "name": "after"}]}]}), encoding="utf-8")
        before = subprocess.run(["git", "-C", self.target, "status", "--porcelain"], capture_output=True, text=True).stdout
        with self.android():
            cli("render", "run", "--target", self.target)
        after = subprocess.run(["git", "-C", self.target, "status", "--porcelain"], capture_output=True, text=True).stdout
        self.assertEqual(before, after)
        report = read_json(self.rundir / render.REPORT_FILE)
        engines = {c["name"]: c.get("engine", "robolectric") for c in report["captures"]}
        self.assertEqual({"dark-big": "layoutlib", "rtl": "robolectric", "weight": "robolectric", "tap-after": "robolectric"}, engines)
        source = (self.root / "generated.kt").read_text()
        self.assertIn('@Preview(name = "dark-big", showBackground = true, fontScale = 2.0f, widthDp = 360, '
                      'uiMode = Configuration.UI_MODE_NIGHT_YES', source)
        self.assertIn("AppTheme(dark = true) { ProfileScreen(title = \"Profile\") }", source)
        self.assertIn("--init-script", (self.root / "preview-calls.log").read_text())
        self.assertTrue(read_json(self.root / ".ai/android-workflow.json")["render"]["modules"][":app"]["preview"]["ok"])
        self.assertIn("layoutlib through `android preview render`", render.device_report(report, {"status": "pass", "acceptance": []}))

    def test_a_module_without_preview_tooling_falls_back_to_robolectric_once_and_for_all(self) -> None:
        self.probed()
        self.ready("render")
        (self.rundir / render.REQUEST_FILE).write_text(json.dumps({
            "module": ":app", "imports": ["com.example.ProfileScreen"],
            "states": [{"name": "title", "ac": ["AC1"], "content": "ProfileScreen(title = \"NoTooling\")"}]}), encoding="utf-8")
        with self.android():
            cli("render", "run", "--target", self.target)
            report = read_json(self.rundir / render.REPORT_FILE)
            self.assertEqual("rendered", report["captures"][0]["status"])
            self.assertNotIn("engine", report["captures"][0])  # Robolectric drew it
            self.assertFalse(read_json(self.root / ".ai/android-workflow.json")["render"]["modules"][":app"]["preview"]["ok"])
            (self.root / "generated.kt").unlink()  # written by every generated-preview attempt
            cli("render", "run", "--target", self.target)
            self.assertFalse((self.root / "generated.kt").exists())  # not tried again in this module

    def test_a_typo_in_a_state_is_the_agents_to_fix_not_a_fallback(self) -> None:
        self.probed()
        self.ready("render")
        (self.rundir / render.REQUEST_FILE).write_text(json.dumps({
            "module": ":app", "states": [{"name": "title", "ac": ["AC1"], "content": "Typo(title = \"x\")"}]}), encoding="utf-8")
        with self.android():
            result = cli("render", "run", "--target", self.target)
        self.assertEqual("failed", result["status"])
        self.assertIn("Unresolved reference 'Typo'", result["error"])
        self.assertNotIn("preview", read_json(self.root / ".ai/android-workflow.json")["render"]["modules"][":app"])

    # --- the dev workflow --------------------------------------------------------------------------

    def test_static_ui_is_proved_by_renders_and_finishes_with_no_device(self) -> None:
        self.probed()
        self.ready("render")
        answer = cli("next", "--target", self.target)
        self.assertEqual((answer["next"], answer["agent"], answer["mode"]), ("spawn", "aw-media", "render"))
        self.assertEqual(answer["ac"], ["AC1"])
        self.assertEqual(cli("next", "--target", self.target)["next"], "wait")
        self.request("title", "title-dark")
        self.assertEqual(cli("render", "run", "--target", self.target)["status"], "passed")
        (self.rundir / render.REVIEW_FILE).write_text(json.dumps({"status": "pass", "acceptance": [
            {"id": "AC1", "text": "Title reads Profile", "status": "met", "captures": ["title", "title-dark"]}]}))
        recorded = cli("render", "verdict", "--target", self.target)
        self.assertEqual((recorded["verdict"], recorded["device_report"]), ("pass", "written"))
        self.assertIn(render.PROOF_LINE, (self.rundir / "device-report.md").read_text())
        self.assertTrue((self.rundir / "media/after/render-title.png").is_file())
        answer = cli("next", "--target", self.target)
        self.assertEqual(answer["command"], "CLI finish --target TARGET")
        cli("finish", "--target", self.target)
        self.assertEqual(load_state(self.root)["status"], "completed")
        lines = pull_request_disclosures({}, load_state(self.root), "Body")
        self.assertTrue(any("proved by JVM renders" in line for line in lines))

    def test_an_interaction_ac_finishes_from_its_frames_with_no_device(self) -> None:
        self.probed()
        self.ready("interaction", acceptance="Tapping Save shows Saved")
        answer = cli("next", "--target", self.target)
        self.assertEqual((answer["agent"], answer["mode"], answer["interaction_ac"]), ("aw-media", "render", ["AC1"]))
        (self.rundir / render.REQUEST_FILE).write_text(json.dumps({"module": ":app", "states": [
            {"name": "save", "ac": ["AC1"], "content": "ProfileScreen()",
             "steps": [{"do": "capture", "name": "before"}, {"do": "click", "text": "Save"}, {"do": "capture", "name": "after"}]}]}))
        self.assertEqual(cli("render", "run", "--target", self.target)["status"], "passed")
        report = read_json(self.rundir / render.REPORT_FILE)
        self.assertEqual([(c["name"], c["state"]) for c in report["captures"]], [("save-before", "save"), ("save-after", "save")])
        (self.rundir / render.REVIEW_FILE).write_text(json.dumps({"status": "pass", "acceptance": [
            {"id": "AC1", "text": "Tapping Save shows Saved", "status": "met", "captures": ["save-before", "save-after"]}]}))
        cli("render", "verdict", "--target", self.target)
        self.assertIn("within one screen", (self.rundir / "device-report.md").read_text())
        self.assertTrue((self.rundir / "media/after/render-save-after.png").is_file())
        self.assertEqual(cli("next", "--target", self.target)["command"], "CLI finish --target TARGET")

    def test_a_render_verdict_needs_rendered_captures(self) -> None:
        self.probed()
        self.ready("render")
        cli("next", "--target", self.target)
        self.request("title")
        cli("render", "run", "--target", self.target)
        (self.rundir / render.REVIEW_FILE).write_text(json.dumps({"status": "pass", "acceptance": [
            {"id": "AC1", "status": "met", "captures": ["other"]}]}))
        self.assertEqual(cli("render", "verdict", "--target", self.target)["status"], "invalid")

    def test_behavior_keeps_the_device_and_renders_run_alongside(self) -> None:
        self.probed()
        self.ready("device|render", acceptance="Tapping save closes the screen|Long titles wrap")
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            answer = cli("next", "--target", self.target)
        self.assertEqual((answer["agent"], answer["mode"]), ("aw-device", "after"))
        self.assertEqual((answer["with_agent"]["agent"], answer["with_agent"]["mode"]), ("aw-media", "render"))
        self.assertEqual(answer["render_ac"], ["AC2"])

    def test_no_device_falls_back_to_renders_instead_of_nothing(self) -> None:
        self.probed()
        self.ready(None)
        answer = cli("next", "--target", self.target)
        self.assertEqual((answer["agent"], answer["mode"]), ("aw-media", "render"))
        self.assertIn("no device", answer["why"])

    def test_no_device_still_probes_while_the_planner_reads(self) -> None:
        # --no-device turns the device off, not the JVM renders: the probe a render AC needs still runs.
        cli("start", "--target", self.target, "--id", "R-4", "--title", "Change ProfileScreen title", "--type", "chore",
            "--level", "standard", "--surfaces", "ui")
        (self.rundir / "change-set-map.json").write_text(json.dumps({"candidate_files": [{"path": SCREEN}]}),
                                                         encoding="utf-8")
        answer = cli("next", "--target", self.target, "--no-device", "--level", "standard")
        self.assertEqual(answer["agent"], "aw-planner")
        self.assertTrue(any("render probe" in item and "--module :app" in item for item in answer.get("also") or []),
                        answer.get("also"))

    def test_with_no_probe_nothing_changes(self) -> None:
        self.ready("render")
        answer = cli("next", "--target", self.target)
        self.assertEqual(answer["next"], "finish")
        self.assertIn("--skip-device", answer["command"])

    def test_a_linked_figma_frame_is_saved_before_the_renders(self) -> None:
        self.probed()
        cli("start", "--target", self.target, "--id", "R-3", "--title", "Change ProfileScreen title", "--type", "chore",
            "--level", "express", "--description", "Design: https://www.figma.com/design/AbC123/Profile?node-id=12-34")
        self.assertEqual(render.figma_links("https://www.figma.com/design/AbC123/Profile?node-id=12-34")[0]["node_id"], "12:34")
        step = render.design_step(self.root, [read_json(self.rundir / "ticket-spec.json")["ticket"]["description"]])
        self.assertEqual(step["next"], "fetch_design")
        self.assertEqual(step["writes"], ["RUN/design/AbC123-12-34.md"])
        cli("render", "design", "--target", self.target, "--skip", "no Figma tool")
        self.assertIsNone(render.design_step(self.root, ["https://www.figma.com/design/AbC123/Profile?node-id=12-34"]))


if __name__ == "__main__":
    unittest.main()

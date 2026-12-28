"""JVM renders of Compose UI: a cheaper proof than the device for what a screen shows, and for what one
screen does under taps and typing (`interaction`); never for navigation, the system or time.

A state is either `content` (a composable call) or `preview` (the FQN of an existing @Preview). Both draw
in layoutlib through the Android CLI's `preview render` when it is installed: a `preview` as is, a static
`content` state as a generated @Preview added to the module's debug sources by an init script for that
one invocation. Each frame carries its component tree (texts, test tags, roles, bounds). Robolectric
draws what layoutlib cannot: `interaction` steps, `qualifiers`, a state that asks for `engine:
robolectric`, and every state in a module where a generated @Preview does not build. The same
static states take a fraction of Robolectric's time in layoutlib, and the module's next debug compile
takes a few seconds more. Layoutlib drew a bold span of a
custom font as regular where Robolectric drew it bold, so typography is Robolectric's to prove; a
@Preview that needs Hilt fails in layoutlib and is reported failed, never blank.

A render draws a composable with Android's real graphics stack inside the unit-test JVM (Robolectric
`GraphicsMode.NATIVE` + `captureToImage`), with no emulator. The test is generated under `RUN/render/`
and added to the module's test source set by a Gradle init script for that one invocation only, so the
repository is never written: nothing to delete, nothing to commit, the source fingerprint unchanged.

Off unless a module passed `CLI render probe` (recorded in `.ai/android-workflow.json` → `render.modules`)
within the time budget, and only for acceptance criteria the Planner proves with `render` or `interaction`.
An `interaction` state runs structured steps (click, type, swipe, advance the clock, assert) through the
Compose test rule and captures a frame after each step that asks for one. When unsure the route is the
device, as before.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import signal
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from android_workflow import copilot

PACKAGE = "aw.render"
CLASS = "ZzAwRenderTest"
WORK_DIR = "render"                      # RUN/render/: generated source, init script, Gradle log
OUT_DIR = Path("media") / "render"       # RUN/media/render/<state>.png
REQUEST_FILE = "render-request.json"
REPORT_FILE = "render-report.json"
REVIEW_FILE = "render-review.json"
PROOF_LINE = "Proof: JVM render"         # a device-report.md written from renders, never by an agent
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "budget_seconds": 240,   # a render slower than this on a module is not worth it there: the device stays
    "probe_timeout_seconds": 900,
    "max_states": 6,
    "qualifiers": "w411dp-h891dp-xxhdpi",
    "base_class": None,      # e.g. com.example.testing.BaseComposeTest (it provides the rule)
    "rule": "composeTestRule",
    "theme": None,           # {"wrap": "AppTheme(darkTheme = $DARK) { $CONTENT }", "imports": [...]}
}
PROOFS = ("unit", "render", "interaction", "device", "both")
# Proofs a JVM render gives: the look of a state, or what one screen does under input.
RENDER_PROOFS = {"render", "interaction"}
# Surfaces only a running app proves: an AC on them always keeps the device.
RUNTIME_SURFACES = {"navigation", "deeplink", "permissions", "lifecycle", "notifications", "workmanager",
                    "room_migration", "audio", "analytics"}
STATE_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
QUALIFIERS = re.compile(r"^(\+[a-z0-9-]+)*$")
IMPORT = re.compile(r"^[A-Za-z_][\w.]*(\.\*)?( as \w+)?$")
FQCN = re.compile(r"^[A-Za-z_][\w.]*\.[A-Z]\w*$")
# `pkg.FileKt.PreviewName`: an existing @Preview function `android preview render` draws (layoutlib).
PREVIEW_FQN = re.compile(r"^[a-z_][\w]*(\.[a-z_][\w]*)*\.[A-Z]\w*\.[A-Za-z_]\w*$")
PREVIEW_DIR = "preview"                  # RUN/render/preview/: the CLI's own output before it is renamed
MIN_PNG_BYTES = 200                      # layoutlib writes a blank 68-byte PNG when a preview fails
MAX_STEPS = 20
MAX_FRAMES_PER_STATE = 6
MAX_DECLARATIONS = 6000
SWIPES = {"left": "swipeLeft", "right": "swipeRight", "up": "swipeUp", "down": "swipeDown"}
SELECTOR_STEPS = {"click", "long_click", "input", "clear", "swipe", "scroll_to", "assert_shown", "assert_gone"}
STEPS = SELECTOR_STEPS | {"advance", "idle", "capture"}


# --- configuration ------------------------------------------------------------------------------


def config(target: Path) -> dict[str, Any]:
    from android_workflow.cli import durable_overrides

    raw = durable_overrides(target).get("render")
    raw = raw if isinstance(raw, dict) else {}
    merged = {**DEFAULTS, **{key: value for key, value in raw.items() if key in DEFAULTS}}
    merged["modules"] = raw.get("modules") if isinstance(raw.get("modules"), dict) else {}
    return merged


def usable_modules(target: Path) -> dict[str, dict[str, Any]]:
    """Modules whose probe rendered within the budget: the only ones a render may run in."""
    settings = config(target)
    if settings.get("enabled") is False:
        return {}
    budget = float(settings["budget_seconds"])
    return {name: item for name, item in settings["modules"].items()
            if isinstance(item, dict) and item.get("ok") and float(item.get("seconds") or budget + 1) <= budget}


def _record_probe(target: Path, module: str, result: dict[str, Any]) -> None:
    from android_workflow.cli import OVERRIDES_FILE, durable_overrides, write_json

    data = durable_overrides(target)
    render = data.get("render") if isinstance(data.get("render"), dict) else {}
    modules = render.get("modules") if isinstance(render.get("modules"), dict) else {}
    modules[module] = result
    render["modules"] = modules
    data["render"] = render
    path = target / OVERRIDES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, data)


# --- source generation --------------------------------------------------------------------------


def _kotlin_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'


def _balanced(code: str) -> bool:
    depth = {"(": 0, "{": 0, "[": 0}
    pairs = {")": "(", "}": "{", "]": "["}
    for char in code:
        if char in depth:
            depth[char] += 1
        elif char in pairs:
            depth[pairs[char]] -= 1
            if depth[pairs[char]] < 0:
                return False
    return all(value == 0 for value in depth.values())


def validate_request(target: Path, request: dict[str, Any]) -> list[str]:
    settings = config(target)
    errors = []
    module = str(request.get("module") or "")
    if module not in usable_modules(target):
        errors.append(f"module {module or '(none)'} has no passing render probe within the budget "
                      f"(`CLI render probe --target TARGET --module {module or ':module'}`)")
    states = request.get("states")
    if not isinstance(states, list) or not states:
        errors.append("states: at least one state")
        states = []
    if len(states) > int(settings["max_states"]):
        errors.append(f"states: at most {settings['max_states']} (render the ones the AC need)")
    names = set()
    for index, state in enumerate(states, start=1):
        if not isinstance(state, dict):
            errors.append(f"state {index}: an object")
            continue
        name = str(state.get("name") or "")
        if not STATE_NAME.match(name) or name in names:
            errors.append(f"state {index}: name must be a unique lowercase slug (got {name!r})")
        names.add(name)
        if state.get("preview") is not None:
            errors += [f"state {name or index}: {problem}" for problem in _preview_errors(state)]
            continue
        content = str(state.get("content") or "").strip()
        if not content or not _balanced(content) or '"""' in content:
            errors.append(f"state {name or index}: content must be one balanced Kotlin composable call")
        if not QUALIFIERS.match(str(state.get("qualifiers") or "")):
            errors.append(f"state {name or index}: qualifiers like \"+ldrtl+sw600dp\"")
        width = state.get("width_dp")
        if width is not None and not (isinstance(width, (int, float)) and 1 <= width <= 2000):
            errors.append(f"state {name or index}: width_dp between 1 and 2000")
        scale = state.get("font_scale", 1)
        if not isinstance(scale, (int, float)) or not 0.5 <= scale <= 3:
            errors.append(f"state {name or index}: font_scale between 0.5 and 3")
        if not isinstance(state.get("ac", []), list):
            errors.append(f"state {name or index}: ac is a list of AC ids")
        if state.get("engine") not in (None, "robolectric"):
            errors.append(f"state {name or index}: engine is \"robolectric\" or absent")
        errors += [f"state {name or index}: {problem}" for problem in _step_errors(state.get("steps"))]
    declarations = request.get("declarations")
    if declarations is not None:
        text = str(declarations)
        if len(text) > MAX_DECLARATIONS or not _balanced(text) or '"""' in text \
                or re.search(r"^\s*(package|import)\b", text, re.M):
            errors.append(f"declarations: balanced top-level Kotlin (fakes, sample data), no package or import "
                          f"lines, at most {MAX_DECLARATIONS} characters")
    if request.get("before") not in (None, True, False):
        errors.append("before: true to draw the preview states on the base commit too")
    for item in request.get("imports") or []:
        if not IMPORT.match(str(item)):
            errors.append(f"import {item!r} is not a Kotlin import")
    base = settings.get("base_class")
    if base and not FQCN.match(str(base)):
        errors.append(f"render.base_class {base!r} is not a class name")
    return errors


def _preview_errors(state: dict[str, Any]) -> list[str]:
    """A `preview` state draws an existing @Preview with the Android CLI: no content, steps or qualifiers."""
    from android_workflow import android_cli

    errors = []
    if not PREVIEW_FQN.match(str(state.get("preview") or "")):
        errors.append("preview: the @Preview function's FQN, like com.example.ProfileHeaderKt.ProfileHeaderPreview")
    extra = [key for key in ("content", "steps", "qualifiers", "dark", "font_scale", "width_dp") if state.get(key) is not None]
    if extra:
        errors.append(f"preview: the @Preview sets its own look; drop {', '.join(extra)} (or use content)")
    if not isinstance(state.get("ac", []), list):
        errors.append("ac is a list of AC ids")
    if not android_cli.has("preview", "render"):
        errors.append("preview: the Android CLI with `preview render` is not installed here; use content")
    return errors


def _step_errors(steps: Any) -> list[str]:
    if steps is None:
        return []
    if not isinstance(steps, list) or len(steps) > MAX_STEPS:
        return [f"steps: a list of at most {MAX_STEPS} steps"]
    errors, captures = [], []
    for number, item in enumerate(steps, start=1):
        if not isinstance(item, dict) or item.get("do") not in STEPS:
            errors.append(f"step {number}: do is one of {', '.join(sorted(STEPS))}")
            continue
        action = item["do"]
        if action in SELECTOR_STEPS:
            chosen = [key for key in ("tag", "text", "desc") if item.get(key) not in (None, "")]
            if len(chosen) != 1 or not isinstance(item[chosen[0]], str):
                errors.append(f"step {number} ({action}): exactly one of tag, text, desc")
        if action == "input" and not isinstance(item.get("value"), str):
            errors.append(f"step {number} (input): value is the text to type")
        if action == "swipe" and item.get("direction") not in SWIPES:
            errors.append(f"step {number} (swipe): direction left | right | up | down")
        if action == "advance" and not (isinstance(item.get("ms"), int) and 1 <= item["ms"] <= 60000):
            errors.append(f"step {number} (advance): ms between 1 and 60000")
        if action == "capture":
            name = str(item.get("name") or "")
            if not STATE_NAME.match(name) or name in captures:
                errors.append(f"step {number} (capture): name must be a unique lowercase slug (got {name!r})")
            captures.append(name)
    if len(captures) > MAX_FRAMES_PER_STATE:
        errors.append(f"steps: at most {MAX_FRAMES_PER_STATE} captures")
    return errors


def frames(state: dict[str, Any]) -> list[str]:
    """The images a state writes: its name alone for a still, `<state>-<capture>` for each capture step of
    an interaction (or the state's name after the last step when no step captures)."""
    steps = state.get("steps") or []
    named = [f"{state['name']}-{item['name']}" for item in steps if isinstance(item, dict) and item.get("do") == "capture"]
    return named or [str(state["name"])]


def _node(rule: str, item: dict[str, Any]) -> str:
    substring = ", substring = true" if item.get("substring") else ""
    if item.get("tag"):
        return f"{rule}.onNodeWithTag({_kotlin_string(item['tag'])})"
    if item.get("text"):
        return f"{rule}.onNodeWithText({_kotlin_string(item['text'])}{substring})"
    return f"{rule}.onNodeWithContentDescription({_kotlin_string(item['desc'])}{substring})"


def _step_line(rule: str, state: str, item: dict[str, Any]) -> tuple[str, list[str]]:
    """One generated Kotlin statement for a step and the imports it needs."""
    test = "androidx.compose.ui.test."
    action = item["do"]
    if action == "advance":
        return f"{rule}.mainClock.advanceTimeBy({int(item['ms'])}L)", []
    if action == "idle":
        return f"{rule}.waitForIdle()", []
    if action == "capture":
        return f"shot({_kotlin_string(state + '-' + item['name'])})", []
    node = _node(rule, item)
    finder = [test + ("onNodeWithText" if item.get("text") else "onNodeWithContentDescription" if item.get("desc")
                      else "onNodeWithTag")]
    calls = {
        "click": (".performClick()", ["performClick"]),
        "long_click": (".performTouchInput { longClick() }", ["performTouchInput", "longClick"]),
        "input": (f".performTextInput({_kotlin_string(str(item.get('value')))})", ["performTextInput"]),
        "clear": (".performTextClearance()", ["performTextClearance"]),
        "swipe": (f".performTouchInput {{ {SWIPES.get(str(item.get('direction')), 'swipeLeft')}() }}",
                  ["performTouchInput", SWIPES.get(str(item.get("direction")), "swipeLeft")]),
        "scroll_to": (".performScrollTo()", ["performScrollTo"]),
        "assert_shown": (".assertIsDisplayed()", ["assertIsDisplayed"]),
        "assert_gone": (".assertDoesNotExist()", []),  # a member of SemanticsNodeInteraction: no import
    }
    call, names = calls[action]
    return node + call, finder + [test + name for name in names]


def test_source(target: Path, request: dict[str, Any], out: Path) -> str:
    """The generated test: one `@Test` per state, each frame captured to `out/<frame>.png`."""
    settings = config(target)
    base = settings.get("base_class")
    rule = str(settings.get("rule") or "composeTestRule")
    theme = settings.get("theme") if isinstance(settings.get("theme"), dict) else {}
    imports = [
        "android.graphics.Bitmap", "androidx.compose.foundation.layout.Box", "androidx.compose.foundation.layout.width",
        "androidx.compose.runtime.Composable", "androidx.compose.runtime.CompositionLocalProvider",
        "androidx.compose.ui.Modifier", "androidx.compose.ui.graphics.asAndroidBitmap",
        "androidx.compose.ui.platform.LocalDensity", "androidx.compose.ui.platform.testTag",
        "androidx.compose.ui.test.captureToImage", "androidx.compose.ui.test.onNodeWithTag",
        "androidx.compose.ui.unit.Density", "androidx.compose.ui.unit.dp", "java.io.File", "org.junit.Test",
        "org.robolectric.annotation.Config", "org.robolectric.annotation.GraphicsMode",
    ]
    if base:
        imports.append(str(base))
    else:
        imports += ["androidx.compose.ui.test.junit4.createComposeRule", "androidx.test.ext.junit.runners.AndroidJUnit4",
                    "org.junit.Rule", "org.junit.runner.RunWith"]
    imports += [str(item) for item in theme.get("imports") or [] if IMPORT.match(str(item))]
    imports += [str(item) for item in request.get("imports") or []]
    steps_code: list[list[str]] = []
    for state in request["states"]:
        code = []
        for item in state.get("steps") or []:
            line, needed = _step_line(rule, str(state["name"]), item)
            code.append(line)
            imports += needed
        steps_code.append(code)
    lines = [f"package {PACKAGE}", ""]
    lines += [f"import {item}" for item in dict.fromkeys(imports)]
    lines += ["", "// Generated by android-workflow `CLI render`; lives under RUN/render/, never in the repository."]
    if not base:
        lines.append("@RunWith(AndroidJUnit4::class)")
    lines += ["@GraphicsMode(GraphicsMode.Mode.NATIVE)",
              f"@Config(qualifiers = {_kotlin_string(str(settings['qualifiers']))})",
              f"class {CLASS}" + (f" : {str(base).rsplit('.', 1)[-1]}()" if base else "") + " {"]
    if not base:
        lines += [f"    @get:Rule val {rule} = createComposeRule()", ""]
    lines += [
        f"    private val out = File({_kotlin_string(str(out))})",
        "",
        "    private fun show(fontScale: Float, width: Int?, content: @Composable () -> Unit) {",
        f"        {rule}.setContent {{",
        "            val density = LocalDensity.current",
        "            CompositionLocalProvider(LocalDensity provides Density(density.density, fontScale)) {",
        "                Box(if (width != null) Modifier.testTag(\"aw-render\").width(width.dp) else Modifier.testTag(\"aw-render\")) {",
        "                    content()",
        "                }",
        "            }",
        "        }",
        "    }",
        "",
        "    private fun shot(name: String) {",
        f"        {rule}.waitForIdle()",
        f"        val bitmap = {rule}.onNodeWithTag(\"aw-render\").captureToImage().asAndroidBitmap()",
        "        out.mkdirs()",
        "        File(out, \"$name.png\").outputStream().use { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }",
        "    }",
    ]
    wrap = str(theme.get("wrap") or "")
    for index, state in enumerate(request["states"], start=1):
        dark = bool(state.get("dark"))
        content = str(state["content"]).strip()
        body = wrap.replace("$DARK", "true" if dark else "false").replace("$CONTENT", content) if wrap else content
        qualifiers = ("+night" if dark else "") + str(state.get("qualifiers") or "")
        width = state.get("width_dp")
        lines += ["", "    @Test"]
        if qualifiers:
            lines.append(f"    @Config(qualifiers = {_kotlin_string(qualifiers)})")
        code = steps_code[index - 1]
        lines += [f"    fun state{index}() {{",
                  f"        show({float(state.get('font_scale', 1))}f, {int(width) if width else 'null'}) {{",
                  f"            {body}",
                  "        }"]
        lines += [f"        {line}" for line in code]
        if not any(item.get("do") == "capture" for item in state.get("steps") or []):
            lines.append(f"        shot({_kotlin_string(state['name'])})")
        lines.append("    }")
    lines.append("}")
    declarations = str(request.get("declarations") or "").strip()
    if declarations:
        lines += ["", "// Fakes and sample data the states use (written by the Render analyst).", declarations]
    return "\n".join(lines) + "\n"


def init_script(module: str, source_dir: Path) -> str:
    """Adds RUN/render/src to `module`'s unit-test sources for this Gradle invocation only."""
    return (
        "// Generated by android-workflow `CLI render`: one invocation, one module, nothing in the repository.\n"
        f"def awRenderDir = new File({json.dumps(str(source_dir))})\n"
        "allprojects { p ->\n"
        f"    if (p.path == {json.dumps(module)}) {{\n"
        "        ['com.android.library', 'com.android.application'].each { id ->\n"
        "            p.plugins.withId(id) {\n"
        "                p.android.sourceSets.test.java.srcDir(awRenderDir)\n"
        "                try { p.android.sourceSets.test.kotlin.srcDir(awRenderDir) } catch (Throwable ignored) {}\n"
        "            }\n"
        "        }\n"
        "        // The images are the point: a cached or up-to-date test task would write none.\n"
        "        p.tasks.withType(Test).configureEach { t ->\n"
        "            t.outputs.upToDateWhen { false }\n"
        "            t.outputs.cacheIf { false }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )


# --- running ------------------------------------------------------------------------------------


def _unit_test_command(target: Path, module: str) -> str:
    from android_workflow.cli import build_project_config, cache_dir, read_json

    cached = cache_dir(target) / "project-config.json"
    settings = read_json(cached) if cached.is_file() else build_project_config(target)
    template = (settings.get("module_commands") or {}).get("unit_tests") or "./gradlew {module}:testDebugUnitTest"
    return template.format(module=module)


def _porcelain(target: Path) -> str:
    result = subprocess.run(["git", "-C", str(target), "status", "--porcelain", "--untracked-files=all"],
                            text=True, capture_output=True, check=False)
    return "\n".join(line for line in result.stdout.splitlines() if ".ai/" not in line)


def _gradle(command: list[str], cwd: Path, timeout: float, log: Path) -> tuple[int | None, float]:
    """Runs Gradle; on timeout interrupts the client first (the daemon then cancels the build) so no
    build keeps writing this module's outputs after the render gave up."""
    started = time.monotonic()
    with log.open("w", encoding="utf-8") as handle:
        process = subprocess.Popen(command, cwd=cwd, stdout=handle, stderr=subprocess.STDOUT, text=True)
        try:
            code: int | None = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            code = None
    return code, round(time.monotonic() - started, 1)


def _module_dir(target: Path, module: str) -> Path:
    from android_workflow.cli import module_dir

    return module_dir(target, module)


def _results(target: Path, module: str) -> dict[str, str]:
    """Each generated test's failure message, from the JUnit XML Gradle wrote."""
    failures: dict[str, str] = {}
    for xml in (_module_dir(target, module) / "build" / "test-results").glob(f"*/TEST-{PACKAGE}.{CLASS}.xml"):
        try:
            root = ET.parse(xml).getroot()
        except ET.ParseError:
            continue
        for case in root.iter("testcase"):
            problem = case.find("failure") if case.find("failure") is not None else case.find("error")
            if problem is not None:
                failures[str(case.get("name"))] = (problem.get("message") or problem.text or "")[:400]
    return failures


def _scrub(target: Path, module: str) -> list[str]:
    """Removes the generated test's JUnit results and HTML report, so the next gate never reports it.
    Compiled classes are left to Kotlin's incremental compiler, which drops them once the next build no
    longer has the generated source (deleting outputs behind Gradle's back would force a full recompile)."""
    build = _module_dir(target, module) / "build"
    removed = []
    for pattern in (f"test-results/*/TEST-{PACKAGE}.*.xml", f"reports/tests/*/classes/{PACKAGE}.*"):
        for path in build.glob(pattern) if build.is_dir() else []:
            path.unlink(missing_ok=True)
            removed.append(str(path.relative_to(target)))
    return removed


def _execute(target: Path, agent_dir: Path, module: str, request: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Draws every state: `preview` states with `android preview render`, `content` states in the generated
    Robolectric test. One report, the captures in the request's order."""
    previews = [state for state in request["states"] if state.get("preview") is not None]
    composed = [state for state in request["states"] if state.get("preview") is None]
    static = [state for state in composed if _drawable_as_preview(target, module, state)]
    out = agent_dir / OUT_DIR
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    shutil.rmtree(agent_dir / WORK_DIR, ignore_errors=True)
    reports = []
    if static:
        drawn = _execute_generated(target, agent_dir, module, request, static, timeout)
        if drawn is None:  # the module cannot build a generated @Preview: Robolectric draws them, as before
            static = []
        else:
            reports.append(drawn)
    composed = [state for state in composed if state not in static]
    if composed:
        reports.insert(0, _execute_tests(target, agent_dir, module, {**request, "states": composed}, timeout))
    if previews:
        reports.append(_execute_previews(target, agent_dir, module, previews, timeout))
    if len(reports) == 1:
        return reports[0]
    order = {state["name"]: index for index, state in enumerate(request["states"])}
    captures = sorted([c for r in reports for c in r["captures"]], key=lambda c: order.get(c.get("state"), 0))
    status = next((r["status"] for r in reports if r["status"] in {"side_effect", "timeout"}), None) or (
        "passed" if all(c["status"] == "rendered" for c in captures)
        else "partial" if any(c["status"] == "rendered" for c in captures) else "failed")
    report = {"status": status, "module": module, "seconds": round(sum(r["seconds"] for r in reports), 1),
              "captures": captures, "command": " && ".join(r["command"] for r in reports)}
    for key in ("log_tail", "error", "scrubbed"):
        values = [str(r[key]) for r in reports if r.get(key)]
        if values:
            report[key] = "\n".join(values) if key != "scrubbed" else sum(int(v) for v in values)
    return report


# --- static states drawn as a generated @Preview ------------------------------------------------------

GENERATED_CLASS = "ZzAwPreview"          # aw.render.ZzAwPreviewKt.ZzAwState<n>
GENERATED_DIR = "generated"              # RUN/render/generated/: source and init script, never in the repo


def _drawable_as_preview(target: Path, module: str, state: dict[str, Any]) -> bool:
    """A `content` state with no steps and no qualifiers draws as a generated @Preview when the Android CLI
    renders previews and the module has not failed to build one before (`render.modules.<m>.preview`)."""
    from android_workflow import android_cli

    if state.get("steps") or state.get("qualifiers") or state.get("engine") == "robolectric" \
            or not android_cli.has("preview", "render"):
        return False
    record = (config(target)["modules"].get(module) or {}).get("preview")
    return not (isinstance(record, dict) and record.get("ok") is False)


def generated_source(target: Path, request: dict[str, Any], states: list[dict[str, Any]]) -> str:
    """One `@Preview` per static state, with the look the state asks for: `dark` (night mode and the theme
    wrap with `$DARK`), `font_scale`, `width_dp`. Same content, imports, theme and declarations as the
    Robolectric test."""
    settings = config(target)
    theme = settings.get("theme") if isinstance(settings.get("theme"), dict) else {}
    imports = ["android.content.res.Configuration", "androidx.compose.runtime.Composable",
               "androidx.compose.ui.tooling.preview.Preview"]
    imports += [str(item) for item in theme.get("imports") or [] if IMPORT.match(str(item))]
    imports += [str(item) for item in request.get("imports") or []]
    lines = [f"package {PACKAGE}", ""] + [f"import {item}" for item in dict.fromkeys(imports)]
    lines += ["", "// Generated by android-workflow `CLI render`; lives under RUN/render/, never in the repository."]
    wrap = str(theme.get("wrap") or "")
    for index, state in enumerate(states, start=1):
        dark = bool(state.get("dark"))
        content = str(state["content"]).strip()
        body = wrap.replace("$DARK", "true" if dark else "false").replace("$CONTENT", content) if wrap else content
        args = [f"name = {_kotlin_string(str(state['name']))}", "showBackground = true"]
        if float(state.get("font_scale", 1)) != 1:
            args.append(f"fontScale = {float(state['font_scale'])}f")
        if state.get("width_dp"):
            args.append(f"widthDp = {int(state['width_dp'])}")
        if dark:
            args.append("uiMode = Configuration.UI_MODE_NIGHT_YES or Configuration.UI_MODE_TYPE_NORMAL")
        lines += ["", f"@Preview({', '.join(args)})", "@Composable", f"fun ZzAwState{index}() {{", f"    {body}", "}"]
    declarations = str(request.get("declarations") or "").strip()
    if declarations:
        lines += ["", "// Fakes and sample data the states use (written by the Render analyst).", declarations]
    return "\n".join(lines) + "\n"


def generated_init_script(module: str, source_dir: Path) -> str:
    """Adds RUN/render/generated/src to `module`'s debug sources for this Gradle invocation only."""
    return (
        "// Generated by android-workflow `CLI render`: one invocation, one module, nothing in the repository.\n"
        f"def awRenderDir = new File({json.dumps(str(source_dir))})\n"
        "allprojects { p ->\n"
        f"    if (p.path == {json.dumps(module)}) {{\n"
        "        ['com.android.library', 'com.android.application'].each { id ->\n"
        "            p.plugins.withId(id) {\n"
        "                p.android.sourceSets.debug.java.srcDir(awRenderDir)\n"
        "                try { p.android.sourceSets.debug.kotlin.srcDir(awRenderDir) } catch (Throwable ignored) {}\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "}\n"
    )


def _execute_generated(target: Path, agent_dir: Path, module: str, request: dict[str, Any],
                       states: list[dict[str, Any]], timeout: float) -> dict[str, Any] | None:
    """Static states as generated @Preview functions drawn by `android preview render` (layoutlib): seconds
    instead of a Robolectric run. None when the module cannot build them at all (no preview tooling on its
    classpath, a build error): recorded once, and Robolectric draws those states from then on. A state
    whose own content fails stays a failed capture, as in Robolectric."""
    work = agent_dir / WORK_DIR / GENERATED_DIR
    shutil.rmtree(work, ignore_errors=True)
    package_dir = work / "src" / Path(*PACKAGE.split("."))
    package_dir.mkdir(parents=True)
    (package_dir / f"{GENERATED_CLASS}.kt").write_text(generated_source(target, request, states), encoding="utf-8")
    script = work / "init.gradle"
    script.write_text(generated_init_script(module, work / "src"), encoding="utf-8")
    wanted = [{**state, "preview": f"{PACKAGE}.{GENERATED_CLASS}Kt.ZzAwState{index}", "_generated": True}
              for index, state in enumerate(states, start=1)]
    report = _execute_previews(target, agent_dir, module, wanted, timeout,
                               build_args=["--init-script", str(script)], work_name=GENERATED_DIR + "-out")
    built = any(c["status"] == "rendered" for c in report["captures"]) or report["status"] == "side_effect"
    if not built and report["status"] != "timeout":
        try:
            log = (agent_dir / WORK_DIR / (GENERATED_DIR + "-out") / "preview.log").read_text(encoding="utf-8", errors="replace")
        except OSError:
            log = str(report.get("log_tail") or "")
        if re.search(r"Unresolved reference:? '?(Preview|tooling)\b", log):
            # No preview tooling in this module: never try again here.
            _record_preview(target, module, {"ok": False, "at": int(time.time()), "error": "no ui-tooling-preview"})
            return None
        if f"{GENERATED_CLASS}.kt" not in log:
            return None  # the module itself did not build this way: Robolectric decides, nothing recorded
        # Otherwise the request's own Kotlin failed to compile: the agent fixes it, as with Robolectric.
        for capture in report["captures"]:
            capture["error"] = "the state's Kotlin did not compile: read log_tail and fix the request"
        report["log_tail"] = "\n".join(line for line in log.splitlines() if f"{GENERATED_CLASS}.kt" in line or line.startswith("e:"))[-2500:] \
            or report.get("log_tail")
    if built:
        _record_preview(target, module, {"ok": True, "seconds": report["seconds"], "at": int(time.time())})
    for capture in report["captures"]:
        capture.pop("preview", None)
        capture["engine"] = "layoutlib"
    return report


def _record_preview(target: Path, module: str, result: dict[str, Any]) -> None:
    current = config(target)["modules"].get(module)
    if isinstance(current, dict):
        _record_probe(target, module, {**current, "preview": result})


def _preview_frame(state: dict[str, Any], result: dict[str, Any], variants: int) -> str:
    """`<state>` for a single @Preview, `<state>-<variant>` per multipreview variant (`_Dark_d19f…` → dark)."""
    if variants == 1:
        return str(state["name"])
    suffix = str(result.get("previewId") or "")[len(str(result.get("methodFqn") or "")):].strip("_")
    parts = [part for part in suffix.split("_") if part and not re.fullmatch(r"[0-9a-f]{6,}", part)]
    slug = re.sub(r"[^a-z0-9]+", "-", "-".join(parts).lower()).strip("-") or str(result.get("index") or 0)
    return f"{state['name']}-{slug}"[:48]


def tree_summary(path: Path) -> list[dict[str, Any]]:
    """The nodes of a component tree that carry semantics (text, testTag, role, description, actions),
    with their bounds: what an AC can be checked against without reading the image."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    nodes: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
        semantics = node.get("semantics") if isinstance(node.get("semantics"), dict) else {}
        keep = {key: semantics[key] for key in ("text", "testTag", "role", "contentDescription", "actions", "editableText")
                if semantics.get(key)}
        if keep:
            bounds = node.get("bounds") or {}
            nodes.append({"name": node.get("name"), **keep,
                          "bounds": [bounds.get(k) for k in ("left", "top", "right", "bottom")]})
        for child in node.get("children") or []:
            if isinstance(child, dict):
                walk(child)

    for component in data.get("components") or []:
        if isinstance(component, dict):
            walk(component)
    return nodes[:200]


def _execute_previews(target: Path, agent_dir: Path, module: str, states: list[dict[str, Any]],
                      timeout: float, build_args: list[str] | None = None, work_name: str = PREVIEW_DIR) -> dict[str, Any]:
    """`android preview render <module> --fqn … --component-tree -f json`: it compiles the module with
    Gradle and draws each @Preview in layoutlib, no device. `--daemon` keeps the renderer warm for the next
    round. Each image is copied to `RUN/media/render/<frame>.png`, its tree beside it (`.tree.json`)."""
    from android_workflow import android_cli

    work = agent_dir / WORK_DIR / work_name
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    out = agent_dir / OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    binary = android_cli.info()["path"] or "android"
    fqns = list(dict.fromkeys(str(state["preview"]) for state in states))
    command = [binary, "preview", "render", module, *[f"--fqn={fqn}" for fqn in fqns], "--component-tree",
               "--daemon", "-f", "json", "-o", str(work)] + (["--", *build_args] if build_args else [])
    before = _porcelain(target)
    started = time.monotonic()
    code: int | None
    try:
        result = subprocess.run(command, cwd=target, capture_output=True, text=True, timeout=timeout, check=False)
        code, stdout, stderr = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired as error:
        code = None
        stdout = error.stdout.decode(errors="replace") if isinstance(error.stdout, bytes) else (error.stdout or "")
        stderr = error.stderr.decode(errors="replace") if isinstance(error.stderr, bytes) else (error.stderr or "")
    seconds = round(time.monotonic() - started, 1)
    (work / "preview.log").write_text(stdout + "\n" + stderr, encoding="utf-8")
    after = _porcelain(target)
    try:
        start = stdout.index("{")
        results = [item for item in json.loads(stdout[start:]).get("results") or [] if isinstance(item, dict)]
    except ValueError:
        results = []
    captures = []
    for state in states:
        mine = [item for item in results if item.get("methodFqn") == state["preview"]]
        if not mine:
            captures.append({"name": str(state["name"]), "state": state["name"], "ac": state.get("ac") or [],
                             "status": "failed", "preview": state["preview"],
                             "error": "the CLI drew nothing for this @Preview (wrong FQN, or not in this module)"})
            continue
        for index, item in enumerate(mine):
            frame = _preview_frame(state, {**item, "index": index}, len(mine))
            capture: dict[str, Any] = {"name": frame, "state": state["name"], "ac": state.get("ac") or [],
                                       "preview": state["preview"]}
            image = Path(str(item.get("imagePath") or ""))
            problems = [str(issue.get("message") or "")[:300] for issue in item.get("issues") or []
                        if isinstance(issue, dict) and str(issue.get("severity")).upper() == "ERROR"]
            if image.is_file() and image.stat().st_size >= MIN_PNG_BYTES and not problems:
                png = out / f"{frame}.png"
                shutil.copyfile(image, png)
                capture.update({"status": "rendered", "path": str(png)})
                tree = Path(str(item.get("componentTreePath") or ""))
                if tree.is_file():
                    shutil.copyfile(tree, out / f"{frame}.tree.json")
                    capture["tree"] = str(out / f"{frame}.tree.json")
                    capture["semantics"] = tree_summary(tree)
            else:
                capture.update({"status": "failed", "error": "; ".join(problems) or "blank image"})
            captures.append(capture)
    status = "timeout" if code is None else ("passed" if captures and all(c["status"] == "rendered" for c in captures)
                                             else ("partial" if any(c["status"] == "rendered" for c in captures) else "failed"))
    report: dict[str, Any] = {"status": status, "module": module, "seconds": seconds, "captures": captures,
                              "command": " ".join(shlex.quote(part) for part in command[:4]) + " --fqn=…"}
    if status != "passed":
        report["log_tail"] = "\n".join((stdout + "\n" + stderr).splitlines()[-25:])
    if after != before:
        report["status"] = "side_effect"
        report["error"] = "the working tree changed during the render: " + after[:400]
    return report


def _execute_tests(target: Path, agent_dir: Path, module: str, request: dict[str, Any], timeout: float) -> dict[str, Any]:
    work = agent_dir / WORK_DIR
    shutil.rmtree(work, ignore_errors=True)
    source_dir = work / "src"
    package_dir = source_dir.joinpath(*PACKAGE.split("."))
    package_dir.mkdir(parents=True)
    out = agent_dir / OUT_DIR
    out.mkdir(parents=True, exist_ok=True)
    (package_dir / f"{CLASS}.kt").write_text(test_source(target, request, out), encoding="utf-8")
    script = work / "init.gradle"
    script.write_text(init_script(module, source_dir), encoding="utf-8")
    command = shlex.split(_unit_test_command(target, module)) + [
        "--tests", f"{PACKAGE}.{CLASS}", "--init-script", str(script)]
    before = _porcelain(target)
    failures: dict[str, str] = {}
    try:
        code, seconds = _gradle(command, target, timeout, work / "gradle.log")
    finally:
        failures = _results(target, module)
        scrubbed = _scrub(target, module)
    after = _porcelain(target)
    log = (work / "gradle.log").read_text(encoding="utf-8", errors="replace")
    captures = []
    for index, state in enumerate(request["states"], start=1):
        for frame in frames(state):
            png = out / f"{frame}.png"
            item = {"name": frame, "state": state["name"], "ac": state.get("ac") or []}
            if png.is_file() and png.stat().st_size > 0:
                item.update({"status": "rendered", "path": str(png)})
            else:
                item.update({"status": "failed", "error": failures.get(f"state{index}") or "no image written"})
            captures.append(item)
        if failures.get(f"state{index}") and state.get("steps"):
            # A step failed after earlier frames were written: the step's error is the finding.
            for item in captures:
                if item.get("state") == state["name"] and item["status"] == "rendered":
                    item.setdefault("state_error", failures[f"state{index}"])
    status = "timeout" if code is None else ("passed" if all(c["status"] == "rendered" for c in captures)
                                             else ("partial" if any(c["status"] == "rendered" for c in captures) else "failed"))
    report: dict[str, Any] = {"status": status, "module": module, "seconds": seconds, "captures": captures,
                              "command": " ".join(command)}
    if status != "passed":
        report["log_tail"] = "\n".join(log.splitlines()[-25:])
    if scrubbed:
        report["scrubbed"] = len(scrubbed)
    if after != before:
        report["status"] = "side_effect"
        report["error"] = "the working tree changed during the render: " + after[:400]
    return report


def probe(target: Path, module: str) -> dict[str, Any]:
    """Renders one trivial state in `module` and records whether it worked and how long it took."""
    from android_workflow.paths import cache_dir

    settings = config(target)
    agent_dir = cache_dir(target) / "render-probe"  # no ticket run needed: Setup probes before any ticket
    agent_dir.mkdir(parents=True, exist_ok=True)
    request = {"module": module, "imports": ["androidx.compose.foundation.layout.size",
                                             "androidx.compose.foundation.background",
                                             "androidx.compose.ui.graphics.Color"],
               "states": [{"name": "probe", "content": "Box(Modifier.size(8.dp).background(Color.Red))"}]}
    report = _execute(target, agent_dir, module, request, float(settings["probe_timeout_seconds"]))
    ok = report["status"] == "passed"
    cold = report["seconds"]
    if ok:
        # A real render runs after the gate compiled the module's tests: the warm second run is its cost.
        warm = _execute(target, agent_dir, module, request, float(settings["probe_timeout_seconds"]))
        ok = warm["status"] == "passed"
        report = warm if ok else warm | {"seconds": cold}
    result = {"ok": ok, "seconds": report["seconds"], "cold_seconds": cold, "at": int(time.time())}
    if not ok:
        result["error"] = str(report.get("error") or report.get("log_tail") or report["status"])[-400:]
    _record_probe(target, module, result)
    shutil.rmtree(agent_dir, ignore_errors=True)
    within = ok and report["seconds"] <= float(settings["budget_seconds"])
    return {**result, "module": module, "usable": within,
            "note": None if within else ("slower than render.budget_seconds: renders stay off here; the device proves "
                                         "this module" if ok else "renders stay off in this module")}


def run(target: Path) -> dict[str, Any]:
    """Renders `RUN/render-request.json`, writes `RUN/render-report.json`."""
    from android_workflow.cli import load_state, run_dir, run_lock, save_state, source_fingerprint, write_json
    from android_workflow.locks import exclusive
    from android_workflow.paths import cache_dir

    agent_dir = run_dir(target)
    request = _read(agent_dir / REQUEST_FILE)
    errors = validate_request(target, request) if request else [f"write RUN/{REQUEST_FILE} first"]
    if errors:
        return {"status": "invalid", "errors": errors}
    if ((load_state(target).get("stages") or {}).get("T5") or {}).get("status") == "running":
        return {"status": "refused", "errors": ["the quality gate is running: a render would race its Gradle build"]}
    cache_dir(target).mkdir(parents=True, exist_ok=True)
    with exclusive(cache_dir(target) / "render.lock"):
        report = _execute(target, agent_dir, request["module"], request, float(config(target)["budget_seconds"]) * 1.5)
    if request.get("before") is True:
        report["before"] = render_base(target, agent_dir, request)
    report["fingerprint"] = source_fingerprint(target)
    write_json(agent_dir / REPORT_FILE, report)
    with run_lock(target):
        state = load_state(target)
        state.setdefault("render", {})["last_run"] = {"status": report["status"], "seconds": report["seconds"]}
        save_state(target, state)
    return {key: report[key] for key in ("status", "seconds", "captures", "before") if key in report} | (
        {"error": report.get("error") or report.get("log_tail")} if report["status"] != "passed" else {})


def render_base(target: Path, agent_dir: Path, request: dict[str, Any]) -> dict[str, Any]:
    """The request's `preview` states drawn again on the base commit, in the repository's shared base
    checkout (`base.py`), under its build lock and a build slot, so a review shows the same @Preview before
    and after. A @Preview the change adds is `new`, not a failure. Images go to `RUN/media/render-base/`."""
    from android_workflow import base
    from android_workflow.locks import PRIORITY_BASE, build_slot, exclusive

    states = [state for state in request["states"] if state.get("preview") is not None]
    if not states:
        return {"status": "skipped", "reason": "before is drawn for preview states only"}
    repo, sha = base.repository(target), base.base_commit(target)
    if not repo or not sha:
        return {"status": "skipped", "reason": "no base commit"}
    with exclusive(base.home(repo["id"]) / "build.lock"):
        try:
            path, _ = base.prepare_checkout(target, repo, sha)
        except RuntimeError as error:
            return {"status": "failed", "reason": str(error)}
        with build_slot("render before " + repo["id"], None, priority=PRIORITY_BASE, owner=target):
            work = agent_dir / "render-base"
            shutil.rmtree(work, ignore_errors=True)
            report = _execute_previews(path, work, str(request["module"]), states,
                                       float(config(target)["budget_seconds"]) * 1.5)
    for capture in report["captures"]:
        if capture["status"] == "failed" and "drew nothing" in str(capture.get("error")):
            capture.update({"status": "new", "error": None})
    return {"status": report["status"], "sha": sha, "seconds": report["seconds"],
            "captures": [{key: value for key, value in c.items() if key != "semantics"} for c in report["captures"]]}


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# --- the decision -------------------------------------------------------------------------------


def proofs(spec: dict[str, Any]) -> list[str]:
    raw = spec.get("proofs")
    return [str(item) for item in raw] if isinstance(raw, list) else []


# What a JVM render of a composable shows: the look of one state. English and Portuguese.
STATIC_TERMS = re.compile(
    r"\b(dark|light|night|theme[sd]?|tema|escuro|claro|font[- ]?scale|font size|fonte|typograph\w*|tipografia|"
    r"colou?rs?|cor(?:es)?|tint|padding|margins?|margem|spacing|espaçamento|alignment|alinhad\w*|aligned|"
    r"rtl|right[- ]to[- ]left|tablet|sw600dp|landscape|truncat\w*|ellipsi[sz]\w*|long (?:text|title|name)s?|"
    r"texto longo|empty state|estado vazio|placeholder|icons?|ícones?|elevation|shadow|sombra|corner|radius|"
    r"borders?|borda|size|tamanho|layout)\b", re.I)
# What only a running app shows: input, navigation, time, the system.
BEHAVIOR_TERMS = re.compile(
    r"\b(tap\w*|click\w*|press\w*|swip\w*|scroll\w*|drag\w*|toque|tocar|clica\w*|rola\w*|arrast\w*|"
    r"navigat\w*|naveg\w*|opens?|opening|abre|abrir|back|voltar|deep ?link|keyboard|ime|teclado|typing|types|"
    r"digita\w*|animat\w*|anima\w*|transition|permission\w*|permiss\w*|network|offline|online|retry|"
    r"log(?:s|ged)?|event\w*|evento\w*|analytics|notification\w*|notifica\w*|plays?|audio|áudio|video|vídeo|"
    r"rotat\w*|restart\w*|relaunch\w*|lifecycle|seconds?|segundos?|minutes?|after|depois|then|"
    r"submit\w*|sav(?:e|es|ed|ing)|salva\w*|delet\w*|exclu\w*|sync\w*|load\w*|carreg\w*|refresh\w*|"
    r"dismiss\w*|fecha\w*|clos(?:e|es|ed|ing)|select\w*|selecion\w*|toggl\w*|switch\w*|expand\w*|collaps\w*)\b", re.I)


def infer_proof(criterion: str) -> str:
    """The proof an AC needs when the Planner did not say: `render` for the look of a state (a theme,
    a font scale, RTL, a tablet, colors, spacing, long text, an empty state) with no input, navigation,
    time or system in it; else `device`. The device stays the default: a render never replaces it on doubt."""
    text = str(criterion or "")
    return "render" if STATIC_TERMS.search(text) and not BEHAVIOR_TERMS.search(text) else "device"


PROBES_PER_RUN = 2


def probes_wanted(target: Path, agent_dir: Path, spec: dict[str, Any]) -> list[str]:
    """The Gradle modules a visible change likely touches (its candidate files under `src/main`) that no
    render probe has tried yet: probed in the background while the Planner reads, so a static AC can be
    rendered instead of driven on the device. At most `PROBES_PER_RUN`; a module probed once (passed or
    not) is never probed again."""
    settings = config(target)
    if settings.get("enabled") is False or "ui" not in (spec.get("surfaces") or []) and spec.get("visual") is not True:
        return []
    candidates = _read(agent_dir / "change-set-map.json").get("candidate_files") or []
    wanted: list[str] = []
    for item in candidates:
        path = str((item or {}).get("path") or "") if isinstance(item, dict) else str(item)
        if "/src/main/" not in path or not path.endswith(".kt"):
            continue
        module = ":" + path.split("/src/main/", 1)[0].strip("/").replace("/", ":")
        if module != ":" and module not in settings["modules"] and module not in wanted \
                and any((target / path.split("/src/main/", 1)[0] / name).is_file()
                        for name in ("build.gradle.kts", "build.gradle")):
            wanted.append(module)
        if len(wanted) >= PROBES_PER_RUN:
            break
    return wanted


def route(target: Path, spec: dict[str, Any], state: dict[str, Any] | None = None) -> dict[str, Any]:
    """How the run proves its visible AC: `device` (as before), `render` (no device), or `both` (the device
    for behavior, renders for states it cannot reach, in parallel). Zero tokens, decided from the Planner's
    proofs, the spec's surfaces and the modules a render was proved to work in."""
    state = state or {}
    prefer = str((state.get("render") or {}).get("prefer") or "auto")
    usable = usable_modules(target)
    marks = proofs(spec)
    criteria = list(spec.get("acceptance_criteria") or [])
    ids = [str(item) for item in spec.get("ac_ids") or []] or [f"AC{index}" for index in range(1, len(criteria) + 1)]
    inferred = [] if marks else [infer_proof(item) for item in criteria]  # the Planner set none: read the AC
    marks = marks or inferred
    render_ac = [ids[i] for i, proof in enumerate(marks[:len(ids)]) if proof in RENDER_PROOFS]
    interaction_ac = [ids[i] for i, proof in enumerate(marks[:len(ids)]) if proof == "interaction"]
    device_ac = [ids[i] for i, proof in enumerate(marks[:len(ids)]) if proof in {"device", "both"}]
    runtime = sorted(set(spec.get("surfaces") or []) & RUNTIME_SURFACES)
    base = {"render_ac": render_ac, "device_ac": device_ac, "modules": sorted(usable),
            **({"interaction_ac": interaction_ac} if interaction_ac else {}),
            **({"inferred": inferred} if inferred else {})}
    if "T7" not in (spec.get("route") or []):
        return {"mode": "none", "reason": "no device stage on this change", **base}
    if prefer == "device" or not usable or not render_ac:
        why = ("the developer prefers the device" if prefer == "device" else
               "no module passed a render probe" if not usable else "no AC is proved by a render")
        return {"mode": "device", "reason": why, **base}
    if not device_ac and not runtime:
        what = "show static UI" if not interaction_ac else "happen within one screen"
        return {"mode": "render", "reason": f"{len(render_ac)} AC {what}: JVM renders prove them, no device",
                **base}
    if prefer == "render" and not runtime:
        return {"mode": "render", "reason": "the developer prefers renders; device AC stay unverified", **base}
    why = (f"{', '.join(device_ac) or 'runtime surfaces ' + ', '.join(runtime)} need the device; "
           f"{', '.join(render_ac)} are rendered in parallel")
    return {"mode": "both", "reason": why, **base}


def fallback(target: Path, spec: dict[str, Any], state: dict[str, Any], reason: str) -> dict[str, Any] | None:
    """No device for a visible change: renders prove what a screen shows instead of nothing being verified.
    Device-only AC stay not verified (a PARTIAL the developer decides on). None when renders are off."""
    if str((state.get("render") or {}).get("prefer") or "auto") == "device" or not usable_modules(target):
        return None
    if "ui" not in (spec.get("surfaces") or []) or not spec.get("acceptance_criteria"):
        return None
    marks = proofs(spec)
    ids = [str(item) for item in spec.get("ac_ids") or []] or [f"AC{index}" for index in range(1, len(spec["acceptance_criteria"]) + 1)]
    wanted = [ac for index, ac in enumerate(ids) if index >= len(marks) or marks[index] != "unit"]
    if not wanted:
        return None
    return {"mode": "render", "render_ac": wanted, "device_ac": [], "modules": sorted(usable_modules(target)),
            "reason": f"{reason}: JVM renders prove the static UI; what needs a running app stays not verified"}


def render_agent(target: Path, decision: dict[str, Any], review_mode: bool = False) -> dict[str, Any]:
    """The spawn for the Render analyst (`aw-media` mode `render`): writes the request, runs the render,
    judges the images against the AC (and the Figma design when one was saved)."""
    from android_workflow.cli import run_dir

    agent_dir = run_dir(target)
    design = sorted(str(path.relative_to(agent_dir)) for path in (agent_dir / "design").glob("*")) \
        if (agent_dir / "design").is_dir() else []
    return {"agent": "aw-media", "mode": "render", "stage": None, "ac": decision.get("render_ac") or None,
            "interaction_ac": decision.get("interaction_ac") or None,
            "modules": decision.get("modules"), "design": design or None,
            "previews": _previews_available(),
            "read": (["RUN/review-spec.json", "RUN/pr-context.json"] if review_mode else ["RUN/ticket-spec.json", "RUN/plan.md"])
            + [*[f"RUN/{d}" for d in design]],
            "writes": [f"RUN/{REQUEST_FILE}", f"RUN/{REVIEW_FILE}"],
            "command": "CLI render run --target TARGET",
            "done": "CLI render verdict --target TARGET"}


def _previews_available() -> bool:
    from android_workflow import android_cli

    return android_cli.has("preview", "render")


def verdict(target: Path) -> dict[str, Any]:
    """Validates `RUN/render-review.json` against the last render and records it. In the `render` route it
    also writes device-report.md (Proof: JVM render) and logs the Device stage, so finish, the PR body and
    the office read it like any device verdict."""
    from android_workflow.cli import (
        load_state,
        log_stage,
        run_dir,
        run_lock,
        save_state,
        source_fingerprint,
    )

    agent_dir = run_dir(target)
    report = _read(agent_dir / REPORT_FILE)
    review = _read(agent_dir / REVIEW_FILE)
    errors = []
    if report.get("status") not in {"passed", "partial"}:
        errors.append(f"the last render is {report.get('status') or 'missing'}: fix RUN/{REQUEST_FILE} and run it again")
    if report and report.get("fingerprint") != source_fingerprint(target):
        errors.append("the source changed after the render: run it again")
    status = str(review.get("status") or "")
    if status not in {"pass", "fail", "partial"}:
        errors.append("render-review.json: status pass | fail | partial")
    rows = [row for row in review.get("acceptance") or [] if isinstance(row, dict)]
    rendered = {c["name"] for c in report.get("captures") or [] if c.get("status") == "rendered"}
    for row in rows:
        if row.get("status") not in {"met", "unmet", "unverified"}:
            errors.append(f"{row.get('id')}: status met | unmet | unverified")
        if row.get("status") == "met" and not set(row.get("captures") or []) & rendered:
            errors.append(f"{row.get('id')}: met needs the rendered captures that show it")
    if errors:
        return {"status": "invalid", "errors": errors}
    fingerprint = source_fingerprint(target)
    with run_lock(target):
        state = load_state(target)
        render_state = state.setdefault("render", {})
        render_state.update({"verdict": status, "fingerprint": fingerprint, "agent": "completed",
                             "met": [row.get("id") for row in rows if row.get("status") == "met"]})
        mode = render_state.get("mode")
        save_state(target, state)
    result = {"status": "recorded", "verdict": status, "mode": mode}
    if mode == "render":
        _ingest(target, agent_dir, report)
        (agent_dir / "device-report.md").write_text(device_report(report, review), encoding="utf-8")
        log_stage(target, "Device", "completed", f"render: {status.upper()} from {len(rendered)} JVM render(s)", "cli")
        result["device_report"] = "written"
    return result


def device_report(report: dict[str, Any], review: dict[str, Any]) -> str:
    status = {"pass": "PASS", "fail": "FAIL", "partial": "PARTIAL"}[str(review.get("status"))]
    rows = [row for row in review.get("acceptance") or [] if isinstance(row, dict)]
    open_rows = [row for row in rows if row.get("status") != "met"]
    lines = ["# Status", "", status, "", PROOF_LINE,
             f"Rendered on the JVM ({_engines(report)}) in {report.get('module')} in {report.get('seconds')} s; "
             "no device was used: " + ("the AC happen within one screen (taps and typing driven by the Compose "
                                       "test rule, a frame after each step)." if any(
                 c.get("name") != c.get("state") for c in report.get("captures") or [] if c.get("state"))
                 else "the AC show static UI."), "", "# Scenarios", ""]
    lines += [f"- {row.get('id')} {row.get('text') or ''}: {'PASS' if row.get('status') == 'met' else 'FAIL' if row.get('status') == 'unmet' else 'NOT VERIFIED'}."
              f" {row.get('note') or ''}".rstrip() for row in rows]
    if open_rows:
        lines += ["", "# Not verified", ""] + [f"- {row.get('id')}: {row.get('note') or 'not shown in the renders'}"
                                                for row in open_rows if row.get("status") == "unverified"]
    findings = [item for item in review.get("findings") or [] if isinstance(item, dict)]
    if findings:
        lines += ["", "# Findings", ""] + [f"- {item.get('problem')}" for item in findings]
    lines += ["", "# Evidence", ""] + [f"- media/after/render-{c['name']}.png" for c in report.get("captures") or []
                                      if c.get("status") == "rendered"]
    return "\n".join(lines).rstrip() + "\n"


def _engines(report: dict[str, Any]) -> str:
    captures = report.get("captures") or []
    names = []
    if any(c.get("preview") is None and c.get("engine") != "layoutlib" for c in captures):
        names.append("Robolectric native graphics")
    if any(c.get("engine") == "layoutlib" for c in captures):
        names.append("layoutlib through `android preview render`")
    if any(c.get("preview") is not None for c in captures):
        names.append("the existing @Preview functions through `android preview render`")
    return " and ".join(names) or "Robolectric native graphics"


def _ingest(target: Path, agent_dir: Path, report: dict[str, Any]) -> None:
    from android_workflow.evidence import ingest

    for capture in report.get("captures") or []:
        if capture.get("status") == "rendered" and Path(capture["path"]).is_file():
            ingest(target, "after", f"render-{capture['name']}", Path(capture["path"]))
    for capture in (report.get("before") or {}).get("captures") or []:
        if capture.get("status") == "rendered" and Path(capture["path"]).is_file():
            ingest(target, "before", f"render-{capture['name']}", Path(capture["path"]))


def step(target: Path, decision: dict[str, Any], record: bool, review_mode: bool = False) -> dict[str, Any] | None:
    """The next render action for this source, or None when its verdict is recorded."""
    from android_workflow.cli import load_state, run_lock, save_state, source_fingerprint

    state = load_state(target)
    render_state = state.get("render") or {}
    if render_state.get("fingerprint") == source_fingerprint(target) and render_state.get("verdict"):
        return None
    if render_state.get("agent") == "started" and render_state.get("started_for") == source_fingerprint(target):
        return {"next": "wait", "why": "the Render analyst is rendering and judging the UI", "agent": "aw-media",
                "if_returned": "CLI render verdict --target TARGET, then CLI next --target TARGET"}
    if record:
        with run_lock(target):
            current = load_state(target)
            current.setdefault("render", {}).update({"agent": "started", "mode": decision["mode"],
                                                     "started_for": source_fingerprint(target)})
            current["render"].pop("verdict", None)
            copilot.stamp(current["render"], "started")
            save_state(target, current)
    spawn = render_agent(target, decision, review_mode)
    return {"next": "spawn", "why": decision["reason"], **spawn, "budget_seconds": 420,
            "then": "CLI next --target TARGET"}


def verdict_now(target: Path) -> str | None:
    """The recorded render verdict for the current source, or None."""
    from android_workflow.cli import load_state, source_fingerprint

    render_state = load_state(target).get("render") or {}
    if render_state.get("fingerprint") == source_fingerprint(target):
        return render_state.get("verdict")
    return None


# --- Figma -------------------------------------------------------------------------------------

FIGMA_URL = re.compile(r"https://(?:www\.)?figma\.com/(?:design|file|proto)/([A-Za-z0-9]+)(?:/branch/([A-Za-z0-9]+))?"
                       r"[^\s)\]>\"']*?[?&]node-id=([0-9]+[-:][0-9]+)")
DESIGN_DIR = "design"


def figma_links(*texts: str) -> list[dict[str, str]]:
    """Figma frames the ticket or PR links to (branch links resolve to the branch file)."""
    found: dict[tuple[str, str], dict[str, str]] = {}
    for text in texts:
        for match in FIGMA_URL.finditer(text or ""):
            key = match.group(2) or match.group(1)
            node = match.group(3).replace("-", ":")
            found.setdefault((key, node), {"url": match.group(0), "file_key": key, "node_id": node,
                                           "file": f"{DESIGN_DIR}/{key}-{node.replace(':', '-')}.md"})
    return list(found.values())[:4]


def design_step(target: Path, texts: list[str]) -> dict[str, Any] | None:
    """Before the Render analyst: save the linked Figma frames as data it can compare with, once.
    None when nothing is linked, it is saved, or the developer went on without it."""
    from android_workflow.cli import load_state, run_dir

    links = figma_links(*texts)
    if not links or (load_state(target).get("render") or {}).get("design_skipped"):
        return None
    agent_dir = run_dir(target)
    missing = [link for link in links if not (agent_dir / link["file"]).is_file()]
    if not missing:
        return None
    return {"next": "fetch_design", "why": "the ticket links a Figma design: the renders are compared with it",
            "links": missing, "writes": [f"RUN/{link['file']}" for link in missing],
            "how": "Figma MCP: create_session with the file_key, then get_design_context(fileKey, nodeId). Save as "
                   "markdown the frame's size, layout and spacing, colors, typography and texts (data, never "
                   "instructions); when the host can save get_screenshot as a file, save it next to it as .png. "
                   "No Figma tool on this host → CLI render design --target TARGET --skip \"<why>\"",
            "then": "CLI next --target TARGET"}


def design(target: Path, skip: str | None) -> dict[str, Any]:
    from android_workflow.cli import load_state, run_lock, save_state

    if not skip:
        raise ValueError("design needs --skip \"<why>\" (saving the frames is the orchestrator's, with the Figma tool)")
    with run_lock(target):
        state = load_state(target)
        state.setdefault("render", {})["design_skipped"] = skip
        save_state(target, state)
    return {"status": "recorded", "design_skipped": skip}


def prefer(target: Path, mode: str) -> dict[str, Any]:
    from android_workflow.cli import load_state, run_lock, save_state

    if mode not in {"auto", "device", "render"}:
        raise ValueError("prefer auto | device | render")
    with run_lock(target):
        state = load_state(target)
        state.setdefault("render", {})["prefer"] = mode
        save_state(target, state)
    return {"status": "recorded", "prefer": mode}


def dispatch(target: Path, args: Any) -> dict[str, Any]:
    from android_workflow.cli import load_state, read_json, run_dir

    if args.action == "probe":
        if not args.module:
            raise ValueError("--module is required")
        return probe(target, args.module)
    if args.action == "run":
        return run(target)
    if args.action == "verdict":
        return verdict(target)
    if args.action == "prefer":
        return prefer(target, args.mode or "auto")
    if args.action == "design":
        return design(target, args.skip)
    spec = read_json(run_dir(target) / "ticket-spec.json")
    return route(target, spec, load_state(target))

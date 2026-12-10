"""Maestro flows: the cheap way for the Device agent to start one, and the ones already written.

`scaffold` turns the Planner's navigation recipe into flow files under `RUN/media/flows/`: `_nav.yaml`
(launch and the recipe as numbered TODOs) and one flow per evidence name the recipe ends on, each
already capturing under that name. The agent fills in the selectors and runs `CLI device replay`;
that is less work than driving by hand with coordinates, and the next round replays it for free.

A ticket with nothing to see (audio, analytics events) gets `# aw-events:` lines in its flow: the
replay reads logcat while the flow runs and keeps only the matching lines, never the full log. The flow
stays a yaml, so it runs in the replay's single `maestro test` call.

`known` lists flows earlier tickets of this repository proved (their runs in this checkout and in
the main checkout, and the per-repository library a passing replay feeds), so navigation to a
screen another ticket already reached is copied, not rediscovered.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from android_workflow.paths import media_dir, run_dir, state_home, workflow_root

EVIDENCE_LINE = re.compile(r"(?i)\b(capture|evidence|screenshot|clip|record)\b")
EVIDENCE_NAME = re.compile(r"`([a-z0-9]+(?:-[a-z0-9]+)+)`")
RECIPE_HEADING = re.compile(r"(?i)\b(?:navigation|device) recipe")
KNOWN_LIMIT = 30


def recipe(plan: str) -> list[str]:
    """The navigation recipe's lines from `plan.md`: from its heading to the next heading."""
    lines = plan.splitlines()
    start = next((index for index, line in enumerate(lines) if RECIPE_HEADING.search(line)), None)
    if start is None:
        return []
    found = [lines[start]]
    stepped = False
    for line in lines[start + 1:]:
        step = bool(re.match(r"^\s*(\d+\.|-|\*)\s", line))
        stepped = stepped or bool(re.match(r"^\s*\d+\.\s", line))
        new_section = bool(line) and not line[0].isspace() and not step and stepped
        if line.startswith("#") or new_section:
            break  # the next heading, or a new paragraph once the numbered steps began
        found.append(line)
    while found and not found[-1].strip():
        found.pop()
    return found


def evidence_names(lines: list[str]) -> list[str]:
    names: list[str] = []
    for line in lines:
        if EVIDENCE_LINE.search(line):
            for name in EVIDENCE_NAME.findall(line):
                if name not in names and not name.endswith("gfxinfo"):  # a measurement, not a screen
                    names.append(name)
    return names


ACCOUNT_IN_PLAN = re.compile(r"(?i)\baccount:\s*`?([a-z0-9][a-z0-9_-]*)`?")


def accounts_named(lines: list[str], names: list[str]) -> dict[str, str]:
    """The account (`account: plus` in the recipe) each evidence name needs: the one on its own line, else
    the last one named before it (a step "as `free`: ..." covers the captures after it)."""
    found: dict[str, str] = {}
    current: str | None = None
    for line in lines:
        named = ACCOUNT_IN_PLAN.search(line)
        if named:
            current = named.group(1).lower()
        for name in EVIDENCE_NAME.findall(line):
            if name in names and current and name not in found:
                found[name] = current
    return found


def _compose_checks(agent_dir: Path) -> bool:
    """The run checks Compose cheaply (level 0 or more): stability and one traced replay per flow."""
    from android_workflow.perf_level import checks

    return checks(agent_dir)


def _perf_ticket(agent_dir: Path) -> bool:
    """The run measures performance: its level (`perf_level.py`) is 1 or more. A run from before levels
    falls back to the old rule (a performance skill picked)."""
    from android_workflow.perf_level import measures

    return measures(agent_dir)


NAV = """appId: {app_id}
---
# Shared navigation to the changed screen. Every flow starts with `- runFlow: _nav.yaml`.
# Fill each TODO with a selector (text, id or test tag, never coordinates) and wait on what the
# step shows, never a sleep. A deep link beats tapping through screens: `openLink` once the app is up.
- launchApp{launch}
# TODO: wait on the app's first screen before anything else (an openLink right after launchApp is
# refused: the link's screen may not be drawn when the flow captures it):
# - extendedWaitUntil:
#     visible:
#       id: "..."
#     timeout: 30000
{steps}"""
NAV_LINK = """appId: {app_id}
---
# Shared navigation to the changed screen. Every flow starts with `- runFlow: _nav.yaml`.
# The feature map links "{surface}" to {link}: the flow opens it instead of tapping through screens
# (`CLI device replay` rewrites a flow that taps its way to a linked screen).
- launchApp{launch}
# Wait on the app's first screen before opening the link: the replay refuses a link opened the moment the
# app starts, since the link's screen may not be drawn yet when the flow captures it.
{first_screen}- openLink: "{link}"
{arrival}"""
PINS_LAUNCH = """:
    stopApp: true
    # Feature-flag pins go in the launch, so the flow still runs in the replay's single maestro call:
    # arguments:
    #   {extra}: '{{"<platform>":{{"<flag>":"<variant>"}}}}'"""

VIDEO_FLOW = """appId: {app_id}
---
# aw-ac: TODO the AC this clip proves (e.g. AC1, AC3)
- runFlow: _nav.yaml
# TODO: wait on the screen where the behavior starts (the clip begins here):
# - extendedWaitUntil:
#     visible:
#       id: "..."
#     timeout: 15000
- startRecording: {name}
# TODO: the behavior itself (taps, input, scrolls, the error and the retry), each step waiting on what
# it shows; no length limit. Assert after stopRecording: a failed assert ends the flow, and the CLI
# then keeps the clip as the failure video.
# - tapOn: "..."
- stopRecording
"""

FLOW = """appId: {app_id}
---
# aw-ac: TODO the AC this still proves (the look of one state; a behavior is a clip)
- runFlow: _nav.yaml
# TODO: the steps that reach the state `{name}` shows, then wait on something visible in it:
# - tapOn: "..."
# - extendedWaitUntil:
#     visible:
#       id: "..."
#     timeout: 15000
- takeScreenshot: {name}
"""

ERROR_SCRIPT = """#!/bin/sh
# Runs instead of {name}.yaml: forces the error, runs the flow, restores the network (the replay
# turns wifi and data back on after any script too). Split the yaml at the point where the network
# must go off if the error needs it later than launch.
adb -s "$AW_SERIAL" shell svc wifi disable
adb -s "$AW_SERIAL" shell svc data disable
"$AW_MAESTRO" --device "$AW_SERIAL" test --test-output-dir "$AW_OUT" "$AW_FLOW"
code=$?
adb -s "$AW_SERIAL" shell svc wifi enable
adb -s "$AW_SERIAL" shell svc data enable
exit $code
"""

PERF_SCRIPT = """#!/bin/sh
# Frame timing for a performance ticket: resets gfxinfo, runs the flow, saves the frame stats under
# the flow's name; the replay files `<flow>-gfxinfo.txt` next to the captures, in before and after.
# An emulator renders in software: its numbers compare before with after on the same emulator only;
# say so in the report, and prefer a physical device when one is connected.
adb -s "$AW_SERIAL" shell dumpsys gfxinfo {app_id} reset >/dev/null
"$AW_MAESTRO" --device "$AW_SERIAL" test --test-output-dir "$AW_OUT" "$AW_FLOW"
code=$?
adb -s "$AW_SERIAL" shell dumpsys gfxinfo {app_id} > "$AW_OUT/{name}-gfxinfo.txt"
exit $code
"""

EVENTS = """# Proof with nothing to see (audio, an analytics event, a log line): the replay reads logcat while
# this flow runs and keeps ONLY the lines that match, in {name}-events.txt (never the full log: user
# ids, tokens). The pattern is a regex on "<tag>: <message>"; the count is N, N.. or N..M, checked on
# the after build; tag (optional) reads only that logcat tag; fields (optional) keeps only those JSON
# fields of each line.
# aw-events: {pattern}
# aw-events-tag:
# aw-events-count: 1..
# aw-events-fields:
"""
EVENT_NAME = re.compile(r"(event|audio|sound|autoplay|tts|speech|analytics|log)")
EVENT_SURFACES = frozenset({"audio", "analytics"})


def _event_ticket(agent_dir: Path) -> bool:
    import json

    try:
        spec = json.loads((agent_dir / "ticket-spec.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(EVENT_SURFACES & set(spec.get("surfaces") or []))


def _wants_clips(agent_dir: Path) -> bool:
    """A clip per flow: a bug reproduction, or any AC whose capture is a video (`video.evidence_plan`)."""
    import json

    if (agent_dir / "bug-report.json").is_file():
        return True
    try:
        if (agent_dir / "review-state.json").is_file():
            from android_workflow.review import device_captures

            return "video" in device_captures(agent_dir)["by_ac"].values()
        from android_workflow.video import evidence_plan

        spec = json.loads((agent_dir / "ticket-spec.json").read_text(encoding="utf-8"))
        return bool(evidence_plan(spec)["video_ac"])
    except (OSError, ValueError, KeyError):
        return True  # on doubt, a clip


def _linked_surface(target: Path, lines: list[str]) -> dict[str, Any] | None:
    from android_workflow.cli import feature_map_home
    from android_workflow.deep_links import for_plan

    try:
        return for_plan(lines, feature_map_home(target)) if lines else None
    except OSError:
        return None


def scaffold(target: Path, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write flow templates from the plan's navigation recipe; never overwrite a flow that exists."""
    agent_dir = run_dir(target)
    folder = media_dir(target) / "flows"
    folder.mkdir(parents=True, exist_ok=True)
    app_id = ((config or {}).get("device") or {}).get("application_id") or "TODO.application.id"
    try:
        plan = (agent_dir / "plan.md").read_text(encoding="utf-8")
    except OSError:
        plan = ""
    lines = recipe(plan)
    # A bug triage has no plan yet: its flow reproduces the bug (`repro`), and the fix replays it `after`.
    names = evidence_names(lines) or ["repro" if (agent_dir / "bug-report.json").is_file()
                                      else f"{agent_dir.name.lower()}-after"]
    written: list[str] = []
    kept: list[str] = []

    def put(name: str, text: str, executable: bool = False) -> None:
        path = folder / name
        if path.exists():
            kept.append(name)
            return
        path.write_text(text, encoding="utf-8")
        if executable:
            path.chmod(0o755)
        written.append(name)

    steps = [line.strip() for line in lines[1:] if line.strip()]
    extra = ((config or {}).get("device") or {}).get("pins_extra")
    launch = PINS_LAUNCH.format(extra=extra) if extra else ""
    linked = _linked_surface(target, lines)
    if linked and linked["rewritable"]:
        arrival = (f"- extendedWaitUntil:\n    visible:\n      id: \"{linked['selectors'][0]}\"\n    timeout: 15000\n"
                   if linked["selectors"] else "# TODO: wait on the linked screen (extendedWaitUntil on its test tag)\n")
        first_screen = (f"- extendedWaitUntil:\n    visible:\n      id: \"{linked['first_screen']}\"\n    timeout: 30000\n"
                        if linked.get("first_screen") else
                        "# TODO: no first screen in the feature map: wait on one before the link\n"
                        "# - extendedWaitUntil:\n#     visible:\n#       id: \"...\"\n#     timeout: 30000\n")
        put("_nav.yaml", NAV_LINK.format(app_id=app_id, launch=launch, surface=linked["surface"],
                                         link=linked["link"], arrival=arrival, first_screen=first_screen))
    else:
        why = "a placeholder to fill" if linked and re.search(r"[{}<>]", linked["link"]) \
            else "an http(s) link may open the browser"
        note = (f"# The feature map links \"{linked['surface']}\" to {linked['link']}, but the CLI does not open it "
                f"for you ({why}).\n" if linked else "")
        put("_nav.yaml", NAV.format(app_id=app_id, launch=launch,
                                    steps=note + ("".join(f"# TODO {step}\n" for step in steps)
                                    or "# TODO: no navigation recipe in plan.md; derive it from the NavHost/intent code\n")))
    perf = _perf_ticket(agent_dir)
    events = _event_ticket(agent_dir)
    source = ((config or {}).get("device") or {}).get("event_log_source")
    pattern = f"{source}.*TODO_event_name" if source else "TODO_log_source.*TODO_event_name"
    clips = _wants_clips(agent_dir)
    accounts = accounts_named(lines, names)
    for name in names:
        error = bool(re.search(r"(error|offline|retry|network)", name))
        logged = not error and not perf and bool(events or EVENT_NAME.search(name))
        template = VIDEO_FLOW if clips and not logged else FLOW
        text = template.format(app_id=app_id, name=name)
        if name in accounts:  # the CLI logs this account in before the flow runs
            text = text.replace("---\n", f"---\n# aw-account: {accounts[name]}\n", 1)
        put(f"{name}.yaml", text + (EVENTS.format(name=name, pattern=pattern) if logged else ""))
        if error:
            put(f"{name}.sh", ERROR_SCRIPT.format(name=name), executable=True)
        elif perf and not (folder / f"{name}.sh").exists():
            put(f"{name}.sh", PERF_SCRIPT.format(app_id=app_id, name=name), executable=True)
    return {
        "status": "scaffolded" if written else "kept",
        "folder": str(folder),
        "written": written,
        "kept": kept,
        "evidence_names": names,
        **({"accounts": accounts} if accounts else {}),
        "known_flows": known(target)[:KNOWN_LIMIT],
        "next": "fill the TODO selectors (reuse a known flow where it reaches the same screen), then "
                "`CLI device replay --target TARGET --serial SERIAL`; fix a failing flow, never the app",
    }


def library(target: Path) -> Path | None:
    from android_workflow.base import home, repository

    repo = repository(target)
    return home(repo["id"]) / "flows" if repo else None


def _library_name(target: Path) -> str:
    """`<ticket>@<worktree>`: worktrees running the same ticket side by side keep their own flows."""
    return f"{run_dir(target).name}@{target.resolve().name}"


def remember(target: Path) -> str | None:
    """After a replay that passed: keep this run's flows in the repository's library."""
    root = library(target)
    source = media_dir(target) / "flows"
    if root is None or not source.is_dir():
        return None
    destination = root / _library_name(target)
    shutil.rmtree(destination, ignore_errors=True)
    destination.mkdir(parents=True, exist_ok=True)
    for path in source.iterdir():
        if path.is_file() and path.suffix in {".yaml", ".yml", ".sh"}:
            shutil.copy2(path, destination / path.name)
    return str(destination)


def known(target: Path) -> list[dict[str, Any]]:
    """Flows other tickets of this repository proved: newest first, one line of what each does."""
    from android_workflow.base import repository

    folders: list[Path] = []
    current = run_dir(target).resolve()
    roots = [workflow_root(target)]
    repo = repository(target)
    if repo and Path(repo["main"]).resolve() != target.resolve():
        roots.append(workflow_root(Path(repo["main"])))
    for root in roots:
        if root.is_dir():
            folders.extend(path / "media" / "flows" for path in root.iterdir()
                           if path.is_dir() and path.resolve() != current)
    lib = library(target)
    if lib and lib.is_dir():
        folders.extend(path for path in lib.iterdir() if path.is_dir() and path.name != _library_name(target))
    seen: set[tuple[str, str]] = set()
    found: list[dict[str, Any]] = []
    for folder in folders:
        if not folder.is_dir():
            continue
        ticket = folder.parent.parent.name if folder.name == "flows" else folder.name
        for path in folder.glob("*.yaml"):
            key = (ticket, path.name)
            if key in seen:
                continue
            seen.add(key)
            try:
                text = path.read_text(encoding="utf-8")
                mtime = path.stat().st_mtime
            except OSError:
                continue
            steps = [line.strip("- ").strip() for line in text.split("---", 1)[-1].splitlines()
                     if line.strip().startswith("-")][:4]
            found.append({"ticket": ticket, "path": str(path), "steps": "; ".join(steps), "mtime": mtime})
    found.sort(key=lambda item: item["mtime"], reverse=True)
    return [{key: value for key, value in item.items() if key != "mtime"} for item in found]

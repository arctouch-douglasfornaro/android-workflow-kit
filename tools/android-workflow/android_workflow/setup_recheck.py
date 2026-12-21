"""Setup's re-check by code: a profile accepted once stays trusted while the facts a build file can change still
hold. When `feature_setup.py` says the profile needs Setup only because build files changed, the profile was
edited or a cited file moved, this module settles it without an agent:

- `build_changed`: the recorded formatter tasks, variant, application id and launcher are checked against what
  the CLI detects in the build now. All hold: accepted as is. One does not: only that fact goes to the agent.
- `cited_file_missing`: a citation is pointed at the one tracked file of the same name; with none or several,
  its table row goes (the Planner and Reviewer read the code itself).
- `profile_edited`: the developer's edit is the profile now.

Code patterns, conventions, seams and accounts never depend on a build file: they are learned once per project.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

RECHECKED = frozenset({"build_changed", "profile_edited", "cited_file_missing"})
EXEMPLAR = re.compile(r"`([\w./\-]+\.(?:kt|kts|java|xml|gradle|md)):(\d+)`")


def _probe() -> Any:
    from android_workflow.cli import KIT_BIN

    if str(KIT_BIN) not in sys.path:
        sys.path.insert(0, str(KIT_BIN))
    import android_probe  # type: ignore[import-not-found]

    return android_probe


def _variant(command: str) -> str:
    """`./gradlew {module}:testProdDebugUnitTest` → `proddebug`; `testDebugUnitTest` → `debug`."""
    found = re.search(r"test(\w*?)UnitTest", command or "")
    return found.group(1).lower() if found else ""


def changed_facts(target: Path, recorded: dict[str, Any], detected: dict[str, Any]) -> list[str]:
    """The recorded facts the current build no longer supports, one line each; [] when all hold.

    `recorded` is `.ai/android-workflow.json` (what Setup wrote), `detected` the CLI's `configure()["detected"]`."""
    problems: list[str] = []
    commands = recorded.get("commands") or {}
    quality = detected.get("quality") or {}
    for key in ("format_check", "format_apply"):
        mine, now = commands.get(key), quality.get(key)
        if mine and now and mine != now:
            problems.append(f"{key}: recorded `{mine}`, the build now has `{now}`")
    flavors = [str(name).lower() for name in quality.get("product_flavors") or []]
    variant = _variant((recorded.get("module_commands") or {}).get("unit_tests") or commands.get("unit_tests") or "")
    if quality.get("has_product_flavors") and variant and not any(variant.startswith(name) for name in flavors):
        problems.append(f"variant: tasks use `{variant}`, the build's flavors are {', '.join(flavors) or 'unresolved'}")
    if not quality.get("has_product_flavors") and variant and variant not in {"debug", "release", ""}:
        problems.append(f"variant: tasks use `{variant}`, the build has no product flavors now")
    device = recorded.get("device") or {}
    probe = _probe()
    app_id = str(device.get("application_id") or "")
    module = str(device.get("app_module") or "").strip(":").replace(":", "/")
    if app_id:
        ids = [line.split(" → ", 1) for line in probe.find_application_ids(str(target))]
        if module:
            ids = [pair for pair in ids if pair[0].rsplit("/", 1)[0] == module] or ids
        if ids and not any(app_id == found or app_id.startswith(found + ".") for _, found in ids):
            problems.append(f"application_id: recorded `{app_id}`, not declared by the app module now")
    launcher = str(device.get("launch_activity") or "")
    if launcher:
        name = launcher.rsplit(".", 1)[-1]
        manifests = probe.scan_tree(str(target))["manifest"]
        if manifests and not any(name in probe.read_text(path) for path in manifests
                                 if not probe.in_build_output(path, str(target))):
            problems.append(f"launch_activity: `{launcher}` is in no manifest now")
    return problems


def _tracked(target: Path, name: str) -> list[str]:
    done = subprocess.run(["git", "-C", str(target), "ls-files", "--", f"*/{name}", name], text=True,
                          capture_output=True, check=False)
    return sorted({line.strip() for line in done.stdout.splitlines() if line.strip()})


def repoint(target: Path, profile: Path, missing: list[str]) -> dict[str, list[str]]:
    """Point each missing citation at the one tracked file of the same name, or drop its table row."""
    text = profile.read_text(encoding="utf-8")
    moved, dropped = [], []
    for path in missing:
        found = _tracked(target, Path(path).name)
        if len(found) == 1:
            text = text.replace(f"`{path}:", f"`{found[0]}:")
            moved.append(f"{path} → {found[0]}")
            continue
        lines = text.splitlines(keepends=True)
        kept = [line for line in lines if not (line.lstrip().startswith("|") and f"`{path}:" in line)]
        text = "".join(kept)
        text = re.sub(rf"`{re.escape(path)}:\d+`", "", text)
        dropped.append(path)
    profile.write_text(text, encoding="utf-8")
    return {"repointed": moved, "dropped": dropped}


def recheck(target: Path, helper: dict[str, Any], recorded: dict[str, Any], detected: dict[str, Any],
            profile: Path) -> dict[str, Any]:
    """`{resolved, facts_changed, repointed, dropped, why}`: resolved means the helper can accept now."""
    why = [str(item) for item in helper.get("why") or []]
    out: dict[str, Any] = {"why": why, "resolved": False, "facts_changed": []}
    if not why or not set(why) <= RECHECKED:
        return out
    if "cited_file_missing" in why:
        out.update(repoint(target, profile, [str(path) for path in helper.get("cited_files_missing") or []]))
    if "build_changed" in why:
        out["facts_changed"] = changed_facts(target, recorded, detected)
    out["resolved"] = not out["facts_changed"]
    return out

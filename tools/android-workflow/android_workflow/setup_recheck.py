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
import tempfile
from pathlib import Path
from typing import Any

RECHECKED = frozenset({"build_changed", "profile_edited", "cited_file_missing"})
EXEMPLAR = re.compile(r"`([\w./\-]+\.(?:kt|kts|java|xml|gradle|md)):(\d+)`")
INVENTORY_SCRIPT = Path(__file__).with_name("setup-inventory.gradle")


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


def gradle_inventory(target: Path) -> dict[str, Any] | None:
    """Read the evaluated build model. An offline or unsupported build leaves discovery to Setup."""
    from android_workflow.cli import read_json

    with tempfile.TemporaryDirectory(prefix="aw-setup-") as temp:
        output = Path(temp) / "inventory.json"
        try:
            result = subprocess.run(
                ["./gradlew", "--offline", "--quiet", "--no-configuration-cache", "--no-configure-on-demand",
                 "--init-script", str(INVENTORY_SCRIPT), f"-Daw.setup.inventory={output}", "help"],
                cwd=target, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90, check=False,
            )
            if result.returncode == 0 and output.is_file():
                model = read_json(output)
                if model.get("applications") and model.get("tasks"):
                    return model
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return None


def inventory_problems(recorded: dict[str, Any], model: dict[str, Any]) -> list[str]:
    """Check the recorded commands and the ID for their exact app variant."""
    from android_workflow.cli import gradle_invocation

    applications = model["applications"]
    tasks = model["tasks"]
    commands = recorded.get("commands") or {}
    device = recorded.get("device") or {}
    install_command = commands.get("install") or ""
    install = gradle_invocation(install_command)
    install_tasks = [task.removeprefix(":").split(":") for task in install[1]] if install else []
    install_tasks = [parts for parts in install_tasks if re.fullmatch(r"install\w+", parts[-1])]
    app_module = device.get("app_module")
    install_module = (":" + ":".join(install_tasks[0][:-1])
                      if len(install_tasks) == 1 and len(install_tasks[0]) > 1 else None)
    if app_module:
        app_module = ":" + app_module.strip(":")
    elif install_module:
        app_module = install_module
    elif len(applications) == 1:
        app_module = next(iter(applications))
    if app_module not in applications:
        return [f"app_module: recorded `{app_module}` has no Android application variants"
                if app_module else "app_module: select the application module for the recorded commands"]

    if install_command and len(install_tasks) != 1:
        return ["install: verify which application variant the recorded command installs"]
    if install_module and install_module != app_module:
        return [f"install: recorded command targets `{install_module}` instead of `{app_module}`"]
    problems = []
    for group, keys in ((commands, ("format_check", "format_apply", "detekt", "build", "unit_tests",
                                    "android_lint", "install")),
                        (recorded.get("module_commands") or {}, ("compile", "unit_tests", "android_lint"))):
        for key in keys:
            command = group.get(key) or ""
            invocation = gradle_invocation(command.replace("{module}", app_module))
            for task in invocation[1] if invocation else []:
                if ":" in task:
                    module, name = task.rsplit(":", 1)
                    exists = name in tasks.get(":" + module.strip(":"), [])
                elif key == "install":
                    exists = task in tasks.get(app_module, [])
                else:
                    exists = any(task in names for names in tasks.values())
                if not exists:
                    problems.append(f"{key}: recorded Gradle task `{task}` is absent")

    variants = {name.lower(): app_id for name, app_id in applications[app_module].items()}
    variant = (install_tasks[0][-1].removeprefix("install").lower() if len(install_tasks) == 1 else
               _variant((recorded.get("module_commands") or {}).get("unit_tests") or commands.get("unit_tests") or "")
               or "debug")
    app_id = device.get("application_id")
    if variant not in variants:
        problems.append(f"variant: `{variant}` is absent from `{app_module}`")
    elif app_id and app_id != variants[variant]:
        problems.append(f"application_id: recorded `{app_id}`, Gradle reports `{variants[variant]}` for `{variant}`")
    return problems


def changed_facts(target: Path, recorded: dict[str, Any], detected: dict[str, Any], *,
                  model: dict[str, Any] | None = None) -> list[str]:
    """The recorded facts the current build no longer supports, one line each; [] when all hold.

    `recorded` is `.ai/android-workflow.json` (what Setup wrote), `detected` the CLI's `configure()["detected"]`."""
    problems = inventory_problems(recorded, model) if model else []
    commands = recorded.get("commands") or {}
    quality = detected.get("quality") or {}
    for key in ("format_check", "format_apply"):
        mine, now = commands.get(key), quality.get(key)
        if mine and now and mine != now and (not model or mine == "none"):
            problems.append(f"{key}: recorded `{mine}`, the build now has `{now}`")
    flavors = [str(name).lower() for name in quality.get("product_flavors") or []]
    variant = _variant((recorded.get("module_commands") or {}).get("unit_tests") or commands.get("unit_tests") or "")
    if not model and quality.get("has_product_flavors") and variant and not any(variant.startswith(name) for name in flavors):
        problems.append(f"variant: tasks use `{variant}`, the build's flavors are {', '.join(flavors) or 'unresolved'}")
    if not model and not quality.get("has_product_flavors") and variant and variant not in {"debug", "release", ""}:
        problems.append(f"variant: tasks use `{variant}`, the build has no product flavors now")
    device = recorded.get("device") or {}
    probe = _probe()
    app_id = str(device.get("application_id") or "")
    module = str(device.get("app_module") or "").strip(":").replace(":", "/")
    if app_id and not model:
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
            profile: Path, *, use_gradle: bool) -> dict[str, Any]:
    """`{resolved, facts_changed, repointed, dropped, why}`: resolved means the helper can accept now."""
    why = [str(item) for item in helper.get("why") or []]
    out: dict[str, Any] = {"why": why, "resolved": False, "facts_changed": []}
    if not why or not set(why) <= RECHECKED:
        return out
    if "cited_file_missing" in why:
        out.update(repoint(target, profile, [str(path) for path in helper.get("cited_files_missing") or []]))
    if "build_changed" in why:
        out["changed_build_files"] = helper.get("changed_build_files") or []
        model = gradle_inventory(target) if use_gradle and (target / "gradlew").is_file() else None
        out["facts_changed"] = changed_facts(target, recorded, detected, model=model)
        out["build_check"] = "gradle" if model else "source"
        device = recorded.get("device") or {}
        if not model and (device.get("app_module") or (recorded.get("commands") or {}).get("install")):
            out["facts_changed"].append("variant: verify the recorded install/test tasks and effective application ID "
                                        "from the changed build files; the Gradle model is unavailable")
    out["resolved"] = not out["facts_changed"]
    return out

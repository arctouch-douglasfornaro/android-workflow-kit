from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection

from android_workflow import copilot
from android_workflow.autonomy import LEVELS as AUTONOMY_LEVELS
from android_workflow.paths import (
    KIT_ROOT,
    SKILL_DIR,
    cache_dir,
    clean_runs,
    current_ticket_id,
    development_run_id,
    ensure_gitignore,
    list_runs,
    run_dir,
    set_current,
    ticket_slug,
    workflow_root,
)

SCHEMA_VERSION = 1
STAGES = [f"T{i}" for i in range(10)]
STAGE_ROLES = {
    "T0": "Bootstrap",
    "T1": "Triage",
    "T2": "Localizer",
    "T3": "Planner",
    "T4": "Implementer",
    "T4L": "Tech Lead",
    "T5": "Quality gate",
    "T6": "Reviewer",
    "T7": "Device",
    "T8": "Delivery",
    "T9": "Telemetry",
    "T10": "PR Watcher",
}


# Agents that work inside a stage; the log shows the agent that actually ran.
AGENT_STAGES = {
    "setup": "T0", "planner": "T3", "implementer": "T4", "quality gate": "T5",
    "gate": "T5", "reviewer": "T6", "device": "T7", "delivery": "T8", "tech lead": "T4L",
    "pr watcher": "T10", "watcher": "T10",
}


def stage_label(stage: str) -> str:
    """People read role names; T-codes stay inside the run files."""
    return STAGE_ROLES.get(stage, stage)


def resolve_stage(value: str) -> tuple[str, str]:
    """`Implementer`, `aw-implementer`, `quality-gate` or `T4` → (stage id, role name to show)."""
    text = value.strip()
    if text.upper() in STAGE_ROLES:
        return text.upper(), STAGE_ROLES[text.upper()]
    key = re.sub(r"[-_\s]+", " ", text.lower())
    key = key[3:] if key.startswith("aw ") else key
    roles = {name.lower(): stage for stage, name in STAGE_ROLES.items()}
    stage = AGENT_STAGES.get(key) or roles.get(key)
    if not stage:
        names = ", ".join(dict.fromkeys(name.title() for name in AGENT_STAGES if name != "gate"))
        raise ValueError(f"unknown stage {value!r}; use a role name: {names}")
    display = (
        key.title() if key in AGENT_STAGES and key not in {"gate", "quality gate", "pr watcher", "watcher"}
        else STAGE_ROLES[stage]
    )
    return stage, display


def role_view(value: Any) -> Any:
    """CLI output with role names in place of stage ids (`stages`, `current_stage`)."""
    if isinstance(value, list):
        return [role_view(item) for item in value]
    if not isinstance(value, dict):
        return value
    view: dict[str, Any] = {}
    for key, item in value.items():
        if key == "stages" and isinstance(item, dict):
            view[key] = {STAGE_ROLES.get(stage, stage): role_view(entry) for stage, entry in item.items()}
        elif key == "current_stage" and isinstance(item, str):
            view[key] = STAGE_ROLES.get(item, item)
        else:
            view[key] = role_view(item)
    return view


from android_workflow.autopilot import DEFAULTS as AUTOPILOT_DEFAULTS  # noqa: E402

DEFAULT_CONFIG: dict[str, Any] = {
    "tools": {"gradle": "./gradlew", "adb": "adb"},
    "commands": {
        "build": "./gradlew assembleDebug",
        "unit_tests": "./gradlew testDebugUnitTest",
        "android_lint": "./gradlew lintDebug",
        "ktlint": None,
        "format_check": None,
        "format_apply": None,
        "detekt": None,
        "install": "./gradlew installDebug",
    },
    "device": {"app_module": None, "application_id": None, "launch_activity": None,
               "flow_timeout_seconds": 180, "after_budget_seconds": 300,
               "budget_minutes": 0, "boot_stall_seconds": 360},
    # Pure Kotlin/Java modules have no variants: `:data:compileKotlin`, not `compileDebugKotlin`.
    "jvm_modules": None,  # None = detect; a list recorded by Setup wins
    "jvm_module_commands": {
        "compile": "./gradlew {module}:compileKotlin",
        "unit_tests": "./gradlew {module}:test",
        "android_lint": None,
    },
    "module_commands": {
        "compile": "./gradlew {module}:compileDebugKotlin",
        "unit_tests": "./gradlew {module}:testDebugUnitTest",
        "android_lint": "./gradlew {module}:lintDebug",
    },
    "quality_gates": {
        # One Gradle invocation with --continue instead of one per task.
        "batch_gradle": True,
        # Downstream modules that reference a changed declaration get compile + unit tests.
        "max_consumer_modules": 12,
    },
    # `daily_base`: every new branch of the day starts from one pinned base commit (daily_base.py).
    "execution": {"command_timeout_seconds": 900, "daily_base": True},
    # Device minutes of performance measuring per level (0, 1, 2): past it the level drops by one.
    "perf": {"budget_minutes": [10, 10, 60]},
    # Slack channels /next-work reads for requests besides the developer's mentions, Linear epics whose
    # unstarted sub-issues it ranks first, and the only sources it reads (empty: every one the host offers).
    "next_work": {"slack_channels": [], "linear_epics": [], "sources": []},
    # How far back the first `rules collect` reads the team's PR comments; later ones start at the cursor.
    "rules": {"backfill_days": 90},
    # The office's sound and the macOS notification when a run waits for the developer.
    "office": {"alerts": {"sound": True, "notify": True}},
    # Who runs a ticket's loop: `driver` (`CLI run`, driver.py: code, headless agents, a cheap model only for
    # judgment steps), `llm` (the session loops on `next`) or `auto` (driver in Claude Code and Codex, else llm).
    "orchestrator": {"mode": "auto", "step_model": "sonnet", "permission_mode": "auto",
                     "host": "claude", "progress": "silent"},
    # `autopilot start`: how much runs at once and how often it looks (autopilot.py, DEFAULTS).
    "autopilot": dict(AUTOPILOT_DEFAULTS),
}


def read_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def write_json(path: Path, value: dict[str, Any]) -> None:
    """Atomic: the office watcher reads these files while commands write them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def text_if_exists(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, UnicodeDecodeError, OSError):
        return ""


TOOLKIT_SOURCES = (
    (Path(__file__).resolve().parent, "*.py"),
    (SKILL_DIR, "*.json"),
)
# Only the code that decides a gate, a verdict or the next step: the office page, token counting,
# emulators, caches and the scripts around the CLI never change a run's result.
TOOLKIT_JUDGING_MODULES = frozenset({
    "cli.py", "decide.py", "delivery.py", "evidence.py", "flows.py", "render.py", "replay.py", "review.py",
    "team.py", "watch.py", "base.py",
})


def toolkit_fingerprint() -> dict[str, str]:
    """Hash of the code that judges a run, so a change to it mid-run is seen and noted."""
    files: dict[str, str] = {}
    package = Path(__file__).resolve().parent
    for root, pattern in TOOLKIT_SOURCES:
        if not root.is_dir():
            continue
        for path in root.glob(pattern):
            if not path.is_file() or (root == package and path.name not in TOOLKIT_JUDGING_MODULES):
                continue
            files[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


TOOLKIT_FINGERPRINT_FILE = "toolkit-fingerprint.json"
# Prose an agent reads (role files, the skill) does not judge a run: editing it mid-run never blocks the gate.
TOOLKIT_PROSE_SUFFIXES = (".md",)


def refresh_toolkit_fingerprint(agent_dir: Path, stage: str, actor: str = "cli") -> list[str]:
    """The toolkit's judging code changed since it was fingerprinted: note it in the stage log and the run
    state and fingerprint it again, so the run goes on with it (a block made hosts re-run `start`)."""
    changed = toolkit_changes(agent_dir)
    if not changed:
        return []
    path = agent_dir / TOOLKIT_FINGERPRINT_FILE
    recorded = read_json(path) if path.exists() else {}
    history = list(recorded.get("changed_during_run") or [])
    history.append({"at": int(time.time()), "files": changed})
    write_json(path, {"files": toolkit_fingerprint(), "changed_during_run": history[-20:]})
    names = ", ".join(Path(item).name for item in changed[:6]) + ("…" if len(changed) > 6 else "")
    append_stage_log(agent_dir, stage, "note", actor, f"the workflow toolkit changed during this run ({names}); "
                                                     "fingerprint refreshed, the run continues with it")
    return changed


def toolkit_changes(agent_dir: Path) -> list[str]:
    path = agent_dir / TOOLKIT_FINGERPRINT_FILE
    recorded = read_json(path).get("files") if path.exists() else None
    if not recorded:
        return []
    current = toolkit_fingerprint()
    return sorted(
        path for path in set(recorded) | set(current)
        if recorded.get(path) != current.get(path) and not path.endswith(TOOLKIT_PROSE_SUFFIXES)
    )


PRUNE_DIRS = frozenset({
    ".git", "build", ".gradle", ".ai", ".idea", ".kotlin", "node_modules", "out",
    ".cxx", "generated", "intermediates",
})


class RepoScan:
    """One pruned walk of the repository shared by every detector.

    `rglob` over a real app also walks build/, .gradle/ and node_modules; on a large project
    that took minutes per `start`. Pruning while walking keeps it to seconds.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dir_names: set[str] = set()
        self.gradle_files: list[Path] = []
        self.kotlin_files: list[Path] = []
        self.java_files: list[Path] = []
        for current, dirs, files in os.walk(root):
            dirs[:] = sorted(name for name in dirs if name not in PRUNE_DIRS)
            self.dir_names.update(name.lower() for name in dirs)
            for name in files:
                path = Path(current) / name
                if name.endswith((".gradle", ".gradle.kts", ".toml")):
                    self.gradle_files.append(path)
                elif name.endswith(".kt"):
                    self.kotlin_files.append(path)
                elif name.endswith(".java"):
                    self.java_files.append(path)
        self._gradle_text: str | None = None

    @property
    def gradle_text(self) -> str:
        if self._gradle_text is None:
            self._gradle_text = "\n".join(text_if_exists(path) for path in self.gradle_files)
        return self._gradle_text


def all_gradle_text(root: Path, scan: RepoScan | None = None) -> str:
    return (scan or RepoScan(root)).gradle_text


def first_match(patterns: list[str], text: str) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text, re.MULTILINE)
        if match:
            return match.group(1)
    return None


def detect_modules(root: Path) -> list[str]:
    settings = text_if_exists(root / "settings.gradle.kts") or text_if_exists(root / "settings.gradle")
    modules: set[str] = set()
    for line in settings.splitlines():
        if "include" not in line or line.lstrip().startswith("//"):
            continue
        modules.update(re.findall(r"""['"](:[^'"]+)['"]""", line))
    if not modules and ((root / "app" / "build.gradle").exists() or (root / "app" / "build.gradle.kts").exists()):
        modules.add(":app")
    return sorted(modules)


def module_dir(root: Path, module: str) -> Path:
    return root.joinpath(*module.strip(":").split(":"))


def resolve_constant(value: str | None, root: Path, text: str) -> str | None:
    """`compileSdk = COMPILE_SDK_VERSION` -> the number from gradle.properties or an `ext` value."""
    if not value or value.isdigit():
        return value
    name = value.split(".")[-1]
    sources = text_if_exists(root / "gradle.properties") + "\n" + text
    quoted = re.escape(name)
    return first_match(
        [
            rf"""^\s*(?:ext\.)?{quoted}\s*[=:]\s*['"]?(\d+)""",  # gradle.properties / Groovy ext
            rf"""extra\[\s*["']{quoted}["']\s*\]\s*=\s*(\d+)""",  # Kotlin DSL extra["NAME"] = 37
            rf"""(?:val|const val)\s+{quoted}\s*(?::\s*Int)?\s*=\s*(\d+)""",  # buildSrc constant
        ],
        sources,
    )


def detect_versions(root: Path, scan: RepoScan | None = None) -> dict[str, str | None]:
    text = all_gradle_text(root, scan)
    sdk = {
        key: resolve_constant(
            first_match([rf"{key}(?:Version)?\s*[=( ]\s*([A-Za-z_][\w.]*|\d+)"], text), root, text
        )
        for key in ("compileSdk", "minSdk", "targetSdk")
    }
    wrapper = text_if_exists(root / "gradle/wrapper/gradle-wrapper.properties")
    return {
        "gradle": first_match([r"gradle-([0-9][0-9A-Za-z.+-]*)-(?:bin|all)\.zip"], wrapper),
        "agp": first_match(
            [
                r"""com\.android\.(?:application|library)['"]?\)?\s+version\s+['"]([^'"]+)""",
                r"""^\s*(?:androidGradlePlugin|android-gradle-plugin|agp)[\w-]*\s*=\s*['"]([^'"]+)""",
            ],
            text,
        ),
        "kotlin": first_match(
            [
                r"""org\.jetbrains\.kotlin\.[\w.]+['"]?\)?\s+version\s+['"]([^'"]+)""",
                r"""^\s*kotlin(?:Version|-version|_version)?\s*=\s*['"]([^'"]+)""",
            ],
            text,
        ),
        "compile_sdk": sdk["compileSdk"],
        "min_sdk": sdk["minSdk"],
        "target_sdk": sdk["targetSdk"],
    }


JVM_PLUGIN = re.compile(
    r"""kotlin\(\s*["']jvm["']\s*\)|org\.jetbrains\.kotlin\.jvm|["']?java-library["']?|id\s*\(?\s*["']java["']"""
    r"""|alias\(\s*libs\.plugins\.[\w.]*\bjvm\b[\w.]*\s*\)|apply\s+plugin:\s*["'](?:kotlin|java-library|java)["']"""
)


def detect_jvm_modules(root: Path, modules: list[str]) -> list[str]:
    """Modules whose own build file applies a JVM plugin and nothing that could make it Android.

    `apply from:` / convention plugins can add Android indirectly, so those stay Android unless
    Setup records otherwise.
    """
    found = []
    for module in modules:
        directory = module_dir(root, module)
        text = text_if_exists(directory / "build.gradle.kts") or text_if_exists(directory / "build.gradle")
        if JVM_PLUGIN.search(text) and not re.search(r"com\.android|android\s*\{|apply\s+from|\bandroid\b[\w.]*\)", text):
            found.append(module)
    return found


ANDROID_TEST_PLUGIN = re.compile(
    r"""com\.android\.test\b|alias\(\s*libs\.plugins\.[\w.]*\bandroid[\w.]*\.test\s*\)"""
)
BASELINE_PROFILE_PLUGIN = re.compile(r"androidx\.baselineprofile|libs\.plugins\.[\w.]*baselineprofile")


def detect_android_test_modules(root: Path, modules: list[str]) -> dict[str, str]:
    """`com.android.test` modules (Macrobenchmark, Baseline Profile) → the compile task they have.

    They have no unit tests or Android lint, and the baseline-profile plugin leaves no debug variant
    (`benchmarkRelease`, `nonMinifiedRelease`), so `compileDebugKotlin` would fail the whole batch.
    """
    found: dict[str, str] = {}
    for module in modules:
        directory = module_dir(root, module)
        text = text_if_exists(directory / "build.gradle.kts") or text_if_exists(directory / "build.gradle")
        if ANDROID_TEST_PLUGIN.search(text):
            found[module] = "compileNonMinifiedReleaseKotlin" if BASELINE_PROFILE_PLUGIN.search(text) else "compileDebugKotlin"
    return found


def detect_module_graph(root: Path, modules: list[str]) -> dict[str, list[str]]:
    known = set(modules)
    graph: dict[str, list[str]] = {}
    for module in modules:
        directory = module_dir(root, module)
        text = text_if_exists(directory / "build.gradle.kts") or text_if_exists(directory / "build.gradle")
        dependencies = set(re.findall(r"""project\s*\(\s*['"](:[^'"]+)['"]\s*\)""", text))
        dependencies.update(re.findall(r"""project\s*\(\s*path\s*=\s*['"](:[^'"]+)['"]""", text))
        graph[module] = sorted(dependencies & known)
    return graph


def detect_architecture(root: Path, scan: RepoScan | None = None) -> dict[str, Any]:
    scan = scan or RepoScan(root)
    signals = [name for name in ("domain", "data", "presentation", "ui", "feature", "core") if name in scan.dir_names]
    return {
        "style": "layered" if {"domain", "data"} <= set(signals) else "not_detected",
        "signals": signals,
        "compose": any(path.name.endswith("Screen.kt") for path in scan.kotlin_files)
        or "compose" in scan.gradle_text.lower(),
    }


def detect_conventions(root: Path, modules: list[str], scan: RepoScan | None = None) -> dict[str, Any]:
    scan = scan or RepoScan(root)
    kotlin = scan.kotlin_files
    return {
        "primary_language": "kotlin" if kotlin else ("java" if scan.java_files else "not_detected"),
        "source_roots": [
            str(path.relative_to(root))
            for module in modules
            for path in [module_dir(root, module) / "src/main"]
            if path.exists()
        ],
        "package_samples": [
            match.group(1)
            for path in kotlin[:20]
            if (match := re.search(r"^package\s+([\w.]+)", text_if_exists(path), re.MULTILINE))
        ][:5],
    }


def detect_tests(root: Path, modules: list[str]) -> dict[str, Any]:
    unit_roots, instrumented_roots = [], []
    for module in modules:
        base = module_dir(root, module) / "src"
        if (base / "test").exists():
            unit_roots.append(str((base / "test").relative_to(root)))
        if (base / "androidTest").exists():
            instrumented_roots.append(str((base / "androidTest").relative_to(root)))
    return {"unit_roots": unit_roots, "instrumented_roots": instrumented_roots}


# Formatter plugins, most specific first: (plugin id pattern, check task, format task).
FORMATTERS: tuple[tuple[str, re.Pattern[str], str, str], ...] = (
    ("kotlinter", re.compile(r"org\.jmailen\.kotlinter|jmailen\.gradle"), "lintKotlin", "formatKotlin"),
    ("ktlint-gradle", re.compile(r"org\.jlleitschuh\.gradle\.ktlint"), "ktlintCheck", "ktlintFormat"),
    ("spotless", re.compile(r"com\.diffplug\.spotless"), "spotlessCheck", "spotlessApply"),
)
DETEKT_PLUGIN = re.compile(r"io\.gitlab\.arturbosch\.detekt|dev\.detekt")
BUILD_LOGIC_DIRS = ("build-logic", "buildSrc", "gradle/plugins", "convention", "plugins")


def build_configuration_text(root: Path, scan: RepoScan | None = None) -> str:
    """Gradle scripts, version catalogs and convention-plugin sources, where plugins are applied."""
    if scan is not None:
        logic = [
            path for path in scan.kotlin_files
            if any(path.relative_to(root).as_posix().startswith(name + "/") for name in BUILD_LOGIC_DIRS)
        ]
        return scan.gradle_text + "\n" + "\n".join(text_if_exists(path) for path in logic)
    skip = PRUNE_DIRS
    paths: list[Path] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in skip]
        relative = Path(current).relative_to(root).as_posix()
        in_build_logic = any(relative == name or relative.startswith(name + "/") for name in BUILD_LOGIC_DIRS)
        for name in files:
            if name.endswith((".gradle", ".gradle.kts", ".toml")) or (in_build_logic and name.endswith(".kt")):
                paths.append(Path(current) / name)
    return "\n".join(text_if_exists(path) for path in sorted(paths))


def braced_blocks(text: str, keyword: str) -> list[str]:
    """Bodies of every `keyword { ... }` block, honoring nested braces (flavors nest configs)."""
    blocks = []
    for match in re.finditer(rf"\b{re.escape(keyword)}\s*\{{", text):
        depth, start = 1, match.end()
        for index in range(start, len(text)):
            depth += {"{": 1, "}": -1}.get(text[index], 0)
            if depth == 0:
                blocks.append(text[start:index])
                break
    return blocks


def detect_quality_tools(root: Path, scan: RepoScan | None = None) -> dict[str, Any]:
    text = build_configuration_text(root, scan)
    gradle = "./gradlew" if (root / "gradlew").exists() else "gradle"
    formatter = next(((name, check, fmt) for name, pattern, check, fmt in FORMATTERS if pattern.search(text)), None)
    flavors = sorted({
        name
        for block in braced_blocks(text, "productFlavors")
        for name in re.findall(r"""(?:create|register|maybeCreate)\(\s*["']([A-Za-z0-9_]+)["']""", block)
        + re.findall(r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*\{", block, re.M)
    } - {"all", "configureEach", "getByName", "named"})
    return {
        "formatter": formatter[0] if formatter else None,
        "format_check": f"{gradle} {formatter[1]}" if formatter else None,
        "format_apply": f"{gradle} {formatter[2]}" if formatter else None,
        "detekt": f"{gradle} detekt" if DETEKT_PLUGIN.search(text) else None,
        "has_product_flavors": "productFlavors" in text,
        "product_flavors": flavors,
    }


def detect_tools_and_commands(
    root: Path, config: dict[str, Any], scan: RepoScan | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    quality = detect_quality_tools(root, scan)
    commands = dict(config["commands"])
    overridden = config.get("_overridden_commands", set())
    for key in ("format_check", "format_apply", "detekt"):
        if key not in overridden and quality[key]:
            commands[key] = quality[key]
    if "ktlint" not in overridden and commands.get("format_check"):
        commands["ktlint"] = commands["format_check"]
    tools = dict(config["tools"])
    tools["gradle"] = "./gradlew" if (root / "gradlew").exists() else "gradle"
    return tools, commands


OVERRIDES_FILE = Path(".ai") / "android-workflow.json"


def durable_overrides(root: Path) -> dict[str, Any]:
    """Facts the Setup agent (or a human) proved; they survive `clean` and re-detection."""
    path = root / OVERRIDES_FILE
    return read_json(path) if path.is_file() else {}


def merge_head(target: Path) -> str | None:
    """The commit being merged in (`pr sync` stopped on a conflict, or before its commit), else None."""
    result = subprocess.run(["git", "-C", str(target), "rev-parse", "-q", "--verify", "MERGE_HEAD"],
                            text=True, capture_output=True, check=False)
    return result.stdout.strip() or None if result.returncode == 0 else None


def pr_base_ref(target: Path) -> str | None:
    """`origin/<base>` of the PR this run delivers or watches (a stacked PR's base is another branch)."""
    try:
        watch = read_json(run_dir(target) / "pr-watch.json")
    except (FileNotFoundError, OSError, ValueError):
        return None
    base = ((watch.get("pr") or {}) if isinstance(watch, dict) else {}).get("base")
    return f"origin/{base}" if base else None


def diff_base(target: Path) -> str | None:
    """The commit this change is measured against.

    While a merge of the base branch is in progress, that is the commit being merged (MERGE_HEAD): the
    change is what this branch adds on top of it, never the base branch's own files.

    Otherwise it is the merge-base of HEAD with the PR's base branch (origin's default branch when there
    is no PR yet) whenever the pinned `base_commit` is behind it, or is not on that branch at all. The
    first: the base branch was merged in after the run started, and its files are not ours. The second:
    the run was started (or recreated) on an existing PR branch, so the pin is a PR commit, and the PR
    is everything since the merge-base. Either way a merge that adds nothing keeps the same file set,
    so the fingerprint and every verdict stay fresh.
    """
    repo_map_path = cache_dir(target) / "repo-map.json"
    base = read_json(repo_map_path).get("base_commit") if repo_map_path.exists() else None
    if not base:
        return None
    merging = merge_head(target)
    if merging:
        return merging

    def git_out(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(target), *args], text=True, capture_output=True, check=False)

    def ancestor(older: str, newer: str) -> bool:
        return git_out("merge-base", "--is-ancestor", older, newer).returncode == 0

    candidates: list[str] = []
    pr_base = pr_base_ref(target)
    if pr_base:
        candidates.append(pr_base)
    head = git_out("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
    candidates += [head] if head else [f"origin/{name}" for name in ("main", "master", "develop")]
    for ref in dict.fromkeys(candidates):
        merged = git_out("merge-base", "HEAD", ref)
        if merged.returncode != 0:
            continue
        upstream = merged.stdout.strip()
        if upstream and upstream != base and (ancestor(base, upstream) or not ancestor(base, ref)):
            return upstream
        break
    return base


def git_base_commit(root: Path) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        text=True,
        capture_output=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def build_project_config(root: Path, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    merged_overrides = deep_merge(durable_overrides(root), overrides or {})
    config = deep_merge(DEFAULT_CONFIG, merged_overrides)
    config["_overridden_commands"] = set((merged_overrides.get("commands") or {}).keys())
    modules = detect_modules(root)
    if config.get("jvm_modules") is None:
        config["jvm_modules"] = detect_jvm_modules(root, modules)
    scan = RepoScan(root)
    tools, commands = detect_tools_and_commands(root, config, scan)
    del config["_overridden_commands"]
    return deep_merge(
        config,
        {
            "schema_version": SCHEMA_VERSION,
            "target_root": str(root.resolve()),
            # The gate reads these; detected values fill only what no override set.
            "tools": tools,
            "commands": commands,
            "detected": {
                "versions": detect_versions(root, scan),
                "modules": modules,
                "module_graph": detect_module_graph(root, modules),
                "architecture": detect_architecture(root, scan),
                "conventions": detect_conventions(root, modules, scan),
                "tests": detect_tests(root, modules),
                "tools": tools,
                "commands": commands,
                "quality": detect_quality_tools(root, scan),
            },
        },
    )


def configure(target: Path, override_path: Path | None = None) -> dict[str, Any]:
    overrides = read_json(override_path) if override_path else {}
    if overrides:
        durable = target / OVERRIDES_FILE
        durable.parent.mkdir(parents=True, exist_ok=True)
        write_json(durable, deep_merge(durable_overrides(target), overrides))
    config = build_project_config(target)
    write_json(cache_dir(target) / "project-config.json", config)
    return config


def bootstrap(target: Path, override_path: Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    cache = cache_dir(target)
    cache.mkdir(parents=True, exist_ok=True)
    ensure_gitignore(target)
    config_path = cache / "project-config.json"
    env_path = cache / "env.json"
    repo_map_path = cache / "repo-map.json"
    current_commit = git_base_commit(target)
    if not override_path and config_path.exists() and env_path.exists() and repo_map_path.exists() and current_commit:
        cached_map = read_json(repo_map_path)
        if cached_map.get("base_commit") == current_commit:
            return read_json(env_path), cached_map
    # Base commit moved (or no cache): re-detect, so build changes are never read from a stale cache.
    config = configure(target, override_path)
    detected = config["detected"]
    env = {
        "schema_version": SCHEMA_VERSION,
        "target_root": config["target_root"],
        "versions": detected["versions"],
        "tools": detected["tools"],
        "commands": detected["commands"],
        "quality_gates": config["quality_gates"],
        "tests": detected["tests"],
    }
    repo_map = {
        "schema_version": SCHEMA_VERSION,
        "base_commit": current_commit,
        "modules": detected["modules"],
        "module_graph": detected["module_graph"],
        "architecture": detected["architecture"],
        "conventions": detected["conventions"],
    }
    write_json(env_path, env)
    write_json(repo_map_path, repo_map)
    return env, repo_map


SETUP_HELPER = KIT_ROOT / "bin" / "feature_setup.py"
KIT_BIN = SETUP_HELPER.parent
PROFILE_FILE = Path(".ai") / "project-profile.md"
PROFILE_REQUIRED_SECTIONS = ("Build commands", "Lint engine", "Tests", "Code patterns")


def profile_gaps(target: Path) -> list[str]:
    """Profile sections the Setup agent must fill before the workflow trusts them."""
    text = text_if_exists(target / PROFILE_FILE)
    gaps = []
    for heading in PROFILE_REQUIRED_SECTIONS:
        match = re.search(rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
        rows = [
            line for line in (match.group(1).splitlines() if match else [])
            if line.startswith("|") and not re.match(r"^\|[\s|:-]*\|?$", line)
            and not re.match(r"^\|\s*(What|Module|Area|Rule)\b", line)
            and not re.search(r"\|\s*\|\s*$", line)
        ]
        if not rows:
            gaps.append(f"profile section `{heading}` is empty")
    return gaps


SETUP_STATE_FILE = Path(".ai") / "workflow" / "_setup" / "profile-state.json"
BUILD_ROOT_FILES = ("gradle/libs.versions.toml", "gradle.properties")
BUILD_ROOT_DIRS = ("buildSrc", "build-logic")


def main_worktree(target: Path) -> Path | None:
    """The repository's main checkout when TARGET is another worktree of it (`git worktree list`); never
    for a folder nested in some other repository."""
    top = subprocess.run(["git", "-C", str(target), "rev-parse", "--show-toplevel"],
                         text=True, capture_output=True, check=False)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != target.resolve():
        return None
    result = subprocess.run(["git", "-C", str(target), "worktree", "list", "--porcelain"],
                            text=True, capture_output=True, check=False)
    first = next((line[len("worktree "):] for line in result.stdout.splitlines() if line.startswith("worktree ")), None)
    if result.returncode != 0 or not first:
        return None
    main = Path(first).resolve()
    return None if main == target.resolve() else main


def build_files(root: Path) -> dict[str, str]:
    """sha256 of every file that decides the build: settings.gradle*, build.gradle* (any module),
    gradle/libs.versions.toml, gradle.properties, buildSrc/ and build-logic/."""
    found: dict[str, str] = {}
    for current, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in PRUNE_DIRS]
        relative = Path(current).relative_to(root).as_posix()
        in_logic = any(relative == name or relative.startswith(name + "/") for name in BUILD_ROOT_DIRS)
        for name in files:
            path = (Path(relative) / name).as_posix() if relative != "." else name
            if in_logic or name.startswith(("settings.gradle", "build.gradle")) or path in BUILD_ROOT_FILES:
                try:
                    found[path] = hashlib.sha256((Path(current) / name).read_bytes()).hexdigest()
                except OSError:
                    continue
    return found


def _setup_helper() -> Any:
    if str(KIT_BIN) not in sys.path:
        sys.path.insert(0, str(KIT_BIN))
    import feature_setup  # type: ignore[import-not-found]

    return feature_setup


def _accepted_setup(root: Path) -> bool:
    """Setup there was accepted and its profile not edited since (a learned Device recipe is no edit)."""
    state = read_json(root / SETUP_STATE_FILE) if (root / SETUP_STATE_FILE).is_file() else {}
    profile = root / PROFILE_FILE
    if not (state.get("complete") and profile.is_file()):
        return False
    digests = {hashlib.sha256(profile.read_bytes()).hexdigest()}
    with contextlib.suppress(Exception):
        digests.add(_setup_helper().profile_digest(profile))
    return state.get("profile_digest") in digests


DEPENDENCY_LINE = re.compile(
    r"^\s*(?:\w*(?:[Ii]mplementation|Api|api|[Cc]ompileOnly|[Rr]untimeOnly)|ksp\w*|kapt\w*|annotationProcessor|"
    r"coreLibraryDesugaring|lintChecks|detektPlugins|platform|enforcedPlatform)\s*[(\s\"']")
CATALOG_LIBRARY_SECTIONS = {"versions", "libraries", "bundles"}


def setup_shape(path: Path) -> bytes | None:
    """A build file as the Setup profile sees it: plugins, modules, flavors and tasks stay; dependency
    versions, dependency declarations and the catalog's libraries go (they never change the gate). None
    when the file is missing."""
    if not path.is_file():
        return None
    data = path.read_bytes()
    try:
        if str(KIT_BIN) not in sys.path:
            sys.path.insert(0, str(KIT_BIN))
        from feature_setup import structural_text  # type: ignore[import-not-found]

        data = structural_text(path.name, data)
    except Exception:  # noqa: BLE001 - without the helper the exact bytes decide
        pass
    if not path.name.endswith((".toml", ".gradle", ".gradle.kts")):
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    kept, section, depth = [], "", 0
    for line in text.splitlines():
        if depth:  # inside a `dependencies { … }` block: what the module depends on, never how it builds
            depth += line.count("{") - line.count("}")
            continue
        header = re.match(r"^\s*\[([^\]]+)\]\s*$", line) if path.name.endswith(".toml") else None
        if header:
            section = header.group(1).strip()
        elif path.name.endswith(".toml") and section in CATALOG_LIBRARY_SECTIONS:
            continue
        elif re.match(r"^\s*dependencies\s*\{", line):
            depth = max(line.count("{") - line.count("}"), 0)
            continue
        elif DEPENDENCY_LINE.match(line):
            continue
        if line.strip():
            kept.append(line.rstrip())
    return "\n".join(kept).encode()


def same_setup_shape(mine: Path, theirs: Path) -> bool:
    ours = setup_shape(mine)
    return ours is not None and ours == setup_shape(theirs)


def _ever_accepted(root: Path) -> bool:
    """Setup there was accepted once (it may be stale now: the code re-checks it) and its profile has no gaps."""
    state = read_json(root / SETUP_STATE_FILE) if (root / SETUP_STATE_FILE).is_file() else {}
    return bool(state.get("accepted_profile_digest") and state.get("accepted_files") is not None
                and (root / PROFILE_FILE).is_file() and not profile_gaps(root))


def adopt_setup(target: Path, source: Path) -> dict[str, Any] | None:
    """A worktree of a checkout set up once: copy its profile, its `.ai/android-workflow.json` and its setup state,
    even when the source is stale or build files differ; `run_setup` then re-checks them here by code
    (`setup_recheck.py`) and the source is never written. None when TARGET is set up already; else
    `{adopted, from, reason}`."""
    if _accepted_setup(target) or not SETUP_HELPER.is_file():
        return None
    if (target / PROFILE_FILE).is_file() and not profile_gaps(target):
        return None  # a filled profile of its own (a Setup agent's work): never overwritten
    if not _ever_accepted(source):
        return {"adopted": False, "from": str(source), "reason": "the source checkout's setup was never accepted"}
    snapshot = Path(".ai") / "workflow" / "_setup" / "profile-accepted.md"
    for relative in (PROFILE_FILE, SETUP_STATE_FILE, snapshot):
        if (source / relative).is_file():
            (target / relative).parent.mkdir(parents=True, exist_ok=True)
            (target / relative).write_bytes((source / relative).read_bytes())
    if not (target / OVERRIDES_FILE).is_file() and (source / OVERRIDES_FILE).is_file():
        (target / OVERRIDES_FILE).write_bytes((source / OVERRIDES_FILE).read_bytes())
    return {"adopted": True, "from": str(source)}


# Why the profile needs Setup again, from `feature_setup.py`. These have a known scope (the build files that
# changed, the rows edited since the accepted snapshot, the exemplars that disappeared), so Setup re-checks
# only that; anything else (missing, never accepted, forced) is a full Setup.
DELTA_SETUP_REASONS = frozenset({"build_changed", "profile_edited", "cited_file_missing"})
FULL_SETUP_STEPS = frozenset({"profile"})


def _accounts_notice(target: Path) -> dict[str, Any]:
    """`{accounts: ...}` for `start` when the app declares test accounts that are not ready on this
    machine, so the developer fills them in before the Device stage needs one; {} otherwise."""
    from android_workflow import accounts

    try:
        config_path = cache_dir(target) / "project-config.json"
        device = accounts.overlay(target, (read_json(config_path) if config_path.is_file() else {}).get("device") or {})
        report = accounts.check(target, device)
    except Exception:  # noqa: BLE001 - a notice, never a reason for start to fail
        return {}
    if report["status"] != "incomplete":
        return {}
    return {"accounts": {name: report[name] for name in ("file", "ready", "missing", "next") if report.get(name)}}


def feature_map_home(target: Path, source_repo: Path | None = None) -> Path:
    """The checkout whose `.ai/feature-map.md` every worktree of the app shares: the main one."""
    return (source_repo or main_worktree(target) or target).resolve()


def setup_spawns(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The Setup agents to start for the missing steps: one for everything that blocks the ticket (strong
    when the profile is involved, else standard), one more in the background for the feature map."""
    blocking = [step["step"] for step in steps if step.get("blocking")]
    spawns: list[dict[str, Any]] = []
    if blocking:
        if FULL_SETUP_STEPS & set(blocking):
            blocking = ["profile"]  # a full Setup covers the sections, variants, formatter and app id
        strong = "profile" in blocking  # a delta is a few named facts: the standard tier
        spawns.append({"agent": "aw-setup", "steps": blocking, "tier": "strong" if strong else "standard",
                       "blocking": True})
    if any(step["step"] == "feature_map" for step in steps):
        spawns.append({"agent": "aw-setup", "steps": ["feature_map"], "tier": "standard", "blocking": False})
    return spawns


def run_setup(
    target: Path,
    force: bool = False,
    accept: bool = False,
    source_repo: Path | None = None,
) -> dict[str, Any]:
    """Project setup, once per configuration: shared profile + fingerprint, quality tools, overrides.

    A worktree of a checkout already set up (`--source-repo`, else the main worktree) adopts that setup
    and rechecks any changed build facts. Returns what the Setup agent must resolve.
    """
    began = time.monotonic()
    if not any((target / name).is_file() for name in ("settings.gradle", "settings.gradle.kts")):
        raise ValueError(f"{target} has no Gradle settings file")
    source = source_repo or main_worktree(target)
    adopted = adopt_setup(target, source) if source and not accept and not force else None
    if source_repo and not (target / OVERRIDES_FILE).is_file() and (source_repo / OVERRIDES_FILE).is_file():
        (target / OVERRIDES_FILE).parent.mkdir(parents=True, exist_ok=True)
        (target / OVERRIDES_FILE).write_text((source_repo / OVERRIDES_FILE).read_text(encoding="utf-8"),
                                             encoding="utf-8")
    helper: dict[str, Any] = {"status": "unavailable", "requires_explorer": True}
    rechecked: dict[str, Any] | None = None
    config = configure(target)
    if SETUP_HELPER.is_file():
        flags = ["--accept"] if accept else ["--ensure"] + (["--force"] if force else [])
        defer_probe = not accept and not force and _ever_accepted(target)
        if defer_probe:
            flags.append("--no-probe")
        if source_repo and not accept:
            flags += ["--source-repo", str(source_repo.resolve())]
        result = subprocess.run(
            [sys.executable, str(SETUP_HELPER), "--repo-root", str(target), *flags],
            text=True, capture_output=True, check=False,
        )
        try:
            helper = json.loads(result.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            helper = {"status": "error", "error": (result.stderr or result.stdout).strip()[-400:]}
        if helper.get("status") == "error":
            raise ValueError(f"setup helper failed: {helper.get('error')}")
        if helper.get("requires_explorer") and not accept and not force:
            from android_workflow import setup_recheck

            review_context = {}
            with contextlib.suppress(FileNotFoundError):
                context_path = run_dir(target) / "pr-context.json"
                if context_path.is_file():
                    review_context = read_json(context_path)
            rechecked = setup_recheck.recheck(target, helper, durable_overrides(target),
                                              config["detected"], target / PROFILE_FILE,
                                              use_gradle=not review_context or review_context.get("own_pr") is True)
            if rechecked["resolved"]:
                accepted = subprocess.run([sys.executable, str(SETUP_HELPER), "--repo-root", str(target), "--accept",
                                           "--expected-configuration", helper["configuration"]],
                                          text=True, capture_output=True, check=False)
                with contextlib.suppress(IndexError, json.JSONDecodeError):
                    after = json.loads(accepted.stdout.strip().splitlines()[-1])
                    rechecked["accepted"] = after.get("status") == "ready"
                    if rechecked["accepted"]:
                        helper = {**after, "why": []}
            else:
                helper = {**helper, "facts_changed": rechecked["facts_changed"]}
        if defer_probe and helper.get("requires_explorer"):
            try:
                helper["probe"] = str(_setup_helper().write_probe(target))
            except (OSError, subprocess.SubprocessError) as error:
                raise ValueError(f"setup probe failed: {error}") from error
    ensure_gitignore(target)
    open_pending_setup(target)
    quality = config["detected"]["quality"]
    overrides = durable_overrides(target)
    reasons: list[str] = []
    steps: list[dict[str, Any]] = []
    if helper.get("requires_explorer"):
        why = [str(item) for item in helper.get("why") or ["not_accepted"]]
        reasons.append("profile is missing, stale or not accepted (" + ", ".join(why) + ")")
        if set(why) <= DELTA_SETUP_REASONS:
            steps.append({"step": "profile_delta", "why": why, "blocking": True,
                          "facts_changed": helper.get("facts_changed") or [],
                          "changed_build_files": helper.get("changed_build_files") or [],
                          "cited_files_missing": helper.get("cited_files_missing") or [],
                          "accepted_snapshot": helper.get("accepted_snapshot")})
        else:
            steps.append({"step": "profile", "why": why, "blocking": True})
    gaps = profile_gaps(target)
    reasons.extend(gaps)
    if gaps:
        steps.append({"step": "profile_sections", "blocking": True,
                      "sections": [re.sub(r"^profile section `(.*)` is empty$", r"\1", gap) for gap in gaps]})
    if quality["has_product_flavors"] and "unit_tests" not in (overrides.get("module_commands") or {}):
        reasons.append(
            "product flavors found "
            f"({', '.join(quality['product_flavors']) or 'names unresolved'}); "
            "record the real compile/test/lint/install tasks in .ai/android-workflow.json"
        )
        steps.append({"step": "variants", "blocking": True, "flavors": quality["product_flavors"]})
    if not config["commands"].get("format_check") and "format_check" not in (overrides.get("commands") or {}):
        reasons.append("no formatter detected; confirm none exists or record it")
        steps.append({"step": "formatter", "blocking": True})
    if not (config.get("device") or {}).get("application_id"):
        reasons.append("debug applicationId / launch entry not recorded")
        steps.append({"step": "app_id", "blocking": True})
    if accept and reasons:
        raise ValueError("cannot accept setup: " + "; ".join(reasons))
    if not reasons and (rechecked or {}).get("accepted"):
        _log_pending_setup(target, "completed", "accepted the saved profile after checking changed facts",
                           "cli", 0, time.monotonic() - began, None)
    from android_workflow import feature_map

    map_home = feature_map_home(target, source_repo)
    map_status = feature_map.status(target, map_home)
    if map_status["status"] != "ok":
        steps.append({"step": "feature_map", "blocking": False, "status": map_status["status"],
                      "path": map_status["path"], "uncovered_count": map_status["uncovered_count"],
                      "uncovered": map_status["uncovered"],
                      "incomplete_rows": map_status.get("incomplete_rows") or []})
    return {
        "status": "ready" if not reasons else "needs_setup_agent",
        "reasons": reasons,
        "missing_steps": steps,
        "spawn": setup_spawns(steps),
        "feature_map": {key: map_status.get(key) for key in ("path", "status", "rows", "uncovered_count", "orphans")},
        **({"adopted_setup": adopted} if adopted else {}),
        **({"rechecked_setup": rechecked} if rechecked else {}),
        **({"new_options": new_options} if (new_options := _new_options(target)) else {}),
        "profile": str(target / PROFILE_FILE),
        "probe": helper.get("probe"),
        "overrides_file": str(target / OVERRIDES_FILE),
        "quality": quality,
        "gate_commands": {key: config["commands"].get(key) for key in (
            "format_check", "format_apply", "detekt", "build", "unit_tests", "android_lint", "install")},
        "module_commands": config["module_commands"],
        "jvm_modules": config.get("jvm_modules") or [],
        "jvm_module_commands": config.get("jvm_module_commands"),
    }


def _new_options(target: Path) -> list[dict[str, Any]]:
    """Kit options this project has neither set nor declined (`options.py`); never fails the setup."""
    from android_workflow import options

    try:
        return options.pending(target)
    except (OSError, ValueError):
        return []


def normalize_question(value: Any, index: int) -> dict[str, Any]:
    if isinstance(value, dict):
        return {
            "id": str(value.get("id", f"business-{index}")),
            "question": str(value.get("question", "")),
            "answer": value.get("answer"),
        }
    return {"id": f"business-{index}", "question": str(value), "answer": None}


# A surface in this set puts the Device stage (T7) on the route; `domain` is the one that does not.
DEVICE_SURFACES = frozenset({
    "ui", "navigation", "permissions", "lifecycle", "runtime_di", "room_migration",
    "notifications", "deeplink", "workmanager", "audio", "analytics",
})
SURFACES = DEVICE_SURFACES | {"domain"}


def parse_surfaces(value: Any) -> list[str]:
    """Surfaces as an agent writes them: a list, or names split by comma, pipe, semicolon or space, any case.

    An unknown name is refused: kept, it matched no device surface and the route silently lost the Device
    (`"ui|analytics"` read as one name did exactly that)."""
    items = value if isinstance(value, (list, tuple)) else [value]
    names: list[str] = []
    for item in items:
        for name in re.split(r"[,|;\s]+", str(item or "").strip().lower()):
            if name and name not in names:
                names.append(name)
    unknown = [name for name in names if name not in SURFACES]
    if unknown:
        raise ValueError(f"unknown surface {', '.join(unknown)}; use {','.join(sorted(SURFACES))} "
                         "(comma-separated; domain is the one that skips the device)")
    return names


def route_for(ticket_type: str, complexity: str, risk: str, surfaces: list[str]) -> list[str]:
    route = ["T0", "T1", "T2"]
    if ticket_type == "bug" or complexity != "low" or risk != "low":
        route.append("T3")
    route.extend(["T4", "T5", "T6"])
    if DEVICE_SURFACES.intersection(surfaces):
        route.append("T7")
    route.extend(["T8", "T9"])
    return route


def infer_surfaces(ticket: dict[str, Any]) -> list[str]:
    explicit = parse_surfaces(ticket.get("surfaces") or [])
    if explicit:
        return explicit
    criteria = " ".join(str(item) for item in ticket.get("acceptance_criteria") or [])
    tokens = set(
        re.findall(
            r"[a-zà-ÿ]+",
            f"{ticket.get('title') or ''} {ticket.get('description') or ''} {criteria}".lower(),
        )
    )
    return [surface for surface, words in SURFACE_KEYWORDS if words & tokens]


# Ticket text may be English or Portuguese, so each surface lists both spellings.
SURFACE_KEYWORDS: tuple[tuple[str, frozenset[str]], ...] = (
    ("notifications", frozenset({
        "notification", "notifications", "reminder", "reminders", "alarm", "push",
        "notificação", "notificações", "notificacao", "lembrete",
    })),
    ("ui", frozenset({
        "icon", "ui", "compose", "layout", "screen", "button", "dialog", "sheet", "toolbar",
        "card", "banner", "color", "colour", "theme", "text", "label", "image", "animation",
        "tela", "botão", "botao", "ícone", "icone", "cor", "tema", "texto", "imagem", "animação",
    })),
    ("navigation", frozenset({
        "navigation", "navigate", "tab", "tabs", "back", "navegação", "navegacao", "aba",
    })),
    ("deeplink", frozenset({"deeplink", "deeplinks", "applink", "universal"})),
    ("permissions", frozenset({"permission", "permissions", "permissão", "permissao"})),
    ("lifecycle", frozenset({"lifecycle", "rotation", "foreground", "background", "resume"})),
    ("workmanager", frozenset({"workmanager", "worker", "periodic", "sync"})),
    # Behavior with nothing to see is still proven on the device, from the filtered logcat.
    ("audio", frozenset({
        "audio", "sound", "tts", "speech", "autoplay", "speaker", "voice",
        "áudio", "som", "voz", "fala",
    })),
    # A vendor is listed only when its name is no ordinary word ("segment", "heap", "adjust") and says
    # analytics by itself (Firebase is also push, crashes and login).
    ("analytics", frozenset({
        "analytics", "event", "events", "tracking", "evento", "eventos",
        "amplitude", "mixpanel", "posthog", "appsflyer", "mparticle", "rudderstack", "clevertap", "countly", "matomo",
    })),
    ("room_migration", frozenset({"room", "migration", "database", "migração", "migracao"})),
)


RUNTIME_SURFACES = frozenset({"audio", "analytics"})


def find_pr_template(root: Path) -> str | None:
    files = (
        root / ".github" / "PULL_REQUEST_TEMPLATE.md",
        root / ".github" / "pull_request_template.md",
        root / "docs" / "pull_request_template.md",
        root / "PULL_REQUEST_TEMPLATE.md",
        root / ".azuredevops" / "pull_request_template.md",
        root / ".bitbucket" / "PULL_REQUEST_TEMPLATE.md",
    )
    for path in files:
        if path.is_file():
            return path.relative_to(root).as_posix()
    for folder in (
        root / ".github" / "PULL_REQUEST_TEMPLATE",
        root / ".gitlab" / "merge_request_templates",
    ):
        if not folder.is_dir():
            continue
        matches = sorted(path for path in folder.glob("*.md") if path.is_file())
        if matches:
            return matches[0].relative_to(root).as_posix()
    return None


def ticket_spec(ticket: dict[str, Any], target: Path | None = None) -> dict[str, Any]:
    ticket_type = str(ticket.get("type", "chore"))
    complexity = str(ticket.get("complexity", "low"))
    risk = str(ticket.get("risk", "low"))
    surfaces = infer_surfaces(ticket)
    questions = [normalize_question(value, index) for index, value in enumerate(ticket.get("business_questions", []), 1)]
    return {
        "schema_version": SCHEMA_VERSION,
        "ticket": {"id": ticket.get("id"), "title": ticket.get("title"), "description": ticket.get("description", "")},
        "type": ticket_type,
        "reproduction": ticket.get("reproduction"),
        "acceptance_criteria": [str(item) for item in ticket.get("acceptance_criteria", [])],
        "surfaces": surfaces,
        "complexity": complexity,
        "risk": risk,
        "business_questions": questions,
        "route": route_for(ticket_type, complexity, risk, surfaces),
        "pr_template": find_pr_template(target) if target else None,
        **({"level_override": ticket["level"]} if ticket.get("level") in LEVELS else {}),
    }


LEVELS = ("express", "standard", "full")

RUN_VERDICTS = ("gate-report.json", "review.json", "device-report.md", "delivery.json", "prebuild.json")


def initialize_later_artifacts(agent_dir: Path, review: bool = False) -> None:
    artifacts = {
        "change-set-map.json": {
            "schema_version": 1, "candidate_files": [], "symbols": [], "related_tests": [],
            "extension_points": [], "neighbor_patterns": [], "affected_modules": [],
            "public_api_changed": False,
        },
        "gate-report.json": {
            "schema_version": 1, "status": "not_run", "steps": [], "retries": 0,
            "prohibitions_respected": True,
        },
        "review.json": {
            "schema_version": 1, "status": "not_run", "blocking": [], "concerns": [], "suggestions": [],
        },
        "stage-metrics.json": {"schema_version": 1, "stages": {}},
    }
    for name, value in artifacts.items():
        path = agent_dir / name
        if not path.exists():
            write_json(path, value)
    markdown = {
        "plan.md": "# Objective\n\nNot required for this route.\n\n# Steps\n\n# Out of scope\n\n# Verification\n",
        "implementation-notes.md": "# Decisions\n\nHost has not implemented yet.\n\n# Trade-offs\n\n# Out of scope\n\n# Assumptions\n",
        "device-report.md": "# Status\n\nnot_run\n\n# Device\n\n# Scenarios\n\n# Evidence\n\n# Not verified\n",
        "stage-log.md": "# Stage log\n\n| time | stage | status | actor | note |\n|---|---|---|---|---|\n",
    }
    if review:  # reviewing someone else's PR: nothing is implemented here, the Planner writes plan.md
        markdown.pop("plan.md")
        markdown.pop("implementation-notes.md")
    for name, value in markdown.items():
        path = agent_dir / name
        if not path.exists():
            path.write_text(value, encoding="utf-8")


def pending_question(spec: dict[str, Any], answers: dict[str, str]) -> dict[str, Any] | None:
    for question in spec["business_questions"]:
        if question.get("answer") is None and question["id"] not in answers:
            return {"id": question["id"], "question": question["question"]}
    return None


def stage_start(state: dict[str, Any], stage: str) -> float:
    state["current_stage"] = stage
    state["stages"][stage] = {"status": "running"}
    return time.monotonic()


def stage_end(
    state: dict[str, Any],
    metrics: dict[str, Any],
    stage: str,
    started: float,
    status: str = "completed",
    **details: Any,
) -> None:
    duration = round(time.monotonic() - started, 6)
    state["stages"][stage] = {"status": status, **details}
    metrics["stages"][stage] = {
        "status": status,
        "wall_time_seconds": duration,
        "attempts": details.get("attempts", 0 if status == "awaiting_host" else 1),
        "tokens": details.get("tokens"),
    }
    if metrics["stages"][stage]["attempts"]:
        metrics["stages"][stage]["attempt_reasons"] = {"first": 1}
        metrics["stages"][stage]["last_close"] = {"status": status, "actor": "cli"}


# Why a stage ran again, kept per attempt in stage-metrics.json (`attempt_reasons`) so the retro tells
# rework from a round that only went on: first, resumed (after the developer's answer or a wait),
# continued (the agent finishing what the CLI opened), rework (the last round failed or was refused),
# fix_round (a loop stage run again by a fix round), repeat (run again after a clean close).
ATTEMPT_REASONS = ("first", "resumed", "continued", "rework", "fix_round", "repeat")
REWORK_STATUSES = frozenset({"failed", "escalated", "blocked", "rejected", "changes_requested", "error", "fail"})
LOOP_STAGES = frozenset({"T4", "T4L", "T5", "T6", "T7", "T10"})


def attempt_reason(
    entry: dict[str, Any], stage: str, actor: str = "cli", resumed: bool = False, refused: bool = False,
) -> str:
    """Why this attempt of `stage` happened, from how its previous attempt closed."""
    if not (entry.get("attempts") or 0):
        return "first"
    last = entry.get("last_close") if isinstance(entry.get("last_close"), dict) else {}
    if refused or last.get("status") in REWORK_STATUSES:
        return "rework"
    if resumed or last.get("needs_input"):
        return "resumed"
    if last.get("actor") == "cli" and actor != "cli":
        return "continued"
    return "fix_round" if stage in LOOP_STAGES else "repeat"


def record_stage_metrics(
    metrics: dict[str, Any],
    stage: str,
    status: str,
    seconds: float | None = None,
    tokens: int | None = None,
    attempts: int = 1,
    reason: str | None = None,
    actor: str = "cli",
    note: str = "",
    reasons: dict[str, int] | None = None,
) -> None:
    """Accumulate across rounds: a stage that runs twice costs twice. Unknown stays None, never 0.

    Each counted attempt keeps its reason (`attempt_reason` when none is given); `reasons` merges counts
    already classified elsewhere (the Setup logged before `start`)."""
    entry = metrics.setdefault("stages", {}).setdefault(stage, {})
    if reasons:
        counts = entry.setdefault("attempt_reasons", {})
        for key, value in reasons.items():
            if key in ATTEMPT_REASONS and isinstance(value, int) and value > 0:
                counts[key] = counts.get(key, 0) + value
    elif attempts > 0:
        why = reason if reason in ATTEMPT_REASONS else attempt_reason(entry, stage, actor)
        counts = entry.setdefault("attempt_reasons", {})
        counts[why] = counts.get(why, 0) + attempts
    if attempts > 0:
        entry["last_close"] = {"status": status, "actor": actor,
                               **({"needs_input": True} if note.lstrip().upper().startswith("NEEDS_INPUT") else {})}
    entry["status"] = status
    if seconds is not None:
        entry["wall_time_seconds"] = round((entry.get("wall_time_seconds") or 0) + max(seconds, 0), 3)
    else:
        entry.setdefault("wall_time_seconds", None)
    if tokens is not None:
        entry["tokens"] = (entry.get("tokens") or 0) + tokens
    else:
        entry.setdefault("tokens", None)
    entry["attempts"] = (entry.get("attempts") or 0) + attempts


def record_totals(metrics: dict[str, Any], state: dict[str, Any]) -> None:
    reported = [
        item["tokens"] for item in metrics.get("stages", {}).values()
        if isinstance(item, dict) and isinstance(item.get("tokens"), int)
    ]
    created = state.get("created_at")
    missing = [
        STAGE_ROLES.get(stage, stage) for stage, item in metrics.get("stages", {}).items()
        if stage in {"T3", "T4", "T4L", "T6", "T7"} and isinstance(item, dict)
        and (item.get("attempts") or 0) > 0 and item.get("tokens") is None
    ]
    metrics["totals"] = {
        "wall_time_seconds": max(int(time.time()) - int(created), 0) if created else None,
        "tokens": sum(reported) if reported else None,
        "stages_reporting_tokens": len(reported),
        # Agents that ran but never reported tokens: the total above leaves them out.
        "stages_missing_tokens": missing,
    }


def review_change_set(target: Path, files: list[str], repo_map: dict[str, Any]) -> dict[str, Any]:
    """The change set of a PR under review: its changed files, the modules they live in and the tests it touches."""
    modules = repo_map.get("modules") or []
    prefixes = {module: str(module_dir(target, module).relative_to(target)) + "/" for module in modules}
    affected = sorted({module for path in files for module, prefix in prefixes.items() if path.startswith(prefix)})
    return {
        "schema_version": 1,
        "candidate_files": [{"path": path, "reason": "changed by the PR"} for path in files],
        "symbols": [],
        "related_tests": [path for path in files if "test" in {part.lower() for part in Path(path).parts}][:12],
        "extension_points": [],
        "neighbor_patterns": [],
        "affected_modules": affected,
        "public_api_changed": False,
        "source": "pr_diff",
    }


def locate_change_set(target: Path, spec: dict[str, Any], repo_map: dict[str, Any]) -> dict[str, Any]:
    raw_terms = re.findall(
        r"[A-Za-zÀ-ÿ_][A-Za-zÀ-ÿ0-9_]{2,}",
        " ".join(
            [
                str(spec["ticket"].get("title") or ""),
                str(spec["ticket"].get("description") or ""),
                *spec["acceptance_criteria"],
            ]
        ),
    )
    ignored = {
        "para", "com", "uma", "que", "the", "and", "android", "quando", "deve", "from",
        "with", "this", "that", "into", "your", "have",
        "for", "not", "are", "was", "been", "will", "can", "should", "when",
        # Common in code too (`bodySmall`): they fill the list, and a look-only change loses the express level.
        "small", "correct",
        "user", "users", "show", "add", "fix", "update", "new", "make", "after", "before",
        "must", "only", "also", "all", "any", "some", "screen", "app", "feature", "bug",
        # Portuguese function words, for tickets written in Portuguese.
        "por", "pelo", "pela", "como", "mais", "sem", "dos", "das", "nos", "nas", "sobre",
        "após", "antes", "usuário", "usuario", "mostrar", "exibir", "adicionar", "corrigir",
        "alterar", "ajustar", "novo", "nova", "tela", "não", "nao", "ser", "está", "esta",
    }
    skip_parts = PRUNE_DIRS
    terms = {term.lower() for term in raw_terms if term.lower() not in ignored}
    scored: list[tuple[int, dict[str, Any]]] = []
    source_paths: list[Path] = []
    suffixes = {".kt", ".java", ".xml"}
    for root, dirs, files in os.walk(target):
        dirs[:] = [name for name in dirs if name not in skip_parts]
        source_paths.extend(Path(root) / name for name in files if Path(name).suffix in suffixes)
    for path in source_paths:
        relative = str(path.relative_to(target))
        haystack_path = f"{path.stem} {relative}".lower()
        content = None
        matched: list[str] = []
        score = 0
        for term in terms:
            if term in haystack_path:
                score += 3
                matched.append(term)
                continue
            if content is None:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                content = text_if_exists(path).lower() if size and size <= 64_000 else ""
            if term in content:
                score += 1
                matched.append(term)
        if matched:
            scored.append((score, {"path": relative, "matched_terms": sorted(matched)[:8]}))
    scored.sort(key=lambda item: (-item[0], item[1]["path"]))
    candidates = [item[1] for item in scored[:12]]
    modules = repo_map["modules"]
    affected = sorted(
        {
            module
            for item in candidates
            for module in modules
            if item["path"].startswith(str(module_dir(target, module).relative_to(target)) + "/")
        }
    )
    candidate_stems = {Path(item["path"]).stem.removesuffix("Test") for item in candidates}
    related_tests = [
        str(path.relative_to(target))
        for path in source_paths
        if "test" in {part.lower() for part in path.parts}
        and any(stem and stem in path.stem for stem in candidate_stems)
    ][:12]
    return {
        "schema_version": 1,
        "candidate_files": candidates,
        "symbols": [],
        "related_tests": related_tests[:12],
        "extension_points": [],
        "neighbor_patterns": [],
        "affected_modules": affected,
        "public_api_changed": False,
    }


def write_plan(agent_dir: Path, spec: dict[str, Any], change_set: dict[str, Any]) -> None:
    candidates = "\n".join(f"- `{item['path']}`" for item in change_set["candidate_files"][:10]) or "- Target not located yet"
    bug_step = "- Reproduce deterministically and add a failing test before the fix.\n" if spec["type"] == "bug" else ""
    content = (
        f"# Objective\n\n{spec['ticket'].get('title') or 'Execute the given ticket.'}\n\n"
        f"# Steps\n\n{bug_step}- Confirm candidate files.\n- Implement the smallest change.\n"
        f"- Validate acceptance criteria and tests.\n\n# Candidate files\n\n{candidates}\n\n"
        "# Out of scope\n\n- Files and modules outside `change-set-map.json`.\n\n"
        "# Verification\n\n- Incremental gates for affected modules.\n"
    )
    (agent_dir / "plan.md").write_text(content, encoding="utf-8")


def execute_command(
    command: str,
    target: Path,
    timeout: int,
    full_output: bool = False,
) -> dict[str, Any]:
    """Run `command` in `target` and keep the tail of its output."""
    started = time.monotonic()
    try:
        from android_workflow.gradle_cache import wrap

        parts, env = wrap(shlex.split(command), target)
        result = subprocess.run(
            parts,
            cwd=target,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        combined = (result.stdout + "\n" + result.stderr).strip().splitlines()
        command_result = {
            "command": command,
            "exit_code": result.returncode,
            "duration_seconds": round(time.monotonic() - started, 3),
            "output_excerpt": combined[-25:],
        }
        if full_output:
            command_result["output"] = combined
        return command_result
    except (OSError, subprocess.TimeoutExpired) as error:
        return {
            "command": command,
            "exit_code": 124 if isinstance(error, subprocess.TimeoutExpired) else 127,
            "duration_seconds": round(time.monotonic() - started, 3),
            "output_excerpt": [str(error)],
            **({"output": [str(error)]} if full_output else {}),
        }


def secret_scan(target: Path) -> dict[str, Any]:
    base = diff_base(target)
    result = subprocess.run(
        ["git", "-C", str(target), "diff", base or "HEAD", "--no-ext-diff", "--unified=0"],
        text=True,
        capture_output=True,
        check=False,
    )
    status = subprocess.run(
        ["git", "-C", str(target), "status", "--porcelain"],
        text=True,
        capture_output=True,
        check=False,
    )
    lines = result.stdout.splitlines()
    for entry in status.stdout.splitlines():
        if not entry.startswith("?? "):
            continue
        path = target / entry[3:]
        if path.is_file() and path.stat().st_size <= 1_000_000:
            lines.extend(f"+{line}" for line in text_if_exists(path).splitlines())
    patterns = [
        re.compile(r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY"),
        re.compile(r"(?i)(?:api[_-]?key|secret|token|password)\s*[:=]\s*['\"][^'\"]{8,}"),
    ]
    findings = []
    for index, line in enumerate(lines, 1):
        if line.startswith("+") and not line.startswith("+++") and any(pattern.search(line) for pattern in patterns):
            findings.append({"diff_line": index, "kind": "possible_secret"})
    return {"status": "failed" if findings else "passed", "findings": findings}


def modules_for_paths(target: Path, paths: list[str], modules: list[str]) -> list[str]:
    """Map changed files to the deepest Gradle module that contains them."""
    found: set[str] = set()
    for name in paths:
        best: tuple[int, str] | None = None
        for module in modules:
            prefix = module_dir(target, module).relative_to(target).as_posix() + "/"
            if name.startswith(prefix) and (best is None or len(prefix) > best[0]):
                best = (len(prefix), module)
        if best:
            found.add(best[1])
    return sorted(found)


def gate_modules(target: Path, change_set: dict[str, Any]) -> list[str]:
    """Gate the modules the Implementer actually touched, not the Localizer's guess."""
    return gate_scope(target, change_set)[0]


def gate_scope(target: Path, change_set: dict[str, Any]) -> tuple[list[str], bool]:
    """Modules to gate, and whether every changed file lives inside one of them."""
    repo_map_path = cache_dir(target) / "repo-map.json"
    cached = read_json(repo_map_path).get("modules", []) if repo_map_path.exists() else []
    modules = detect_modules(target) or cached
    changes = source_changes(target)
    touched = modules_for_paths(target, changes, modules)
    if not touched:
        return list(change_set.get("affected_modules") or []), False
    covered = all(modules_for_paths(target, [name], modules) for name in changes)
    return touched, covered


DECLARATION_PATTERN = re.compile(
    r"^(?!(?:[a-z]+[ \t]+)*(?:private|internal)[ \t])(?:[a-z]+[ \t]+)*(?:class|interface|object|typealias)"
    r"[ \t]+([A-Z]\w*)",
    re.M,
)
SOURCE_SUFFIXES = frozenset({".kt", ".java"})


MAX_CONSUMER_TEST_CLASSES = 40


def consumer_test_classes(target: Path, consumers: list[str], names: set[str]) -> dict[str, list[str] | None]:
    """Per consumer module, the test classes (`com.example.FooTest`) that mention a changed declaration.

    An empty list means none does; None (too many, or a class name that cannot be read) means run them all.
    """
    found: dict[str, list[str] | None] = {}
    patterns = [argument for name in sorted(names) for argument in ("-e", name)]
    for module in consumers:
        folders = [path.relative_to(target).as_posix() for path in sorted(module_dir(target, module).glob("src/test*"))
                   if path.is_dir() and "fixtures" not in path.name.lower()]
        if not folders or not patterns:
            found[module] = []
            continue
        result = subprocess.run(
            ["git", "-C", str(target), "grep", "--untracked", "-l", "-w", "-F", *patterns, "--", *folders],
            text=True, capture_output=True, check=False,
        )
        if result.returncode not in (0, 1):  # 1 = no match; anything else: not readable, run them all
            found[module] = None
            continue
        hits = [line for line in result.stdout.splitlines() if line]
        classes: list[str] = []
        for hit in hits:
            path = target / hit
            text = text_if_exists(path)
            if path.suffix not in SOURCE_SUFFIXES or "@Test" not in text:
                continue  # a fake or a helper is not a test class: filtering on it would match nothing
            package = re.search(r"^\s*package\s+([\w.]+)", text, re.M)
            classes.append(f"{package.group(1)}.{path.stem}" if package else path.stem)
        found[module] = None if len(classes) > MAX_CONSUMER_TEST_CLASSES else sorted(set(classes))
    return found


def changed_declarations(target: Path, changes: list[str]) -> set[str]:
    """Type names another module could reference: each changed main-source file's name and its
    top-level declarations that are neither private nor internal (nested types go through them)."""
    names: set[str] = set()
    for name in changes:
        path = Path(name)
        if path.suffix not in SOURCE_SUFFIXES or "main" not in path.parts:
            continue
        names.add(path.stem)
        names.update(DECLARATION_PATTERN.findall(text_if_exists(target / name)))
    return names


def consumer_modules(
    target: Path, config: dict[str, Any], touched: list[str], changes: list[str],
) -> tuple[list[str], list[str]]:
    """Modules that depend on a touched module and reference one of its changed declarations.

    The gate otherwise builds only the touched modules, so a changed type breaks its callers in CI
    first. Returns the modules to gate and the ones left out over `max_consumer_modules`.
    """
    graph = (config.get("detected") or {}).get("module_graph") or {}
    names = changed_declarations(target, changes)
    if not graph or not names or not touched:
        return [], []
    dependents: dict[str, set[str]] = {}
    for module, dependencies in graph.items():
        for dependency in dependencies:
            dependents.setdefault(dependency, set()).add(module)
    seen = set(touched)
    queue = list(touched)
    candidates: list[str] = []
    while queue:
        for module in sorted(dependents.get(queue.pop(0), ())):
            if module not in seen:
                seen.add(module)
                candidates.append(module)
                queue.append(module)
    if not candidates:
        return [], []
    directories = [module_dir(target, module).relative_to(target).as_posix() for module in candidates]
    patterns = [argument for name in sorted(names) for argument in ("-e", name)]
    hits = git_lines(target, "grep", "-l", "-w", "-F", *patterns, "--", *directories) or []
    found = set(modules_for_paths(target, hits, candidates))
    consumers = [module for module in candidates if module in found]
    limit = int((config.get("quality_gates") or {}).get("max_consumer_modules", 12))
    return consumers[:limit], consumers[limit:]


COVERS_PATTERN = re.compile(r"^covers:[ \t]*\n((?:[ \t]+-[ \t]*\S.*\n?)+)", re.M)


def doc_covers(text: str) -> list[str]:
    """The `covers:` list of a doc's YAML frontmatter; empty when it has none."""
    if not text.startswith("---"):
        return []
    frontmatter = text.split("\n---", 1)[0]
    found = COVERS_PATTERN.search(frontmatter + "\n")
    if not found:
        return []
    entries = (line.strip()[1:].strip().strip("'\"") for line in found.group(1).splitlines())
    return [entry.rstrip("/") for entry in entries if entry]


def feature_docs_step(target: Path, config: dict[str, Any], changes: list[str]) -> dict[str, Any] | None:
    """Fail when a production file changed under a path a feature doc `covers:` and that doc did not.

    Reads the working tree, so it holds before anything is committed. Off unless the project
    records `feature_docs.glob`.
    """
    pattern = (config.get("feature_docs") or {}).get("glob")
    if not pattern:
        return None
    # `changes` holds source files only; the docs themselves (.md) come from the full change list.
    edited = set(changes) | set(changed_paths(target)[0])
    stale: list[str] = []
    for doc in sorted(target.glob(pattern)):
        relative = doc.relative_to(target).as_posix()
        if relative in edited:
            continue
        covered = [
            name for name in changes
            for cover in doc_covers(text_if_exists(doc))
            if name.startswith(cover + "/") and "main" in Path(name).parts
        ]
        if covered:
            stale.append(f"{relative} covers {len(covered)} changed file(s) but was not updated: " + ", ".join(covered[:5]))
    return {
        "command": f"feature docs ({pattern})",
        "exit_code": 1 if stale else 0,
        "outcome": "failed" if stale else "passed",
        "duration_seconds": 0.0,
        "output_excerpt": stale,
    }


GRADLE_EXECUTABLES = frozenset({"gradlew", "gradle", "gradlew.bat"})


TASK_OPTIONS = frozenset({"--tests"})


def gradle_task_args(command: str) -> tuple[str, list[tuple[str, list[str]]]] | None:
    """`(program, [(task, its options)])` for a Gradle task command. Only task options the gate
    writes itself (`--tests <filter>` after a test task) are allowed; any other flag → None."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    if len(parts) < 2 or Path(parts[0]).name not in GRADLE_EXECUTABLES:
        return None
    tasks: list[tuple[str, list[str]]] = []
    index = 1
    while index < len(parts):
        part = parts[index]
        if part in TASK_OPTIONS and tasks and index + 1 < len(parts) and not parts[index + 1].startswith("-"):
            tasks[-1][1].extend([part, parts[index + 1]])
            index += 2
            continue
        if part.startswith("-"):
            return None
        tasks.append((part, []))
        index += 1
    return (parts[0], tasks) if tasks else None


def gradle_invocation(command: str) -> tuple[str, list[str]] | None:
    """`(program, tasks)` for a plain Gradle task command; None when it has flags or is not Gradle."""
    parsed = gradle_task_args(command)
    return (parsed[0], [task for task, _ in parsed[1]]) if parsed else None


def scoped_format_checks(format_check: str, modules: list[str]) -> list[str]:
    """`./gradlew lintKotlin` → `./gradlew :a:lintKotlin ...`; anything else is kept whole."""
    invocation = gradle_invocation(format_check)
    if not invocation or not modules:
        return [format_check]
    program, tasks = invocation
    if len(tasks) != 1 or ":" in tasks[0]:
        return [format_check]
    return [shlex.join([program, f"{module}:{tasks[0]}"]) for module in modules]


def gate_commands(
    config: dict[str, Any],
    change_set: dict[str, Any],
    needs_device: bool,
    modules: list[str] | None = None,
    scope_format: bool = False,
    consumers: list[str] | None = None,
    consumer_tests: dict[str, list[str] | None] | None = None,
) -> list[str]:
    """Order steps so the cheapest likely failure runs first; lint is last because it is slowest.

    The APK is not assembled here: the Device stage builds and installs it once. With
    `scope_format`, the formatter runs only in `modules` (every changed file must live in one).
    """
    del needs_device  # kept for call-site compatibility
    commands: list[str] = []
    format_check = config["commands"].get("format_check") or config["commands"].get("ktlint")
    if format_check:
        commands.extend(scoped_format_checks(format_check, modules or []) if scope_format else [format_check])
    modules = change_set["affected_modules"] if modules is None else modules
    if modules:
        jvm = set(config.get("jvm_modules") or [])
        known = set((config.get("detected") or {}).get("modules") or [])
        unknown = [module for module in modules if module not in known]
        if unknown and config.get("target_root"):
            jvm.update(detect_jvm_modules(Path(config["target_root"]), unknown))
        unknown = [module for module in consumers or [] if module not in known and module not in jvm]
        if unknown and config.get("target_root"):
            jvm.update(detect_jvm_modules(Path(config["target_root"]), unknown))
        android_tests = (detect_android_test_modules(Path(config["target_root"]), [*modules, *(consumers or [])])
                         if config.get("target_root") else {})
        for name in ("compile", "unit_tests", "android_lint"):
            for module in [*modules, *(consumers if name != "android_lint" and consumers else [])]:
                table = config.get("jvm_module_commands", {}) if module in jvm else config["module_commands"]
                template = table.get(name)
                if not template or (module in android_tests and name != "compile"):
                    continue
                command = template.format(module=module)
                if module in android_tests:
                    command = re.sub(rf"{re.escape(module)}:compile\w*Kotlin\b", f"{module}:{android_tests[module]}", command)
                parsed = gradle_task_args(command)
                if (name == "unit_tests" and module not in modules and consumer_tests is not None and module in consumer_tests
                        and parsed and len(parsed[1]) == 1):
                    # A consumer runs only the test classes that use a changed declaration (None: all of them).
                    classes = consumer_tests[module]
                    if classes == [] and table.get("compile"):
                        continue  # no test of this module uses it: compiling the module is the check
                    if classes:
                        command += "".join(f" --tests {shlex.quote(name_)}" for name_ in classes)
                commands.append(command)
        if config["commands"].get("detekt"):
            commands.append(config["commands"]["detekt"])
    else:
        commands.extend(
            command
            for command in (
                config["commands"].get("build"),
                config["commands"].get("unit_tests"),
                config["commands"].get("detekt"),
                config["commands"].get("android_lint"),
            )
            if command
        )
    if change_set.get("public_api_changed") and config["commands"].get("unit_tests"):
        commands.append(config["commands"]["unit_tests"])
    return list(dict.fromkeys(commands))


PASSING_OUTCOMES = frozenset({"passed", "waived"})
EXPRESS_MAX_FILES = 3
FAILED_TASK_PATTERN = re.compile(r"Execution failed for task '([^']+)'")
TASK_LINE_PATTERN = re.compile(r"^> Task (:\S*)(?:\s+(\S.*))?$")
MISSING_TASK_PATTERN = re.compile(r"Cannot locate tasks? that match '([^']+)'")
BASELINE_CREATED_PATTERN = re.compile(r"Created baseline file (\S+)")
BASELINE_ABORT = "Aborting build since new baseline file was created"
BASELINE_NAME_PATTERN = re.compile(r"(?i)baseline[^/]*\.xml$")
LINT_REPORT_PATTERN = re.compile(r"The full lint text report is located at:\s*(\S+)")
LINT_LINE_PATTERN = re.compile(r"^.+?:(\d+): (?:Error|Fatal|Warning): ")
LINT_HEADER_PATTERN = re.compile(r"^.+?:(?:\d+:)? (?:Error|Fatal|Warning): ")
LINT_ISSUE_PATTERN = re.compile(r"^(.+?):(?:\d+:)? (Error|Fatal|Warning): (.+) \[([\w-]+)(?: from [^\]]+)?\]$")
KOTLINTER_ISSUE_PATTERN = re.compile(r"^(\S+?\.kts?):\d+:\d+:? Lint error > (.+)$")
LINT_SUMMARY_PATTERN = re.compile(r"^\s*(\d+) errors?, (\d+) warnings?", re.M)
WAIVABLE_CATEGORIES = frozenset({"android_lint", "format"})
# Formatter, compiler and test findings are printed before the failure summary, not inside it.
DIAGNOSTIC_LINE_PATTERN = re.compile(r"Lint error >|^e: |: error: | FAILED$|\.(?:kt|kts|java|xml):\d+")


def step_passes(step: dict[str, Any]) -> bool:
    outcome = step.get("outcome") or ("passed" if step.get("exit_code") == 0 else "failed")
    return outcome in PASSING_OUTCOMES


def gate_steps_pass(steps: list[dict[str, Any]]) -> bool:
    return all(step_passes(step) for step in steps)


def gate_units(commands: list[str], batch: bool) -> list[list[str]]:
    """Plain Gradle task commands share one invocation; anything else runs on its own, in order."""
    units: list[list[str]] = []
    batch_index: int | None = None
    program: str | None = None
    for command in commands:
        invocation = gradle_invocation(command)
        if batch and invocation and program in (None, invocation[0]):
            if batch_index is None:
                batch_index, program = len(units), invocation[0]
                units.append([])
            units[batch_index].append(command)
        else:
            units.append([command])
    return units


def failure_blocks(lines: list[str]) -> dict[str, list[str]]:
    """`* What went wrong` text per failed task path."""
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for line in lines:
        match = FAILED_TASK_PATTERN.search(line)
        if match:
            current = match.group(1)
            blocks.setdefault(current, []).append(line.strip())
            continue
        stripped = line.strip()
        if current is None:
            continue
        if stripped.startswith(("* Try:", "* What went wrong", "BUILD FAILED")) or re.match(r"^={5,}", stripped):
            current = None
            continue
        blocks[current].append(line.rstrip())
    return blocks


def task_matches(requested: str, executed: str, prefix: bool) -> bool:
    """`:a:lintKotlin` covers `:a:lintKotlinMain`; a bare name selects that task in every project."""
    project, _, name = executed.rpartition(":")
    if requested.startswith(":"):
        want_project, _, want_name = requested.rpartition(":")
        if project != want_project:
            return False
    else:
        want_name = requested
    return name.startswith(want_name) if prefix else name == want_name


def failure_category(command: str) -> str | None:
    """Classify lint and formatter tasks for their diagnostic output."""
    invocation = gradle_invocation(command)
    if not invocation:
        return None
    names = [task.rpartition(":")[2].lower() for task in invocation[1]]
    if any(name.startswith("lintkotlin") or "ktlint" in name or "spotless" in name for name in names):
        return "format"
    if any(name.startswith("lint") for name in names):
        return "android_lint"
    return None


def relative_to_root(path: str, root: Path) -> str:
    text = path[len("file://"):] if path.startswith("file://") else path
    candidate = Path(text)
    if candidate.is_absolute():
        try:
            return candidate.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return candidate.as_posix()
    return candidate.as_posix()


def finding_line(text: str) -> int | None:
    match = LINT_LINE_PATTERN.match(text.strip())
    return int(match.group(1)) if match else None


def lint_issue_lines(lines: list[str]) -> list[str]:
    """One string per lint finding: a long message wraps onto later lines, its `[IssueId]` on the last one."""
    joined: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if not LINT_HEADER_PATTERN.match(line):
            continue
        while not LINT_ISSUE_PATTERN.match(line) and index < len(lines):
            following = lines[index].strip()
            if not following or LINT_HEADER_PATTERN.match(following):
                break
            line = f"{line} {following}"
            index += 1
        joined.append(line)
    return joined


def step_findings(command: str, block: list[str], lines: list[str], root: Path) -> list[tuple[str, str, int | None]]:
    """`(file, finding, line)`, keyed without line numbers so an edit above an old finding is not new."""
    category = failure_category(command)
    found: list[tuple[str, str, int | None]] = []
    if category == "android_lint":
        reports = dict.fromkeys(LINT_REPORT_PATTERN.findall("\n".join(block)))
        for report in reports:
            for line in lint_issue_lines(text_if_exists(Path(report)).splitlines()):
                match = LINT_ISSUE_PATTERN.match(line)
                if match:
                    path = relative_to_root(match.group(1), root)
                    found.append((path, f"{path} [{match.group(4)}] {match.group(3)}", finding_line(line)))
        # Some AGP versions print the finding inline but omit the report path from an individual
        # task's failure block when multiple lint tasks run together. Preserve changed-file
        # classification in that case by reading the same diagnostic format directly.
        if not reports:
            for line in lint_issue_lines(block):
                match = LINT_ISSUE_PATTERN.match(line)
                if match:
                    path = relative_to_root(match.group(1), root)
                    found.append((path, f"{path} [{match.group(4)}] {match.group(3)}", finding_line(line)))
    elif category == "format":
        tasks = (gradle_invocation(command) or ("", []))[1]
        prefixes = [
            module_dir(root, task.rpartition(":")[0]).relative_to(root).as_posix() + "/"
            for task in tasks
            if task.startswith(":") and task.rpartition(":")[0]
        ]
        for line in lines:
            match = KOTLINTER_ISSUE_PATTERN.match(line.strip())
            if not match:
                continue
            path = relative_to_root(match.group(1), root)
            if not prefixes or any(path.startswith(prefix) for prefix in prefixes):
                found.append((path, f"{path} {match.group(2)}", None))
    return found


def step_diagnostics(command: str, block: list[str], lines: list[str], root: Path) -> list[str]:
    return [key for _, key, _ in step_findings(command, block, lines, root)]


def lint_report_total(block: list[str]) -> int | None:
    """Findings the lint text reports announce (`3 errors, 2 warnings`); None when none say."""
    totals = [
        int(match.group(1)) + int(match.group(2))
        for report in dict.fromkeys(LINT_REPORT_PATTERN.findall("\n".join(block)))
        for match in [LINT_SUMMARY_PATTERN.search(text_if_exists(Path(report)))]
        if match
    ]
    return sum(totals) if totals else None


def related_diagnostics(tasks: list[str], lines: list[str], root: Path) -> list[str]:
    """Up to 15 finding lines from the modules these tasks belong to (test failures name no path)."""
    folders = []
    for task in tasks:
        project = task.rpartition(":")[0] if task.startswith(":") else ""
        if project:
            folder = module_dir(root, project)
            folders += [f"{folder}/", f"{folder.relative_to(root).as_posix()}/"]
    related = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("> Task") or not DIAGNOSTIC_LINE_PATTERN.search(stripped):
            continue
        if not folders or stripped.endswith(" FAILED") or any(folder in stripped for folder in folders):
            related.append(stripped)
    return related[:15]


def run_gradle_batch(
    program: str,
    commands: list[str],
    root: Path,
    timeout: int,
    log_path: Path,
    exclude: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run every task in one `--continue` build and give each original command its own outcome.

    `timeout` is per command, as when each ran alone, so the batch keeps the same total bound.
    """
    batch_args = [program]
    added: set[str] = set()
    for command in commands:
        for task, options in (gradle_task_args(command) or ("", []))[1]:
            if task not in added:  # a task option (`--tests`) belongs right after its task
                added.add(task)
                batch_args.extend([task, *options])
    lint_init_script: Path | None = None
    if any(failure_category(command) == "android_lint" for command in commands):
        batch_args.extend([
            "-Pandroid.experimental.lint.missingBaselineIsEmptyBaseline=true",
            "-Dlint.baselines.continue=true",
        ])
        root_init_script = log_path.with_name(f"{log_path.stem}-lint.init.gradle")
        root_init_script.parent.mkdir(parents=True, exist_ok=True)
        root_init_script.write_text(
            """gradle.afterProject { project, state ->
    def android = project.extensions.findByName('android')
    if (android != null) {
        android.lint.warningsAsErrors = true
    }
}
""",
            encoding="utf-8",
        )
        lint_init_script = root_init_script
        batch_args.extend(["--init-script", str(lint_init_script)])
    if any("--tests" in options for command in commands for _, options in (gradle_task_args(command) or ("", []))[1]):
        # A filter whose class was renamed or deleted since an earlier round matches nothing: not a failure.
        tests_init = cache_dir(root) / "gate-test-filters.init.gradle"
        tests_init.parent.mkdir(parents=True, exist_ok=True)
        tests_init.write_text(
            "allprojects {\n    tasks.withType(Test).configureEach { filter.failOnNoMatchingTests = false }\n}\n",
            encoding="utf-8",
        )
        batch_args.extend(["--init-script", str(tests_init)])
    for task in exclude or []:
        batch_args.extend(["-x", task])
    batch = shlex.join([*batch_args, "--continue", "--console=plain"])
    try:
        result = execute_command(batch, root, timeout * len(commands), full_output=True)
    finally:
        if lint_init_script is not None:
            lint_init_script.unlink(missing_ok=True)
    lines = result.pop("output")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    code = result["exit_code"]
    task_lines = [match for match in map(TASK_LINE_PATTERN.match, lines) if match]
    seen = [match.group(1) for match in task_lines]
    blocks = failure_blocks(lines)
    failed = list(dict.fromkeys([
        *blocks,
        *(match.group(1) for match in task_lines if (match.group(2) or "").startswith("FAILED")),
    ]))
    steps: list[dict[str, Any]] = []
    for index, command in enumerate(commands):
        own_tasks = (gradle_invocation(command) or ("", []))[1]
        own_failed = [task for task in failed if any(task_matches(want, task, True) for want in own_tasks)]
        ran = all(any(task_matches(want, task, False) for task in seen) for want in own_tasks)
        if code == 0:
            outcome = "passed"
        elif own_failed:
            outcome = "failed"
        else:
            outcome = "passed" if ran else "not_run"
        step: dict[str, Any] = {
            "command": command,
            "exit_code": 0 if outcome == "passed" else (code or 1),
            "duration_seconds": result["duration_seconds"] if index == 0 else None,
            "outcome": outcome,
            "log": str(log_path),
            "output_excerpt": [],
        }
        if index == 0:
            step["batch"] = batch
        if outcome == "failed":
            block = [line for task in own_failed for line in blocks.get(task, [])]
            step["failed_tasks"] = own_failed
            step["output_excerpt"] = (
                [line for line in block if line.strip()][:30] + related_diagnostics(own_tasks, lines, root)
            ) or lines[-25:]
            findings = step_findings(command, block, lines, root)
            step["_findings"] = findings
            step["_diagnostics"] = [key for _, key, _ in findings]
            if failure_category(command) == "android_lint":
                step["_expected_findings"] = lint_report_total(block)
        elif outcome == "not_run":
            step["output_excerpt"] = (
                ["not run: a task it depends on failed; see the failed steps"] if failed else lines[-25:]
            )
        steps.append(step)
    return steps, lines


def git_lines(target: Path, *args: str) -> list[str] | None:
    result = subprocess.run(["git", "-C", str(target), *args], text=True, capture_output=True, check=False)
    return [line for line in result.stdout.splitlines() if line] if result.returncode == 0 else None


def git_tracked(target: Path, relative: str) -> bool:
    return git_lines(target, "ls-files", "--error-unmatch", "--", relative) is not None


def untracked_baselines(target: Path) -> set[str]:
    listed = git_lines(target, "ls-files", "--others", "--exclude-standard") or []
    return {name for name in listed if BASELINE_NAME_PATTERN.search(name)}


def settle_lint_baselines(
    target: Path,
    steps: list[dict[str, Any]],
    lines: list[str],
    before: set[str],
) -> list[str]:
    """Clean up a baseline created by lint when the AGP empty-baseline option is unsupported.

    Such a run has no lint verdict, so delete only newly created, untracked files and mark it
    unverified. Supported AGP versions analyze a missing baseline as empty and return findings.
    """
    created = untracked_baselines(target) - before
    for match in BASELINE_CREATED_PATTERN.finditer("\n".join(lines)):
        relative = relative_to_root(match.group(1), target)
        if relative not in before and not Path(relative).is_absolute() and (target / relative).is_file():
            created.add(relative)
    removed = []
    for relative in sorted(created):
        if (target / relative).is_file() and not git_tracked(target, relative):
            (target / relative).unlink()
            removed.append(relative)
    # Older AGP may create a baseline despite the empty-baseline option; it still hid all findings.
    baseline_dirs = {Path(relative).parent.as_posix() for relative in removed}
    warnings = []
    for step in steps:
        aborted = step["outcome"] == "failed" and any(BASELINE_ABORT in line for line in step["output_excerpt"])
        absorbed = step["outcome"] == "passed" and failure_category(step["command"]) == "android_lint" and any(
            module_dir(target, task.rpartition(":")[0]).relative_to(target).as_posix() in baseline_dirs
            for task in (gradle_invocation(step["command"]) or ("", []))[1]
            if task.startswith(":") and task.rpartition(":")[0]
        )
        if aborted or absorbed:
            step["outcome"] = "unverified"
            step["reason"] = "lint_baseline_missing"
            step.pop("_diagnostics", None)
            deleted = f" (deleted: {', '.join(removed)})" if removed else ""
            warnings.append(
                f"`{step['command']}` not verified: the module has no checked-in lint baseline, so lint "
                f"wrote one{deleted} and gave no verdict"
            )
    return warnings


def git_status_paths(target: Path) -> list[str]:
    """Every modified, deleted, renamed or untracked path (ignored files excluded)."""
    result = subprocess.run(
        ["git", "-C", str(target), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        text=True, capture_output=True, check=False,
    )
    parts = result.stdout.split("\0")
    paths: list[str] = []
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if len(entry) < 4:
            continue
        paths.append(entry[3:])
        if entry[0] in "RC":
            index += 1
    return paths


def merged_in(target: Path, names: Any) -> list[str]:
    """`names` without the files a merge in progress brought from the base branch: during a merge `git
    status` lists every file the base changed as staged, though this change never wrote them."""
    names = list(names)
    merging = merge_head(target)
    if not merging:
        return names
    ours = set(git_lines(target, "diff", "--name-only", merging) or [])
    ours.update(git_lines(target, "ls-files", "--others", "--exclude-standard") or [])
    return [name for name in names if name in ours]


def touched_files(target: Path) -> set[str]:
    """Every file this change touches, whatever its type: the scope lint findings are judged against."""
    names = set(source_changes(target)) | set(merged_in(target, git_status_paths(target)))
    base = diff_base(target)
    diff = subprocess.run(
        ["git", "-C", str(target), "diff", "--name-only", *([base] if base else [])],
        text=True, capture_output=True, check=False,
    )
    names.update(line.strip() for line in diff.stdout.splitlines() if line.strip())
    return {name for name in names if ".ai" not in Path(name).parts}


def tree_state(target: Path) -> dict[str, str]:
    """Content hash of every path `git status` lists; a missing file hashes as deleted."""
    state: dict[str, str] = {}
    for name in git_status_paths(target):
        path = target / name
        state[name] = hashlib.sha1(path.read_bytes()).hexdigest() if path.is_file() else "<deleted>"
    return state


HUNK_PATTERN = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def changed_lines(target: Path, relative: str, base: str | None) -> set[int] | None:
    """Line numbers this change wrote in `relative`; None when every line counts as new (or unknown)."""
    if not base or git_lines(target, "cat-file", "-e", f"{base}:{relative}") is None:
        return None
    result = subprocess.run(
        ["git", "-C", str(target), "diff", "--no-ext-diff", "--unified=0", base, "--", relative],
        text=True, capture_output=True, check=False,
    )
    if result.returncode != 0:
        return None
    lines: set[int] = set()
    for row in result.stdout.splitlines():
        match = HUNK_PATTERN.match(row)
        if match:
            start, count = int(match.group(1)), int(match.group(2) or 1)
            lines.update(range(start, start + count))
    return lines


def only_adds_lines(target: Path, relative: str, base: str | None) -> bool:
    """Whether this change only added text to `relative`: new lines, or an old line kept whole but for
    its closing `>`/`/>` (an XML attribute appended to a tag). A file-level lint finding (no line
    number, such as RtlEnabled on a manifest) then reports something the base already lacked. A file
    whose content is back to the base's (a reverted edit) has no hunks and counts too."""
    result = subprocess.run(
        ["git", "-C", str(target), "diff", "--no-ext-diff", "--unified=0", *([base] if base else []), "--", relative],
        text=True, capture_output=True, check=False,
    )
    if result.returncode != 0:
        return False
    hunks: list[tuple[list[str], list[str]]] = []
    for row in result.stdout.splitlines():
        if HUNK_PATTERN.match(row):
            hunks.append(([], []))
        elif hunks and row.startswith("-") and not row.startswith("---"):
            hunks[-1][0].append(row[1:])
        elif hunks and row.startswith("+") and not row.startswith("+++"):
            hunks[-1][1].append(row[1:])

    def kept(old: str, added: list[str]) -> bool:
        stem = old.rstrip()
        for closing in ("/>", ">"):
            if stem.endswith(closing):
                stem = stem[: -len(closing)].rstrip()
                break
        return bool(stem.strip()) and any(line.rstrip().startswith(stem) for line in added)

    return all(kept(old, added) for removed, added in hunks for old in removed)


def apply_lint_scope(target: Path, config: dict[str, Any], steps: list[dict[str, Any]]) -> list[str]:
    """Waive lint and format failures whose findings all predate this change.

    `changed_lines` (the default) also waives an Android lint finding in a touched file when its line
    is one this change did not write, so a problem the base branch already had never costs a fix
    round. A finding without a line number is waived only when the change only added lines to that
    file. A finding past the end of the file, or in a new file, still fails.
    `changed_files` keeps every finding in a touched file; `all` turns the waiver off. A failure whose
    findings cannot all be read (fewer parsed than the report announces, or none) also stays failed.
    Each waiver is recorded, never silent.
    """
    mode = (config.get("quality_gates") or {}).get("lint_scope", "changed_lines")
    if mode not in ("changed_lines", "changed_files"):
        return []
    touched: set[str] | None = None
    base = diff_base(target) if mode == "changed_lines" else None
    written: dict[str, set[int] | None] = {}
    warnings: list[str] = []

    def predates(path: str, line: int | None) -> bool:
        if path not in touched:  # type: ignore[operator]
            return False
        if path not in written:
            written[path] = changed_lines(target, path, base)
        lines = written[path]
        if line is None:
            return lines is not None and only_adds_lines(target, path, base)
        file = target / path
        length = len(file.read_text(encoding="utf-8", errors="replace").splitlines()) if file.is_file() else 0
        return lines is not None and 0 < line <= length and line not in lines

    for step in steps:
        if step["outcome"] != "failed" or failure_category(step["command"]) not in WAIVABLE_CATEGORIES:
            continue
        findings: list[tuple[str, str, int | None]] = step.get("_findings") or []
        expected = step.get("_expected_findings")
        if not findings or (expected is not None and expected > len(findings)):
            continue
        touched = touched_files(target) if touched is None else touched
        line_scope = mode == "changed_lines" and failure_category(step["command"]) == "android_lint"
        old = [key for path, key, line in findings if path in touched and line_scope and predates(path, line)]
        inside = [
            key for path, key, line in findings
            if path in touched and not (line_scope and predates(path, line))
        ]
        if inside:
            step["in_scope_findings"] = len(inside)
            continue
        files = sorted({path for path, _, _ in findings})
        step["outcome"] = "waived"
        step["waiver"] = {
            "reason": "findings_on_unchanged_lines" if old else "findings_outside_change_set",
            "count": len(findings),
            "file_count": len(files),
            "files": files[:20],
            **({"unchanged_lines": old[:20]} if old else {}),
        }
        where = (
            f"{len(old)} of them on lines this change did not write" if old
            else f"in {len(files)} file(s) this change does not touch"
        )
        warnings.append(f"`{step['command']}` waived: {len(findings)} finding(s) {where}")
    return warnings


def auto_format(
    target: Path,
    config: dict[str, Any],
    modules: list[str],
    covered: bool,
    log_path: Path,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Run the project's own formatter before the check, so formatting never costs a fix round.

    Only when Setup found or recorded a formatter that can also fix (`format_apply`) and a check
    (`format_check`); `quality_gates.auto_format: false` opts out. The run is scoped to the touched
    modules, and any file the formatter changes that this change did not already modify is restored.
    """
    commands = config.get("commands") or {}
    apply_command, check_command = commands.get("format_apply"), commands.get("format_check")
    if not apply_command or not check_command or (config.get("quality_gates") or {}).get("auto_format") is False:
        return None, []
    timeout = config["execution"]["command_timeout_seconds"]
    scoped = scoped_format_checks(apply_command, modules) if covered else [apply_command]
    before = tree_state(target)
    warnings: list[str] = []

    def run(commands_to_run: list[str]) -> dict[str, Any]:
        invocations = [gradle_invocation(command) for command in commands_to_run]
        if all(invocations):
            tasks = list(dict.fromkeys(task for _, names in invocations for task in names))  # type: ignore[misc]
            line = shlex.join([invocations[0][0], *tasks, "--continue", "--console=plain"])  # type: ignore[index]
            return execute_command(line, target, timeout, full_output=True)
        outputs: list[str] = []
        code = 0
        for command in commands_to_run:
            result = execute_command(command, target, timeout, full_output=True)
            outputs.extend(result.pop("output", []))
            code = code or result["exit_code"]
        return {"exit_code": code, "output": outputs, "duration_seconds": None}

    started = time.monotonic()
    result = run(scoped)
    output = result.pop("output", [])
    if result["exit_code"] != 0 and covered and set(MISSING_TASK_PATTERN.findall("\n".join(output))):
        warnings.append("formatter task missing in a touched module; formatted project-wide")
        result = run([apply_command])
        output = result.pop("output", [])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\n".join(output) + "\n", encoding="utf-8")
    if result["exit_code"] != 0:
        warnings.append("auto-format did not finish cleanly; the format check below decides")
    after = tree_state(target)
    formatted = sorted(name for name, digest in after.items() if name in before and before[name] != digest)
    restored: list[str] = []
    for name in sorted(after):
        if name not in before and git_tracked(target, name):
            subprocess.run(["git", "-C", str(target), "checkout", "--", name], check=False, capture_output=True)
            restored.append(name)
    info = {
        "command": " && ".join(scoped),
        "exit_code": result["exit_code"],
        "duration_seconds": round(time.monotonic() - started, 3),
        "formatted": formatted,
        "restored_outside_change": restored,
        "log": str(log_path),
    }
    if formatted:
        warnings.append(f"auto-format rewrote {len(formatted)} file(s) this change already modified")
    if restored:
        warnings.append(f"auto-format touched {len(restored)} file(s) outside this change; restored them")
    return info, warnings


def run_gate_unit(
    target: Path,
    config: dict[str, Any],
    unit: list[str],
    log_path: Path,
    fallbacks: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str]]:
    timeout = config["execution"]["command_timeout_seconds"]
    invocation = gradle_invocation(unit[0])
    if not invocation:
        step = execute_command(unit[0], target, timeout)
        step["outcome"] = "passed" if step["exit_code"] == 0 else "failed"
        return [step], []
    before = untracked_baselines(target)
    steps, lines = run_gradle_batch(invocation[0], unit, target, timeout, log_path)
    warnings: list[str] = []
    missing = set(MISSING_TASK_PATTERN.findall("\n".join(lines)))
    scoped_tasks = {(gradle_invocation(command) or ("", [""]))[1][0] for command in unit if command in fallbacks}
    if missing and scoped_tasks and missing <= scoped_tasks:
        # A module without the formatter task: fall back to the project-wide formatter command.
        unit = list(dict.fromkeys(fallbacks.get(command, command) for command in unit))
        warnings.append(f"formatter task missing in {', '.join(sorted(missing))}; ran it project-wide")
        steps, lines = run_gradle_batch(invocation[0], unit, target, timeout, log_path)
    warnings.extend(settle_lint_baselines(target, steps, lines, before))
    warnings.extend(apply_lint_scope(target, config, steps))
    waived_tasks = [task for step in steps if step["outcome"] == "waived" for task in step.get("failed_tasks") or []]
    blocked = [step["command"] for step in steps if step["outcome"] == "not_run"]
    if waived_tasks and blocked and not any(step["outcome"] == "failed" for step in steps):
        # A task that depends on a waived one (app lint checking its libraries) never ran: run it alone
        # without the waived task, so a pre-existing failure outside the change never blocks the gate.
        rerun_log = log_path.with_name(f"{log_path.stem}-after-waiver{log_path.suffix}")
        rerun, rerun_lines = run_gradle_batch(invocation[0], blocked, target, timeout, rerun_log, exclude=waived_tasks)
        warnings.extend(settle_lint_baselines(target, rerun, rerun_lines, before))
        warnings.extend(apply_lint_scope(target, config, rerun))
        by_command = {step["command"]: step for step in rerun}
        steps = [by_command.get(step["command"], step) if step["outcome"] == "not_run" else step for step in steps]
        warnings.append(f"re-ran {len(blocked)} step(s) blocked by a waived task, without {', '.join(waived_tasks)}")
    for step in steps:
        diagnostics = step.pop("_diagnostics", None)
        step.pop("_findings", None)
        step.pop("_expected_findings", None)
        if diagnostics:
            step["diagnostic_count"] = len(diagnostics)
    return steps, warnings


def gate_attempt(
    target: Path,
    config: dict[str, Any],
    change_set: dict[str, Any],
    needs_device: bool,
    attempt: int,
    run_number: int = 1,
    extras: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """One pass over the gate; stops after the first unit that has a real failure.

    The formatter fixes first when the project has one that can. Without that, the format check
    runs alone before the slow tasks, so a formatting failure returns in seconds, not after a build.
    """
    modules, covered = gate_scope(target, change_set)
    changes = source_changes(target)
    consumers, omitted = consumer_modules(target, config, modules, changes)
    gates = config.get("quality_gates") or {}
    tests = None
    if gates.get("consumer_tests", "referencing") != "all" and consumers:
        tests = consumer_test_classes(target, consumers, changed_declarations(target, changes))
    # Keep every module and test filter of earlier rounds: the same task list reuses Gradle's
    # configuration cache (a changed list recomputes it, minutes on a large app).
    earlier = (read_json(run_dir(target) / "gate-report.json").get("scope") or {}) if (run_dir(target) / "gate-report.json").exists() else {}
    def still(module: str) -> bool:  # an earlier module is dropped only once its folder is gone
        return module_dir(target, module).is_dir()
    modules = list(dict.fromkeys([*[m for m in earlier.get("modules") or [] if still(m)], *modules]))
    consumers = [m for m in dict.fromkeys([*[m for m in earlier.get("consumers") or [] if still(m)], *consumers]) if m not in modules]
    if tests is not None or earlier.get("consumer_tests"):
        merged: dict[str, list[str] | None] = {}
        for module in consumers:
            before = (earlier.get("consumer_tests") or {}).get(module, [])
            now = None if tests is None else tests.get(module, [])
            merged[module] = None if before is None or now is None else sorted(set(before) | set(now))
        tests = merged
    if extras is not None:
        extras["scope"] = {"modules": modules, "consumers": consumers, "consumer_tests": tests}
    commands = gate_commands(
        config, change_set, needs_device, modules, scope_format=covered, consumers=consumers, consumer_tests=tests,
    )
    format_check = config["commands"].get("format_check") or config["commands"].get("ktlint")
    fallbacks = {
        command: format_check
        for command in (scoped_format_checks(format_check, modules) if covered and format_check else [])
        if command != format_check
    }
    batch = config.get("quality_gates", {}).get("batch_gradle", True)
    stem = f"gate-run{run_number}-attempt{attempt}"
    warnings: list[str] = []
    if extras is not None and consumers:
        extras["consumer_modules"] = consumers
    if omitted:
        warnings.append(
            f"{len(omitted)} more consumer module(s) reference a changed declaration and were not gated: "
            + ", ".join(omitted)
        )
    spec_path = run_dir(target) / "ticket-spec.json"
    route = read_json(spec_path).get("route") or [] if spec_path.exists() else []
    if route and "T3" not in route and len(changes) > EXPRESS_MAX_FILES and not planner_ran(target):
        warnings.append(
            f"no Planner ran (express route) but {len(changes)} files changed; express allows {EXPRESS_MAX_FILES}"
        )
    formatted, format_warnings = auto_format(
        target, config, modules, covered, run_dir(target) / f"{stem}-format.log",
    )
    warnings.extend(format_warnings)
    if extras is not None and formatted is not None:
        extras["auto_format"] = formatted
    format_commands = [command for command in commands if failure_category(command) == "format"]
    rest = [command for command in commands if command not in format_commands]
    units = (
        [*gate_units(format_commands, batch), *gate_units(rest, batch)]
        if formatted is None and format_commands and rest
        else gate_units(commands, batch)
    )
    steps: list[dict[str, Any]] = []
    docs = feature_docs_step(target, config, changes)
    if docs:
        # A stale doc fails the gate but does not stop the build: one round reports every problem.
        docs["attempt"] = attempt
        steps.append(docs)
    for index, unit in enumerate(units, 1):
        log_path = run_dir(target) / f"{stem}-{index}.log"
        unit_steps, unit_warnings = run_gate_unit(target, config, unit, log_path, fallbacks)
        for step in unit_steps:
            step["attempt"] = attempt
        steps.extend(unit_steps)
        warnings.extend(unit_warnings)
        if not gate_steps_pass(unit_steps):
            break
    return steps, warnings


def planner_ran(target: Path) -> bool:
    """The host may run the Planner on an express route (a re-plan); its plan counts like any other."""
    agent_dir = run_dir(target)
    plan = agent_dir / "plan.md"
    if plan.exists() and "Not required for this route." not in plan.read_text(encoding="utf-8"):
        return True
    metrics = read_json(agent_dir / "stage-metrics.json") if (agent_dir / "stage-metrics.json").exists() else {}
    return bool(((metrics.get("stages") or {}).get("T3") or {}).get("tokens"))


# Gradle itself failing, not the change: a lock another build held too long, a daemon that died, a
# service it could not start, a daemon out of memory. Retried once; never a fix round for the Implementer.
GRADLE_INFRA_PATTERNS = (
    re.compile(r"Timeout waiting to lock", re.I),
    re.compile(r"Gradle build daemon disappeared unexpectedly", re.I),
    re.compile(r"Could not receive a message from the daemon", re.I),
    re.compile(r"Could not connect to the Gradle daemon", re.I),
    re.compile(r"Could not create service of type", re.I),
    re.compile(r"Daemon will be stopped at the end of the build after running out of JVM memory", re.I),
    re.compile(r"Expiring Daemon because JVM heap space is exhausted", re.I),
    re.compile(r"OutOfMemoryError: (?:GC overhead limit exceeded|Metaspace)", re.I),
    # KSP's stale incremental snapshots: the retry runs without incremental KSP (gradle_cache.KSP_OFF).
    re.compile(r"Number of loaded files in snapshots differs", re.I),
)


DISK_FULL = re.compile(r"No space left on device|not enough space on the disk|ENOSPC|disk quota exceeded", re.I)
MIN_FREE_GB = 3.0


def free_gb(path: Path) -> float:
    try:
        return round(shutil.disk_usage(path).free / 1024 ** 3, 1)
    except OSError:
        return -1.0


def disk_full_failure(target: Path, steps: list[dict[str, Any]]) -> str | None:
    """A failed step whose log says the disk is full: not the change, and no retry can fix it."""
    for step in steps:
        if step_passes(step):
            continue
        log = step.get("log")
        text = text_if_exists(Path(log)) if log else ""
        if DISK_FULL.search(text) or DISK_FULL.search(" ".join(step.get("output_excerpt") or [])):
            return f"the disk is full ({free_gb(target)} GB free)"
    return None


def gradle_infra_failure(steps: list[dict[str, Any]]) -> str | None:
    """The line of a failed step's log that shows Gradle's own failure, or None (a real failure)."""
    failed = [step for step in steps if not step_passes(step)]
    if not failed:
        return None
    for step in failed:
        log = step.get("log")
        text = text_if_exists(Path(log)) if log else ""
        for line in text.splitlines():
            if any(pattern.search(line) for pattern in GRADLE_INFRA_PATTERNS):
                return line.strip()[:300]
    return None


def worktree_build_lock(target: Path):
    """One Gradle build at a time in this checkout: the gate and the background device build share the
    project's caches, and two builds at once ended in "Timeout waiting to lock file hash cache"."""
    from android_workflow.locks import exclusive

    return exclusive(cache_dir(target) / "worktree-build.lock")


def run_gate_rounds(
    target: Path,
    config: dict[str, Any],
    change_set: dict[str, Any],
    needs_device: bool,
    run_number: int = 1,
    extras: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str], float]:
    """One gate attempt; a red gate goes back to the Implementer, not to a retry loop here. Only a Gradle
    infrastructure failure (`GRADLE_INFRA_PATTERNS`) is retried, once, and recorded in `extras["infra"]`."""
    started = time.monotonic()
    free = free_gb(target)
    if 0 <= free < MIN_FREE_GB:
        # A build on a nearly full disk fails late and looks like the change's fault (G1–G3 "not run").
        reason = f"only {free} GB free on the disk (the gate needs at least {MIN_FREE_GB:g} GB)"
        if extras is not None:
            extras["disk_full"] = reason
        step = {"command": "disk space check", "exit_code": 1, "outcome": "failed", "output_excerpt": [reason],
                "duration_seconds": 0}
        return [step], [reason], round(time.monotonic() - started, 3)
    from android_workflow.scenario import require_clear

    with worktree_build_lock(target):
        require_clear(target)
        steps, warnings = gate_attempt(target, config, change_set, needs_device, 1, run_number, extras)
        full = disk_full_failure(target, steps)
        if full:
            if extras is not None:
                extras["disk_full"] = full
            return steps, warnings, round(time.monotonic() - started, 3)
        infra = gradle_infra_failure(steps)
        if infra:
            from android_workflow.gradle_cache import note_ksp_fault

            note_ksp_fault(target, infra)
            append_stage_log(run_dir(target), "T5", "retry", "cli", f"Gradle infrastructure failure, retried once: {infra}")
            steps, warnings = gate_attempt(target, config, change_set, needs_device, 2, run_number, extras)
            infra = gradle_infra_failure(steps)
            if extras is not None:
                extras["infra_retried"] = True
                if infra:
                    extras["infra"] = infra
    return steps, warnings, round(time.monotonic() - started, 3)


def markdown_section_value(content: str, heading: str) -> str:
    """The text under `# heading` (any level; `## Status: PASS` keeps `: PASS`), up to the next heading
    of the same or a higher level."""
    match = re.search(rf"(?m)^(#+)[ \t]*{re.escape(heading)}\b", content)
    if not match:
        return ""
    rest = content[match.end():]
    end = re.search(rf"(?m)^#{{1,{len(match.group(1))}}}[ \t]", rest)
    return (rest[:end.start()] if end else rest).strip()


def device_report_status(device: str) -> str:
    """The report's verdict word: `PASS`, `FAIL`, `BLOCKED` or `PARTIAL` (anything after it is a note),
    from its `Status` section (`## Status: BLOCKED`, or the word on the line under it), else from a
    bare first line (`PASS`, `**BLOCKED** …`, `Status: FAIL`)."""
    first = markdown_section_value(device, "Status").splitlines()
    if first:
        words = re.findall(r"[a-z_]+", first[0].strip().lower())
        return words[0] if words else ""
    line = next((item for item in device.splitlines() if item.strip()), "")
    words = re.findall(r"[a-z_]+", line.lower())
    words = words[1:] if words[:1] == ["status"] else words
    return words[0] if words and words[0] in DEVICE_VERDICT_WORDS else ""


DEVICE_VERDICT_WORDS = frozenset({"pass", "passed", "partial", "fail", "failed", "blocked"})


NOTHING = re.compile(r"(?i)^\s*[-*]?\s*(none|n/?a|nothing|—|-)?\s*\.?\s*$")


def device_report_anomalies(device: str) -> list[str]:
    """What the Device saw and could not explain (`# Anomalies`): it makes a PASS a partial one."""
    body = markdown_section_value(device, "Anomalies")
    return [line.strip() for line in body.splitlines()
            if line.strip() and not NOTHING.match(line) and not line.startswith("Timing:")]  # the closing line


STUB_PR_MARKER = "See the diff and `implementation-notes.md`"


def _body_lines(text: str) -> list[str]:
    """The lines of a PR body that say something: no headings, HTML comments, checklist items, table
    rules or blank lines, whitespace and case folded."""
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    kept = []
    for line in text.splitlines():
        line = " ".join(line.split()).lower()
        if not line or line.startswith("#") or re.match(r"^[-*]\s+\[[ xX]\]", line) or re.fullmatch(r"[|:\- ]+", line):
            continue
        kept.append(line)
    return kept


def is_stub_pr_body(content: str, spec: dict[str, Any] | None = None, template: str | None = None) -> bool:
    """Nothing written by the Delivery agent: empty, the marker, the ticket title/description `finish`
    wrote as a placeholder, only headings and checklist, or the repo's PR template left as it is."""
    text = content.strip()
    if not text or STUB_PR_MARKER in text:
        return True
    said = _body_lines(text)
    if not said:
        return True
    if spec is not None and said == _body_lines(short_pr_body(spec)):
        return True
    if template:
        from_template = set(_body_lines(template))
        if all(line in from_template for line in said):
            return True
    return False


def short_pr_body(spec: dict[str, Any]) -> str:
    ticket = spec.get("ticket") or {}
    title = str(ticket.get("title") or "Android change").strip()
    description = str(ticket.get("description") or "").strip()
    if description and description != title:
        return f"{title}\n\n{description}\n"
    return f"{title}\n"


# Line-anchored so prose like "the file is generated with buildSrc" is kept.
AGENT_ATTRIBUTION_PATTERN = re.compile(
    r"^\s*(?:"
    r"co-authored-by:\s*.*(?:claude|chatgpt|copilot|gemini|antigravity|cursor|bot|"
    r"cloud\s*code|codex|grok|anthropic|openai)"
    r"|(?:🤖\s*)?generated\s+with\s+\[?(?:claude|chatgpt|copilot|gemini|antigravity|"
    r"cursor|cloud\s*code|codex|grok)"
    r"|made(?:\s+with|-with:)\s+\[?(?:cloud\s*code|claude|chatgpt|copilot|gemini|cursor|codex)"
    r"|🤖\s*generated\s+with"
    r"|assisted-by:"
    r")",
    re.I | re.M,
)


def strip_agent_attribution(text: str) -> str:
    kept = [line for line in text.splitlines() if not AGENT_ATTRIBUTION_PATTERN.search(line)]
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return f"{cleaned}\n" if cleaned else ""


# Opt-in per project (`attribution` in .ai/android-workflow.json); off by default. Agents never write
# these lines: the CLI strips whatever they wrote and adds the project's own line at delivery/post time.
HOST_ATTRIBUTION = {
    "claude": ("🤖 Generated with Claude Code", "Co-Authored-By: Claude <noreply@anthropic.com>"),
    "codex": ("🤖 Generated with Codex", ""),
    "cursor": ("🤖 Generated with Cursor", ""),
    "gemini": ("🤖 Generated with Gemini CLI", ""),
    "copilot": ("🤖 Generated with GitHub Copilot", ""),
}
# What Codex sets in every shell it opens; the other CODEX_* variables can be the developer's own (an API key).
CODEX_SHELL_ENV = ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_CI", "CODEX_SANDBOX")
HOST_ENV = "ANDROID_WORKFLOW_HOST"


def agent_host() -> str | None:
    """The agent host running the workflow, from its own environment (ANDROID_WORKFLOW_HOST wins)."""
    forced = os.environ.get(HOST_ENV, "").strip().lower()
    if forced:
        return forced
    agent = os.environ.get("AI_AGENT", "").lower()
    if os.environ.get("CLAUDECODE") or agent.startswith("claude"):
        return "claude"
    # VS Code runs Claude, Codex and Copilot, and names Copilot in AI_AGENT for all three: the two others first.
    if agent.startswith("codex") or any(os.environ.get(key) for key in CODEX_SHELL_ENV):
        return "codex"
    if agent.startswith("github_copilot") or os.environ.get("COPILOT_CLI") or os.environ.get("COPILOT_AGENT_SESSION_ID"):
        return "copilot"
    if any(key.startswith("CODEX_") and key != "CODEX_HOME" for key in os.environ):
        return "codex"
    if agent.startswith("cursor") or os.environ.get("CURSOR_AGENT") or os.environ.get("CURSOR_TRACE_ID"):
        return "cursor"
    if agent.startswith("gemini") or os.environ.get("GEMINI_CLI"):
        return "gemini"
    return None


def attribution(target: Path) -> dict[str, Any]:
    """`attribution` from .ai/android-workflow.json: `true`, or {enabled, text, commit_trailer,
    pull_request, review}. Off (nothing added) unless enabled; `text`/`commit_trailer` default to the host's."""
    overrides = durable_overrides(target)
    main = None if "attribution" in overrides else main_worktree(target)
    # A worktree's config is a copy taken when it was created; the project's policy lives in the main checkout.
    raw = (durable_overrides(main) if main else overrides).get("attribution")
    config = {"enabled": raw} if isinstance(raw, bool) else (raw if isinstance(raw, dict) else {})
    if not config.get("enabled"):
        return {"enabled": False, "footer": "", "trailer": "", "pull_request": False, "review": False}
    host = agent_host()
    footer, trailer = HOST_ATTRIBUTION.get(host or "", ("", ""))
    footer = str(config["text"]).strip() if isinstance(config.get("text"), str) else footer
    trailer = str(config["commit_trailer"]).strip() if isinstance(config.get("commit_trailer"), str) else trailer
    return {"enabled": True, "host": host, "footer": footer, "trailer": trailer,
            "pull_request": config.get("pull_request", True) is not False,
            "review": config.get("review", True) is not False}


def with_footer(text: str, footer: str) -> str:
    """Text without agent attribution, plus the project's footer (when set) as its last paragraph."""
    cleaned = strip_agent_attribution(text).rstrip()
    if not footer:
        return f"{cleaned}\n" if cleaned else ""
    return f"{cleaned}\n\n{footer}\n" if cleaned else f"{footer}\n"


def with_trailer(message: str, trailer: str) -> str:
    """Commit message without agent attribution, plus the project's trailer (when set)."""
    cleaned = strip_agent_attribution(message).rstrip()
    if not trailer:
        return f"{cleaned}\n" if cleaned else ""
    return f"{cleaned}\n\n{trailer}\n"


def write_pr_description(agent_dir: Path, content: str) -> None:
    (agent_dir / "pr-description.md").write_text(strip_agent_attribution(content), encoding="utf-8")


def write_delivery(agent_dir: Path, spec: dict[str, Any], state: dict[str, Any]) -> None:
    existing = (agent_dir / "pr-description.md").read_text(encoding="utf-8") if (agent_dir / "pr-description.md").exists() else ""
    if existing and not is_stub_pr_body(existing):
        write_pr_description(agent_dir, existing)
        return
    write_pr_description(agent_dir, short_pr_body(spec))


STAGE_LOG_DEDUPE_SECONDS = 15


def last_stage_log_time(agent_dir: Path) -> float | None:
    """When the run's stage log got its latest row (epoch), or None."""
    try:
        lines = (agent_dir / "stage-log.md").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        logged = line[2:].partition(" ")[0]
        try:
            return datetime.strptime(logged, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    return None


def append_stage_log(
    agent_dir: Path,
    stage: str,
    status: str,
    actor: str = "cli",
    note: str = "",
    role: str | None = None,
    at: float | None = None,
) -> None:
    path = agent_dir / "stage-log.md"
    if not path.exists():
        path.write_text(
            "# Stage log\n\n| time | stage | status | actor | note |\n|---|---|---|---|---|\n",
            encoding="utf-8",
        )
    now = datetime.fromtimestamp(at, timezone.utc) if at is not None else datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    safe_note = note.replace("|", "\\|").replace("\n", " ")
    row = f"| {role or stage_label(stage)} | {status} | {actor} | {safe_note} |"
    # The lock makes check-and-append atomic: two concurrent `start`s otherwise both pass the check.
    with path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.seek(0)
        shown_role = role or stage_label(stage)
        # A repeated command (a retried `start`, a double `update-spec`) must not log the same event twice.
        # Nor does one round: the agent logs its `completed`, then the orchestrator logs it again with
        # the tokens; metrics merge the two, and the chat log keeps the first line only.
        for line in reversed(handle.read().splitlines()[-12:]):
            logged, _, rest = line[2:].partition(" ")
            try:
                age = (now - datetime.strptime(logged, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds()
            except ValueError:
                continue
            if rest.strip() == row and age <= STAGE_LOG_DEDUPE_SECONDS:
                return
            cells = [cell.strip() for cell in rest.strip().strip("|").split("|")]
            if len(cells) < 3 or cells[0] != shown_role:
                continue
            if cells[1] in OPENING_STATUSES or cells[1] != status:
                break  # a new round of this role began, or it ended differently: this line is news
            said = len(cells) > 3 and cells[3] != ""
            if (
                status == "completed" and actor != "cli" and cells[2] != "cli" and age <= DUPLICATE_WINDOW_SECONDS
                and (said or not safe_note)
            ):
                return
        handle.write(f"| {stamp} {row}\n")


def changed_paths(target: Path) -> tuple[list[str], list[str]]:
    """Every path the change touched, of any type, and the tracked subset: (names, tracked)."""
    names: list[str] = []
    try:
        recorded = run_dir(target) / "t4-files.json"
    except FileNotFoundError:
        recorded = None
    if recorded and recorded.exists():
        names.extend(str(item) for item in read_json(recorded).get("files", []))
    base = diff_base(target)
    diff_cmd = ["git", "-C", str(target), "diff", "--name-only"]
    if base:
        diff_cmd.append(base)
    diff = subprocess.run(diff_cmd, text=True, capture_output=True, check=False)
    tracked = [line.strip() for line in diff.stdout.splitlines() if line.strip()]
    names.extend(tracked)
    status = subprocess.run(
        ["git", "-C", str(target), "status", "--porcelain"],
        text=True,
        capture_output=True,
        check=False,
    )
    listed = [entry[3:].strip().split(" -> ")[-1].strip('"') for entry in status.stdout.splitlines() if len(entry) >= 4]
    names.extend(merged_in(target, listed))
    return names, tracked


def source_changes(target: Path) -> list[str]:
    names, tracked = changed_paths(target)
    suffixes = {".kt", ".java", ".xml", ".kts", ".gradle"}
    changed: set[str] = set()
    for name in names:
        path = Path(name)
        if ".ai" in path.parts:
            continue
        # A lint baseline only counts when a tracked one changed; a new one is a gate side effect.
        if BASELINE_NAME_PATTERN.search(name) and name not in tracked:
            continue
        if path.suffix in suffixes:
            changed.add(name)
    return sorted(changed)


def device_visible_changes(target: Path) -> list[str]:
    """Changed app code a user can see or feel on the device: a resource, the manifest, or a Kotlin file
    with a @Composable, in a main or flavor source set (never a test source set)."""
    found: list[str] = []
    # `git status` shows a new folder as one entry; a new screen in a new package must still count.
    new = [name for name in git_lines(target, "ls-files", "--others", "--exclude-standard") or []
           if Path(name).suffix in {".kt", ".xml"} and ".ai" not in Path(name).parts]
    for name in dict.fromkeys([*source_changes(target), *new]):
        parts = Path(name).parts
        if "src" not in parts[:-1]:
            continue
        at = parts.index("src")
        source_set = parts[at + 1] if at + 1 < len(parts) - 1 else ""
        if not source_set or "test" in source_set.lower():
            continue
        path = target / name
        if parts[-1] == "AndroidManifest.xml" or (at + 2 < len(parts) - 1 and parts[at + 2] == "res"):
            found.append(name)
        elif path.suffix == ".kt" and path.is_file() and "@Composable" in path.read_text(encoding="utf-8", errors="replace"):
            found.append(name)
    return found


WORKFLOW_AI_ENTRIES = frozenset({"workflow", "android-workflow.json", "project-profile.md", "feature-map.md", "review-rules"})


def is_workflow_file(name: str, tracked: Collection[str]) -> bool:
    """The workflow's own files (run state, its config, the profile) never ship; another `.ai/` path is the
    repo's own (its skills, its rules) only when git tracks it."""
    parts = Path(name).parts
    if ".ai" not in parts:
        return False
    rest = parts[parts.index(".ai") + 1:]
    return bool(rest and rest[0] in WORKFLOW_AI_ENTRIES) or name not in tracked


def fingerprint_paths(target: Path) -> list[str]:
    """The code changes plus every other file git tracks as changed or the Implementer recorded (a
    README, a doc). A fix round that edits only docs is still a change the Reviewer must see. A new file
    under a source set (`src/`: a resource, a journey, an asset) is part of the change even untracked; any
    other stray untracked file is not."""
    _, tracked = changed_paths(target)
    try:
        recorded_file = run_dir(target) / "t4-files.json"
    except FileNotFoundError:
        recorded_file = None
    recorded = [str(item) for item in read_json(recorded_file).get("files", [])] if recorded_file and recorded_file.exists() else []
    kept = set(source_changes(target))
    added = [name for name in git_lines(target, "ls-files", "--others", "--exclude-standard") or []
             if "src" in Path(name).parts[:-1] and ".ai" not in Path(name).parts]
    for name in set(tracked) | set(recorded) | set(added):
        if is_workflow_file(name, tracked):
            continue
        if BASELINE_NAME_PATTERN.search(name) and name not in tracked:
            continue
        kept.add(name)
    return sorted(kept)


def source_fingerprint(target: Path, paths: list[str] | None = None) -> str:
    """Identity of the change, or of the same files in an isolated build checkout."""
    digest = hashlib.sha256()
    for name in fingerprint_paths(target) if paths is None else paths:
        path = target / name
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(path.read_bytes() if path.is_file() else b"<deleted>")
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def record_no_code_round(target: Path, why: str) -> None:
    """A round with nothing to implement still leaves notes: the reason, under the earlier decisions."""
    path = run_dir(target) / "implementation-notes.md"
    text = text_if_exists(path)
    if not text.strip() or "Host has not implemented yet." in text:
        text = "# Decisions\n\n"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    path.write_text(text.rstrip() + f"\n\n# Round without code ({stamp})\n\n{why.strip()}\n", encoding="utf-8")


def implementation_errors(target: Path) -> list[str]:
    errors: list[str] = []
    notes = text_if_exists(run_dir(target) / "implementation-notes.md")
    if "Host has not implemented yet." in notes or not notes.strip():
        errors.append("implementation-notes.md is still the Implementer stub")
    if not fingerprint_paths(target):
        errors.append("no diff outside workflow artifact dirs")
    return errors


def update_spec(target: Path, args: argparse.Namespace) -> dict[str, Any]:
    """Let the Planner correct what the CLI guessed; the route is recomputed from the result."""
    agent_dir = run_dir(target)
    spec = read_json(agent_dir / "ticket-spec.json")
    if args.surfaces is not None:
        spec["surfaces"] = parse_surfaces(args.surfaces)
    if args.acceptance is not None:
        spec["acceptance_criteria"] = [item.strip() for item in args.acceptance.split("|") if item.strip()]
    for field in ("type", "complexity", "risk", "reproduction"):
        value = getattr(args, field)
        if field == "reproduction" and value is not None and not value.strip():
            raise ValueError("--reproduction is empty: write the steps that show the bug and what happens")
        if value is not None:
            spec[field] = value
    # An AC about audio or events is a runtime behavior: it keeps its device surface whatever the list says
    # (only the developer's --no-device skips the device).
    runtime = [surface for surface in infer_surfaces({"acceptance_criteria": spec.get("acceptance_criteria") or []})
               if surface in RUNTIME_SURFACES and surface not in spec["surfaces"]]
    if runtime:
        spec["surfaces"] = [*spec["surfaces"], *runtime]
        spec["surfaces_from_ac"] = runtime
    spec["route"] = route_for(spec["type"], spec["complexity"], spec["risk"], spec["surfaces"])
    if getattr(args, "visual", None) is not None:
        spec["visual"] = args.visual == "yes"
    if getattr(args, "proofs", None) is not None:
        from android_workflow.render import PROOFS

        marks = [item.strip().lower() for item in args.proofs.split("|") if item.strip()]
        wrong = [item for item in marks if item not in PROOFS]
        if wrong or len(marks) != len(spec.get("acceptance_criteria") or []):
            raise ValueError(f"--proofs needs one of {'|'.join(PROOFS)} per AC "
                             f"({len(spec.get('acceptance_criteria') or [])} AC, got {len(marks)}"
                             + (f"; unknown: {', '.join(wrong)}" if wrong else "") + ")")
        spec["proofs"] = marks
    elif args.acceptance is not None:
        spec.pop("proofs", None)  # new AC: their proofs are the Planner's to restate
    evidence_warnings: list[str] = []
    if getattr(args, "evidence", None) is not None:
        from android_workflow.video import EVIDENCE, evidence_plan

        kinds = [item.strip().lower() for item in args.evidence.split("|") if item.strip()]
        wrong = [item for item in kinds if item not in EVIDENCE]
        if wrong or len(kinds) != len(spec.get("acceptance_criteria") or []):
            raise ValueError(f"--evidence needs one of {'|'.join(EVIDENCE)} per AC "
                             f"({len(spec.get('acceptance_criteria') or [])} AC, got {len(kinds)}"
                             + (f"; unknown: {', '.join(wrong)}" if wrong else "") + ")")
        spec["evidence"] = kinds
        evidence_warnings = evidence_plan(spec).get("warnings") or []
    elif args.acceptance is not None:
        spec.pop("evidence", None)  # new AC: their captures are inferred again until the Planner restates them
    if getattr(args, "device_kind", None) is not None:
        if args.device_kind == "phone":
            spec.pop("device_kind", None)
        else:
            spec["device_kind"] = args.device_kind
    if getattr(args, "perf_level", None) is not None:
        from android_workflow.perf_level import override as perf_override

        perf_override(agent_dir, spec, args.perf_level, getattr(args, "perf_reason", None))
    elif getattr(args, "perf_reason", None):
        raise ValueError("--perf-reason goes with --perf-level")
    if getattr(args, "parallel_parts", None) is not None:
        spec["parallel_parts"] = max(int(args.parallel_parts), 1)
        spec["parallel_files"] = max(int(args.parallel_files or 0), 0)
    from android_workflow.decide import apply_level

    # The rules may raise the level (a Planner found a risky surface), never lower it; an express
    # the rules forbid (a bug, an open question, risk above low) is refused.
    apply_level(spec, explicit=getattr(args, "level", None), planner=bool(getattr(args, "level", None)))
    reproduction_only = args.reproduction is not None and not any(
        value is not None for field, value in vars(args).items() if field not in {"command", "target", "reproduction", "gh_args"}
    )
    if not reproduction_only:
        spec["planner_updated"] = True  # a later `start` of this ticket keeps these decisions
    asked = [item.strip() for item in (getattr(args, "question", None) or "").split("|") if item.strip()]
    if asked:
        require_question_defaults(target, asked)
        known = spec.setdefault("business_questions", [])
        seen = {" ".join(str(item.get("question") or "").lower().split()) for item in known if isinstance(item, dict)}
        fresh = [text for text in dict.fromkeys(asked) if " ".join(text.lower().split()) not in seen]
        base = len(known)  # read once: the ids run on (business-4 after three), never skipping
        now = round(time.time(), 3)
        known.extend({**normalize_question(text, base + index), "at": now} for index, text in enumerate(fresh, 1))
        spec["replan"] = True  # the plan waits on the answers: the Planner runs again once they are in
    errors = validate_artifact("ticket-spec.json", spec)
    if errors:
        raise ValueError("; ".join(errors))
    write_json(agent_dir / "ticket-spec.json", spec)
    append_stage_log(agent_dir, "T1", "completed", "host",
                     "bug reproduction saved" if reproduction_only else "ticket-spec.json updated by Planner")
    with run_lock(target):
        leave_reproduction_gate(target, load_state(target), spec)
    if asked:
        pause_for_planner(target, spec)
    return {**spec, "evidence_warnings": evidence_warnings} if evidence_warnings else spec


def require_question_defaults(target: Path, asked: list[str]) -> None:
    """`autonomy.questions = default`: a Planner question with no `(default: …)` would stop an autonomous
    run until the developer came back (a past run waited hours on one), so it is refused and the Planner
    names the default it would take."""
    from android_workflow import autonomy

    if autonomy.get(target, "questions") != "default":
        return
    missing = [text for text in asked if not autonomy.take_default(text)]
    if missing:
        raise ValueError(
            "autonomy questions=default: every question ends with the default you would take, as "
            "`<question> (default: <answer>)`, and the run takes it without stopping; missing in: "
            + " | ".join(missing))


def pause_for_planner(target: Path, spec: dict[str, Any]) -> None:
    """The Planner's NEEDS_INPUT, in the run's files: `next` asks the developer and, once answered,
    runs the Planner again with the answers instead of handing its unsettled plan to the Implementer."""
    with run_lock(target):
        state = load_state(target)
        question = pending_question(spec, state.get("answers") or {})
        if not question:
            return
        if state.get("status") != "paused":
            state["paused_from"] = state.get("status")
        state.update({"status": "paused", "pending_question": question})
        save_state(target, state)
    append_stage_log(run_dir(target), "T3", "paused", "host", f"waiting on {question['id']}: {question['question']}")


def ticket_from_flags(args: argparse.Namespace) -> dict[str, Any]:
    if args.ticket:
        return read_json(args.ticket)
    from android_workflow.pasted_ticket import read as read_pasted

    surfaces = parse_surfaces(args.surfaces or "")
    return {
        "id": args.id,
        "title": args.title,
        "description": (read_pasted(args.description_file) if args.description_file else args.description) or args.title or "",
        "type": args.type or "feature",
        "reproduction": args.reproduction,
        "acceptance_criteria": [
            item.strip() for item in (args.acceptance or "").split("|") if item.strip()
        ],
        "surfaces": surfaces,
        "complexity": args.complexity or "low",
        "risk": args.risk or "low",
        "explicit": [name for name in ("type", "complexity", "risk") if getattr(args, name) is not None],
        "business_questions": [],
        **({"level": args.level} if getattr(args, "level", None) else {}),
    }


def run_quality_gate(target: Path) -> dict[str, Any]:
    agent_dir = run_dir(target)
    config = read_json(cache_dir(target) / "project-config.json")
    change_set = read_json(agent_dir / "change-set-map.json")
    spec = read_json(agent_dir / "ticket-spec.json")
    needs_device = "T7" in spec["route"]
    previous = read_json(agent_dir / "gate-report.json") if (agent_dir / "gate-report.json").exists() else {}
    prior_runs = list(previous.get("prior_runs") or [])
    if previous.get("status") == "failed":
        prior_runs.append(
            {
                "status": "failed",
                "steps": previous.get("steps") or [],
            }
        )
    run_number = int(previous.get("run") or 0) + 1
    extras: dict[str, Any] = {}
    changed_toolkit = refresh_toolkit_fingerprint(agent_dir, "T5")
    if changed_toolkit:
        extras["toolkit_changed"] = changed_toolkit  # noted, never a block: the gate runs with the new code
    from android_workflow.locks import PRIORITY_FIX, PRIORITY_GATE, build_slot

    def slot_wait(holders: list[dict[str, Any]]) -> None:
        busy = ", ".join(str(item.get("label")) for item in holders) or "other builds"
        append_stage_log(agent_dir, "T5", "waiting", "cli", f"every build slot is busy ({busy}); the gate waits")

    priority = PRIORITY_FIX if run_number > 1 else PRIORITY_GATE  # a fix round is closer to the PR
    with build_slot(f"gate {agent_dir.name} ({target.name})", config, on_wait=slot_wait, priority=priority,
                    owner=target) as slot:
        steps, warnings, duration = run_gate_rounds(
            target, config, change_set, needs_device, run_number=run_number, extras=extras,
        )
    if slot["waited_seconds"] >= 1:
        extras["waited_for_build_slot_seconds"] = slot["waited_seconds"]
    scan = secret_scan(target)
    from android_workflow.review_rules import FINDINGS_FILE, check_safely

    rules = check_safely(target, diff_base(target))
    write_json(agent_dir / FINDINGS_FILE, rules)
    gate_status = "passed" if gate_steps_pass(steps) and scan["status"] == "passed" and rules["status"] != "failed" else "failed"
    waivers = [
        {"command": step["command"], **step["waiver"]} for step in steps if step.get("waiver")
    ]
    units = [
        {"tasks": step["batch"], "duration_seconds": step["duration_seconds"], "log": step["log"]}
        for step in steps if step.get("batch")
    ]
    report = {
        "schema_version": 1,
        "status": gate_status,
        "run": run_number,
        "fingerprint": source_fingerprint(target),
        "steps": steps,
        "units": units,
        "waivers": waivers,
        "warnings": warnings,
        "duration_seconds": duration,
        "secret_scan": scan,
        "review_rules": rules,
        "prior_runs": prior_runs[-3:],
        # Gradle failing by itself is not a red gate of the change: the streak stays where it was.
        "red_streak": int(previous.get("red_streak") or 0) if gate_status == "failed" and (extras.get("infra") or extras.get("disk_full"))
        else (int(previous.get("red_streak") or (1 if previous.get("status") == "failed" else 0)) + 1)
        if gate_status == "failed" else 0,
        "prohibitions_respected": True,
        **extras,
    }
    write_json(agent_dir / "gate-report.json", report)
    return report


def load_state(target: Path) -> dict[str, Any]:
    return read_json(run_dir(target) / "run-state.json")


def save_state(target: Path, state: dict[str, Any], metrics: dict[str, Any] | None = None) -> None:
    state["updated_at"] = int(time.time())
    write_json(run_dir(target) / "run-state.json", state)
    if metrics is not None:
        write_json(run_dir(target) / "stage-metrics.json", metrics)


OPENING_STATUSES = frozenset({"started", "running"})
DUPLICATE_WINDOW_SECONDS = 600


def open_clock(entry: dict[str, Any], now: float) -> None:
    """Mark when an agent began, so the office can count its time second by second."""
    entry.setdefault("running_since", round(now, 3))


def close_clock(entry: dict[str, Any], now: float) -> float | None:
    """Seconds since the matching `started`, or None when the stage was never opened."""
    since = entry.pop("running_since", None)
    return max(now - float(since), 0) if isinstance(since, (int, float)) else None


# Stages run by an agent, whose tokens the host's transcript can tell when the orchestrator passes none.
TOKEN_STAGES = frozenset({"T0", "T3", "T4", "T4L", "T6", "T7", "T8", "T10"})


def measured_round(target: Path, agent_dir: Path, stage: str, slice_id: str | None, since: Any) -> dict[str, Any] | None:
    """This round's tokens and the total it processed, from the host's transcript (None: not readable)."""
    if stage not in TOKEN_STAGES or not isinstance(since, (int, float)):
        return None
    from android_workflow.usage import measure_round

    try:
        return measure_round(target, agent_dir, stage, slice_id, float(since))
    except Exception:  # noqa: BLE001 - a host's file format changed
        return None


def measured_tokens(target: Path, agent_dir: Path, stage: str, slice_id: str | None, since: Any) -> tuple[int | None, str | None]:
    """This round's tokens, read from the host's own transcript (the same number the host reports)."""
    if stage not in TOKEN_STAGES or not isinstance(since, (int, float)):
        return None, None
    from android_workflow.usage import measure

    try:
        found = measure(target, agent_dir, stage, slice_id, float(since))
    except Exception:  # noqa: BLE001 - a host's file format changed: keep the old behaviour (a warning)
        return None, None
    return found if found else (None, None)


@contextlib.contextmanager
def run_lock(target: Path, agent_dir: Path | None = None):
    """One writer at a time for a run's state files: parallel agents log at the same moment, and a
    read-modify-write without it loses one of the updates."""
    path = (agent_dir if agent_dir is not None else run_dir(target)) / ".state.lock"
    if agent_dir is None:
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


SETUP_PENDING_FILE = "setup-pending.json"


def pending_setup_path(target: Path) -> Path:
    return cache_dir(target) / SETUP_PENDING_FILE


@contextlib.contextmanager
def pending_setup_lock(target: Path):
    path = cache_dir(target) / ".setup.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def open_pending_setup(target: Path) -> None:
    """`setup` runs before the ticket's `start`: until then the Setup agent's logs wait here, not in
    whichever run `current.json` still names (the previous ticket's)."""
    with pending_setup_lock(target):
        path = pending_setup_path(target)
        if not path.exists():
            write_json(path, {"opened_at": round(time.time(), 3), "events": []})


def _log_pending_setup(
    target: Path, status: str, note: str, actor: str, tokens: int | None, seconds: float | None,
    wait_seconds: float | None,
) -> dict[str, Any]:
    with pending_setup_lock(target):
        path = pending_setup_path(target)
        pending = read_json(path)
        now = time.time()
        pending.setdefault("events", []).append({"at": round(now, 3), "status": status, "actor": actor, "note": note})
        if status in OPENING_STATUSES:
            pending.setdefault("running_since", round(now, 3))
        else:
            since = pending.pop("running_since", None)
            if seconds is None and isinstance(since, (int, float)):
                seconds = max(now - since, 0)
            if wait_seconds and seconds is not None:
                seconds = max(seconds - wait_seconds, 0)
            if seconds is not None:
                pending["seconds"] = round((pending.get("seconds") or 0) + seconds, 3)
            if tokens is not None:
                pending["tokens"] = (pending.get("tokens") or 0) + tokens
            why = attempt_reason({"attempts": pending.get("attempts") or 0,
                                  "last_close": {"status": pending.get("status")}}, "T0", actor)
            reasons = pending.setdefault("attempt_reasons", {})
            reasons[why] = reasons.get(why, 0) + 1
            pending["attempts"] = (pending.get("attempts") or 0) + 1
            pending["status"] = status
        write_json(path, pending)
    return {"stage": "Setup", "status": status, "recorded": "pending",
            "note": "kept for this ticket's `start`, which adds it to the new run"}


def attach_pending_setup(target: Path, agent_dir: Path, state: dict[str, Any], metrics: dict[str, Any]) -> None:
    """`start` takes the Setup logged since `setup`: its time, tokens and stage-log rows join this run."""
    with pending_setup_lock(target):
        path = pending_setup_path(target)
        pending = read_json(path) if path.exists() else {}
        path.unlink(missing_ok=True)
    for event in pending.get("events") or []:
        append_stage_log(agent_dir, "T0", str(event.get("status")), str(event.get("actor") or "host"),
                         str(event.get("note") or ""), role="Setup", at=event.get("at"))
    if pending.get("attempts") or pending.get("tokens") is not None:
        record_stage_metrics(metrics, "T0", "completed", seconds=pending.get("seconds"), tokens=pending.get("tokens"),
                             attempts=pending.get("attempts") or 0, actor="host",
                             reasons=pending.get("attempt_reasons") or {"first": 1, "repeat": max((pending.get("attempts") or 0) - 1, 0)})
        if pending.get("tokens") is not None:
            metrics["stages"]["T0"]["tokens_source"] = "reported"
    if isinstance(pending.get("running_since"), (int, float)):
        # The Setup agent is still working: its `completed` lands in this run and closes the clock.
        metrics["stages"]["T0"]["running_since"] = pending["running_since"]
        metrics["stages"]["T0"]["status"] = "started"
        state["stages"]["T0"] = {"status": "started"}


# What each agent's `completed` stands on: the file it must have written in this round. An agent that
# returns without it is resumed, never logged as done (a stub once shipped as the PR description).
STAGE_ARTIFACTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "T3": ("aw-planner", ("plan.md", "review-spec.json", "ticket-spec.json")),  # or its `update-spec`
    "T4": ("aw-implementer", ("implementation-notes.md",)),
    "T4L": ("aw-tech-lead", ("implementation-notes.md", "team-plan.json")),
    "T6": ("aw-reviewer", ("review.json",)),
    "T7": ("aw-device", ("device-report.md",)),
    "T8": ("aw-delivery", ("pr-description.md",)),
}
ARTIFACT_CLOCK_SLACK_SECONDS = 2  # file mtimes and the logged clock may disagree by this much


def artifact_stub(name: str, text: str, spec: dict[str, Any] | None = None, template: str | None = None) -> bool:
    """The file still holds what the CLI wrote before the agent ran (or nothing at all)."""
    if not text.strip():
        return True
    if name == "implementation-notes.md":
        return "Host has not implemented yet." in text
    if name == "plan.md":
        return "Not required for this route." in text
    if name == "ticket-spec.json":
        try:
            return not json.loads(text).get("planner_updated")
        except (ValueError, AttributeError):
            return True
    if name == "device-report.md":
        return device_report_status(text) in {"", "not_run"}
    if name == "review.json":
        try:
            return json.loads(text).get("status") in (None, "", "not_run")
        except (ValueError, AttributeError):
            return True
    if name == "pr-description.md":
        return is_stub_pr_body(text, spec, template)
    return False


def stage_artifact_error(agent_dir: Path, stage: str, since: Any) -> str | None:
    """Why `stage` cannot be logged `completed`: its artifact is missing, empty, still the stub, or
    older than this round's `started` (`since`). None when one of its files is fresh."""
    if stage not in STAGE_ARTIFACTS:
        return None
    agent, names = STAGE_ARTIFACTS[stage]
    spec = read_json(agent_dir / "ticket-spec.json") if (agent_dir / "ticket-spec.json").is_file() else {}
    template = None
    if stage == "T8" and spec.get("pr_template"):
        # RUN is TARGET/.ai/workflow/<ticket>
        template = text_if_exists(agent_dir.parents[2] / str(spec["pr_template"])) or None
    problems = []
    for name in names:
        path = agent_dir / name
        if not path.is_file():
            problems.append(f"{name} is missing")
            continue
        if artifact_stub(name, path.read_text(encoding="utf-8", errors="replace"), spec, template):
            problems.append(f"{name} is empty or still the stub")
            continue
        if isinstance(since, (int, float)) and path.stat().st_mtime + ARTIFACT_CLOCK_SLACK_SECONDS < float(since):
            problems.append(f"{name} was not written in this round (older than its `started`)")
            continue
        return None
    return (f"{STAGE_ROLES.get(stage, stage)} returned without its artifact ({'; '.join(problems)}): resume "
            f"{agent} to write RUN/{names[0]}, then log `completed` again")


def premise_error(agent_dir: Path) -> str | None:
    """Why the Implementer's round cannot be logged `completed`: `next` handed it a premise to test (the
    same check failed two rounds in a row) and implementation-notes.md has no `## Premise` with every field."""
    from android_workflow.decide import DECISIONS_FILE, PREMISE_FIELDS, PREMISE_SECTION

    since = float(read_json(agent_dir / "run-state.json").get("created_at") or 0) if (agent_dir / "run-state.json").is_file() else 0
    premise = None
    for line in text_if_exists(agent_dir / DECISIONS_FILE).splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if (item.get("agent") == "aw-implementer" and item.get("next") in {"spawn", "fix"}
                and float(item.get("at") or 0) >= since):
            premise = item.get("premise")  # only the round handed last: a later round of another kind clears it
    if not premise:
        return None
    notes = text_if_exists(agent_dir / "implementation-notes.md")
    section = re.search(r"(?ms)^#{1,3}\s*Premise\b(.*?)(?=^#{1,3}\s|\Z)", notes)
    body = section.group(1) if section else ""
    missing = [field for field in PREMISE_FIELDS
               if not re.search(rf"(?mi)^\s*[-*]?\s*{re.escape(field)}\s*:\s*\S", body)]
    if not missing:
        return None
    return (f"{', '.join(premise.get('checks') or [])} failed two rounds in a row, so this fix round starts by testing "
            f"the premise: RUN/implementation-notes.md needs `{PREMISE_SECTION}` with "
            + ", ".join(f"`{field}:`" for field in missing)
            + ". Resume aw-implementer to write it, then log `completed` again")


def review_tree_error(target: Path, agent_dir: Path, opened: bool) -> str | None:
    """Why review.json does not describe the working tree as it is now, or None.

    The tree it reviewed is its own `reviewed_tree` (the `tree` the `checks` answer handed the Reviewer),
    else the tree when this round's `started` was logged. Whitespace-only differences and files the
    gate's formatter rewrote do not count."""
    review = read_json(agent_dir / "review.json") if (agent_dir / "review.json").is_file() else {}
    state = read_json(agent_dir / "run-state.json")
    entry = (state.get("stages") or {}).get("T6") or {}
    seen = str(review.get("reviewed_tree") or "") or (entry.get("started_tree") if opened else None)
    if not seen:
        return None
    try:
        current = tree_under_review(target, state)
    except (OSError, subprocess.SubprocessError):
        return None
    if not current or current == seen:
        return None
    changed = git_lines(target, "diff", "-w", "--ignore-blank-lines", "--name-only", seen, current)
    if changed is None:
        return None if review.get("reviewed_tree") is None else (
            f"review.json names reviewed_tree {seen[:12]}, which is not a tree of this repository: re-run the Reviewer")
    gate = read_json(agent_dir / "gate-report.json") if (agent_dir / "gate-report.json").is_file() else {}
    formatted = set((gate.get("auto_format") or {}).get("formatted") or [])
    changed = [name for name in changed if name not in formatted and ".ai" not in Path(name).parts]
    if not changed:
        return None
    return (f"review.json is stale: it reviewed tree {seen[:12]}, and the working tree changed since "
            f"({', '.join(changed[:5])}{'…' if len(changed) > 5 else ''}): resume aw-reviewer on the delta "
            "(`CLI delta --target TARGET`), then log `completed` again")


def add_returned_args(parser: argparse.ArgumentParser, wait: bool = True) -> None:
    """`--returned` and `--wait` of `next`, `review next` and `triage next` (decide.answer_after)."""
    parser.add_argument("--returned", metavar="STAGE",
                        help="next: the agent that just returned; logs its `completed` as `CLI log` would, then answers")
    parser.add_argument("--note", default="", help="next --returned: the stage note")
    parser.add_argument("--tokens", type=int, help="next --returned: tokens the agent reported")
    parser.add_argument("--seconds", type=float, help="next --returned: stage wall time, when the host measured it")
    parser.add_argument("--file", action="append", default=[], dest="files", help="next --returned: a file it changed")
    parser.add_argument("--conductor", metavar="ID",
                        help="next: the id of the driver of this run; claims the run")
    if wait:
        parser.add_argument("--wait", action="store_true",
                            help="block while the answer is a base build or emulator boot still under way")
        parser.add_argument("--timeout", type=float, default=540, help="seconds --wait waits (at most 570)")


def returned_of(args: argparse.Namespace) -> dict[str, Any] | None:
    if not getattr(args, "returned", None):
        if getattr(args, "note", "") or getattr(args, "tokens", None) is not None or getattr(args, "files", None):
            raise ValueError("--note, --tokens and --file go with --returned STAGE")
        return None
    return {"stage": args.returned, "note": args.note, "tokens": args.tokens, "seconds": args.seconds,
            "files": args.files}


def log_stage(*args: Any, **kwargs: Any) -> dict[str, Any]:
    target = args[0] if args else kwargs["target"]
    stage = args[1] if len(args) > 1 else kwargs["stage"]
    if resolve_stage(stage)[0] == "T0" and pending_setup_path(target).exists():
        names = ("status", "note", "actor", "files", "tokens", "seconds", "wait_seconds", "slice_id")
        values = {**dict(zip(names, args[2:])), **{key: value for key, value in kwargs.items() if key in names}}
        return _log_pending_setup(
            target, values["status"], values.get("note") or "", values.get("actor") or "host", values.get("tokens"),
            values.get("seconds"), values.get("wait_seconds"),
        )
    with run_lock(target):
        return _log_stage(*args, **kwargs)


def _log_stage(
    target: Path,
    stage: str,
    status: str,
    note: str = "",
    actor: str = "host",
    files: list[str] | None = None,
    tokens: int | None = None,
    seconds: float | None = None,
    wait_seconds: float | None = None,
    slice_id: str | None = None,
) -> dict[str, Any]:
    """Record a host stage by role name (or stage id).

    Without `seconds`, its time runs from the stage's `started` (else the gap since the last recorded
    event). `wait_seconds` is time the run spent waiting on a human inside that gap; it is kept apart
    and not counted as work. `slice_id` (Implementer only) records one Implementer of a team.
    """
    from android_workflow.team import normalize_slice, slice_role

    agent_dir = run_dir(target)
    stage, role = resolve_stage(stage)
    if slice_id is not None:
        if stage != "T4":
            raise ValueError("--slice is only for the Implementer")
        slice_id = normalize_slice(slice_id)
    shown = slice_role(slice_id) if slice_id else role
    if stage == "T7" and status == "completed":
        unproven = device_pass_unproven(target, agent_dir) or device_gaps_untried(agent_dir)
        if unproven:
            raise ValueError(unproven)
    if status == "completed" and not slice_id and read_json(agent_dir / "run-state.json").get("status") != "paused":
        stages_now = read_json(agent_dir / "run-state.json").get("stages") or {}
        clock = ((read_json(agent_dir / "stage-metrics.json").get("stages") or {}).get(stage) or {}).get("running_since")
        opened = (stages_now.get(stage) or {}).get("status") in OPENING_STATUSES
        missing = stage_artifact_error(agent_dir, stage, clock if opened else None) \
            or (review_tree_error(target, agent_dir, opened) if stage == "T6" else None) \
            or (premise_error(agent_dir) if stage == "T4" else None)
        if missing:
            with contextlib.suppress(OSError, ValueError):
                # `next` reads this and resumes the agent instead of waiting for it forever.
                state_now = load_state(target)
                state_now.setdefault("stages", {}).setdefault(stage, {})["missing_artifact"] = missing
                save_state(target, state_now)
            raise ValueError(missing)
    replanned = False
    if stage == "T3" and status == "completed" and read_json(agent_dir / "run-state.json").get("status") != "paused":
        spec_path = agent_dir / "ticket-spec.json"
        spec = read_json(spec_path) if spec_path.is_file() else {}
        if spec.pop("replan", None):  # the Planner finished with the developer's answers
            write_json(spec_path, spec)
            replanned = True
    # A round that ends without a `started` counts from the last event: read it before this one is logged.
    previous_event = last_stage_log_time(agent_dir)
    append_stage_log(agent_dir, stage, status, actor, note, role=shown)
    # A Device round ending keeps the device: it stays this run's until `finish` (the next round
    # finds this run's build and flows on it, and no other run installs in between).
    if stage == "T4" and files:
        kept = [
            item
            for item in files
            if ".ai" not in Path(item).parts
        ]
        if kept and slice_id:
            # Parallel Implementers each report their own files: keep the union, never the last one.
            previous = read_json(agent_dir / "t4-files.json").get("files", []) if (agent_dir / "t4-files.json").exists() else []
            kept = list(dict.fromkeys([*previous, *kept]))
        if kept:
            write_json(agent_dir / "t4-files.json", {"files": kept})
    state = load_state(target)
    metrics = read_json(agent_dir / "stage-metrics.json")
    now = time.time()
    if slice_id:
        return _log_slice(target, agent_dir, state, metrics, slice_id, status, note, files, tokens, seconds, wait_seconds, now)
    state.setdefault("stages", {}).setdefault(stage, {})
    previous = str(state["stages"][stage].get("status") or "")
    state["stages"][stage]["status"] = status
    copilot.stamp(state["stages"][stage], status)
    refused = bool(state["stages"][stage].pop("missing_artifact", None))
    if stage == "T6" and status == "started":
        try:
            # What the Reviewer is about to read: `completed` refuses a review.json of another tree.
            state["stages"][stage]["started_tree"] = tree_under_review(target, state)
        except (OSError, subprocess.SubprocessError):
            state["stages"][stage].pop("started_tree", None)
    if note:
        state["stages"][stage]["note"] = note
    entry = metrics.setdefault("stages", {}).setdefault(stage, {})
    if status in OPENING_STATUSES:
        # A marker: the agent's time is measured from here to its `completed`, and the office counts it live.
        if status == "started":
            seconds = None
        if previous not in OPENING_STATUSES:
            entry.pop("running_since", None)  # a clock left open by a crashed round starts over
        open_clock(entry, now)
    duplicate = False
    round_start = entry.get("running_since") or entry.get("last_logged_at") or state.get("created_at")
    if status not in OPENING_STATUSES:
        # The same round logged twice (the agent, then the orchestrator with the tokens): one round,
        # its time and attempt counted once, its tokens not added twice.
        last = entry.get("last_logged_at")
        latest = metrics.get("last_log") or {}
        duplicate = (
            seconds is None and previous == status and "running_since" not in entry
            and isinstance(last, (int, float)) and now - last < DUPLICATE_WINDOW_SECONDS
            and latest.get("stage") == stage and latest.get("status") == status  # nothing else happened in between
        )
        since = close_clock(entry, now)
        if duplicate:
            seconds = None
        elif seconds is None:
            # No `started`: the gap since the last recorded event (a stage-log row, e.g. the PR Watcher's
            # `sync`, or a state change), never the hours the run sat waiting before that.
            last_event = max(previous_event or 0, float(state.get("updated_at") or 0))
            seconds = since if since is not None else (max(now - last_event, 0) if last_event else None)
    if wait_seconds and seconds is not None:
        seconds = max(seconds - wait_seconds, 0)
    source = "reported" if tokens is not None else None
    if status not in OPENING_STATUSES and stage in TOKEN_STAGES:
        # The host's transcript wins over a reported figure: orchestrators round or estimate it.
        measured = measured_round(target, agent_dir, stage, None, round_start)
        if measured:
            if tokens is not None and tokens != measured["tokens"]:
                entry["tokens_reported"] = tokens
            if duplicate and entry.get("tokens_source") not in (None, "reported"):
                tokens = None  # the round's measured figure is already counted
            else:
                tokens, source = measured["tokens"], measured["host"]
            if measured.get("processed"):
                entry["processed_tokens"] = measured["processed"]
        if not duplicate:
            from android_workflow.friction import auto_digest

            auto_digest(target, agent_dir, stage, round_start)  # the round's friction counts, for the retro
    if source and status not in OPENING_STATUSES:
        entry["tokens_source"] = source
    if duplicate:
        counted = entry.get("round_tokens") or 0
        added = max(tokens - counted, 0) if tokens is not None else None
        entry["round_tokens"] = max(counted, tokens or 0)
        record_stage_metrics(metrics, stage, status, seconds=None, tokens=added or None, attempts=0)
    else:
        if status not in OPENING_STATUSES:
            entry["round_tokens"] = tokens or 0
        counted = 0 if status in {"running", "awaiting_host", "started"} else 1
        resumed = replanned or bool(wait_seconds) or (
            float(state.get("answered_at") or 0) > float(entry.get("last_logged_at") or entry.get("running_since") or 0)
            and bool(entry.get("attempts"))
        )
        record_stage_metrics(
            metrics, stage, status, seconds=seconds, tokens=tokens, attempts=counted,
            reason=attempt_reason(entry, stage, actor, resumed=resumed, refused=refused) if counted else None,
            actor=actor, note=note,
        )
    if status not in OPENING_STATUSES:
        metrics["stages"][stage]["last_logged_at"] = round(now, 3)
    metrics["last_log"] = {"stage": stage, "status": status}
    if wait_seconds:
        entry = metrics["stages"][stage]
        entry["human_wait_seconds"] = round((entry.get("human_wait_seconds") or 0) + wait_seconds, 3)
    if status == "completed" and stage == "T4":
        state["status"] = "running"
        state["current_stage"] = "T5"
    elif status == "completed" and stage == "T4L" and team_integrated(agent_dir, state):
        # The Tech Lead's integration ends the team's implementation: the gate is next.
        state["stages"].setdefault("T4", {}).update({"status": "completed", "integrated": True})
        state["status"] = "running"
        state["current_stage"] = "T5"
    elif status == "completed" and stage in {"T5", "T6", "T7", "T8"} and state.get("status") != "completed":
        route = list((read_json(agent_dir / "ticket-spec.json").get("route") if (agent_dir / "ticket-spec.json").exists() else None) or STAGES)
        later = [item for item in route if item > stage and item in {"T6", "T7", "T8"}]
        if stage == "T8":
            state.update({"status": "completed", "current_stage": None})
        else:
            state.update({"status": "running", "current_stage": later[0] if later else "T8"})
    if status == "completed" and stage == "T7" and not duplicate and isinstance(round_start, (int, float)):
        from android_workflow.evidence import archive_stale_after

        # Captures of an earlier source (older than this round) never reach the PR table.
        archive_stale_after(target, source_fingerprint(target), before=float(round_start))
    if status == "completed" and stage in {"T6", "T7"}:
        verdict = recorded_verdict(agent_dir, stage)
        fingerprint = source_fingerprint(target)
        state["stages"][stage].update({"verdict": verdict, "fingerprint": fingerprint})
        history = [item for item in state["stages"][stage].get("history") or [] if isinstance(item, dict)]
        if not any(item.get("fingerprint") == fingerprint and item.get("verdict") == verdict for item in history):
            history.append({"verdict": verdict, "fingerprint": fingerprint})
        state["stages"][stage]["history"] = history[-10:]
        if stage == "T6" and not duplicate:  # a repeated log must not move what the review saw
            try:
                tree = tree_under_review(target, state)
            except (OSError, subprocess.SubprocessError):
                tree = None  # a delta review then reads the whole diff, as before
            if tree:
                # What this review saw: a delta review reads only `git diff <reviewed_tree>`.
                state["stages"]["T6"]["reviewed_tree"] = tree
            if not (agent_dir / "review-state.json").is_file():  # android-review records its rounds when it posts
                from android_workflow.precision import record_round

                record_round(agent_dir, "workflow", None)
    save_state(target, state, metrics)
    warnings: list[str] = []
    if status == "completed" and tokens is None and role and role.lower() in AGENT_STAGES and stage != "T5":
        warnings.append(f"{role} logged without --tokens: pass the total the agent's result reports")
    if status == "started":
        changed_toolkit = refresh_toolkit_fingerprint(agent_dir, stage)
        if changed_toolkit:
            warnings.append(
                f"the workflow toolkit changed since `start` ({len(changed_toolkit)} file(s)): noted in the stage "
                "log and fingerprinted again; the run continues (do not re-run `start`)"
            )
    return {**state, "warnings": warnings} if warnings else state


GATE_START_SECONDS = 15.0  # how long `gate --detach` waits to see its gate recorded as running


def mark_gate_started(target: Path) -> None:
    """The gate can take minutes: show it working (and its clock running) while it does.

    Its pid is recorded, so a gate killed by a signal (a host's command timeout) is not shown as
    running forever."""
    agent_dir = run_dir(target)
    with run_lock(target):
        state = load_state(target)
        metrics = read_json(agent_dir / "stage-metrics.json")
        previous = (state.get("stages") or {}).get("T5") or {}
        state.setdefault("stages", {})["T5"] = {**previous, "status": "running", "pid": os.getpid()}
        entry = metrics.setdefault("stages", {}).setdefault("T5", {})
        entry.pop("running_since", None)
        open_clock(entry, time.time())
        append_stage_log(agent_dir, "T5", "started", "cli", "running the checks")
        save_state(target, state, metrics)
    refresh_office(target)


def detach_gate(target: Path) -> dict[str, Any]:
    """The gate in a process of its own, for a host whose commands end with the turn or the editor: the call
    answers once the gate is recorded as running, and `next --wait` follows it."""
    from android_workflow.decide import _process_alive

    def recorded() -> dict[str, Any]:
        return (load_state(target).get("stages") or {}).get("T5") or {}

    then = "CLI next --target TARGET --wait"
    stage = recorded()
    if stage.get("status") == "running" and _process_alive(stage.get("pid")):
        return {"status": "running", "pid": stage.get("pid"), "why": "a gate of this run is already running", "then": then}
    launcher = Path(__file__).resolve().parents[3] / "bin" / "android-workflow"
    log, report = run_dir(target) / "gate-detached.log", run_dir(target) / "gate-report.json"
    before = report.stat().st_mtime_ns if report.is_file() else 0
    with log.open("w", encoding="utf-8") as output:
        child = subprocess.Popen([sys.executable, str(launcher), "gate", "--target", str(target)], cwd=str(target),
                                 stdout=output, stderr=output, stdin=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + GATE_START_SECONDS
    while child.poll() is None and recorded().get("pid") != child.pid:
        if time.monotonic() > deadline:
            break
        time.sleep(0.1)
    ended_red = report.is_file() and report.stat().st_mtime_ns != before
    if child.returncode and not ended_red:
        raise ValueError(f"the gate did not start: {log.read_text(encoding='utf-8').strip()[-300:]}")
    return {"status": "started", "pid": child.pid, "log": str(log), "then": then}


def mark_gate_interrupted(target: Path) -> None:
    """A gate that crashed or was stopped must not look like it is still running."""
    try:
        agent_dir = run_dir(target)
        with run_lock(target):
            state = load_state(target)
            metrics = read_json(agent_dir / "stage-metrics.json")
            state.setdefault("stages", {})["T5"] = {"status": "failed", "note": "the gate did not finish"}
            close_clock(metrics.setdefault("stages", {}).setdefault("T5", {}), time.time())
            append_stage_log(agent_dir, "T5", "failed", "cli", "the gate did not finish")
            save_state(target, state, metrics)
    except (OSError, ValueError):
        pass


def snapshot_tree(target: Path) -> str | None:
    """A git tree of the working tree as it is now (tracked and new files, ignored ones left out),
    written through a throwaway index: the real index, HEAD and the files are never touched."""
    import shutil
    import tempfile

    index = subprocess.run(["git", "-C", str(target), "rev-parse", "--git-path", "index"],
                           text=True, capture_output=True, check=False)
    if index.returncode != 0:
        return None
    real = Path(index.stdout.strip())
    real = real if real.is_absolute() else target / real
    with tempfile.TemporaryDirectory() as folder:
        scratch = Path(folder) / "index"
        if real.is_file():
            shutil.copyfile(real, scratch)
        env = {**os.environ, "GIT_INDEX_FILE": str(scratch)}
        added = subprocess.run(["git", "-C", str(target), "add", "-A", "--", "."], env=env,
                               capture_output=True, check=False, timeout=120)
        if added.returncode != 0:
            return None
        tree = subprocess.run(["git", "-C", str(target), "write-tree"], env=env, text=True,
                              capture_output=True, check=False, timeout=60)
    return tree.stdout.strip() if tree.returncode == 0 and tree.stdout.strip() else None


def tree_under_review(target: Path, state: dict[str, Any]) -> str | None:
    """What a Reviewer reads: the ticket's files as they are now, or the head of the PR, whatever a build wrote
    in its worktree meanwhile."""
    if state.get("mode") == "review":
        return next(iter(git_lines(target, "rev-parse", "HEAD^{tree}") or []), None)
    return snapshot_tree(target)


def review_delta(target: Path) -> dict[str, Any]:
    """What changed since the last review: `RUN/review-delta.diff` (new files included), for a
    delta review that reads only that. A PR review's own round prepared that file from the two heads
    (`review start`): it is answered as it is. A review whose stage is not logged yet left its tree in
    review.json."""
    agent_dir = run_dir(target)
    state = load_state(target)
    whole = "review the whole diff from the base commit"
    if state.get("mode") == "review":
        from android_workflow.review import DELTA_FILE, STATE_FILE

        round_state = read_json(agent_dir / STATE_FILE) if (agent_dir / STATE_FILE).is_file() else {}
        before, head, path = round_state.get("previous_head"), round_state.get("head"), agent_dir / DELTA_FILE
        if int(round_state.get("round") or 1) < 2 or not before or not path.is_file():
            return {"status": "no_previous_review", "next": whole}
        since = round_state.get("delta_from") or before  # what the file was compared with (`review.delta_start`)
        names = git_lines(target, "diff", "--name-only", str(since), str(head))
        if names is None:
            return {"status": "unavailable", "reason": f"commit {str(before)[:12]} is not in this repository",
                    "next": whole}
        return {"status": "ok", "previous_head": before, "head": head, "files": names, "diff": str(path)}
    old = ((state.get("stages") or {}).get("T6") or {}).get("reviewed_tree")
    if not old and (agent_dir / "review.json").is_file():
        old = read_json(agent_dir / "review.json").get("reviewed_tree")
    if not old:
        return {"status": "no_previous_review", "next": whole}
    if git_lines(target, "ls-tree", "--name-only", str(old)) is None:
        return {"status": "unavailable", "reason": f"the reviewed tree {str(old)[:12]} is not in this repository",
                "next": whole}
    try:
        new = snapshot_tree(target)
    except (OSError, subprocess.SubprocessError):
        new = None
    if not new:
        return {"status": "unavailable", "next": whole,
                "reason": "git could not write a snapshot of the working tree (a read-only .git?)"}
    names = git_lines(target, "diff", "--name-only", old, new) or []
    diff = subprocess.run(["git", "-C", str(target), "diff", old, new], text=True, capture_output=True, check=False).stdout
    path = agent_dir / "review-delta.diff"
    path.write_text(diff, encoding="utf-8")
    return {"status": "ok", "reviewed_tree": old, "current_tree": new, "files": names, "diff": str(path)}


def team_integrated(agent_dir: Path, state: dict[str, Any]) -> bool:
    """True once every slice of the team plan has completed and none is still working."""
    from android_workflow.team import read_plan

    plan = read_plan(agent_dir)
    if not plan or len(plan["slices"]) < 2:
        return False
    slices = ((state.get("stages") or {}).get("T4") or {}).get("slices") or {}
    return all((slices.get(item["id"]) or {}).get("status") == "completed" for item in plan["slices"])


def _log_slice(
    target: Path,
    agent_dir: Path,
    state: dict[str, Any],
    metrics: dict[str, Any],
    slice_id: str,
    status: str,
    note: str,
    files: list[str] | None,
    tokens: int | None,
    seconds: float | None,
    wait_seconds: float | None,
    now: float,
) -> dict[str, Any]:
    """One Implementer of a team. Its own time and tokens are kept per slice; the stage's wall time is
    the window in which any slice was working (parallel work is not counted twice), its tokens the sum."""
    from android_workflow.team import slice_role

    stage_state = state.setdefault("stages", {}).setdefault("T4", {})
    slices_state = stage_state.setdefault("slices", {})
    item = slices_state.setdefault(slice_id, {})
    item["status"] = status
    copilot.stamp(item, status)
    if note:
        item["note"] = note
    stage = metrics.setdefault("stages", {}).setdefault("T4", {})
    entry = stage.setdefault("slices", {}).setdefault(slice_id, {})
    if status in OPENING_STATUSES:
        open_clock(entry, now)
        open_clock(stage, now)
        own = None
    else:
        round_start = entry.get("running_since") or entry.get("last_logged_at") or state.get("created_at")
        last = entry.get("last_logged_at")
        # The agent's own `completed` took its tokens from the transcript, then the orchestrator logs the
        # same round with the reported total: that total replaces the transcript's, it does not add to it.
        repeat = ("running_since" not in entry and entry.get("status") == status
                  and entry.get("tokens_source") not in {None, "reported"}
                  and isinstance(last, (int, float)) and now - last < DUPLICATE_WINDOW_SECONDS)
        earlier = entry.pop("tokens_source", None)
        if tokens is None and repeat:
            entry["tokens_source"] = earlier
        elif tokens is None:
            tokens, source = measured_tokens(target, agent_dir, "T4", slice_id, round_start)
            if source:
                entry["tokens_source"] = source
        elif tokens is not None:
            entry["tokens_source"] = "reported"
        if repeat and tokens is not None:
            counted = entry.get("round_tokens") or 0
            entry["round_tokens"] = max(counted, tokens)
            tokens = max(tokens - counted, 0) or None
        elif not repeat:
            entry["round_tokens"] = tokens or 0
        entry["last_logged_at"] = round(now, 3)
        since = close_clock(entry, now)
        own = seconds if seconds is not None else since
        if wait_seconds and own is not None:
            own = max(own - wait_seconds, 0)
    entry["status"] = status
    if own is not None:
        entry["wall_time_seconds"] = round((entry.get("wall_time_seconds") or 0) + own, 3)
    else:
        entry.setdefault("wall_time_seconds", None)
    if tokens is not None:
        entry["tokens"] = (entry.get("tokens") or 0) + tokens
        stage["tokens"] = (stage.get("tokens") or 0) + tokens
    else:
        entry.setdefault("tokens", None)
        stage.setdefault("tokens", None)
    if status not in OPENING_STATUSES:
        entry["attempts"] = (entry.get("attempts") or 0) + 1
        if files:
            entry["files"] = list(dict.fromkeys([*(entry.get("files") or []), *[f for f in files if ".ai" not in Path(f).parts]]))
    still_working = any(
        (other.get("status") in OPENING_STATUSES) for name, other in slices_state.items() if name != slice_id
    )
    if status in OPENING_STATUSES:
        stage_state["status"] = "started"
        stage["status"] = "started"
    elif not still_working:
        window = close_clock(stage, now)
        if window is not None:
            stage["wall_time_seconds"] = round((stage.get("wall_time_seconds") or 0) + window, 3)
        stage["attempts"] = (stage.get("attempts") or 0) + 1
        stage["status"] = status
        if status == "completed" and stage_state.get("integrated"):
            # A fix round after the Tech Lead integrated: the change goes straight back to the gate.
            stage_state["status"] = "completed"
            state["status"] = "running"
            state["current_stage"] = "T5"
        else:
            # Every Implementer is done; the Tech Lead integrates their work before the gate.
            stage_state["status"] = "integrating" if status == "completed" else status
    stage.setdefault("wall_time_seconds", None)
    save_state(target, state, metrics)
    if status == "completed" and tokens is None and not entry.get("tokens_source"):
        return {**state, "warnings": [f"{slice_role(slice_id)} logged without --tokens: pass the total the agent's result reports"]}
    return state


def recorded_verdict(agent_dir: Path, stage: str) -> str:
    """Read the Reviewer's or Device agent's verdict from its artifact."""
    if stage == "T6":
        path = agent_dir / "review.json"
        review = read_json(path) if path.exists() else {}
        if review.get("status") == "approved" and review.get("blocking"):
            return "changes_requested"
        return str(review.get("status") or "not_run")
    path = agent_dir / "device-report.md"
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    status = device_report_status(text) if text else ""
    verdict = {"passed": "pass", "failed": "fail"}.get(status, status or "not_run")
    if verdict == "pass" and device_report_anomalies(text):
        return "partial"
    if verdict == "pass":
        from android_workflow.perf import device_regressions

        if device_regressions(agent_dir):
            return "partial"  # a performance ticket got worse past the limits: the developer decides
    return verdict


MAESTRO_UNAVAILABLE = re.compile(r"(?im)^\W*maestro:\s*unavailable\b\W*(\S.{3,})$")
UNREACHABLE = re.compile(r"(?im)^\W*unreachable:\s*(\S.{3,})$")
UNREACHABLE_SKIP = "the changed surface is not reachable by navigation on the device"


def device_unreachable(target: Path, agent_dir: Path) -> str | None:
    """Why the Device could not reach the changed surface by navigation, or None: a BLOCKED or PARTIAL
    device-report.md of the current source with an `Unreachable: <why>` line and nothing under Anomalies.
    The kit's rule: such a device check is skipped without asking."""
    path = agent_dir / "device-report.md"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    match = UNREACHABLE.search(text)
    if not match or recorded_verdict(agent_dir, "T7") not in {"blocked", "partial"} or device_report_anomalies(text):
        return None
    device = (load_state(target).get("stages") or {}).get("T7") or {}
    if device.get("fingerprint") != source_fingerprint(target):
        return None
    return " ".join(match.group(1).split()).strip(" .-\u2014") or "no navigation path"



GAP_AC = re.compile(r"^\W*(AC\d+)\b", re.I)
TRIED = re.compile(r"\btried\b\s*:", re.I)
STATE_UNREACHABLE = re.compile(r"\bstate unreachable\b", re.I)
SCENARIO_CLAUSE = re.compile(r"\bscenarios?\b\s*:\s*([^;]+)", re.I)
NOT_A_REASON = re.compile(r"\b(budget|no time|out of time|not (?:attempted|tried)|skipped)\b", re.I)


def _scenario_answered(item: str) -> bool:
    """A `state unreachable` line says what the forced scenario hit, or why no seam can force the state.
    The device budget is no reason: the scenario's build is the CLI's time (a review wrote an AC off with
    "forced scenario patch not attempted: the 300s device budget was spent")."""
    clause = SCENARIO_CLAUSE.search(item)
    return bool(clause) and not NOT_A_REASON.search(clause.group(1))


def device_gaps_untried(agent_dir: Path) -> str | None:
    """Why a PASS or PARTIAL device report cannot be logged yet, or None: an AC under Not verified that does
    not say what was tried. Most "not verified" AC in past runs were reachable with a known technique
    (background and return, night mode, rotation, a window size, offline, the event payload): the Device
    looks the condition up in device-driving §7 and the state ladder first, and writes what each step hit."""
    from android_workflow.review import NOT_A_DEVICE_GAP

    path = agent_dir / "device-report.md"
    verdict = recorded_verdict(agent_dir, "T7")
    if not path.is_file() or verdict not in {"pass", "partial", "blocked"}:
        return None
    text = path.read_text(encoding="utf-8")
    match = re.search(r"^#+\s*Not verified\s*$(.*?)(?=^#|\Z)", text, re.M | re.S | re.I)
    bullets = [line.strip()[2:].strip() for line in (match.group(1) if match else "").splitlines()
               if line.strip().startswith(("- ", "* "))]
    unforced = sorted({GAP_AC.match(item).group(1).upper() for item in bullets
                       if GAP_AC.match(item) and STATE_UNREACHABLE.search(item) and not _scenario_answered(item)})
    if unforced:
        return (f"device-report.md writes {', '.join(unforced)} off as `state unreachable` without the forced "
                "scenario (the ladder's step 4): write the smallest patch at the seam that decides the state, run "
                "`CLI device scenario --target TARGET --name <name> --patch RUN/scenarios/<name>.patch` (its build is "
                "the CLI's time, not your budget) and replay the AC's flow with `--scenario <name>`. Only when no seam "
                "can force it, write `scenario: none (<why>)` on that line. Then log again")
    untried = sorted({GAP_AC.match(item).group(1).upper() for item in bullets
                      if GAP_AC.match(item) and not TRIED.search(item) and not NOT_A_DEVICE_GAP.search(item)})
    if not untried or verdict == "blocked":
        return None
    return (f"device-report.md lists {', '.join(untried)} under Not verified without saying what was tried. "
            "Look the condition up in device-driving §7 (hard-to-reach conditions) and the state ladder, try "
            "what applies within the budget, then write `ACn: <what stays unseen>; tried: <each step and what it "
            "hit>`. An AC proved by unit tests, renders or a follow-up goes in Scenarios, not Not verified. "
            "Then log again")


STALE_REPORT_SECONDS = 30  # a replay this much newer than device-report.md ran after the report was written


SAME_CAPTURE_RE = re.compile(r"^\s*[-*]?\s*Same capture on purpose:\s*(.+?)\s+(?:—|-{1,2})\s+\S", re.M)


def unexplained_duplicates(replayed: dict[str, Any], report: str) -> list[list[str]]:
    """The replay's byte-identical capture groups that no `Same capture on purpose:` line names."""
    explained = {name.strip().strip("`") for line in SAME_CAPTURE_RE.findall(report)
                 for name in re.split(r"[,\s]+", line) if name.strip()}
    return [names for names in replayed.get("duplicate_captures") or []
            if isinstance(names, list) and not set(names) <= explained]


def device_pass_unproven(target: Path, agent_dir: Path) -> str | None:
    """Why a Device PASS cannot be recorded yet, or None.

    A PASS stands on flows the next round can replay: `RUN/replay.json` from `CLI device replay` for
    this very source with at least one flow passed. Hand-driving with adb taps and sleeps is what made
    every device round start from zero. The one way out is a report line `Maestro: unavailable — <why>`
    (Maestro truly cannot run here), which the PR then discloses."""
    path = agent_dir / "device-report.md"
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    replay_file = agent_dir / "replay.json"
    if replay_file.is_file() and replay_file.stat().st_mtime > path.stat().st_mtime + STALE_REPORT_SECONDS:
        # A report written before the last replay describes a round that is gone (a past run said
        # "the last replay failed" over a replay that had passed).
        return ("replay.json is newer than device-report.md: update the report (Status, Not verified, "
                "Anomalies) with the last replay, then log again")
    verdict = recorded_verdict(agent_dir, "T7")
    if verdict not in {"pass", "partial"} or MAESTRO_UNAVAILABLE.search(text):
        return None
    spec_file = agent_dir / "ticket-spec.json"
    if verdict == "partial" and spec_file.is_file() and "review_files" in read_json(spec_file):
        # Reviewing someone else's PR: a hand-driven PARTIAL is what the device could show, and it never
        # holds the approval. Asking for replayable flows first only added a round.
        return None
    from android_workflow.render import PROOF_LINE

    if PROOF_LINE in text and (load_state(target).get("render") or {}).get("fingerprint") == source_fingerprint(target):
        return None  # written by `CLI render verdict` from this source's renders, never by an agent
    replayed = read_json(agent_dir / "replay.json") if (agent_dir / "replay.json").is_file() else {}
    same = unexplained_duplicates(replayed, text) if verdict == "pass" else []
    if same and replayed.get("fingerprint") == source_fingerprint(target):
        listed = "; ".join(", ".join(names) for names in same)
        return (f"captures with the same bytes under different names ({listed}): the variant they should show "
                "(theme, size, orientation, state) did not apply, so they prove no AC that tells them apart. Fix "
                "the flow and replay, report that AC under Not verified (PARTIAL), or, when the screen really "
                "does not change, add the line `Same capture on purpose: <names> — <why>` to device-report.md")
    proven = replayed.get("fingerprint") == source_fingerprint(target) and any(
        (item or {}).get("status") == "passed" for item in replayed.get("flows") or [])
    if proven:
        return None
    reason = ("no saved flow was replayed" if not replayed
              else "the last replay is for an earlier source" if replayed.get("fingerprint") != source_fingerprint(target)
              else "no flow passed in the last replay")
    return (f"a Device PASS needs replayable flows ({reason}): `CLI device scaffold --target TARGET`, fill the "
            "selectors, `CLI device replay --target TARGET --serial SERIAL`, then log again. If Maestro truly cannot "
            "run, add the line `Maestro: unavailable — <why>` to device-report.md. A round with nothing visible to "
            "verify keeps the earlier PASS with `finish --keep-device \"<why>\"` instead")


def media_files(agent_dir: Path, phase: str) -> list[Path]:
    folder = agent_dir / "media" / phase
    return sorted(path for path in folder.glob("*") if path.is_file() and not path.name.startswith(".")) \
        if folder.is_dir() else []


def pr_round_device_changes(agent_dir: Path, state: dict[str, Any]) -> list[str] | None:
    """In a PR feedback round (the run finished once), the ids of this round's `changes` marked
    `device: true`; None outside a PR round or when the round has no `changes`. A pr-feedback.json
    older than the last delivery belongs to a round already pushed: a later round (the developer's own
    request) is not described by it."""
    if not state.get("finished_fingerprint"):
        return None
    path = agent_dir / "pr-feedback.json"
    delivered = agent_dir / "delivery.json"
    try:
        if path.is_file() and delivered.is_file() and delivered.stat().st_mtime > path.stat().st_mtime:
            return None
    except OSError:
        return None
    feedback = read_json(path) if path.is_file() else {}
    changes = [change for change in feedback.get("changes") or [] if isinstance(change, dict)]
    if not changes:
        return None
    return [str(change.get("id")) for change in changes if change.get("device") is True]


TEST_SOURCE = re.compile(r"(^|/)src/(test|androidTest|testFixtures)\w*/")
APP_BUILD_FILE = re.compile(r"(\.gradle(\.kts)?|\.toml|\.properties|\.pro)$")


def round_only_tests(target: Path, agent_dir: Path, state: dict[str, Any]) -> list[str] | None:
    """A round after the PR opened whose every app change is a test source: those files, else None.

    Only when HEAD is still the commit the last delivery pushed (its source passed or kept the device
    check), so the round's changes are exactly the working tree against HEAD. A file under any other
    `src/` folder or a build file counts as an app change; files outside both (docs, `.ai/`) do not."""
    if not state.get("finished_fingerprint"):
        return None
    delivery = read_json(agent_dir / "delivery.json") if (agent_dir / "delivery.json").is_file() else {}
    sha = str(delivery.get("sha") or "") if delivery.get("committed") else ""
    head = git_lines(target, "rev-parse", "HEAD")
    if not sha or not head or head[0] != sha:
        return None
    changed = git_lines(target, "diff", "--name-only", "--no-renames", "--relative", "HEAD", "--")
    untracked = git_lines(target, "ls-files", "--others", "--exclude-standard")
    if changed is None or untracked is None:
        return None
    files = [path for path in dict.fromkeys([*changed, *untracked]) if not path.startswith(".ai/")]
    tests = [path for path in files if TEST_SOURCE.search(path)]
    app = [path for path in files if path not in tests and ("src/" in path or APP_BUILD_FILE.search(path))]
    return tests if tests and not app else None


def verification_errors(
    target: Path,
    spec: dict[str, Any],
    state: dict[str, Any],
    gate: dict[str, Any],
    skip_device: str | None,
    accept_partial: str | None = None,
) -> list[str]:
    """Every verdict must exist and belong to the current source, so a late fix cannot ship unverified."""
    agent_dir = run_dir(target)
    current = source_fingerprint(target)
    errors: list[str] = []
    if gate.get("status") == "passed" and gate.get("fingerprint") not in (None, current):
        errors.append("gate is stale (source changed after it passed); run `gate` again")
    review = state.get("stages", {}).get("T6", {})
    if recorded_verdict(agent_dir, "T6") != "approved":
        errors.append("review.json is not approved; run the Reviewer and `log --stage Reviewer`")
    elif review.get("fingerprint") != current:
        errors.append("review is missing or stale; re-review the change and `log --stage Reviewer`")
    if "T7" in spec["route"] and not skip_device:
        device = state.get("stages", {}).get("T7", {})
        verdict = recorded_verdict(agent_dir, "T7")
        if verdict == "partial" and not accept_partial:
            errors.append("device-report.md is PARTIAL (Not verified or Anomalies); ask the developer, then "
                          "`finish --accept-partial \"<what stays unverified>\"` or `finish --draft`")
        elif verdict not in {"pass", "partial"}:
            errors.append("device-report.md is not PASS; run the Device stage and `log --stage Device`")
        elif device.get("fingerprint") != current:
            errors.append("device verdict is missing or stale; re-run the Device stage and `log --stage Device`")
        if "ui" in spec["surfaces"] and not media_files(agent_dir, "after"):
            errors.append("visual ticket has no media/after evidence")
    return errors


NO_DEVICE_CHECK_ENV = "ANDROID_WORKFLOW_NO_DEVICE_CHECK"


def connected_device(target: Path) -> str | None:
    """The serial of a ready device, asked to adb (never guessed); None when there is none or no adb."""
    if os.environ.get(NO_DEVICE_CHECK_ENV):
        return None
    from android_workflow.emulator import status as device_status

    try:
        current = device_status(target)
    except Exception:  # noqa: BLE001 - no SDK, no adb: nothing to check
        return None
    if current.get("status") in {"connected", "ready"}:
        return str(current.get("serial") or (current.get("devices") or ["a device"])[0])
    return None


def _waiting_for_device(agent_dir: Path) -> bool:
    """The run's latest decision is a `wait_device` for a device starting for it."""
    from android_workflow.decide import BOOTING, DECISIONS_FILE

    try:
        lines = (agent_dir / DECISIONS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        return item.get("next") == "wait_device" and str(item.get("why") or "").startswith(BOOTING)
    return False


def finish_run(
    target: Path,
    skip_device: str | None = None,
    draft: str | None = None,
    no_device: bool = False,
    keep_device: str | None = None,
    accept_partial: str | None = None,
    developer_said: str | None = None,
) -> dict[str, Any]:
    """Final check before the PR. With `draft`, unresolved checks become known issues of a draft PR.
    `accept_partial` is the developer's answer to a PARTIAL device check: ship it ready for review,
    with what stays unverified disclosed in the PR.

    `skip_device` is refused while a device is connected: "no device" is checked, not believed. The
    developer's own `--no-device` (`no_device`) is the only way to skip a device that is there, and it
    needs proof the developer asked: `start --no-device` on record, or their words (`developer_said`),
    which the stage log and the PR quote. Nothing claims the developer asked without one of them.
    `keep_device` (a PR feedback round with nothing visible on the device) keeps an earlier device PASS
    of this run instead of verifying again; the reason is logged.
    """
    errors = implementation_errors(target)
    if errors:
        raise ValueError("Implementer incomplete: " + "; ".join(errors))
    agent_dir = run_dir(target)
    said = " ".join((developer_said or "").split())
    if no_device or (skip_device and "developer" in skip_device.lower()
                     and not skip_device.startswith(UNREACHABLE_SKIP)):
        recorded = (read_json(agent_dir / "run-state.json") if (agent_dir / "run-state.json").is_file() else {}).get("no_device")
        if not recorded and not said:
            raise ValueError(
                "the developer did not ask to skip the device in this run (no `start --no-device` on record): "
                "run the Device stage (`CLI next`), `finish --draft \"<what blocks it>\"`, or, only if the developer "
                "said so, pass their words verbatim with `--developer-said \"…\"`"
            )
        if said:
            skip_device = f'the developer said: "{said}"'
        elif no_device and not skip_device:
            skip_device = "the developer asked for --no-device (start --no-device)"
    elif skip_device and not draft and _waiting_for_device(agent_dir):
        raise ValueError(
            "an emulator is still starting for this run (the last decision was `wait_device`): wait for it "
            "(`CLI emulator --target TARGET --wait`, then `CLI next`); `next` asks the developer when the wait runs long"
        )
    spec = read_json(agent_dir / "ticket-spec.json")
    if skip_device and not no_device and not draft and "T7" in spec["route"]:
        serial = connected_device(target)
        if serial and not (skip_device.startswith(UNREACHABLE_SKIP) and device_unreachable(target, agent_dir)):
            raise ValueError(
                f"a device is connected ({serial}): run the Device stage (`CLI emulator --wait`, then aw-device) "
                "instead of skipping it. If the screen cannot be reached on it, `finish --draft \"<what blocks it>\"`; "
                "if the developer asked for --no-device, pass `--no-device` too"
            )
    state = load_state(target)
    metrics = read_json(agent_dir / "stage-metrics.json")
    gate = read_json(agent_dir / "gate-report.json")
    if keep_device and "T7" in spec["route"] and not skip_device and recorded_verdict(agent_dir, "T7") not in {"pass", "partial"}:
        visible = pr_round_device_changes(agent_dir, state)
        if visible is None and round_only_tests(target, agent_dir, state):
            visible = []  # a round that changes only tests: nothing on the device changed either
        if visible is None and not state.get("no_device"):
            raise ValueError("--keep-device needs an earlier device PASS in this run, or a PR round whose "
                             "pr-feedback.json changes have no `device: true`; run the Device stage")
        if visible:
            raise ValueError(f"--keep-device: change(s) {', '.join(visible)} have `device: true`; run the Device stage")
        # A PR round that changes nothing on screen, on a run that never had a device PASS (analytics, renders,
        # no device): nothing to keep and nothing to check. Skipped, and said so in the PR.
        skip_device = f"PR round with nothing visible on the device: {keep_device}"
        keep_device = None
    if keep_device and not accept_partial and recorded_verdict(agent_dir, "T7") == "partial" and state.get("device_partial"):
        accept_partial = str(state["device_partial"])  # the developer accepted it in an earlier round
    if keep_device and "T7" in spec["route"] and not skip_device:
        device = state.get("stages", {}).get("T7", {})
        device["fingerprint"] = source_fingerprint(target)
        device["kept"] = keep_device
        device["status"] = "completed"  # a Device `started` logged for this round never ran
        state["stages"]["T7"] = device
        append_stage_log(agent_dir, "T7", "kept", "host", f"earlier PASS kept: {keep_device}")
    issues: list[str] = []
    if gate.get("status") == "failed":
        issues.append("quality gate is failing; see gate-report.json")
    elif gate.get("status") == "blocked":
        issues.append("quality gate is blocked: " + (gate.get("reason") or "see gate-report.json"))
    elif gate.get("status") != "passed":
        issues.append("quality gate was not run")
    refresh_toolkit_fingerprint(agent_dir, "T9")  # noted in the stage log; never an issue of the change
    issues.extend(verification_errors(target, spec, state, gate, skip_device, accept_partial))
    if accept_partial and not issues:
        state["device_partial"] = accept_partial
        append_stage_log(agent_dir, "T7", "accepted", "host", f"partial device check accepted: {accept_partial}")
    if issues and not draft:
        raise ValueError(
            "not verified: " + "; ".join(issues)
            + ". Fix it, or `finish --draft \"<reason>\"` to open the PR as a draft with these issues listed"
        )
    state["draft"] = {"reason": draft, "issues": issues} if issues else None
    finish_started = time.monotonic()
    state["stages"]["T5"] = {"status": "completed" if gate.get("status") == "passed" else "escalated"}
    if "T7" not in spec["route"]:
        state["stages"]["T7"] = {"status": "skipped", "reason": "not_required"}
    elif skip_device:
        state["stages"]["T7"] = {"status": "skipped", "reason": skip_device}
        append_stage_log(agent_dir, "T7", "skipped", "host", skip_device)
    changed = source_changes(target)
    state["stages"]["T4"] = {**(state["stages"].get("T4") or {}), "status": "completed", "files": changed}
    state["stages"]["T8"] = {"status": "completed", "ready_for_review": not issues}
    state["stages"]["T9"] = {"status": "completed"}
    delivery_started = time.monotonic()
    write_delivery(agent_dir, spec, state)
    append_stage_log(agent_dir, "T8", "drafted", "cli", "pr-description.md ready for delivery")
    metrics.setdefault("stages", {}).setdefault("T4", {}).update({"status": "completed", "files": changed})
    record_stage_metrics(metrics, "T8", "completed", seconds=time.monotonic() - delivery_started)
    state.update({
        "status": "completed", "current_stage": None, "pending_question": None,
        "finished_fingerprint": source_fingerprint(target),
    })
    if issues:
        append_stage_log(agent_dir, "T8", "draft", "host", f"{draft}: {len(issues)} known issue(s)")
    append_stage_log(agent_dir, "T9", "completed", "cli", "run completed")
    record_stage_metrics(metrics, "T9", "completed", seconds=time.monotonic() - finish_started)
    record_totals(metrics, state)
    save_state(target, state, metrics)
    from android_workflow.locks import release, unwant

    release(agent_dir)  # the device goes back to the machine (a command still on it keeps it until it exits)
    unwant(agent_dir)
    return state


def status_payload(target: Path) -> dict[str, Any]:
    state = load_state(target)
    log_path = run_dir(target) / "stage-log.md"
    log_text = text_if_exists(log_path)
    tail = "\n".join(log_text.splitlines()[-12:])
    return {
        "status": state.get("status"),
        "current_stage": state.get("current_stage"),
        "current_role": STAGE_ROLES.get(state.get("current_stage") or "", state.get("current_stage")),
        "stages": state.get("stages"),
        "pending_question": state.get("pending_question"),
        "source_changes": source_changes(target),
        "implementation_errors": implementation_errors(target),
        "run_dir": str(run_dir(target)),
        "stage_log_path": str(log_path),
        "stage_log_tail": tail,
        "next": {
            "paused": "resume --question-id ... --answer ...",
            "awaiting_host": "write the change as Implementer, then `log --stage Implementer --status completed` and `gate`",
            "running": "continue the current stage",
            "escalated": "read current_stage and the reason in run-state.json",
            "completed": "nothing; the ticket already has implementation and delivery",
        }.get(state.get("status", ""), "status --target TARGET"),
    }


def execute_pipeline(target: Path, state: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    """Triage is done; locate the change set, check the plan precondition, then hand over to the host."""
    agent_dir = run_dir(target)
    repo_map = read_json(cache_dir(target) / "repo-map.json")
    metrics = read_json(agent_dir / "stage-metrics.json")
    state["stages"]["T1"] = {"status": "completed"}
    review_files = spec.get("review_files")

    started = stage_start(state, "T2")
    # Reviewing a PR: the change set is the PR's diff, not a guess from the ticket text.
    change_set = (review_change_set(target, review_files, repo_map) if review_files is not None
                  else locate_change_set(target, spec, repo_map))
    write_json(agent_dir / "change-set-map.json", change_set)
    append_stage_log(agent_dir, "T2", "completed", "cli",
                     f"{len(change_set['candidate_files'])} file(s) changed by the PR" if review_files is not None
                     else f"{len(change_set['candidate_files'])} candidate file(s)")
    stage_end(state, metrics, "T2", started)
    from android_workflow.decide import apply_level

    apply_level(spec, change_set, spec.pop("level_override", None))
    write_json(agent_dir / "ticket-spec.json", spec)
    append_stage_log(agent_dir, "T1", "completed", "cli", f"level {spec['level']}: " + "; ".join(spec["level_reasons"]))
    if review_files is not None:
        # The review's own steps follow (`CLI review next`): the Planner writes the spec and plan, and
        # nothing is implemented, so no generic plan, no Planner attempt and no Implementer hand-over.
        state.update({"status": "running", "current_stage": "T3"})
        save_state(target, state, metrics)
        return state

    started = stage_start(state, "T3")
    if "T3" in spec["route"]:
        if not (spec.get("planner_updated") and (agent_dir / "plan.md").is_file()):
            write_plan(agent_dir, spec, change_set)  # a restart keeps the plan the Planner wrote
        if reproduction_missing(spec):
            stage_end(state, metrics, "T3", started, "escalated", reason="bug_reproduction_missing")
            state.update({"status": "escalated", "current_stage": "T3"})
            save_state(target, state, metrics)
            return state
        stage_end(state, metrics, "T3", started)
    else:
        stage_end(state, metrics, "T3", started, "skipped", reason="not_required")

    started = stage_start(state, "T4")
    append_stage_log(agent_dir, "T4", "awaiting_host", "cli", "host must implement source")
    stage_end(state, metrics, "T4", started, "awaiting_host", reason="host_must_implement")
    state.update({"status": "awaiting_host", "current_stage": "T4"})
    save_state(target, state, metrics)
    return state


def reproduction_missing(spec: dict[str, Any]) -> bool:
    reproduction = spec.get("reproduction")
    return spec.get("type") == "bug" and (not isinstance(reproduction, str) or not reproduction.strip())


def leave_reproduction_gate(target: Path, state: dict[str, Any], spec: dict[str, Any], record: bool = True) -> bool:
    """A bug stopped for its reproduction goes on to the Planner once the spec has one (or is no bug any more).

    `state` and `spec` change in place, and on disk with `record` (the caller holds `run_lock`)."""
    if state.get("status") != "escalated" or state.get("current_stage") != "T3":
        return False
    errors = validate_artifact("ticket-spec.json", spec)
    if errors:
        raise ValueError("invalid ticket-spec.json: " + "; ".join(errors))
    if reproduction_missing(spec):
        return False
    agent_dir = run_dir(target)
    stages = state.setdefault("stages", {})
    unplanned = (stages.get("T3") or {}).get("status") == "escalated"
    if unplanned:
        # Clear a Planner mark written before this gate opened, including one saved by an older CLI.
        spec.pop("planner_updated", None)
        stages["T3"] = {"status": "completed"}
    if not stages.get("T4"):
        stages["T4"] = {"status": "awaiting_host", "reason": "host_must_implement"}
    state.update({"status": "awaiting_host", "current_stage": "T4"})
    if not record:
        return True
    write_json(agent_dir / "ticket-spec.json", spec)
    metrics = read_json(agent_dir / "stage-metrics.json")
    if unplanned:  # the Planner's first round is no rework of this stop
        metrics.setdefault("stages", {}).setdefault("T3", {}).update(
            {"status": "completed", "last_close": {"status": "completed", "actor": "cli"}})
    append_stage_log(agent_dir, "T3", "resumed", "cli", "the bug has its reproduction: the plan is next")
    save_state(target, state, metrics)
    return True


VERDICT_STAGES = {"review.json": "T6", "device-report.md": "T7"}


def still_valid_verdicts(target: Path, agent_dir: Path) -> dict[str, dict[str, Any]]:
    """Review and device verdicts of the previous start that still describe the current source.

    A `start` after a toolkit change used to wipe an approved review of an unchanged diff, and the
    Reviewer ran again only to say the same thing. Only a passing verdict is kept.
    """
    path = agent_dir / "run-state.json"
    stages = (read_json(path).get("stages") or {}) if path.exists() else {}
    current = source_fingerprint(target)
    kept: dict[str, dict[str, Any]] = {}
    for artifact, stage in VERDICT_STAGES.items():
        entry = stages.get(stage) or {}
        if (
            entry.get("status") == "completed" and entry.get("fingerprint") == current
            and recorded_verdict(agent_dir, stage) in {"approved", "pass"}
        ):
            kept[artifact] = {key: entry[key] for key in ("status", "verdict", "fingerprint", "reviewed_tree", "note") if key in entry}
    return kept


def kept_stage_states(kept: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {VERDICT_STAGES[artifact]: entry for artifact, entry in kept.items()}


def claim_checkout(target: Path, ticket_id: str) -> None:
    """One ticket per checkout: the CLI follows the checkout's current ticket, so starting a second one
    while the first one's agents still work would hand the first session the second run's files."""
    from android_workflow.office import run_is_live

    current = current_ticket_id(target)
    if current and current != ticket_id and run_is_live(workflow_root(target) / current, current=False):
        raise ValueError(
            f"{current} is still running in this checkout (an agent is logged as working on it): starting "
            f"{ticket_id} here would take its run over. Start {ticket_id} in its own worktree "
            "(`feature_workspace.py --worktree`, then `start --target <worktree_path>`); if no session works on "
            f"{current} any more, pass `--take-over`"
        )


def mark_moved_copies(target: Path, ticket_id: str) -> list[str]:
    """The same ticket started in another checkout of this repository (moved to a worktree, or back):
    its unfinished run there is closed as `moved`, pointing here, so it never shows as running."""
    root = target.resolve()
    listed = git_lines(target, "worktree", "list", "--porcelain") or []
    moved = []
    for line in listed:
        if not line.startswith("worktree "):
            continue
        other = Path(line.split(" ", 1)[1]).resolve()
        folder = workflow_root(other) / ticket_id
        if other == root or not (folder / "run-state.json").is_file():
            continue
        state = read_json(folder / "run-state.json")
        if state.get("status") in {"completed", "moved"}:
            continue
        for entry in (state.get("stages") or {}).values():
            if isinstance(entry, dict) and entry.get("status") in {"started", "running", "awaiting_host"}:
                entry["status"] = "moved"
        state.update({"status": "moved", "moved_to": str(root), "current_stage": None, "updated_at": int(time.time())})
        write_json(folder / "run-state.json", state)
        append_stage_log(folder, "T9", "moved", "cli", f"the run continues in {root}", role="Run")
        moved.append(str(folder))
    return moved


def run(target: Path, ticket: dict[str, Any], take_over: bool = False,
        review_files: list[str] | None = None, no_device: bool = False, autonomy: str | None = None) -> dict[str, Any]:
    from android_workflow.codex_usage import bind_thread

    started = time.monotonic()
    ensure_gitignore(target)
    bootstrap(target)
    bootstrap_seconds = time.monotonic() - started
    started = time.monotonic()
    spec = ticket_spec(ticket, target)
    ticket_id = ticket_slug(spec["ticket"].get("id"))
    agent_dir = run_dir(target, ticket_id)
    if not take_over:
        claim_checkout(target, ticket_id)
    from android_workflow.cleanup import restore_run

    restored = restore_run(target, ticket_id)  # a worktree `cleanup` removed while its PR was open
    agent_dir.mkdir(parents=True, exist_ok=True)
    set_current(target, ticket_id)
    mark_moved_copies(target, ticket_id)
    if review_files is None and resumable(agent_dir):
        resumed = resume_run(target, agent_dir, ticket, no_device=no_device, autonomy=autonomy, take_over=take_over)
        return {**resumed, "restored_from_archive": True} if restored else resumed
    spec = keep_planner_decisions(agent_dir, spec, ticket)
    if review_files is not None:
        spec["review_files"] = list(review_files)
    write_json(agent_dir / "ticket-spec.json", spec)
    write_json(agent_dir / TOOLKIT_FINGERPRINT_FILE, {"files": toolkit_fingerprint()})
    kept = still_valid_verdicts(target, agent_dir)
    previous_state = read_json(agent_dir / "run-state.json") if (agent_dir / "run-state.json").is_file() else {}
    # Starting a ticket again is a new run: verdicts of the previous one must not carry over,
    # except a review or device verdict recorded for exactly the source that is there now.
    for verdict in RUN_VERDICTS:
        if verdict not in kept:
            (agent_dir / verdict).unlink(missing_ok=True)
    initialize_later_artifacts(agent_dir, review=review_files is not None)
    # A new start is a new run: metrics from an earlier start of this ticket would be double-counted,
    # so they move to `earlier_runs` (kept, never added to this run's totals).
    metrics: dict[str, Any] = {"schema_version": 1, "stages": {}}
    earlier = read_json(agent_dir / "stage-metrics.json") if (agent_dir / "stage-metrics.json").exists() else {}
    worked = {stage: entry for stage, entry in (earlier.get("stages") or {}).items() if stage not in {"T0", "T1", "T2"}}
    history = list(earlier.get("earlier_runs") or [])
    if worked:
        history.append({"stages": earlier.get("stages"), "totals": earlier.get("totals"), "ended_at": int(time.time())})
    if history:
        metrics["earlier_runs"] = history[-10:]
    record_stage_metrics(metrics, "T0", "completed", seconds=bootstrap_seconds)
    record_stage_metrics(metrics, "T1", "completed", seconds=time.monotonic() - started)
    state = {
        "schema_version": 1,
        "run_id": str(uuid.uuid4()),
        "status": "running",
        "current_stage": "T1",
        "stages": {"T0": {"status": "completed"}, "T1": {"status": "running"}, **kept_stage_states(kept)},
        "pending_question": None,
        "answers": {},
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
    }
    if no_device or previous_state.get("no_device"):
        # The developer's `--no-device`, on record for this ticket: only it lets `finish --no-device` skip
        # the device without the developer's own words (`--developer-said`).
        state["no_device"] = "start --no-device" if no_device else previous_state["no_device"]
    if autonomy or previous_state.get("autonomy"):
        # `start --autonomy LEVEL`: the developer's level for this ticket wins over the config files.
        state["autonomy"] = autonomy or previous_state["autonomy"]
    attach_pending_setup(target, agent_dir, state, metrics)
    write_json(agent_dir / "stage-metrics.json", metrics)
    question = pending_question(spec, state["answers"])
    if question:
        state.update({"status": "paused", "pending_question": question})
        write_json(agent_dir / "run-state.json", state)
        bind_thread(agent_dir)
        return state
    result = execute_pipeline(target, state, spec)
    bind_thread(agent_dir)
    return result


PLANNER_FIELDS = ("surfaces", "acceptance_criteria", "type", "risk", "complexity", "reproduction")


def resumable(agent_dir: Path) -> bool:
    """A run of this ticket that is not over: `start` again continues it instead of starting over."""
    path = agent_dir / "run-state.json"
    if not path.is_file() or not (agent_dir / "ticket-spec.json").is_file():
        return False
    status = read_json(path).get("status")
    if status == "completed":
        return delivered_pr_open(agent_dir)
    return status not in (None, "moved")


def delivered_pr_open(agent_dir: Path) -> bool:
    """The run opened a PR that is not known to be merged or closed: a new `start` is one more round on
    it (PR feedback, a sync), so its render mode, --no-device and accepted checks must carry over."""
    watch = read_json(agent_dir / "pr-watch.json") if (agent_dir / "pr-watch.json").is_file() else {}
    if watch.get("ended"):
        return False
    delivery = read_json(agent_dir / "delivery.json") if (agent_dir / "delivery.json").is_file() else {}
    return bool((watch.get("pr") or {}).get("number") or delivery.get("url") or (delivery.get("pr") or {}).get("url"))


def _ac_key(text: str) -> str:
    return re.sub(r"\W+", " ", str(text).lower()).strip()


def resume_run(target: Path, agent_dir: Path, ticket: dict[str, Any], no_device: bool = False,
               autonomy: str | None = None, take_over: bool = False) -> dict[str, Any]:
    """`start` on a run that is still going (a host re-running it after a toolkit change or a lost
    session): nothing it has is dropped. The acceptance criteria are kept and a new one is only appended,
    the stages, verdicts and metrics stay, and only what the new start states explicitly (type, risk,
    complexity, reproduction, more surfaces, the level) changes the spec."""
    from android_workflow.decide import apply_level

    with run_lock(target):
        spec_path = agent_dir / "ticket-spec.json"
        spec = read_json(spec_path)
        state = load_state(target)
        notes: list[str] = []
        known = {_ac_key(item) for item in spec.get("acceptance_criteria") or []}
        added = []
        for item in ticket.get("acceptance_criteria") or []:
            if str(item).strip() and _ac_key(item) not in known:
                known.add(_ac_key(item))
                added.append(str(item).strip())
        kept = len(spec.get("acceptance_criteria") or [])
        if added:
            spec["acceptance_criteria"] = [*(spec.get("acceptance_criteria") or []), *added]
            if spec.get("ac_ids"):
                spec["ac_ids"] = [*spec["ac_ids"], *[f"AC{kept + index}" for index in range(1, len(added) + 1)]]
            notes.append(f"added {len(added)} AC")
        old_ticket = spec.setdefault("ticket", {})
        for key in ("title", "description"):
            if not old_ticket.get(key) and ticket.get(key):
                old_ticket[key] = ticket[key]
        explicit = set(ticket.get("explicit") or [])
        for field, default in (("type", "feature"), ("risk", "low"), ("complexity", "low")):
            value = ticket.get(field)
            if (field in explicit or value not in (None, "", default)) and value and value != spec.get(field):
                spec[field] = str(value)
                notes.append(f"{field} {value}")
        if str(ticket.get("reproduction") or "").strip() and ticket["reproduction"] != spec.get("reproduction"):
            spec["reproduction"] = ticket["reproduction"]
            notes.append("reproduction")
        more = [item for item in infer_surfaces(ticket) if item not in (spec.get("surfaces") or [])] \
            if ticket.get("surfaces") else []
        if more:
            spec["surfaces"] = [*(spec.get("surfaces") or []), *more]
            notes.append("surfaces +" + ",".join(more))
        spec["route"] = route_for(spec["type"], spec["complexity"], spec["risk"], spec.get("surfaces") or [])
        level = ticket.get("level") if ticket.get("level") in LEVELS else None
        apply_level(spec, read_json(agent_dir / "change-set-map.json") if (agent_dir / "change-set-map.json").is_file()
                    else None, level)
        write_json(spec_path, spec)
        if no_device and not state.get("no_device"):
            state["no_device"] = "start --no-device"
            notes.append("--no-device")
        if autonomy and state.get("autonomy") != autonomy:
            state["autonomy"] = autonomy
            notes.append("--autonomy " + autonomy)
        leave_reproduction_gate(target, state, spec)
        released = copilot.release(state, agent_dir, take_over) if copilot.active() else []
        if released:
            notes.append(f"{', '.join(released)} stopped with its session: handed out again")
        save_state(target, state)
        refresh_toolkit_fingerprint(agent_dir, "T1")
        append_stage_log(agent_dir, "T1", "resumed", "cli",
                         f"start again: the run continues ({kept} AC kept" + (", " + ", ".join(notes) if notes else "") + ")")
    from android_workflow.codex_usage import bind_thread
    from android_workflow.retro import checkpoint_cost

    bind_thread(agent_dir)
    checkpoint_cost(target, agent_dir)
    return {**state, "resumed": True, "acceptance_kept": kept, "acceptance_added": added}


def keep_planner_decisions(agent_dir: Path, spec: dict[str, Any], ticket: dict[str, Any]) -> dict[str, Any]:
    """Starting the same ticket again keeps what the Planner decided (surfaces, AC, type, risk,
    complexity, reproduction) unless the new start states it: the route stays the planned one,
    not the CLI's first guess (a restart once made a 16-file change look like an express ticket)."""
    path = agent_dir / "ticket-spec.json"
    previous = read_json(path) if path.exists() else {}
    if not previous.get("planner_updated"):
        return spec
    explicit = {
        "surfaces": bool(ticket.get("surfaces")), "acceptance_criteria": bool(ticket.get("acceptance_criteria")),
        "reproduction": bool(str(ticket.get("reproduction") or "").strip()),
        "type": "type" in (ticket.get("explicit") or []) or ticket.get("type") not in (None, "", "feature"),
        "risk": "risk" in (ticket.get("explicit") or []) or ticket.get("risk") not in (None, "", "low"),
        "complexity": "complexity" in (ticket.get("explicit") or []) or ticket.get("complexity") not in (None, "", "low"),
    }
    kept = dict(spec)
    for field in PLANNER_FIELDS:
        if not explicit.get(field) and previous.get(field) not in (None, "", []):
            kept[field] = previous[field]
    kept["route"] = route_for(kept["type"], kept["complexity"], kept["risk"], kept["surfaces"])
    kept["planner_updated"] = True
    for field in ("visual", "parallel_parts", "parallel_files"):
        if field in previous:
            kept[field] = previous[field]
    if previous.get("level_source") in {"flag", "planner", "orchestrator"} and "level_override" not in kept:
        kept.update({key: previous[key] for key in ("level", "level_reasons", "level_source") if key in previous})
    return kept


def resume(target: Path, question_id: str, answer: str, correct: bool = False) -> dict[str, Any]:
    """Record the developer's answer to one business question. Any open question can be answered, in
    any order (answers given together are recorded one by one, each by its own id); `correct` replaces
    an answer recorded earlier while the run is still paused. The result echoes the question with its
    answer, so a wrong pairing shows at once."""
    agent_dir = run_dir(target)
    state_path = agent_dir / "run-state.json"
    state = read_json(state_path)
    if state["status"] != "paused":
        raise ValueError("the workflow is not paused")
    spec = read_json(agent_dir / "ticket-spec.json")
    questions = {str(item.get("id")): item for item in spec.get("business_questions") or []}
    question = questions.get(question_id)
    if question is None:
        listed = "; ".join(f"{key}: {item.get('question') or item.get('text')}" for key, item in questions.items())
        raise ValueError(f"no question {question_id!r}; the questions are {listed}")
    answers = state.setdefault("answers", {})
    if question_id in answers and not correct:
        raise ValueError(f"{question_id} is already answered ({answers[question_id]!r}); "
                         "`--correct` replaces it while the run is paused")
    answers[question_id] = answer
    question["answer"] = answer
    write_json(agent_dir / "ticket-spec.json", spec)
    state["answered_at"] = round(time.time(), 3)  # the next round of the paused stage is a resume, not rework
    state["last_answer"] = {"id": question_id, "question": question.get("question") or question.get("text"),
                            "answer": answer}
    next_question = pending_question(spec, state["answers"])
    if next_question:
        state.update({"pending_question": next_question, "updated_at": int(time.time())})
        write_json(state_path, state)
        return state
    if "paused_from" in state:  # paused by the Planner mid-run: the run goes on, `next` re-runs the Planner
        state.update({"status": state.pop("paused_from") or "awaiting_host", "pending_question": None})
        save_state(target, state)
        return state
    return execute_pipeline(target, state, spec)


def validate_artifact(name: str, value: dict[str, Any], schema_path: Path | None = None) -> list[str]:
    schema_path = schema_path or SKILL_DIR / "artifacts.schema.json"
    contracts = read_json(schema_path)["definitions"]
    contract = contracts.get(name)
    if not contract:
        return [f"unknown contract: {name}"]
    errors = [f"missing required field: {field}" for field in contract.get("required", []) if field not in value]
    for field, rules in contract.get("properties", {}).items():
        if field not in value:
            continue
        if "const" in rules and value[field] != rules["const"]:
            errors.append(f"{field} must be {rules['const']!r}")
        if "enum" in rules and value[field] not in rules["enum"]:
            errors.append(f"{field} is outside the enum")
    return errors


# A verbatim quote is data, never an option: the developer's words may be `--no-device` itself.
QUOTE_OPTIONS = ("--developer-said",)


def _join_quotes(argv: list[str] | None) -> list[str] | None:
    """`--developer-said --no-device` → `--developer-said=--no-device`, which argparse reads as a value."""
    if argv is None:
        argv = sys.argv[1:]
    joined: list[str] = []
    index = 0
    while index < len(argv):
        item = argv[index]
        if item in QUOTE_OPTIONS and index + 1 < len(argv) and argv[index + 1].startswith("-"):
            joined.append(f"{item}={argv[index + 1]}")
            index += 2
            continue
        joined.append(item)
        index += 1
    return joined


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="android-workflow")
    subparsers = parser.add_subparsers(dest="command", required=True)
    start_parser = subparsers.add_parser("start")
    start_parser.add_argument("--target", required=True, type=Path)
    start_parser.add_argument("--ticket", type=Path)
    start_parser.add_argument("--id")
    start_parser.add_argument("--title")
    start_parser.add_argument("--description", default="")
    start_parser.add_argument("--description-file", type=Path,
                              help="the ticket's whole text, in a file (a shell changes `$` and backticks)")
    start_parser.add_argument("--type")
    start_parser.add_argument("--surfaces", default="")
    start_parser.add_argument("--complexity")
    start_parser.add_argument("--risk")
    start_parser.add_argument("--acceptance", default="")
    start_parser.add_argument("--reproduction")
    start_parser.add_argument("--overrides", type=Path)
    start_parser.add_argument("--level", choices=LEVELS, help="overrides the level the CLI picks")
    start_parser.add_argument("--autonomy", choices=AUTONOMY_LEVELS,
                              help="how much this run decides alone (careful|balanced|autonomous); wins over autonomy.level")
    start_parser.add_argument("--no-device", action="store_true", dest="no_device",
                              help="the developer passed --no-device: recorded, so `finish --no-device` may skip the device")
    start_parser.add_argument("--take-over", action="store_true", dest="take_over",
                              help="start here although another ticket's agent is still logged as working in this "
                                   "checkout (its session is gone); in a Copilot chat, also hand out again what this "
                                   "ticket's other session was working on")
    resume_parser = subparsers.add_parser("resume")
    resume_parser.add_argument("--target", required=True, type=Path)
    resume_parser.add_argument("--question-id", required=True)
    resume_parser.add_argument("--answer", required=True)
    resume_parser.add_argument("--correct", action="store_true", help="replace an answer recorded earlier (run still paused)")
    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--target", required=True, type=Path)
    options_parser = subparsers.add_parser("options", help="kit options this project has not configured yet")
    options_parser.add_argument("--target", required=True, type=Path)
    options_parser.add_argument("--set", dest="set_values", action="append", metavar="KEY=JSON")
    options_parser.add_argument("--decline", action="append", metavar="KEY", help="never suggest it again")
    options_parser.add_argument("--later", action="append", metavar="KEY", help="skip it for a day")
    setup_parser = subparsers.add_parser("setup")
    setup_parser.add_argument("--target", required=True, type=Path)
    setup_parser.add_argument("--force", action="store_true", help="re-probe even if nothing changed")
    setup_parser.add_argument("--accept", action="store_true", help="record that the Setup agent verified the profile")
    setup_parser.add_argument("--source-repo", type=Path, help="main checkout whose setup a worktree may reuse")
    map_parser = subparsers.add_parser("feature-map", help="the app's feature map: where it is, whether it is stale")
    map_parser.add_argument("--target", required=True, type=Path)
    map_parser.add_argument("--source-repo", type=Path, help="main checkout that holds the shared map")
    map_parser.add_argument("--init", action="store_true", help="write the empty skeleton when there is no map")
    map_parser.add_argument("--learn", type=Path, help="merge this file's Surfaces / Not mapped rows into the map")
    rules_parser = subparsers.add_parser(
        "rules", help="personal review rules (ast-grep, local): collect, patterns, decide, check, test, list")
    rules_parser.add_argument("rules_action", choices=("collect", "patterns", "decide", "check", "test", "list"))
    rules_parser.add_argument("--target", required=True, type=Path)
    rules_parser.add_argument("--rule", type=Path, help="test: the rule file to try on the whole app")
    rules_parser.add_argument("--min", type=int, default=2, dest="minimum", help="patterns: runs a term must appear in")
    rules_parser.add_argument("--base", help="check: compare with this commit instead of the run's base")
    rules_parser.add_argument("--limit", type=int, default=20, help="patterns: groups shown (0: all)")
    rules_parser.add_argument("--backfill-days", type=int, help="collect: how far the first collect goes back")
    rules_parser.add_argument("--local-only", action="store_true", help="collect: only the runs' findings, no GitHub")
    rules_parser.add_argument("--term", help="decide: the candidate's term, as patterns shows it")
    rules_parser.add_argument("--decision", choices=("accepted", "rejected"), help="decide: the developer's call")
    rules_parser.add_argument("--rule-id", help="decide: the rule that covers an accepted candidate")
    gate_parser = subparsers.add_parser("gate")
    gate_parser.add_argument("--target", required=True, type=Path)
    gate_parser.add_argument("--detach", action="store_true",
                             help="run the gate in a process of its own and answer at once; `next --wait` follows it")
    log_parser = subparsers.add_parser("log")
    log_parser.add_argument("--target", required=True, type=Path)
    log_parser.add_argument(
        "--stage", required=True,
        help="role name: Planner, Implementer, Quality gate, Reviewer, Device, Delivery",
    )
    log_parser.add_argument("--status", required=True, help="`started` when an agent begins, `completed` when it ends")
    log_parser.add_argument("--note", default="")
    log_parser.add_argument("--actor", default="host")
    log_parser.add_argument("--file", action="append", default=[], dest="files")
    log_parser.add_argument("--tokens", type=int, help="tokens the agent reported for this stage")
    log_parser.add_argument("--seconds", type=float, help="stage wall time, when the host measured it")
    log_parser.add_argument(
        "--wait-seconds", type=float, dest="wait_seconds",
        help="time inside this stage spent waiting on the human; excluded from the stage's work time",
    )
    log_parser.add_argument(
        "--no-code", dest="no_code", metavar="WHY",
        help="Implementer: a round that changed no code on purpose (environment, merge conflict kept as is, "
             "rebuild); recorded in implementation-notes.md instead of the Implementer's own notes",
    )
    log_parser.add_argument(
        "--slice", dest="slice_id",
        help="Implementer of a team: the slice id from team-plan.json (S1, S2, S3)",
    )
    finish_parser = subparsers.add_parser("finish")
    finish_parser.add_argument("--target", required=True, type=Path)
    finish_parser.add_argument(
        "--skip-device",
        metavar="REASON",
        help="finish without the required Device stage; the reason is logged",
    )
    finish_parser.add_argument(
        "--no-device", action="store_true",
        help="skip the Device stage even with a device connected: needs `start --no-device` or --developer-said",
    )
    finish_parser.add_argument(
        "--developer-said", metavar="QUOTE", dest="developer_said",
        help="the developer's own words asking to skip the device, verbatim; recorded in the stage log and the PR",
    )
    finish_parser.add_argument(
        "--keep-device", metavar="REASON",
        help="a PR feedback round with nothing visible on the device: keep the earlier device PASS",
    )
    finish_parser.add_argument(
        "--accept-partial", metavar="WHAT", dest="accept_partial",
        help="the developer accepted a PARTIAL device check: ready for review, WHAT stays unverified (in the PR)",
    )
    finish_parser.add_argument(
        "--draft",
        metavar="REASON",
        help="the run stopped after the code was written: deliver a draft PR that lists what is unresolved",
    )
    base_parser = subparsers.add_parser(
        "base", help="today's base commit: status, or refresh (fast-forward to the base branch's tip and move the pin)")
    base_parser.add_argument("base_action", choices=("status", "refresh"))
    base_parser.add_argument("--target", required=True, type=Path)
    base_parser.add_argument("--reason", help="refresh: why the checkout needs what was merged after today's base")
    prebuild_parser = subparsers.add_parser(
        "prebuild", help="build the base APK in the background while the Planner works",
    )
    prebuild_parser.add_argument("--target", required=True, type=Path)
    prebuild_parser.add_argument("--wait", action="store_true", help="block until the build ends")
    prebuild_parser.add_argument("--status", action="store_true", help="report without starting")
    prebuild_parser.add_argument(
        "--if-running", action="store_true", dest="if_running",
        help="report only (kept for older prompts): the base builds in its own checkout, so editing never waits for it",
    )
    prebuild_parser.add_argument("--force", action="store_true", help="build even if the route has no device stage")
    prebuild_parser.add_argument("--timeout", type=float, help="seconds --wait waits (default: the base build's own timeout)")
    deliver_parser = subparsers.add_parser(
        "deliver", help="commit, push and open the PR for a finished run (no agent needed)",
    )
    deliver_parser.add_argument("--target", required=True, type=Path)
    deliver_parser.add_argument("--subject", help="commit and PR title; default `<ticket id>: <ticket title>`, "
                                                      "the title alone for a LOCAL- id")
    deliver_parser.add_argument("--body", help="up to 3 lines of commit body")
    deliver_parser.add_argument("--base")
    deliver_parser.add_argument("--no-commit", action="store_true")
    deliver_parser.add_argument("--no-push", action="store_true")
    deliver_parser.add_argument("--no-pr", action="store_true")
    deliver_parser.add_argument("--from-artifacts", action="store_true",
                                help="fill an unwritten PR description from verified artifacts or return needs_agent")
    deliver_parser.add_argument(
        "--keep-body", action="store_true",
        help="a PR feedback round: push the commit and leave the open PR's description as it is",
    )
    spec_parser = subparsers.add_parser("update-spec")
    spec_parser.add_argument("--target", required=True, type=Path)
    spec_parser.add_argument("--surfaces")
    spec_parser.add_argument("--acceptance", help="criteria separated by |")
    spec_parser.add_argument("--type", choices=("bug", "feature", "chore"))
    spec_parser.add_argument("--complexity", choices=("low", "medium", "high"))
    spec_parser.add_argument("--risk", choices=("low", "medium", "high"))
    spec_parser.add_argument("--reproduction")
    spec_parser.add_argument("--level", choices=LEVELS)
    spec_parser.add_argument("--visual", choices=("yes", "no"), help="a before/after capture helps the PR reviewer")
    spec_parser.add_argument("--parallel-parts", type=int, help="independent parts of the Parallel work (1 = single)")
    spec_parser.add_argument("--parallel-files", type=int, help="files across those parts")
    spec_parser.add_argument("--question", help="the Planner's NEEDS_INPUT, questions separated by |: pauses the run")
    spec_parser.add_argument("--device-kind", dest="device_kind", choices=("phone", "tablet"),
                             help="the screen a device AC needs: tablet = the run's device steps take a tablet AVD")
    spec_parser.add_argument("--perf-level", dest="perf_level", choices=("0", "1", "2", "none"),
                             help="raise or lower the performance level the CLI computed (with --perf-reason)")
    spec_parser.add_argument("--perf-reason", dest="perf_reason", help="why the level differs from the CLI's")
    spec_parser.add_argument("--proofs", help="one proof per AC, in --acceptance order, separated by |: "
                                              "unit | render | interaction | device | both")
    spec_parser.add_argument("--evidence", help="one capture per AC, in --acceptance order, separated by |: "
                                                "video (behavior over time, the default on doubt) | still (the look of "
                                                "one state) | events (nothing to see) | none (unit or render proof; an interaction AC keeps video)")
    list_parser = subparsers.add_parser("list")
    list_parser.add_argument("--target", required=True, type=Path)
    cleanup_parser = subparsers.add_parser(
        "cleanup", help="remove the workflow's worktrees whose PR is merged or closed (--all: every one; open "
                        "PRs' runs are archived in the main checkout first)")
    cleanup_parser.add_argument("--target", required=True, type=Path)
    cleanup_parser.add_argument("--all", action="store_true", help="every worktree, not only merged/closed PRs")
    cleanup_parser.add_argument("--pr", type=int, help="only the worktree of this PR")
    cleanup_parser.add_argument("--base", action="store_true", help="also remove the base-build checkout")
    cleanup_parser.add_argument("--dry-run", action="store_true", help="say what would go; remove nothing")
    cleanup_parser.add_argument("--force", action="store_true",
                                help="also a worktree a session touched in the last 15 min (the session asking for it)")
    clean_parser = subparsers.add_parser("clean")
    clean_parser.add_argument("--target", required=True, type=Path)
    clean_parser.add_argument("--ticket", help="delete only this ticket's run; without it every run is deleted")
    clean_parser.add_argument(
        "--stale", nargs="?", type=float, const=24.0, metavar="HOURS",
        help="remove unfinished runs (awaiting_host/paused/running) idle for HOURS (default 24)",
    )
    device_parser = subparsers.add_parser(
        "device", help="Maestro flows by code: replay them, scaffold them from the plan, install the current build",
    )
    device_parser.add_argument("action", choices=("replay", "scaffold", "build", "install", "release", "launch", "login",
                                                  "scenario", "probe", "again"),
                               help="build: the current APK with no device held (RUN/after-build.json), reused by install and replay; "
                                    "again: the developer's `again` on a partial device check (next spawns the Device); "
                                    "login: a test account (--account) on the device, the way device.accounts says")
    device_parser.add_argument("--check", action="append", default=[], dest="check",
                               help="probe: notification:<text> | alarm[:<text>] | job[:<text>] | db:<file>:<select …> "
                                    "(repeat): what the app left in the system, read with adb")
    device_parser.add_argument("--run-jobs", action="store_true", dest="run_jobs",
                               help="probe: force the app's scheduled jobs (WorkManager included) to run now first")
    device_parser.add_argument("--wait", type=float, default=0,
                               help="probe: seconds to keep polling until every check passes")
    device_parser.add_argument("--account", help="login: the account kind (device.accounts); default: its default")
    device_parser.add_argument("--force", action="store_true", help="login: log in even when this install already is")
    device_parser.add_argument("--pins", help='launch: feature-flag pins as JSON, e.g. \'{"android":{"flag":true}}\'')
    device_parser.add_argument("--link", help="launch: deep link opened once the app runs (the app's own scheme)")
    device_parser.add_argument("--detach", action="store_true",
                               help="build: in a process of its own; answers at once and a later install or replay reuses the APK")
    device_parser.add_argument("--target", required=True, type=Path)
    device_parser.add_argument("--serial")
    device_parser.add_argument("--phase", choices=("before", "after"), default="after",
                               help="after (default): install the current build, run the flows, file media/after; "
                                    "before: run them on the base build (the cached base APK when there is one), file media/before")
    device_parser.add_argument("--install-base", action="store_true", dest="install_base",
                               help="with --phase before: install the cached base APK first (the late before)")
    device_parser.add_argument("--flow", action="append", default=[], dest="flow",
                               help="replay: run only this flow (repeat or comma-separate); every other flow keeps "
                                    "its last result on this source")
    device_parser.add_argument("--fresh", action="store_true",
                               help="replay: run every flow, even one that already passed on this very build")
    device_parser.add_argument("--name", help="scenario: the forced scenario's name (lowercase, dashes)")
    device_parser.add_argument("--patch", type=Path, help="scenario: the unified diff that forces the state "
                                                          "(applied for the build only, then reverted)")
    device_parser.add_argument("--revert", action="store_true",
                               help="scenario: take a left-over scenario patch off the checkout")
    device_parser.add_argument("--scenario", help="replay: install this forced scenario's APK instead of the current "
                                                  "build (needs --flow)")
    device_parser.add_argument("--all", action="store_true", dest="full",
                               help="replay: run every flow even after one fails (a fix round's replay otherwise runs "
                                    "the failed and changed flows first and stops at the first real failure)")
    accounts_parser = subparsers.add_parser(
        "accounts", help="test accounts: init writes the local credentials file's empty keys; check says which kinds are ready")
    accounts_parser.add_argument("action", choices=("init", "check"))
    accounts_parser.add_argument("--target", required=True, type=Path)
    autonomy_parser = subparsers.add_parser("autonomy", help="the autonomy policy in effect and where each value comes from")
    autonomy_parser.add_argument("--target", required=True, type=Path)
    approve_parser = subparsers.add_parser("approve", help="the developer's OK for a step `autonomy` asks about")
    approve_parser.add_argument("--target", required=True, type=Path)
    approve_parser.add_argument("step", choices=("deliver",))
    next_parser = subparsers.add_parser("next", help="the one thing to do now, decided from the run's files")
    next_parser.add_argument("--target", required=True, type=Path)
    next_parser.add_argument("--no-device", action="store_true")
    next_parser.add_argument("--no-watch", action="store_true")
    next_parser.add_argument("--dry-run", action="store_true", help="decide without recording or logging")
    next_parser.add_argument("--level", choices=LEVELS, help="express or standard, when `next` said choose_level")
    add_returned_args(next_parser)
    conductor_parser = subparsers.add_parser("conductor", help="who drives this run, if anyone (its claim)")
    conductor_parser.add_argument("--target", required=True, type=Path)
    conductor_parser.add_argument("--release", action="store_true", help="end its claim: another driver or the session can drive the run")
    conductor_parser.add_argument("--handback", choices=("ASK", "SHOW", "BLOCKED"),
                                  help="the driver stops for the developer: notify them and show it in the office")
    conductor_parser.add_argument("--why", default="", help="--handback: one line, the question or the blocker")
    run_parser = subparsers.add_parser(
        "run", help="drive a ticket from start to its PR's merge with no orchestrator session (driver.py)")
    run_parser.add_argument("--target", required=True, type=Path)
    run_parser.add_argument("--id", help="the ticket key: workspace, Setup, the ticket's text and start come first")
    run_parser.add_argument("--title", default="")
    run_parser.add_argument("--description", default="")
    run_parser.add_argument("--description-file", type=Path,
                            help="the ticket's whole text, in a file (a shell changes `$` and backticks); with no --id "
                                 "it answers with the one question about the ticket's number")
    run_parser.add_argument("--no-id", action="store_true", dest="no_id",
                            help="the text has no ticket number, or nobody can be asked: the run gets a LOCAL- id")
    run_parser.add_argument("--type", choices=("bug", "feature"), dest="ticket_type")
    run_parser.add_argument("--reproduction")
    run_parser.add_argument("--level", choices=("express", "standard", "full"))
    run_parser.add_argument("--autonomy")
    run_parser.add_argument("--worktree", action="store_true")
    run_parser.add_argument("--no-device", action="store_true", dest="no_device")
    run_parser.add_argument("--no-watch", action="store_true", dest="no_watch")
    run_parser.add_argument("--no-commit", action="store_true", dest="no_commit", help="stop after finish: no Delivery")
    run_parser.add_argument("--no-push", action="store_true", dest="no_push", help="Delivery commits locally only")
    run_parser.add_argument("--no-pr", action="store_true", dest="no_pr", help="Delivery pushes, opens no PR")
    run_parser.add_argument("--host", choices=("claude", "codex"), help="the host the agents run on (default claude)")
    run_parser.add_argument("--serve", action="store_true", help="run the loop in this process (what --detach starts)")
    run_parser.add_argument("--detach", action="store_true", help="start the driver in the background and return")
    run_parser.add_argument("--answer", help="the developer's answer to the driver's open question; then "
                                             "waits for the next event, as --await")
    run_parser.add_argument("--question", help="--answer: the question id (default the open one)")
    run_parser.add_argument("--status", action="store_true", help="the driver's state and its open question")
    run_parser.add_argument("--await", action="store_true", dest="await_event",
                            help="block until the driver asks a question, ends or dies (a session's background task)")
    run_parser.add_argument("--seen", help="--await: a question id already shown to the developer")
    run_parser.add_argument("--since", type=int,
                            help="also wake on a milestone after this driver.log line (`progress`, its `since`)")
    run_parser.add_argument("--limit", type=float,
                            help="--await: answer `timeout` after this many seconds (a host with no background notices)")
    run_parser.add_argument("--stop", action="store_true", help="stop the driver of this run")
    run_parser.add_argument("--tell", metavar="TEXT",
                            help="a note from the developer for the running ticket: the agent at work takes it now, "
                                 "a finished change gets one more Implementer round")
    run_parser.add_argument("--owner", type=int, help=argparse.SUPPRESS)  # the session whose closing cancels the run
    run_parser.add_argument("--by-default", action="store_true",  # a reload names its --host: nobody asked for it
                            help=argparse.SUPPRESS)
    watch_parser = subparsers.add_parser(
        "watch", help="draw a driven run live in this terminal (each stage, what its agent does, a spinner): "
                      "reads a local file, costs no tokens")
    watch_parser.add_argument("--target", type=Path, help="the app checkout (default: the latest run on this machine)")
    watch_parser.add_argument("--id", help="the ticket to watch (default: the latest live run under --target)")
    watch_parser.add_argument("--once", action="store_true", help="print the run so far and return")
    delta_parser = subparsers.add_parser("delta", help="what changed since the last review (RUN/review-delta.diff)")
    delta_parser.add_argument("--target", required=True, type=Path)
    skills_parser = subparsers.add_parser("skills", help="pick the Android skills each agent reads (RUN/skills.json)")
    skills_parser.add_argument("--target", required=True, type=Path)
    skills_parser.add_argument("--add", action="append", default=[], help="a skill the Planner wants read (repeatable)")
    skills_parser.add_argument("--drop", action="append", default=[], help="a skill that does not apply (repeatable)")
    team_parser = subparsers.add_parser("team", help="check the Tech Lead's team-plan.json, or who touched what")
    team_parser.add_argument("--target", required=True, type=Path)
    team_parser.add_argument("--check", action="store_true", help="after the Implementers: write team-report.json")
    emulator_parser = subparsers.add_parser(
        "emulator", help="start an existing emulator when no device is connected (and stop it at the end)",
    )
    emulator_parser.add_argument("--target", required=True, type=Path)
    emulator_parser.add_argument("--wait", action="store_true", help="block until the device has booted")
    emulator_parser.add_argument("--stop", action="store_true", help="close the emulator, only if the workflow started it")
    emulator_parser.add_argument("--status", action="store_true", help="report without starting anything")
    emulator_parser.add_argument(
        "--wait-free", action="store_true", dest="wait_free",
        help="block until a ready device no other run is using is free for this run (starts one more "
             "emulator first when device.max_emulators > 1)",
    )
    emulator_parser.add_argument("--for", dest="need", choices=["perf", "tablet"],
                                 help="with --wait-free: a performance measurement (a GPU-rendering device first), "
                                      "or an AC only a tablet screen shows (smallest width >= 600 dp: a tablet AVD "
                                      "starts, or waits for the run holding it); kept for the run's later device steps")
    emulator_parser.add_argument("--min-api", dest="min_api", type=int,
                                 help="with --wait-free: the API the measurement needs (e.g. a benchmark module's minSdk)")
    emulator_parser.add_argument("--new-avd", dest="new_avd", choices=["yes", "no"],
                                 help="the developer's answer to next's offer to create an AVD for frame metrics "
                                      "(no: measure without frame numbers; the CLI never creates one)")
    emulator_parser.add_argument("--avd", help="AVD to start (default: the first free AVD in device.avd order, then phones before tablets)")
    emulator_parser.add_argument("--headless", action="store_true", help="start without a window")
    emulator_parser.add_argument("--timeout", type=float, help="seconds --wait waits for the boot (default 300)")
    autopilot_parser = subparsers.add_parser(
        "autopilot", help="one supervisor per app: watches your PRs, starts reviews and next tickets by itself")
    autopilot_parser.add_argument("autopilot_action", choices=("start", "status", "pause", "resume", "stop", "run"))
    autopilot_parser.add_argument("--target", required=True, type=Path, help="the app's checkout (its main one is used)")
    autopilot_parser.add_argument("--agent", choices=("claude", "codex"),
                                  help="start / run: the agent every launched session runs (default: the one running this)")
    autopilot_parser.add_argument("--dry-run", action="store_true", dest="dry_run", help="start: check and print, start nothing")
    work_parser = subparsers.add_parser("work", help="autopilot tickets: launch one /android-workflow tab per ticket")
    work_parser.add_argument("work_action", choices=("launch", "status"))
    work_parser.add_argument("--target", required=True, type=Path)
    work_parser.add_argument("--ticket", help="launch: the ticket key (ABC-123)")
    work_parser.add_argument("--title", help="launch: the ticket's title")
    work_parser.add_argument("--agent", choices=("claude", "codex"), help="launch: the agent the tab runs")
    work_parser.add_argument("--dry-run", action="store_true", dest="dry_run", help="launch: write the launcher only")
    codex_role_parser = subparsers.add_parser("codex-agent", help="run a workflow role at its configured Codex model and effort")
    codex_role_parser.add_argument("--target", required=True, type=Path)
    codex_role_parser.add_argument("--role", required=True, help="workflow role name, such as aw-planner")
    codex_role_parser.add_argument("--prompt-file", required=True, type=Path, help="file with the stage inputs and prompt")
    codex_role_parser.add_argument("--resume", help="resume the session id returned by an earlier call for this role")
    office_parser = subparsers.add_parser("office", help="open the page that shows the agents of every app and run")
    office_parser.add_argument("--target", type=Path, help="open it at this app's current run (and refresh its runs)")
    office_parser.add_argument("--no-open", action="store_true", help="only print the page's path")
    office_parser.add_argument("--prune", action="store_true",
                               help="drop runs whose app or run folder is gone (a removed worktree, a clean)")
    office_parser.add_argument("--days", type=float, help="with --prune: also drop past runs idle this many days")
    dashboard_parser = subparsers.add_parser("dashboard", help="what the workflows did over a period: runs, outcomes, "
                                                               "tokens, US$, time (HTML, Markdown or JSON)")
    dashboard_parser.add_argument("--since", type=float, default=30, help="days to read (0: every record kept)")
    dashboard_parser.add_argument("--target", type=Path,
                                  help="accepted for symmetry with the other commands: the dashboard covers every app "
                                       "(--app narrows it)")
    dashboard_parser.add_argument("--workflow", choices=("development", "review", "triage"), help="only this workflow")
    dashboard_parser.add_argument("--app", type=Path, help="only this app's runs (any checkout of it)")
    dashboard_parser.add_argument("--format", choices=("html", "md", "json"), default="html")
    dashboard_parser.add_argument("--out", type=Path, help="where to write it (default the state folder: ~/.cache/android-workflow/dashboard/)")
    dashboard_parser.add_argument("--no-open", action="store_true", help="html: do not open it in the browser")
    dashboard_parser.add_argument("--live", action="store_true",
                                  help="open HTML that reads the latest report saved by the workflow")
    dashboard_parser.add_argument("--codex-usd-per-credit", type=float,
                                  help="replace the Codex USD benchmark with a supplied USD-per-credit rate")
    dashboard_parser.add_argument("--share", action="store_true",
                                  help="no ticket, app, branch or PR names: hashes and counts only")
    dashboard_parser.set_defaults(target=None)  # main() refreshes the office of a --target; this reads no app
    dashboard_parser.add_argument("--store", type=Path, help="where the retro records live (default ~/.cache/android-workflow/retro)")
    pr_parser = subparsers.add_parser("pr", help="PR Watcher: follow the open PR until it is merged")
    pr_parser.add_argument("action", choices=("status", "wait", "reply", "rerequest", "ci", "sync", "merge", "feedback",
                                              "body", "base", "gh", "launch", "finish", "inbox", "release"))
    pr_parser.add_argument("--target", required=True, type=Path)
    pr_parser.add_argument("--stay", action="store_true",
                           help="wait: keep polling here even when the autopilot follows PRs (a question still waits)")
    pr_parser.add_argument("--pr", type=int, help="PR number (default: the one this run opened, else the branch's)")
    pr_parser.add_argument("--timeout", type=float, default=540.0, help="wait: give up after this many seconds")
    pr_parser.add_argument("--once", action="store_true",
                           help="inbox: first pass of the listener, launches a watch for every open PR of yours not watched")
    pr_parser.add_argument("--wait", action="store_true", help="inbox: poll until a new PR of yours opens")
    pr_parser.add_argument("--dry-run", action="store_true", dest="dry_run", help="launch: write the launcher only")
    pr_parser.add_argument("--agent", choices=("claude", "codex"),
                           help="launch: the agent the tab runs (default: review.inbox.agent, else the agent running this)")
    pr_parser.add_argument("--interval", type=float, default=60.0, help="wait: seconds between reads (it slows down while idle)")
    pr_parser.add_argument("--item", help="reply: the comment id from pr-inbox.json")
    pr_parser.add_argument("--body", help="reply: the answer to post")
    pr_parser.add_argument("--skip", metavar="REASON", help="reply: mark the comment handled without posting")
    pr_parser.add_argument("--edit", action="store_true", help="reply: rewrite the answer already posted for --item")
    pr_parser.add_argument("--approved", action="store_true",
                           help="reply: post the answer held for --item (watch.post_replies false) after the developer's OK")
    pr_parser.add_argument("--set", dest="set_base", metavar="BRANCH", help="base: the PR's new base branch")

    pr_parser.add_argument("--reviewer", action="append", default=[], help="rerequest: a login (repeatable)")
    pr_parser.add_argument("--check", help="ci: the failing check's name")
    pr_parser.add_argument("--as", dest="verdict", help="ci: ours | unrelated | rerun")
    pr_parser.add_argument("--reason", help="ci: one line on why")
    pr_parser.add_argument("--continue", dest="resume", action="store_true", help="sync: conflicts resolved, commit and push")
    pr_parser.add_argument("--keep-session", action="store_true", dest="keep_session",
                           help="finish: remove the worktree but stop no session (the driver finishing its own PR)")
    pr_parser.add_argument("--section", help='body: the heading whose section to replace, e.g. "## Analytics events"')
    pr_parser.add_argument("--file", type=Path, help="body: the markdown that becomes that section")
    review_parser = subparsers.add_parser("review", help="Android Review: review an open PR, post one review after the OK")
    review_parser.add_argument("review_action", choices=("start", "run", "next", "ci", "draft", "edit", "shown", "post", "answer", "device", "ticket", "wait", "replies", "reply", "status", "inbox", "launch", "finish", "measure", "stats", "second", "release", "follow"))
    review_parser.add_argument("--target", required=True, type=Path,
                               help="run --pr / start / status / inbox / launch / finish: the app's main checkout; otherwise: the review worktree")
    review_parser.add_argument("--pr", help="start / run / status / launch / finish: PR number, URL or branch name")
    review_parser.add_argument("--worktree", type=Path, help="start / run --pr: where the review worktree goes")
    review_parser.add_argument("--no-media", action="store_true", dest="no_media", help="start / run --pr: do not download PR media")
    review_parser.add_argument("--allow-untrusted", action="store_true", dest="allow_untrusted",
                               help="start / run --pr: the developer agreed to check out and build this head (a fork, a new symbolic link)")
    review_parser.add_argument("--no-device", action="store_true", dest="no_device")
    review_parser.add_argument("--stay", action="store_true",
                               help="wait: keep polling here even when the autopilot follows PRs (a question still waits)")
    review_parser.add_argument("--drive", action="store_true",
                               help="next: run the mechanical steps (draft, a post the rules allow, giving the device back) "
                                    "and answer only what needs the agent")
    review_parser.add_argument("--dry-run", action="store_true", dest="dry_run")
    review_parser.add_argument("--take-over", action="store_true", dest="take_over",
                               help="start: hand out again what another chat was working on; only once it is stopped (GitHub Copilot)")
    review_parser.add_argument("--agent", choices=("claude", "codex"),
                               help="run: agent provider; launch: the agent the tab runs (default: review.inbox.agent)")
    review_parser.add_argument("--detach", action="store_true",
                               help="second: run it in a process of its own and answer at once (GitHub Copilot)")
    review_parser.add_argument("--refused", metavar="TEXT",
                               help="second: Copilot's subagent tool did not take review.second_model, and what it answered")
    review_parser.add_argument("--wait", action="store_true",
                               help="ci: poll until the checks finish; inbox: poll until a PR asks for our review")
    review_parser.add_argument("--once", action="store_true",
                               help="inbox: look once and launch what it finds; the listener then keeps going with --wait")
    review_parser.add_argument("--timeout", type=float, default=540)
    review_parser.add_argument("--approved", action="store_true",
                               help="finish: our review approved the open PR: remove its worktree and close its session")
    review_parser.add_argument("--follow", choices=("run", "start", "stop", "status"), default="run", dest="follow_action",
                               help="follow: run the loop (default; what `review post` starts detached), start it "
                                    "detached, stop it, or show its state")
    review_parser.add_argument("--drop", action="append", default=[], help="edit: a comment (C2), reply (R1) or capture (E1) id to drop (repeatable)")
    review_parser.add_argument("--set", action="append", nargs=2, metavar=("ID", "TEXT"), default=[],
                               help="edit: new text for a comment (repeatable)")
    review_parser.add_argument("--keep-open", action="append", default=[], dest="keep_open",
                               help="edit / replies: a thread id (T1 / R1) to leave open instead of resolving (repeatable)")
    review_parser.add_argument("--event", help="edit: APPROVE | COMMENT | REQUEST_CHANGES")
    review_parser.add_argument("--body", help="edit: the review body")
    review_parser.add_argument("--by", choices=("developer", "agent"), default="developer",
                               help="edit: agent = the orchestrator's own correction, posted under the same rules as an unedited draft")
    review_parser.add_argument("--draft-id", dest="draft_id", help="shown / post / reply: the draft id the developer saw / approved")
    review_parser.add_argument("--question", help="answer: the Planner's question")
    review_parser.add_argument("--answer", help="answer: the developer's answer")
    review_parser.add_argument("--require", help="device: why the device must run although no UI file changed")
    review_parser.add_argument("--skip", help="ticket: go on without the Jira ticket, and why")
    review_parser.add_argument("--mode", choices=("pr", "workflow"),
                               help="measure: pr (android-review, default) or workflow (aw-reviewer on our own PR); stats: only this mode")
    review_parser.add_argument("--repo", help="stats: only this repository (owner/name)")
    add_returned_args(review_parser, wait=False)
    review_parser.add_argument("--since-days", type=float, dest="since_days", help="stats: only PRs measured in the last N days")
    triage_parser = subparsers.add_parser("triage", help="android-bug-triage: reproduce a bug, find its cause, draft the ticket")
    triage_parser.add_argument("triage_action", choices=("start", "next", "report", "approve", "posted",
                                                          "replied", "repro", "ticket", "add"))
    triage_parser.add_argument("--target", required=True, type=Path)
    triage_parser.add_argument("--input", help="start / add: anything that reports the bug: a ticket key or link, a "
                                                "Slack thread, any other link, a stack trace, a description, or a mix")
    triage_parser.add_argument("--id", help="start with no --input: the triage to go on with (default: this checkout's)")
    triage_parser.add_argument("--take-over", action="store_true", dest="take_over",
                               help="start: hand out the current triage's stage again once its chat is stopped")
    triage_parser.add_argument("--source", help="ticket: the source id (from fetch_sources) to go on without")
    triage_parser.add_argument("--accept-thin", action="store_true", dest="accept_thin",
                               help="add: reproduce from the thin report as it is")
    triage_parser.add_argument("--no-device", action="store_true", dest="no_device")
    triage_parser.add_argument("--dry-run", action="store_true", dest="dry_run")
    triage_parser.add_argument("--draft-id", dest="draft_id",
                               help="approve / posted / replied: the draft id the developer approved")
    triage_parser.add_argument("--reply", action="store_true",
                               help="approve: the Slack reply draft, not the ticket draft")
    triage_parser.add_argument("--url", help="posted / replied: the comment, ticket or Slack message link")
    triage_parser.add_argument("--skip", help="posted / replied / repro / ticket: go on without it, and why")
    triage_parser.add_argument("--again", action="store_true", help="repro: reproduce again")
    triage_parser.add_argument("--accept-blocked", action="store_true", dest="accept_blocked",
                               help="repro: go on to the cause from the code alone")
    add_returned_args(triage_parser)
    retro_parser = subparsers.add_parser("retro", help="what each run says about the workflow, kept on this machine: "
                                                       "capture, note, gripe, digest, report, plan, guard")
    retro_parser.add_argument("retro_action", choices=("capture", "note", "gripe", "digest", "report", "plan", "guard"))
    retro_parser.add_argument("--target", type=Path, help="capture / note: the app (its current run)")
    retro_parser.add_argument("--store", type=Path, help="where the records live (default ~/.cache/android-workflow/retro)")
    retro_parser.add_argument("--outcome", help="capture: merged | closed | posted | … (default: read from the run)")
    retro_parser.add_argument("--stage", help="note: setup | planner | implementer | reviewer | device | … | orchestrator")
    retro_parser.add_argument("--cause", help="note: instructions_unclear | instructions_missing | tool_gap | … | other")
    retro_parser.add_argument("--text", help="note / gripe: one or two sentences about the workflow, never the app")
    retro_parser.add_argument("--step", help="gripe: what the agent was trying to do when it got in the way")
    retro_parser.add_argument("--fix", help="gripe: what would have helped (an instruction, a tool, a check)")
    retro_parser.add_argument("--cost", type=int, help="gripe: about how many turns it cost")
    retro_parser.add_argument("--slice", help="digest: the Implementer slice (S1, S2…) of a team run")
    retro_parser.add_argument("--since", type=int, default=30, help="report / plan: days to read (0: all)")
    retro_parser.add_argument("--min", type=int, default=3, dest="minimum", help="report / plan: runs a signal must appear in")
    retro_parser.add_argument("--workflow", choices=("development", "review", "triage"), help="report: only this workflow")
    retro_parser.add_argument("--signal", help="report: the records behind one signal")
    retro_parser.add_argument("--limit", type=int, default=3, help="plan: how many candidates the plan takes")
    retro_parser.add_argument("--kit", type=Path, help="guard: the kit checkout to check (default this kit)")
    retro_parser.add_argument("--app", action="append", default=[], help="guard: an app checkout (repeatable; default "
                                                                          "every app the office knows)")
    retro_parser.add_argument("--all", action="store_true", help="guard: every tracked file, not only the change")
    evidence_parser = subparsers.add_parser("evidence")
    evidence_parser.add_argument("action", choices=("capture", "ingest", "compare", "list", "frames"))
    evidence_parser.add_argument("--target", required=True, type=Path)
    evidence_parser.add_argument("--phase", choices=("before", "after"), default="after")
    evidence_parser.add_argument("--name", default="screen")
    evidence_parser.add_argument("--kind", choices=("screenshot", "video"), default="screenshot")
    evidence_parser.add_argument("--seconds", type=int, default=8)
    evidence_parser.add_argument("--file", type=Path)
    render_parser = subparsers.add_parser("render", help="JVM renders of Compose UI (Robolectric native graphics)")
    render_parser.add_argument("action", choices=("probe", "run", "verdict", "route", "prefer", "design"))
    render_parser.add_argument("--target", required=True, type=Path)
    render_parser.add_argument("--module", help="probe: the Gradle module, e.g. :features:profile")
    render_parser.add_argument("--mode", choices=("auto", "device", "render"), help="prefer: how visible AC are proved")
    render_parser.add_argument("--skip", help="design: go on without the Figma design, and why")
    android_cli_parser = subparsers.add_parser(
        "android-cli", help="what the official Android CLI on this machine offers (version, commands), cached")
    android_cli_parser.add_argument("--refresh", action="store_true", help="probe again even if the cache matches")
    android_cli_parser.set_defaults(target=None)
    gradle_parser = subparsers.add_parser(
        "gradle", help="local Gradle tasks of the change: gradle --target APP -- :module:task [--tests 'Pattern']")
    gradle_parser.add_argument("--target", required=True, type=Path)
    perf_parser = subparsers.add_parser("perf", help="performance ticket checks: Compose stability of the change vs its base")
    perf_parser.add_argument("action", choices=("stability", "report"))
    perf_parser.add_argument("--target", required=True, type=Path)
    argv = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if argv[:2] == ["pr", "gh"] and "--" in argv:
        # `pr gh --target T -- <gh arguments>`: everything after `--` goes to gh untouched.
        cut = argv.index("--")
        argv, passthrough = argv[:cut], argv[cut + 1:]
    if argv[:1] == ["gradle"] and "--" in argv:  # `gradle --target T -- <tasks>`: Gradle's own words
        cut = argv.index("--")
        argv, passthrough = argv[:cut], argv[cut + 1:]
    argv = _join_quotes(argv)
    args = parser.parse_args(argv)
    args.gh_args = passthrough
    return args


def _office(args: argparse.Namespace) -> tuple[Any, int]:
    """The one office for every app: `--target` publishes that app's runs and opens it at its current run."""
    import webbrowser

    from android_workflow import hub

    result: dict[str, Any] = {}
    if args.prune:
        result.update(hub.prune(args.days))
    elif args.days is not None:
        raise ValueError("--days only goes with --prune")
    if args.target:
        from android_workflow.office import render

        path = render(args.target.resolve())
    else:
        hub.publish_page()
        path = hub.page_path()
    url = hub.office_url(args.target.resolve() if args.target else None)
    opened = False
    if not args.no_open:
        try:
            opened = bool(webbrowser.open(url))
        except Exception:  # noqa: BLE001 - a sandboxed host cannot open a browser: the link is in the answer
            opened = False
    return {"office": str(path), "hub": str(hub.page_path()), "url": url, "opened": opened, **result}, 0


def _dispatch(args: argparse.Namespace) -> tuple[Any, int]:
    if args.command == "office" and not args.target:
        return _office(args)
    if args.command == "dashboard":  # reads the retro records and the office index, never an app's run
        if args.live:
            from android_workflow.dashboard_live import run as run_live_dashboard

            return run_live_dashboard(args)
        from android_workflow.dashboard import run as run_dashboard

        return run_dashboard(args)
    if args.command == "retro":  # report / plan / guard read no app; capture / note take --target
        from android_workflow.retro import dispatch as dispatch_retro

        return dispatch_retro(args)
    if args.command == "android-cli":  # the machine's CLI, never an app
        from android_workflow import android_cli

        return android_cli.info(refresh=args.refresh), 0
    target = args.target.resolve()
    toolkit = lambda folder: (folder / "tools" / "android-workflow" / "android_workflow" / "cli.py").is_file()
    if (target / ".ai").resolve() == KIT_ROOT.resolve() or target == KIT_ROOT.resolve() or toolkit(target / ".ai") or toolkit(target):
        # `--target ~` would write runs (and the office) inside the toolkit itself.
        raise ValueError(f"{target} is not an Android app: pass the app folder with --target")
    if args.command == "codex-agent":
        from android_workflow.driver import run_codex_agent

        return run_codex_agent(target, args.role, args.prompt_file.read_text(encoding="utf-8"), args.resume)
    ensure_gitignore(target)
    guarded = args.command if args.command in {"next", "gate", "delta", "finish", "deliver"} else (
        "sync" if args.command == "pr" and getattr(args, "action", None) == "sync" else
        "triage next" if args.command == "triage" and args.triage_action == "next" else None)
    if guarded and not getattr(args, "dry_run", False):
        from android_workflow.scenario import require_clear

        require_clear(target)
    pr_action = getattr(args, "action", None) if args.command == "pr" else None
    if args.command in {"next", "resume", "finish", "deliver"} or pr_action in {"wait", "finish"}:
        from android_workflow.codex_usage import bind_thread

        ticket = current_ticket_id(target)
        if ticket:
            folder = run_dir(target, ticket)
            number = getattr(args, "pr", None) if pr_action else None
            with contextlib.suppress(OSError, ValueError):
                watch = read_json(folder / "pr-watch.json") if number else {}
                if not number or (watch.get("pr") or {}).get("number") == number:
                    bind_thread(folder)
    if args.command == "start":
        from android_workflow import pasted_ticket

        if args.id and not args.ticket:
            pasted_ticket.complete(run_dir(target, args.id), args)
        if not args.ticket and not (args.id and args.title):
            raise ValueError("start requires --ticket or --id and --title (a run that exists needs only --id)")
        if args.overrides:
            configure(target, args.overrides)
        result = run(target, ticket_from_flags(args), take_over=args.take_over, no_device=args.no_device,
                     autonomy=args.autonomy)
        if args.id:
            from android_workflow.review import TICKET_HOW, jira_keys, ticket_source, tickets_config

            key = next(iter(jira_keys(str(args.id))), None)
            if args.description_file:
                pasted_ticket.record(run_dir(target, args.id), args.id, args.title, pasted_ticket.read(args.description_file))
            text = pasted_ticket.source_of(run_dir(target, args.id), args.id, bool(args.description_file))
            if text and isinstance(result, dict):
                result = {**result, "ticket_source": text}
            elif key and isinstance(result, dict):
                # Where the ticket lives, so the host reads it (AC, comments) from the right tracker.
                result = {**result, "ticket_source": {"key": key, "tracker": ticket_source(key, tickets_config(target)),
                                                      "how": TICKET_HOW}}
        from android_workflow.skills import refresh as refresh_skills

        refresh_skills(target)  # which Android skills this ticket needs, from the ticket and its likely files
        if isinstance(result, dict) and not args.no_device:
            result = {**result, **_accounts_notice(target)}
        return result, 0
    if args.command == "run":
        return run_command(args), 0
    if args.command == "conductor":
        from android_workflow import conductor as conductors

        if args.handback:
            return conductors.hand_back(target, args.handback, args.why), 0
        return (conductors.release(target) if args.release else conductors.status(target)), 0
    if args.command == "resume":
        from android_workflow.retro import checkpoint_cost, detect_workflow

        result = resume(target, args.question_id, args.answer, correct=args.correct)
        if detect_workflow(run_dir(target)) == "development":
            checkpoint_cost(target)
        return result, 0
    if args.command == "log":
        if getattr(args, "no_code", None):
            if resolve_stage(args.stage)[0] not in {"T4", "T4L"} or args.status != "completed":
                raise ValueError("--no-code is for `log --stage Implementer --status completed`")
            record_no_code_round(target, args.no_code)
        result = log_stage(
            target, args.stage, args.status, args.note, args.actor, args.files, args.tokens, args.seconds,
            args.wait_seconds, args.slice_id,
        )
        if args.status == "started" and resolve_stage(args.stage)[0] == "T4":
            from android_workflow.skills import refresh as refresh_skills

            refresh_skills(target)  # an Implementer starts (or a fix round): the code it changed so far counts too
        return result, 0
    if args.command == "gate" and args.detach:
        return detach_gate(target), 0
    if args.command == "gate":
        mark_gate_started(target)
        import signal

        def stopped(signum: int, _frame: Any) -> None:
            raise SystemExit(128 + signum)  # a host timeout: unwind, so the gate is marked as not finished

        previous_handlers = {}
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                previous_handlers[sig] = signal.signal(sig, stopped)
            except ValueError:  # not the main thread: nothing to install
                pass
        try:
            report = run_quality_gate(target)
        except BaseException:
            mark_gate_interrupted(target)
            sys.stderr.write(f"the gate did not finish: run `CLI next --target {target}` now and tell the developer\n")
            raise
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        with run_lock(target):
            state = load_state(target)
            metrics = read_json(run_dir(target) / "stage-metrics.json")
            status = "completed" if report["status"] == "passed" else "escalated"
            state["stages"]["T5"] = {"status": status, "gate": report["status"]}
            since = close_clock(metrics.setdefault("stages", {}).setdefault("T5", {}), time.time())
            record_stage_metrics(
                metrics, "T5", status,
                seconds=report.get("duration_seconds") if report.get("duration_seconds") is not None else since,
            )
            if status == "escalated":
                state.update({"status": "escalated", "current_stage": "T5"})
            else:
                state.update({"status": "running", "current_stage": "T6"})
            notes = [report["status"]]
            if report.get("reason"):
                notes.append(report["reason"])
            if report.get("waivers"):
                notes.append(f"{len(report['waivers'])} lint step(s) waived: findings this change did not introduce")
            formatted = (report.get("auto_format") or {}).get("formatted")
            if formatted:
                notes.append(f"auto-formatted {len(formatted)} file(s)")
            append_stage_log(run_dir(target), "T5", status, "cli", "; ".join(notes))
            save_state(target, state, metrics)
        return {"gate": report, "run": state}, 0 if status == "completed" else 1
    if args.command == "status":
        return status_payload(target), 0
    if args.command == "finish":
        from android_workflow.scenario import require_clear

        with worktree_build_lock(target), run_lock(target):
            require_clear(target)
            finished = finish_run(
                target, skip_device=args.skip_device, draft=args.draft, no_device=args.no_device,
                keep_device=args.keep_device, accept_partial=args.accept_partial, developer_said=args.developer_said,
            )
        from android_workflow.retro import auto_capture

        auto_capture(target, workflow="development")  # local, silent: never changes what finish answers
        from android_workflow.rule_mining import auto_collect

        auto_collect(target)  # the run's findings into the rule-mining store; no network, never fails finish
        return finished, 0
    if args.command == "base":
        from android_workflow import daily_base

        if args.base_action == "status":
            return {"enabled": daily_base.enabled(target), "pin": daily_base.read_pin(target),
                    "check": read_json(run_dir(target) / daily_base.CHECK_FILE)
                    if (run_dir(target) / daily_base.CHECK_FILE).is_file() else None}, 0
        result = daily_base.refresh(target, args.reason or "asked for (CLI base refresh)")
        return result, 0 if result.get("status") in {"moved", "current"} else 1
    if args.command == "prebuild":
        from android_workflow.prebuild import current_status, start_prebuild, wait_prebuild

        if args.status:
            return current_status(target), 0
        if args.if_running:
            # The base builds in its own checkout: the Implementer never waits for it to edit.
            return {**current_status(target), "may_edit": True}, 0
        record = start_prebuild(target, force=args.force)
        if args.wait and record.get("status") == "running":
            record = wait_prebuild(target, timeout=args.timeout) if args.timeout else wait_prebuild(target)
        return record, 0 if record.get("status") in {"running", "passed", "skipped"} else 1
    if args.command == "deliver":
        from android_workflow.delivery import deliver
        from android_workflow.scenario import require_clear

        with worktree_build_lock(target):
            require_clear(target)
            delivered = deliver(
                target, subject=args.subject, body=args.body, base=args.base,
                no_commit=args.no_commit, no_push=args.no_push, no_pr=args.no_pr, keep_body=args.keep_body,
                from_artifacts=args.from_artifacts,
            )
        from android_workflow.retro import auto_capture

        if delivered.get("status") != "needs_agent":
            if args.from_artifacts and delivered.get("sha") and (
                (load_state(target).get("stages") or {}).get("T8") or {}
            ).get("status") in OPENING_STATUSES:
                log_stage(target, "Delivery", "completed", f"delivered {delivered['sha'][:12]}", actor="cli")
            auto_capture(target, workflow="development")
        return delivered, 0
    if args.command == "options":
        from android_workflow import options

        if args.set_values or args.decline or args.later:
            return options.answer(target, args.set_values, args.decline, args.later), 0
        return {"pending": options.pending(target)}, 0
    if args.command == "setup":
        result = run_setup(target, force=args.force, accept=args.accept, source_repo=args.source_repo)
        return result, 0
    if args.command == "feature-map":
        from android_workflow import feature_map

        home = feature_map_home(target, args.source_repo)
        learned = None
        if args.init:
            feature_map.init(home)
        if args.learn:
            learned = feature_map.learn(home, args.learn.resolve())
        result = feature_map.status(target, home)
        return ({**result, "learned": learned} if learned else result), 0
    if args.command == "rules":
        from android_workflow import review_rules

        if args.rules_action == "collect":
            from android_workflow.rule_mining import collect

            result = collect(target, backfill=args.backfill_days, local_only=args.local_only)
            return result, 1 if result.get("team_error") else 0
        if args.rules_action == "decide":
            from android_workflow.rule_mining import decide

            return decide(target, args.term or "", args.decision or "", args.rule_id), 0
        if args.rules_action == "patterns":
            return review_rules.patterns(target, max(1, args.minimum), max(0, args.limit)), 0
        if args.rules_action == "list":
            return {"rules": review_rules.listing(target), "rules_dir": str(review_rules.main_checkout(target) / review_rules.RULES_DIR),
                    "global_rules_dir": str(review_rules.home_rules_dir()), "ast_grep": review_rules.binary()}, 0
        if args.rules_action == "test":
            if not args.rule:
                raise ValueError("rules test needs --rule FILE")
            result = review_rules.test(target, args.rule.resolve())
            return result, 1 if result.get("error") else 0
        result = review_rules.check(target, args.base or diff_base(target))
        try:
            write_json(run_dir(target) / review_rules.FINDINGS_FILE, result)
        except FileNotFoundError:
            pass  # no run here: the answer is the output
        return result, 0
    if args.command == "update-spec":
        result = update_spec(target, args)
        from android_workflow.perf_level import current as perf_current, for_agents
        from android_workflow.skills import refresh as refresh_skills

        refresh_skills(target)  # the surfaces and AC just set may move the performance level
        settled = perf_current(run_dir(target))
        if not settled.get("legacy"):
            result = {**result, "perf": {**settled, **(for_agents(run_dir(target)) or {})}}
        return result, 0
    if args.command == "list":
        runs = list_runs(target)
        current = next((item["ticket_id"] for item in runs if item["current"]), None)
        return {"runs": runs, "current": current}, 0
    if args.command == "cleanup":
        from android_workflow.cleanup import cleanup

        result = cleanup(target, scope="all" if args.all else "merged", base=args.base, dry_run=args.dry_run,
                         pr=args.pr, force=args.force)
        return result, 1 if result["failed"] else 0
    if args.command == "clean":
        from android_workflow.live import stop_watcher

        if not args.ticket and args.stale is None:
            from android_workflow.emulator import stop as stop_emulator

            stop_watcher(target)  # every run goes: the office has nothing left to watch
            stop_emulator(target)  # only one the workflow started; its record lives in the cache
        return clean_runs(target, ticket_id=args.ticket, stale_hours=args.stale), 0
    if args.command == "office":
        return _office(args)
    if args.command == "device":
        from android_workflow.replay import replay

        if args.action == "again":
            from android_workflow.decide import mark_device_again

            return mark_device_again(target, run_dir(target)), 0
        if args.action == "scaffold":
            from android_workflow.flows import scaffold

            config_path = cache_dir(target) / "project-config.json"
            return scaffold(target, read_json(config_path) if config_path.is_file() else {}), 0
        if args.action == "login":
            from android_workflow.accounts import login

            serial = args.serial or connected_device(target)
            if not serial:
                return {"status": "no_device"}, 1
            result = login(target, serial, args.account, force=args.force)
            return result, 0 if result["status"] in {"kept", "logged_in"} else 1
        if args.action == "scenario":
            from android_workflow import scenario

            if args.revert:
                with worktree_build_lock(target):  # a scenario still building takes its own patch off
                    result = scenario.revert(target)
                return result, 0 if result["status"] in {"reverted", "clean"} else 1
            if not args.name and not args.patch:
                return scenario.listed(target), 0
            if not (args.name and args.patch):
                raise ValueError("scenario needs --name and --patch (or --revert, or nothing to list them)")
            result = scenario.build(target, args.name, args.patch.expanduser())
            return result, 0 if result["status"] == "built" else 1
        if args.action == "release":
            from android_workflow.locks import release

            return {"released": release(run_dir(target), serial=args.serial)}, 0
        if args.action == "build":
            from android_workflow.replay import build_current

            result = build_current(target)
            return result, 0 if result["status"] in {"passed", "no_build_command", "no_apk"} else 1
        if args.action == "launch":
            from android_workflow.replay import launch_app

            serial = args.serial or connected_device(target)
            if not serial:
                return {"status": "no_device"}, 1
            result = launch_app(target, serial, pins=args.pins, link=args.link)
            return result, 0 if result["status"] == "launched" else 1
        if args.action == "probe":
            from android_workflow import probe
            from android_workflow.emulator import adb_path
            from android_workflow.paths import media_dir
            from android_workflow.replay import device_settings

            serial = args.serial or connected_device(target)
            if not serial:
                return {"status": "no_device"}, 1
            app, adb = device_settings(target).get("application_id"), adb_path(target)
            if not adb or not app:
                return {"status": "unavailable",
                        "reason": "no adb or no device.application_id in .ai/android-workflow.json"}, 1
            result = probe.probe(probe.Device(adb, serial, app), args.check, wait=args.wait, run_jobs=args.run_jobs)
            with contextlib.suppress(ValueError, FileNotFoundError):  # no run: the answer only, nothing filed
                result["saved"] = str(probe.save(media_dir(target) / args.phase, result))
            return result, 0 if result["status"] == "passed" else 1
        if args.action == "install":
            from android_workflow.replay import install_current

            serial = args.serial or connected_device(target)
            if not serial:
                return {"status": "no_device"}, 1
            result = install_current(target, serial)
            return result, 0 if result["status"] == "installed" else 1
        only = [name.strip() for item in args.flow for name in item.split(",") if name.strip()]
        if args.scenario and (args.phase != "after" or not only):
            raise ValueError("--scenario replays only the flows named with --flow, in the after phase")
        result = replay(target, serial=args.serial, phase=args.phase,
                        install_base_apk=True if args.install_base else None, only=only or None, fresh=args.fresh,
                        full=args.full, scenario=args.scenario)
        return result, 0 if result["status"] in {"replayed", "partial"} else 1
    if args.command == "accounts":
        from android_workflow import accounts

        config_path = cache_dir(target) / "project-config.json"
        device = accounts.overlay(target, (read_json(config_path) if config_path.is_file() else {}).get("device") or {})
        result = accounts.init(target, device) if args.action == "init" else accounts.check(target, device)
        return result, 0 if result["status"] != "no_accounts" or args.action == "check" else 1
    if args.command == "autonomy":
        from android_workflow.autonomy import effective, user_config_path

        return {**effective(target), "files": {"user": str(user_config_path()),
                                               "project": str(target / OVERRIDES_FILE)}}, 0
    if args.command == "approve":
        with run_lock(target):
            state = load_state(target)
            state.setdefault("approved", {})[args.step] = int(time.time())
            save_state(target, state)
        append_stage_log(run_dir(target), "T8", "approved", "developer", f"the developer approved {args.step}")
        return {"status": "approved", "step": args.step}, 0
    if args.command == "next":
        from android_workflow.decide import next_action

        from android_workflow.decide import answer_after
        from android_workflow.panel import tell

        if args.dry_run and (args.returned or args.wait):
            raise ValueError("--returned and --wait record; leave out --dry-run")
        if args.dry_run:
            return tell(run_dir(target), copilot.foreground(target, next_action(
                target, no_device=args.no_device, record=False, no_watch=args.no_watch, level=args.level)), record=False), 0
        return tell(run_dir(target), copilot.foreground(target, answer_after(target, lambda record: next_action(
            target, no_device=args.no_device, record=record, no_watch=args.no_watch, level=args.level,
        ), returned=returned_of(args), wait=args.timeout if args.wait else None, conductor=args.conductor))), 0
    if args.command == "delta":
        from android_workflow.scenario import require_clear

        with worktree_build_lock(target):
            require_clear(target)
            return review_delta(target), 0
    if args.command == "skills":
        from android_workflow.skills import select

        return select(target, add=args.add, drop=args.drop), 0
    if args.command == "team":
        from android_workflow.team import check_plan, team_report

        if args.check:
            return team_report(target), 0
        return check_plan(target)
    if args.command == "emulator":
        from android_workflow.emulator import dispatch_emulator

        return dispatch_emulator(target, args)
    if args.command == "autopilot":
        from android_workflow import autopilot

        action = args.autopilot_action
        if action == "start":
            result = autopilot.start(target, agent=args.agent, dry_run=args.dry_run)
            return result, 1 if result["status"] == "blocked" else 0
        if action == "run":
            if not args.agent:
                raise ValueError("autopilot run needs --agent (start passes it)")
            return autopilot.run(target, args.agent), 0
        if action == "status":
            return autopilot.status(target), 0
        if action == "stop":
            return autopilot.stop(target), 0
        if action == "resume":
            return autopilot.resume(target), 0
        return autopilot.pause(target, True), 0
    if args.command == "work":
        from android_workflow import work_inbox
        from android_workflow.review_inbox import script_home

        if args.work_action == "status":
            main = script_home(target)
            runs = work_inbox.ticket_runs(main)
            result = {"in_progress": work_inbox.in_progress(main, runs), "runs": runs}
            try:
                from android_workflow import autopilot
                from android_workflow.watch import github_env

                result["retry"], result["not_retried"] = work_inbox.interrupted(
                    main, work_inbox.own_prs(github_env(main), main), runs,
                    autopilot.settings(main)["max_launches_per_ticket"])
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                result["retry"], result["retry_error"] = None, str(error)[:300]
            return result, 0
        if not args.ticket or not args.title:
            raise ValueError("work launch needs --ticket and --title")
        result = work_inbox.launch(target, args.ticket, args.title, agent=args.agent, dry_run=args.dry_run)
        return result, 0 if result["status"] in {"launched", "dry_run"} else 1
    if args.command == "pr":
        from android_workflow.watch import dispatch as dispatch_pr

        if args.action == "sync":
            from android_workflow.scenario import require_clear

            with worktree_build_lock(target):
                require_clear(target)
                return dispatch_pr(target, args)
        return dispatch_pr(target, args)
    if args.command == "review":
        from android_workflow.review import dispatch as dispatch_review

        missing = {"start": "pr", "shown": "draft_id", "post": "draft_id", "reply": "draft_id", "answer": "answer", "device": "require",
                   "status": "pr", "launch": "pr", "finish": "pr", "measure": "pr"}.get(args.review_action)
        if missing and not getattr(args, missing):
            raise ValueError(f"review {args.review_action} needs --{missing.replace('_', '-')}")
        if args.review_action == "answer" and not args.question:
            raise ValueError("review answer needs --question")
        if args.review_action == "second":
            from android_workflow.panel import SECOND_WORKER_RUN, detach_second, refuse_model, run_second

            worker_run = os.environ.pop(SECOND_WORKER_RUN, None)
            agent_dir = run_dir(target, worker_run)
            if args.refused is not None:
                result = refuse_model(target, agent_dir, args.refused)
            elif args.detach:
                result = detach_second(target, agent_dir)
            else:
                result = run_second(target, agent_dir, worker=worker_run is not None)
            return result, 0 if result.get("status") in {"done", "started", "running", "recorded"} else 1
        return dispatch_review(target, args)
    if args.command == "triage":
        from android_workflow.triage import dispatch as dispatch_triage

        return dispatch_triage(target, args)
    if args.command == "evidence":
        from android_workflow.evidence import dispatch_evidence

        config_path = cache_dir(target) / "project-config.json"
        config = read_json(config_path) if config_path.exists() else None
        result = dispatch_evidence(target, args, config)
        if args.action in {"capture", "ingest"}:
            append_stage_log(run_dir(target), "T7", "completed", "cli", f"evidence {args.action} {args.name}")
        return result, 0
    if args.command == "render":
        from android_workflow.render import dispatch as dispatch_render

        result = dispatch_render(target, args)
        return result, 0 if result.get("status") not in {"invalid", "refused"} else 1
    if args.command == "gradle":
        from android_workflow.host_bridge import gradle

        return gradle(target, args.gh_args)
    if args.command == "perf":
        from android_workflow import perf

        if args.action == "report":
            config_path = cache_dir(target) / "project-config.json"
            device = (read_json(config_path) if config_path.is_file() else {}).get("device") or {}
            return perf.report(run_dir(target), device), 0
        result = perf.stability(target)
        return result, 0 if result.get("status") in {"ok", "skipped"} else 1
    raise ValueError(f"unknown command: {args.command}")


OFFICE_URL_COMMANDS = {"start", "status", "office", "run"}


def refresh_office(target: Path) -> None:
    """Keep the office page in step with the run; a page problem never fails a workflow command.

    While the run is live, a background watcher keeps the page current between commands too.
    """
    from android_workflow.live import ensure_watcher
    from android_workflow.office import render

    try:
        if (target / ".ai" / "workflow").is_dir():
            render(target)
            ensure_watcher(target)
    except Exception:  # noqa: BLE001 - the page is a convenience, never a gate
        pass


def run_command(args: Any) -> dict[str, Any]:
    """`CLI run`: the driver (`driver.py`). Without --serve or --detach it starts the driver in the background
    when none runs, then waits for its first question or its end (`--await`), so a session spends a turn only
    when the developer is needed."""
    from android_workflow import driver

    target = args.target.resolve()
    if args.status:
        return driver.pending(target)
    if args.stop:
        return driver.stop(target)
    if args.tell is not None:
        return driver.tell(target, args.tell)
    if args.answer is not None:
        answered = driver.answer(target, args.answer, args.question)
        if answered["status"] != "answered" and not args.await_event:
            return answered  # nothing was asked: there is no answer to wait on
        return {"answered": answered, **driver.await_event(target, seen=answered.get("id"), limit=args.limit,
                                                             since=args.since)}
    if args.await_event:
        return driver.await_event(target, seen=args.seen, limit=args.limit, since=args.since)
    if not args.serve:
        from android_workflow import pasted_ticket

        ask = pasted_ticket.settle(target, args)
        if ask:
            return ask
    existing = run_dir(target, args.id) if args.id else None
    if existing and (existing / "run-state.json").is_file() and current_ticket_id(target) != existing.name:
        if driver.alive(target):
            raise ValueError("another ticket's driver is active in this checkout: use the requested ticket's worktree "
                             "or stop the current driver before switching tickets")
        set_current(target, existing.name, development_run_id(existing))
    if not args.serve:
        if not existing or (existing / "run-state.json").is_file():
            args.host = args.host or driver.resumed_host(target)
        if driver.mode(target, args.host) == "llm":
            answer = {"status": "llm", **driver.session_loop(target)}
            if args.description_file:
                answer.update({"id": args.id, "title": args.title, "description_file": str(args.description_file),
                               "then": "execute.md from step 1 with this id and title; `CLI start` also gets "
                                       "--description-file with this file"})
            return answer
    if args.id and not args.serve:
        has_run = (workflow_root(target) / ticket_slug(args.id) / "run-state.json").is_file()
    else:
        has_run = True
    if args.serve:
        driver.require_host(target, args.host, serve=True)
        if agent_host() == "copilot":  # a driver asked for in a Copilot chat: its steps are its own host's, not the chat's
            os.environ[HOST_ENV] = driver.host_for(target, args.host).name
        if args.id and not (workflow_root(target) / ticket_slug(args.id) / "run-state.json").is_file():
            pointer = workflow_root(target) / f"driver-{ticket_slug(args.id)}.json"
            try:
                target = driver.prestart(target, args.id, args.title, worktree=args.worktree, level=args.level,
                                         no_device=args.no_device, autonomy=args.autonomy, kind=args.ticket_type,
                                         reproduction=args.reproduction, description_file=args.description_file,
                                         host=driver.host_for(target, args.host), owner=args.owner)
            except driver.Stop as stop:
                write_json(pointer, {"ended": stop.status, "why": stop.why})
                from android_workflow.live_feed import Feed

                Feed(ticket_slug(args.id), main=driver.main_of(args.target.resolve())).emit("finish", f"{stop.status}: {stop.why}")
                return {"status": stop.status, "why": stop.why}
            write_json(pointer, {"target": str(target)})
        running = driver.alive(target)
        if running:
            return {"status": "running", "pid": running, "why": "a driver already drives this run"}
        return driver.Driver(target, host=driver.host_for(target, args.host), no_device=args.no_device,
                             no_watch=args.no_watch, no_commit=args.no_commit, no_push=args.no_push,
                             no_pr=args.no_pr, owner=args.owner,
                             asked=not args.by_default).drive()
    running = driver.alive(target) if has_run else None
    if not running:
        driver.require_host(target, args.host)
        argv = ["run", "--target", str(target), "--serve"]
        if not driver.asked_for(target, args.host):
            argv.append("--by-default")
        for flag, value in (("--id", args.id), ("--title", args.title), ("--description-file", args.description_file),
                            ("--type", args.ticket_type), ("--reproduction", args.reproduction),
                            ("--level", args.level), ("--autonomy", args.autonomy), ("--host", args.host)):
            if value:
                argv += [flag, str(value)]
        argv += [flag for flag, on in (("--worktree", args.worktree), ("--no-device", args.no_device),
                                       ("--no-watch", args.no_watch), ("--no-commit", args.no_commit),
                                       ("--no-push", args.no_push), ("--no-pr", args.no_pr)) if on]
        owner = None if args.detach else driver.session_owner()
        if owner:  # closing the developer's session (or quitting it) cancels the run
            argv += ["--owner", str(owner)]
        if not has_run:
            workflow_root(target).mkdir(parents=True, exist_ok=True)
            log = workflow_root(target) / f"driver-{ticket_slug(args.id)}.log"
            with log.open("a", encoding="utf-8") as stream:
                pid = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parents[3] / "bin" / "android-workflow"),
                                        *argv], stdout=stream, stderr=stream, stdin=subprocess.DEVNULL,
                                       start_new_session=True, cwd=str(target)).pid
        else:
            pid = driver.detach(target, argv)
        started = {"status": "started", "pid": pid}
    else:
        started = {"status": "running", "pid": running}
    again: dict[str, Any] = {}
    if args.description_file:
        # The pasted file now carries the ticket's id in its name: a start that ended early needs both to go again.
        started.update({"id": args.id, "description_file": str(args.description_file)})
        again = {"then": "once that is solved, run the same command with this `--id` and this `--description-file`, "
                         "without --no-id"}
    if args.detach:
        return started
    if not has_run:
        # Workspace, Setup and the ticket come first; a worktree changes TARGET, which the driver writes down.
        pointer = workflow_root(target) / f"driver-{ticket_slug(args.id)}.json"
        while True:
            found = read_json(pointer) if pointer.is_file() else {}
            if found.get("ended"):
                pointer.unlink(missing_ok=True)
                return {**started, "event": "ended", "ended": found["ended"], "why": found.get("why"), **again}
            if found.get("target"):
                pointer.unlink(missing_ok=True)
                target = Path(found["target"])
                started["target"] = str(target)
                break
            if not driver._pid_alive(started["pid"]):
                return {**started, **again, "event": "stopped", "why": "the driver ended before the run started: see "
                                                              + str(workflow_root(target) / f"driver-{ticket_slug(args.id)}.log")}
            time.sleep(3)
    if not has_run:
        # The run exists now: wake the session once, so the developer gets the office link right away.
        return {**started, "event": "started", "since": 0,
                "watch": f"python3 ~/.ai/bin/android-workflow watch --target {shlex.quote(str(target))}"}
    return {**started, **driver.await_event(target, seen=args.seen, pid=started.get("pid"), limit=args.limit,
                                            since=args.since)}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "watch":  # a drawing for the developer's terminal, not JSON for an agent
        from android_workflow import live_feed

        return live_feed.watch(args.id, args.target.resolve() if args.target else None, once=args.once)
    from android_workflow import device_jobs, host_bridge, toolenv

    try:
        host_bridge.check(args)
        served = host_bridge.forward(args, sys.argv[1:] if argv is None else argv)
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if served is not None:  # a sandboxed agent's command: the host ran it and its output is printed
        return served
    toolenv.prepare(args.target.resolve() if getattr(args, "target", None) else None)
    try:
        result, code = device_jobs.run(args, sys.argv[1:] if argv is None else argv) or _dispatch(args)
        if args.target and args.command != "codex-agent":
            refresh_office(args.target.resolve())
        banner = None
        if (args.command in OFFICE_URL_COMMANDS or (args.command == "triage" and args.triage_action == "start")) \
                and isinstance(result, dict):
            from android_workflow.hub import office_banner, office_message, office_url

            target = args.target.resolve() if args.target else None
            # A `file://` link, opened at this run: the host pastes `office_message` as is, and one
            # (Cmd+)click opens the office.
            url = office_url(target)
            result = {**result, "office_url": url, "office_message": office_message(url)}
            banner = office_banner(url, current_ticket_id(target) if target else None)
        print(json.dumps(role_view(result), indent=2, ensure_ascii=False))
        # Only for a person at a terminal: an agent reads `office_message` from the JSON, and the banner on
        # its `2>&1` broke `json.load` of every piped `status`/`gate` (ANDROID_WORKFLOW_BANNER=1 forces it).
        if banner and (sys.stderr.isatty() or os.environ.get("ANDROID_WORKFLOW_BANNER") == "1"):
            sys.stdout.flush()
            # On stderr: the JSON stays parseable, and the link is the last thing the command prints.
            print(banner, file=sys.stderr)
        return code
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

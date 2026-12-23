"""Performance checks of a performance ticket: Compose recompositions at runtime and stability at compile time.

A run at performance level 0 (any @Composable change) runs stability and one traced run per replay flow;
level 1 or more adds the repeated runs, frames, memory and cold start (`perf_level.py`).
Nothing is added to the app: no dependency, no build file edit.

**Recompositions (runtime).** While a replay flow runs, `atrace` on the device records the app's own
trace sections (`-a <application id>`; a debug build is debuggable, so they are on). Compose writes
`Compose:recompose`, `Compose:applyChanges`, `Recomposer:recompose` and the like as begin/end marks;
pairing them per thread gives how many recomposition passes the flow caused and how long each phase
took. The flow runs alone (never in the batched call), on the base build and on the new one, so the
two compare. These are passes per frame, not counts per composable: that needs
`compose-runtime-tracing` in the app, which the workflow never adds.

**Stability (compile time).** `CLI perf stability` compiles the changed modules that apply the Compose
compiler plugin, with its reports on through a Gradle init script (`compose-reports.gradle`, outside the
project), on the PR and on the base commit (the shared base checkout, under the same lock and build slot
as the base build), and diffs them: a class that became unstable, a composable that stopped being
skippable or restartable, a parameter that became unstable, and the module metrics. With strong skipping
(the default since Kotlin 2.0) an unstable parameter no longer stops a skip, but a new instance on each
composition still recomposes the child: the report says which mode the module compiles in.
"""

from __future__ import annotations

import gzip
import json
import re
import shlex
import shutil
import subprocess
import time
import zlib
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

STABILITY_FILE = "compose-stability.json"
INIT_SCRIPT = Path(__file__).with_name("compose-reports.gradle")
TRACE_FILE = "compose-trace.txt.gz"
COMPOSE_FILE = "compose.json"
TRACE_BUFFER_KB = 32768
COMPOSE_SECTION = re.compile(r"^(Compose|Recomposer):")
# `<task>-<tid> (<tgid>) [cpu] flags ts: tracing_mark_write: B|<pid>|<name>` or `… E|<pid>` / `… E`.
MARK = re.compile(r"-(\d+)\s+(?:\(\s*[\d-]+\)\s+)?\[\d+\]\s+\S+\s+([\d.]+):\s+tracing_mark_write:\s+([BE])(?:\|\d+\|(.*))?")


# --- recompositions at runtime ---------------------------------------------------------------------


class ComposeTrace:
    """`atrace` of the app's trace sections around one flow; `stop` writes the trace and its numbers."""

    def __init__(self, serial: str, application_id: str, adb: str | None = None) -> None:
        self.serial = serial
        self.app = application_id
        self.adb = adb or _adb()
        self.started = False

    def _shell(self, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([self.adb, "-s", self.serial, "shell", *args], capture_output=True, timeout=timeout,
                              check=False)

    def start(self) -> bool:
        try:
            self._shell("atrace", "--async_stop")  # a trace another command left running would refuse ours
            result = self._shell("atrace", "--async_start", "-b", str(TRACE_BUFFER_KB), "-a", self.app,
                                 "view", "gfx", "am")
        except (OSError, subprocess.SubprocessError):
            return False
        self.started = result.returncode == 0
        return self.started

    def stop(self, folder: Path) -> dict[str, Any] | None:
        if not self.started:
            return None
        self.started = False
        try:
            raw = self._shell("atrace", "--async_stop", "-z", timeout=120).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        text = decode_trace(raw)
        if not text:
            return None
        folder.mkdir(parents=True, exist_ok=True)
        with gzip.open(folder / TRACE_FILE, "wt", encoding="utf-8") as handle:
            handle.write(text)
        stats = compose_stats(text)
        (folder / COMPOSE_FILE).write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")
        return stats


def _adb() -> str:
    from android_workflow.replay import _adb as adb

    return adb()


def decode_trace(raw: bytes) -> str:
    """`atrace -z` output: a `TRACE:` header, then the zlib-compressed text (or the text itself)."""
    index = raw.find(b"TRACE:")
    body = raw[index + len(b"TRACE:"):].lstrip(b"\r\n") if index >= 0 else raw
    try:
        return zlib.decompress(body).decode("utf-8", "replace")
    except zlib.error:
        return body.decode("utf-8", "replace")


def compose_stats(text: str) -> dict[str, Any]:
    """Compose's trace sections, paired begin/end per thread: count and milliseconds per section, and the
    headline numbers (recomposition passes, composition and apply time)."""
    stacks: dict[str, list[tuple[str, float]]] = defaultdict(list)
    count: Counter[str] = Counter()
    total: Counter[str] = Counter()
    for line in text.splitlines():
        found = MARK.search(line)
        if not found:
            continue
        tid, stamp, kind, name = found.group(1), float(found.group(2)), found.group(3), found.group(4)
        if kind == "B":
            stacks[tid].append(((name or "").strip(), stamp))
        elif stacks[tid]:
            section, began = stacks[tid].pop()
            if COMPOSE_SECTION.match(section):
                count[section] += 1
                total[section] += stamp - began
    sections = {name: {"count": count[name], "ms": round(total[name] * 1000, 1)} for name in sorted(count)}
    return {
        "recompositions": count.get("Compose:recompose", 0),
        "recompose_ms": round(total.get("Compose:recompose", 0.0) * 1000, 1),
        "apply_ms": round(total.get("Compose:applyChanges", 0.0) * 1000, 1),
        "recomposer_passes": count.get("Recomposer:recompose", 0),
        "sections": sections,
        "per_composable": False,  # Compose writes per-composable sections only with compose-runtime-tracing
    }


def read_compose(folder: Path) -> dict[str, Any] | None:
    path = folder / COMPOSE_FILE
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except ValueError:
        return None


def compare(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any] | None:
    """Base vs new build for one flow: each headline number and its change in percent."""
    if not before or not after:
        return None
    out: dict[str, Any] = {}
    for key in ("recompositions", "recompose_ms", "apply_ms", "recomposer_passes"):
        a, b = before.get(key), after.get(key)
        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
            continue
        out[key] = {"before": a, "after": b,
                    "change_percent": round((b - a) * 100.0 / a, 1) if a else (0.0 if b == a else None)}
    return out or None


# --- stability at compile time ---------------------------------------------------------------------

CLASS_HEAD = re.compile(r"^(stable|unstable|runtime)\s+class\s+(\S+)\s*\{", re.M)
FUN_HEAD = re.compile(r"^((?:[a-z]+\s+)*)(?:scheme\(\"[^\"]*\"\)\s+)?fun\s+([\w.$`]+?)\(\s*$", re.M)
PARAM = re.compile(r"^\s+(?:(stable|unstable|runtime|static|@static|<unused>)\s+)?([\w`]+):\s*(.+?)\s*$")


def parse_classes(text: str) -> dict[str, str]:
    return {name: stability for stability, name in CLASS_HEAD.findall(text)}


def parse_composables(text: str) -> dict[str, dict[str, Any]]:
    """`{fqn: {restartable, skippable, readonly, params: {name: stability}}}` from `*-composables.txt`."""
    found: dict[str, dict[str, Any]] = {}
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        head = FUN_HEAD.match(lines[index])
        if not head:
            index += 1
            continue
        flags = set(head.group(1).split())
        params: dict[str, str] = {}
        index += 1
        while index < len(lines) and lines[index].strip() != ")":
            param = PARAM.match(lines[index])
            if param:
                params[param.group(2)] = param.group(1) or "stable"
            index += 1
        found[head.group(2)] = {"restartable": "restartable" in flags, "skippable": "skippable" in flags,
                                "readonly": "readonly" in flags, "params": params}
        index += 1
    return found


def read_reports(folder: Path) -> dict[str, dict[str, Any]]:
    """`{module dir: {classes, composables, metrics}}` from a reports folder the init script wrote."""
    modules: dict[str, dict[str, Any]] = {}
    for module in sorted(path for path in folder.iterdir() if path.is_dir()) if folder.is_dir() else []:
        entry: dict[str, Any] = {"classes": {}, "composables": {}, "metrics": {}}
        for path in module.rglob("*-classes.txt"):
            entry["classes"].update(parse_classes(path.read_text(encoding="utf-8", errors="replace")))
        for path in module.rglob("*-composables.txt"):
            entry["composables"].update(parse_composables(path.read_text(encoding="utf-8", errors="replace")))
        for path in module.rglob("*-module.json"):
            try:
                entry["metrics"] = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                pass
        modules[module.name] = entry
    return modules


METRIC_KEYS = ("skippableComposables", "restartableComposables", "totalComposables", "knownUnstableArguments",
               "inferredUnstableClasses", "memoizedLambdas", "totalLambdas")


def diff_reports(base: dict[str, dict[str, Any]], head: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """What the PR made worse, per module: classes that became unstable, composables that stopped being
    skippable or restartable (or arrived that way), parameters that became unstable, and metric changes."""
    changes: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    strong = False
    for module, now in sorted(head.items()):
        before = base.get(module) or {"classes": {}, "composables": {}, "metrics": {}}
        strong = strong or bool(((now.get("metrics") or {}).get("featureFlags") or {}).get("StrongSkipping"))
        for name, stability in sorted(now["classes"].items()):
            old = before["classes"].get(name)
            if stability == "unstable" and old != "unstable":
                changes.append({"kind": "class_unstable" if old else "new_unstable_class", "module": module,
                                "name": name, "before": old, "after": stability})
        for name, fun in sorted(now["composables"].items()):
            old = before["composables"].get(name)
            if fun["restartable"] and not fun["skippable"] and not fun["readonly"] and (old is None or old["skippable"]):
                changes.append({"kind": "not_skippable" if old else "new_not_skippable", "module": module, "name": name})
            if old and old["restartable"] and not fun["restartable"] and not fun["readonly"]:
                changes.append({"kind": "not_restartable", "module": module, "name": name})
            for param, stability in sorted(fun["params"].items()):
                was = (old or {}).get("params", {}).get(param)
                if stability == "unstable" and was != "unstable":
                    changes.append({"kind": "param_unstable", "module": module, "name": name, "param": param,
                                    "before": was, "after": stability})
        delta = {}
        for key in METRIC_KEYS:
            a, b = (before.get("metrics") or {}).get(key), (now.get("metrics") or {}).get(key)
            if isinstance(a, int) and isinstance(b, int) and a != b:
                delta[key] = {"before": a, "after": b}
        if delta:
            metrics[module] = delta
    return {"changes": changes, "metrics": metrics, "strong_skipping": strong}


def locate(target: Path, changes: list[dict[str, Any]], files: Iterable[str]) -> None:
    """Add `file:line` to each change whose class or composable is declared in a changed file."""
    texts = {}
    for name in files:
        if name.endswith(".kt") and (target / name).is_file():
            texts[name] = (target / name).read_text(encoding="utf-8", errors="replace").splitlines()
    for change in changes:
        short = str(change["name"]).rsplit(".", 1)[-1].strip("`")
        pattern = re.compile(rf"\b(class|object|interface)\s+{re.escape(short)}\b" if "class" in change["kind"]
                             else rf"\bfun\s+(?:<[^>]*>\s*)?{re.escape(short)}\s*\(")
        for name, lines in texts.items():
            hit = next((number for number, line in enumerate(lines, 1) if pattern.search(line)), None)
            if hit:
                change["location"] = f"{name}:{hit}"
                break


def changed_modules(target: Path, base_sha: str) -> tuple[list[str], list[str]]:
    """(Gradle module paths, changed files) of the change: a file's module is the folder before `/src/`."""
    from android_workflow.cli import fingerprint_paths

    diffed = subprocess.run(["git", "-C", str(target), "diff", "--name-only", base_sha], capture_output=True,
                            text=True, check=False).stdout.split()
    files = sorted(set(diffed) | set(fingerprint_paths(target)))
    modules = []
    for name in files:
        if Path(name).is_absolute():  # the recorded files may be absolute; a Gradle path is relative to the root
            try:
                name = Path(name).resolve().relative_to(target.resolve()).as_posix()
            except ValueError:
                continue
        if not name.endswith(".kt") or "/src/" not in name:
            continue
        root = name.split("/src/", 1)[0]
        if any((target / root / build).is_file() for build in ("build.gradle.kts", "build.gradle")):
            module = ":" + root.replace("/", ":")
            if module not in modules:
                modules.append(module)
    from android_workflow.cli import detect_android_test_modules

    tests = detect_android_test_modules(target, modules)  # Macrobenchmark / Baseline Profile: no app composables
    return [module for module in modules if module not in tests], files


def _variant(config: dict[str, Any]) -> str:
    """The build variant the project installs (`installDevDebug` → `DevDebug`), else `Debug`."""
    command = str((config.get("commands") or {}).get("install") or (config.get("commands") or {}).get("build") or "")
    found = re.search(r"(?:install|assemble)([A-Z]\w*)", command)
    return found.group(1) if found else "Debug"


MISSING_TASK = re.compile(r"Task '([^']+)' not found in project '([^']+)'")


def compile_reports(root: Path, modules: list[str], variant: str, out: Path, timeout: int = 1800,
                    log: Path | None = None) -> tuple[bool, str]:
    """Compile `modules` in `root` with the Compose reports on (`out`); a module without the variant's
    task falls back to `compileDebugKotlin`. Returns (passed, last lines of the log)."""
    from android_workflow import gradle_cache

    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    tasks = {module: f"{module}:compile{variant}Kotlin" for module in modules}
    text = ""
    for _ in range(len(modules) + 1):
        args = ["./gradlew", "--console=plain", "--init-script", str(INIT_SCRIPT), f"-Daw.composeReports={out}"]
        for task in tasks.values():
            args += [task, "--rerun"]
        parts, env = gradle_cache.wrap(args, root)
        try:
            run = subprocess.run(parts, cwd=root, env=env, capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return False, f"timed out after {timeout}s"
        text = run.stdout + run.stderr
        if log:
            log.write_text(f"$ {shlex.join(args)}  (in {root})\n{text}", encoding="utf-8")
        if run.returncode == 0:
            return True, text[-600:]
        missing = MISSING_TASK.search(text)
        module = next((m for m, task in tasks.items() if missing and task.endswith(missing.group(1))), None)
        if not missing or module is None or tasks[module].endswith(":compileDebugKotlin"):
            return False, text[-1500:]
        tasks[module] = f"{module}:compileDebugKotlin"
    return False, text[-1500:]


def _changes_composables(target: Path) -> bool:
    """A changed Kotlin file has (or had, in a removed line) `@Composable` code: the rule of level 0."""
    from android_workflow.live import live_changes
    from android_workflow.perf_level import COMPOSABLE, diff_text

    changes = [item for item in live_changes(target) if str(item["path"]).endswith(".kt")
               and not re.search(r"/src/\w*[tT]est\w*/", str(item["path"]))]
    if COMPOSABLE.search(diff_text(target, changes)):
        return True
    return any(COMPOSABLE.search((target / item["path"]).read_text(encoding="utf-8", errors="replace"))
               for item in changes if (target / item["path"]).is_file())


def stability(target: Path) -> dict[str, Any]:
    """Compose stability of the change vs its base: RUN/compose-stability.json."""
    from android_workflow import base as base_build
    from android_workflow.cli import read_json
    from android_workflow.locks import PRIORITY_REPORTS, build_slot, exclusive
    from android_workflow.paths import cache_dir, run_dir

    agent_dir = run_dir(target)
    from android_workflow.flows import _compose_checks

    if (read_json(agent_dir / "ticket-spec.json") if (agent_dir / "ticket-spec.json").is_file() else {}
            ).get("mode") == "review":
        # The spec of a PR review carries no level, so the diff decides.
        if not _compose_checks(agent_dir) and not _changes_composables(target):
            return {"status": "skipped", "reason": "no file this PR changes has @Composable code"}
    elif not _compose_checks(agent_dir):
        return {"status": "skipped", "reason": "no performance level: the change touches no @Composable code "
                                               "(ticket-spec.json → perf)"}
    config_path = cache_dir(target) / "project-config.json"
    config = read_json(config_path) if config_path.is_file() else {}
    repo = base_build.repository(target)
    sha = base_build.base_commit(target)
    if not repo or not sha:
        return _save(agent_dir, {"status": "skipped", "reason": "not a git repository with a base commit"})
    modules, files = changed_modules(target, sha)
    if not modules:
        return _save(agent_dir, {"status": "skipped", "reason": "no Kotlin source changed in a Gradle module"})
    variant = _variant(config)
    work = agent_dir / "perf"
    started = time.time()
    with build_slot("compose reports (PR)", config, priority=PRIORITY_REPORTS, owner=target):
        ok, tail = compile_reports(target, modules, variant, work / "reports-head", log=work / "head.log")
    if not ok:
        return _save(agent_dir, {"status": "failed", "phase": "head", "modules": modules, "reason": tail[-800:],
                                 "log": str(work / "head.log")})
    head = read_reports(work / "reports-head")
    if not head:
        return _save(agent_dir, {"status": "skipped", "modules": modules,
                                 "reason": "no changed module applies the Compose compiler plugin"})
    with exclusive(base_build.home(repo["id"]) / "build.lock"):
        try:
            path, _ = base_build.prepare_checkout(target, repo, sha)
        except RuntimeError as error:
            return _save(agent_dir, {"status": "failed", "phase": "base", "reason": str(error)})
        present = [module for module in modules if (path / module.strip(":").replace(":", "/")).is_dir()]
        with build_slot("compose reports (base)", config, priority=PRIORITY_REPORTS, owner=target):
            ok, tail = compile_reports(path, present, variant, work / "reports-base", log=work / "base.log") \
                if present else (True, "")
    if not ok:
        return _save(agent_dir, {"status": "failed", "phase": "base", "modules": present, "reason": tail[-800:],
                                 "log": str(work / "base.log")})
    result = diff_reports(read_reports(work / "reports-base"), head)
    locate(target, result["changes"], files)
    return _save(agent_dir, {"status": "ok", "base": sha, "modules": sorted(head), "variant": variant,
                             "seconds": round(time.time() - started, 1), **result,
                             "read": "each change is a candidate finding; with strong_skipping an unstable "
                                     "parameter matters when a new instance reaches it on every composition"})


def _save(agent_dir: Path, value: dict[str, Any]) -> dict[str, Any]:
    (agent_dir / STABILITY_FILE).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    return {**value, "file": str(agent_dir / STABILITY_FILE)}


# --- frames, launches, memory and repeated runs ----------------------------------------------------

ASYNC = re.compile(r"\s([\d.]+):\s+tracing_mark_write:\s+([SF])\|\d+\|(launching: [^|]+)\|(\d+)")
FRAME_BUDGET_MS = 1000.0 / 60


def launches(text: str) -> list[dict[str, Any]]:
    """Each activity launch the system traced (`launching: <package>` async slice): how long it took."""
    opened: dict[tuple[str, str], float] = {}
    found = []
    for match in ASYNC.finditer(text):
        stamp, kind, name, cookie = float(match.group(1)), match.group(2), match.group(3), match.group(4)
        if kind == "S":
            opened[(name, cookie)] = stamp
        elif (name, cookie) in opened:
            found.append({"name": name.split(": ", 1)[1], "ms": round((stamp - opened.pop((name, cookie))) * 1000, 1)})
    return found


def sections(text: str) -> list[tuple[str, str, float, float]]:
    """Every completed begin/end section as (thread, name, start, end), paired per thread."""
    stacks: dict[str, list[tuple[str, float]]] = defaultdict(list)
    done = []
    for line in text.splitlines():
        found = MARK.search(line)
        if not found:
            continue
        tid, stamp, kind, name = found.group(1), float(found.group(2)), found.group(3), found.group(4)
        if kind == "B":
            stacks[tid].append(((name or "").strip(), stamp))
        elif stacks[tid]:
            section, began = stacks[tid].pop()
            done.append((tid, section, began, stamp))
    return sorted(done, key=lambda item: item[2])


def screen_opens(text: str) -> list[float]:
    """Each Activity the app opened, in ms: from `activityStart` to the end of the first frame its main thread
    drew after `activityResume` (create to first frame, app side; the tap and the system's part are left out)."""
    done = sections(text)
    opened = []
    for tid, name, began, _ in done:
        if name != "activityStart":
            continue
        resume = next((item for item in done if item[0] == tid and item[1] == "activityResume" and item[2] >= began), None)
        frame = next((item for item in done if item[0] == tid and item[1] == "Choreographer#doFrame"
                      and resume and item[2] >= resume[2]), None)
        if frame:
            opened.append(round((frame[3] - began) * 1000, 1))
    return opened


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))], 1)


def framestats(text: str) -> dict[str, Any] | None:
    """`dumpsys gfxinfo <pkg> framestats`: every normal frame (Flags 0) of every window, with its total time
    (intended vsync to completed), the UI thread's share (input to sync queued) and the RenderThread's
    (sync start to completed). Returns frames, janky (past the frame's deadline on API 31+, else over one 60 Hz
    frame), p50/p90/p99 and medians."""
    totals: list[float] = []
    late: list[bool] = []
    ui: list[float] = []
    render: list[float] = []
    header: list[str] | None = None
    for line in text.splitlines():
        line = line.strip().rstrip(",")
        if line.startswith("Flags,"):
            header = line.split(",")
            continue
        if header is None or not line or not line[0].isdigit():
            continue
        values = line.split(",")
        if len(values) < len(header):
            continue
        row = dict(zip(header, values))
        try:
            if int(row["Flags"]) != 0:
                continue
            ns = {key: int(row[key]) for key in ("IntendedVsync", "HandleInputStart", "SyncQueued", "SyncStart",
                                                   "FrameCompleted")}
        except (KeyError, ValueError):
            continue
        total = (ns["FrameCompleted"] - ns["IntendedVsync"]) / 1e6
        if total <= 0 or total > 10_000:
            continue
        totals.append(total)
        # API 31+ gives each frame its deadline (two vsyncs in a pipelined renderer): late past it, as
        # gfxinfo's own "Janky frames" counts; an older format: over one 60 Hz frame.
        deadline = int(row["FrameDeadline"]) if str(row.get("FrameDeadline", "")).isdigit() else 0
        late.append(ns["FrameCompleted"] > deadline if deadline > ns["IntendedVsync"] else total > FRAME_BUDGET_MS)
        ui.append(max(ns["SyncQueued"] - ns["HandleInputStart"], 0) / 1e6)
        render.append(max(ns["FrameCompleted"] - ns["SyncStart"], 0) / 1e6)
    if not totals:
        return None
    return {"frames": len(totals), "janky": sum(late), "janky_percent": round(100.0 * sum(late) / len(totals), 1),
            "p50_ms": _percentile(totals, 0.5), "p90_ms": _percentile(totals, 0.9), "p99_ms": _percentile(totals, 0.99),
            "ui_thread_ms": _percentile(ui, 0.5), "render_thread_ms": _percentile(render, 0.5)}


MEMORY = (re.compile(r"TOTAL PSS:\s+(\d+)"), re.compile(r"^\s+TOTAL:\s+(\d+)", re.M),
          re.compile(r"^\s+TOTAL\s+(\d+)", re.M))


def memory_pss_kb(text: str) -> int | None:
    """The app's total PSS in KB from `dumpsys meminfo <pkg>` (the summary line of any Android version)."""
    for pattern in MEMORY:
        found = pattern.search(text)
        if found:
            return int(found.group(1))
    return None


def run_metrics(compose: dict[str, Any] | None, trace_text: str | None, frames_text: str | None,
                memory_text: str | None) -> dict[str, float]:
    """One measured run as flat numbers (the keys `aggregate` takes medians of)."""
    out: dict[str, float] = {}
    for key in ("recompositions", "recompose_ms", "apply_ms", "recomposer_passes"):
        if compose and isinstance(compose.get(key), (int, float)):
            out[key] = compose[key]
    # The first screen is the flow's own `launchApp`: warm or cold as Maestro left the process, so it says
    # nothing about the change (`cold_starts` measures a controlled cold start). Later ones are the screens
    # the flow opened by navigation: the time to open the ticket's screen.
    opened = screen_opens(trace_text or "")[1:]
    if opened:
        out["screen_open_ms"] = round(sum(opened), 1)
        out["screens_opened"] = len(opened)
    frames = framestats(frames_text or "")
    for key, value in (frames or {}).items():
        out[f"frame_{key}"] = value
    pss = memory_pss_kb(memory_text or "")
    if pss is not None:
        out["memory_pss_kb"] = pss
    return out


def aggregate(runs: list[dict[str, float]]) -> dict[str, dict[str, float]]:
    """Median, min and max of each metric over the runs that measured it."""
    keys = sorted({key for run in runs for key in run})
    out = {}
    for key in keys:
        values = [run[key] for run in runs if isinstance(run.get(key), (int, float))]
        if values:
            ordered = sorted(values)
            middle = len(ordered) // 2
            median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
            out[key] = {"median": round(median, 1), "min": round(ordered[0], 1), "max": round(ordered[-1], 1),
                        "runs": len(values)}
    return out


def compare_medians(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any] | None:
    """Base vs new build per metric, on the medians (`aggregate` shape) or on single numbers."""
    if not before or not after:
        return None
    out = {}
    for key in sorted(set(before) & set(after)):
        a = before[key]["median"] if isinstance(before[key], dict) else before[key]
        b = after[key]["median"] if isinstance(after[key], dict) else after[key]
        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
            continue
        out[key] = {"before": a, "after": b,
                    "change_percent": round((b - a) * 100.0 / a, 1) if a else (0.0 if a == b else None)}
        if isinstance(before[key], dict) and isinstance(after[key], dict):
            out[key]["before_range"] = [before[key].get("min"), before[key].get("max")]
            out[key]["after_range"] = [after[key].get("min"), after[key].get("max")]
    return out or None


def launcher_activity(serial: str, app: str, adb: str | None = None) -> str | None:
    """The app's launcher component (`pkg/class`), as the package manager resolves it."""
    try:
        out = subprocess.run([adb or _adb(), "-s", serial, "shell", "cmd", "package", "resolve-activity", "--brief",
                              "-c", "android.intent.category.LAUNCHER", app], capture_output=True, text=True,
                             timeout=30, check=False).stdout.strip().splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    return out[-1].strip() if out and "/" in out[-1] else None


TOTAL_TIME = re.compile(r"TotalTime:\s+(\d+)")


def cold_starts(serial: str, app: str, runs: int, adb: str | None = None) -> dict[str, Any] | None:
    """`am start -W -S` of the launcher activity `runs` times: the median cold start (TotalTime, ms)."""
    adb = adb or _adb()
    component = launcher_activity(serial, app, adb)
    if not component:
        return None
    times = []
    for _ in range(runs):
        try:
            out = subprocess.run([adb, "-s", serial, "shell", "am", "start", "-W", "-S", "-n", component],
                                 capture_output=True, text=True, timeout=60, check=False).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        found = TOTAL_TIME.search(out)
        if found:
            times.append({"cold_start_ms": float(found.group(1))})
        subprocess.run([adb, "-s", serial, "shell", "input", "keyevent", "KEYCODE_HOME"], capture_output=True,
                       timeout=15, check=False)
    return {"component": component, **aggregate(times)} if times else None


def device_kind(serial: str) -> str:
    return "emulator" if serial.startswith("emulator-") else "physical"


# --- software or GPU rendering --------------------------------------------------------------------
# An emulator draws either on the host's GPU or in software (SwiftShader, on the host or in the guest).
# Frame times in software say nothing about the app: the same flow gave 23.8% janky frames on one run and
# 0% on the next. The signals, most direct first:
# * SurfaceFlinger's `GLES:` line names the GL renderer the guest draws with ("... Translator (Apple
#   GPU)" or "(ANGLE (... Vulkan ...))" on a GPU, "... (Google SwiftShader)" in software);
# * getprop: `ro.hardware.egl=swiftshader` (the guest renders itself), `ro.kernel.qemu.gles` /
#   `qemu.gles` / `ro.boot.qemu.gles` = 0 (no GL pipe to the host);
# * the AVD's config.ini: `hw.gpu.enabled=no`, or `hw.gpu.mode` swiftshader*/guest (`auto` and `host`
#   leave it to the host: `auto` picks the host GPU when it can).
# `ro.hardware.egl=emulation` and `debug.hwui.renderer=skiagl` only say the guest forwards GL to the host,
# never which renderer the host uses. A device that is no emulator draws on its own GPU.
SOFTWARE_GL = re.compile(r"swiftshader|llvmpipe|softpipe|lavapipe|software render", re.I)
SOFTWARE_GPU_MODES = frozenset({"swiftshader_indirect", "swiftshader", "swangle_indirect", "swangle", "guest", "off"})
PROP = re.compile(r"^\[([^\]]+)\]:\s*\[(.*)\]\s*$")


def parse_props(text: str) -> dict[str, str]:
    """`adb shell getprop` (`[key]: [value]` lines) as key → value."""
    return {found.group(1): found.group(2) for line in text.splitlines() if (found := PROP.match(line.strip()))}


def gles_line(surfaceflinger: str) -> str:
    """The `GLES:` line of `dumpsys SurfaceFlinger` (vendor, renderer, version), or ''."""
    return next((line.strip() for line in surfaceflinger.splitlines() if line.strip().startswith("GLES:")), "")


def renderer_from(props: dict[str, str], gles: str = "", avd_config: dict[str, str] | None = None,
                  gpu_flag: str | None = None) -> dict[str, Any]:
    """`{"renderer": "gpu" | "software" | "unknown", "why": ...}` from what the device says (getprop and the
    SurfaceFlinger `GLES:` line), else the emulator's `-gpu` flag and the AVD's config.ini."""
    if gles:
        if SOFTWARE_GL.search(gles):
            return {"renderer": "software", "why": f"SurfaceFlinger {gles[:160]}"}
        return {"renderer": "gpu", "why": f"SurfaceFlinger {gles[:160]}"}
    if props.get("ro.hardware.egl", "").lower().startswith("swiftshader"):
        return {"renderer": "software", "why": f"ro.hardware.egl={props['ro.hardware.egl']}"}
    for key in ("ro.kernel.qemu.gles", "qemu.gles", "ro.boot.qemu.gles"):
        if props.get(key) == "0":
            return {"renderer": "software", "why": f"{key}=0 (no GL pipe to the host)"}
    if gpu_flag:
        mode = gpu_flag.lower()
        return {"renderer": "software" if mode in SOFTWARE_GPU_MODES else "gpu" if mode in {"host", "angle_indirect"}
                else "unknown", "why": f"emulator -gpu {gpu_flag}"}
    config = avd_config or {}
    if config.get("hw.gpu.enabled", "").lower() in {"no", "false"}:
        return {"renderer": "software", "why": "config.ini hw.gpu.enabled=no"}
    mode = config.get("hw.gpu.mode", "").lower()
    if mode in SOFTWARE_GPU_MODES:
        return {"renderer": "software", "why": f"config.ini hw.gpu.mode={mode}"}
    if mode == "host":
        return {"renderer": "gpu", "why": "config.ini hw.gpu.mode=host"}
    if props and "1" not in (props.get("ro.kernel.qemu"), props.get("ro.boot.qemu")):
        return {"renderer": "gpu", "why": "a physical device"}
    return {"renderer": "unknown", "why": f"config.ini hw.gpu.mode={mode}" if mode else "nothing says"}


def device_renderer(serial: str, adb: str | None = None) -> dict[str, Any]:
    """What `serial` renders with and its API level, read from the device (getprop and the SurfaceFlinger
    `GLES:` line; for an emulator, its AVD's config.ini when the device says nothing). Read-only."""
    adb = adb or _adb()

    def shell(*args: str) -> str:
        try:
            return subprocess.run([adb, "-s", serial, *args], capture_output=True, text=True, timeout=30,
                                  check=False).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    props = parse_props(shell("shell", "getprop"))
    gles = gles_line(shell("shell", "dumpsys", "SurfaceFlinger"))
    config: dict[str, str] = {}
    avd = props.get("ro.boot.qemu.avd_name") or props.get("ro.kernel.qemu.avd_name")
    if not gles and avd:
        from android_workflow.emulator import _avd_config

        config = _avd_config(avd)
    found = renderer_from(props, gles, config)
    api = props.get("ro.build.version.sdk", "")
    return {**found, "api": int(api) if api.isdigit() else None, **({"avd": avd} if avd else {})}


def frame_problem(before: dict[str, Any] | None, after: dict[str, Any] | None) -> str | None:
    """Why a replay pair's frame metrics (p50/p90/p99, jank, UI thread) count for nothing: either build was
    drawn in software, or the two on different renderers. None when they compare (or nothing says)."""
    renderers = [((side or {}).get("perf_device") or {}).get("renderer") for side in (before, after)]
    if "software" in renderers:
        return "software rendering"
    if all(item in {"gpu", "software"} for item in renderers) and renderers[0] != renderers[1]:
        return "base and this change on different renderers"
    return None


def _without_frames(metrics: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in metrics.items() if not key.startswith("frame_")}


# --- regressions and the report ----------------------------------------------------------------------

# A metric regresses when the new build's median is worse by BOTH the percent and the absolute amount:
# conservative on purpose, an emulator moves 10-20% between single runs. `points`: an absolute rise in a
# percentage metric. Override per metric in `device.perf_thresholds`.
THRESHOLDS: dict[str, dict[str, float]] = {
    "recompositions": {"percent": 20, "absolute": 5},
    "recompose_ms": {"percent": 30, "absolute": 20},
    "apply_ms": {"percent": 30, "absolute": 10},
    "frame_janky_percent": {"points": 5},
    "frame_p90_ms": {"percent": 25, "absolute": 4},
    "frame_p99_ms": {"percent": 30, "absolute": 8},
    "frame_ui_thread_ms": {"percent": 30, "absolute": 2},
    "screen_open_ms": {"percent": 25, "absolute": 30},
    "cold_start_ms": {"percent": 15, "absolute": 50},
    "memory_pss_kb": {"percent": 15, "absolute": 8192},
}
LABELS = {
    "recompositions": "Recompositions", "recompose_ms": "Recompose (ms)", "apply_ms": "Apply changes (ms)",
    "frame_janky_percent": "Janky frames (%)", "frame_p50_ms": "Frame p50 (ms)", "frame_p90_ms": "Frame p90 (ms)",
    "frame_p99_ms": "Frame p99 (ms)", "frame_ui_thread_ms": "UI thread per frame (ms)",
    "frame_render_thread_ms": "RenderThread per frame (ms)", "screen_open_ms": "Screen open (ms)",
    "cold_start_ms": "Cold start (ms)", "memory_pss_kb": "Memory PSS (MB)",
}
REPORT_FILE = "perf-report.md"


def thresholds(device_config: dict[str, Any] | None = None) -> dict[str, dict[str, float]]:
    custom = (device_config or {}).get("perf_thresholds") or {}
    return {key: {**value, **(custom.get(key) or {})} for key, value in THRESHOLDS.items()}


MIN_FRAMES = 20  # fewer frames than this: frame percentiles say nothing (a deep link that draws a screen once)


def regressions(comparison: dict[str, Any] | None, limits: dict[str, dict[str, float]]) -> list[dict[str, Any]]:
    """Each metric of `perf_vs_before` (per flow, plus `_cold_start`) that got worse past its limit."""
    found = []
    for flow, metrics in (comparison or {}).items():
        frames = (metrics or {}).get("frame_frames") or {}
        few = any(isinstance(frames.get(side), (int, float)) and frames[side] < MIN_FRAMES for side in ("before", "after"))
        for key, value in (metrics or {}).items():
            if few and key.startswith("frame_"):
                continue
            limit = limits.get(key)
            before, after = value.get("before"), value.get("after")
            if not limit or not isinstance(before, (int, float)) or not isinstance(after, (int, float)):
                continue
            rise = after - before
            if "points" in limit:
                worse = rise > limit["points"]
            else:
                worse = rise > limit.get("absolute", 0) and before > 0 and rise * 100.0 / before > limit.get("percent", 0)
            # Repeated runs: the new build's best run must still be worse than the base's worst one, else the
            # medians moved inside the noise (an emulator sharing the machine with other runs).
            low, high = (value.get("after_range") or [None])[0], (value.get("before_range") or [None, None])[1]
            if worse and isinstance(low, (int, float)) and isinstance(high, (int, float)) and low <= high:
                worse = False
            if worse:
                found.append({"flow": "app" if flow == "_cold_start" else flow, "metric": key, "before": before,
                              "after": after, "change_percent": value.get("change_percent"), "limit": limit})
    return found


def base_problems(before: dict[str, Any], after: dict[str, Any]) -> dict[str, str]:
    """Per flow of the `after` replay (and `_cold_start`), why the `before` replay cannot be its Base: the
    base flow did not pass (it stopped early, so its numbers measure another path), or it ran on another
    device than the new build (numbers from two devices never compare)."""
    problems: dict[str, str] = {}
    before_serial, after_serial = before.get("serial"), after.get("serial")
    base = {item.get("flow"): item for item in before.get("flows") or [] if isinstance(item, dict)}
    for item in after.get("flows") or []:
        if not isinstance(item, dict) or item.get("flow") not in base:
            continue
        was = base[item.get("flow")]
        if was.get("status") not in (None, "passed"):
            problems[str(item.get("flow"))] = "base flow failed"
        elif _other_device(was.get("serial") or before_serial, item.get("serial") or after_serial):
            problems[str(item.get("flow"))] = "base from another device"
    if before.get("cold_start") and after.get("cold_start") and _other_device(before_serial, after_serial):
        problems["_cold_start"] = "base from another device"
    return problems


def _other_device(before: Any, after: Any) -> bool:
    return bool(before) and bool(after) and before != after


def _valid_comparison(agent_dir: Path, after: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """`perf_vs_before` without the flows whose base is not valid (`base_problems`), and those reasons."""
    problems = dict(after.get("perf_no_base") or {})
    before = _read_before(agent_dir)
    try:
        problems.update(base_problems(before, after))
    except AttributeError:
        pass
    comparison = {flow: value for flow, value in (after.get("perf_vs_before") or {}).items() if flow not in problems}
    if frame_problem(before, after):  # software rendering: frame times never compare nor regress
        comparison = {flow: _without_frames(value or {}) for flow, value in comparison.items()}
    return comparison, problems


def _read_before(agent_dir: Path) -> dict[str, Any]:
    try:
        value = json.loads((agent_dir / "replay-before.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _shown(key: str, value: Any) -> str:
    if not isinstance(value, (int, float)):
        return "—"
    if key == "memory_pss_kb":
        return f"{value / 1024:.1f}"
    return f"{value:g}"


def _flow_name(flow: str) -> str:
    """`scroll.sh` / `scroll.yaml` → `scroll`: one flow whatever drives it."""
    return re.sub(r"\.(ya?ml|sh)$", "", flow)


def report(agent_dir: Path, device_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """The performance table (base → this change, medians) and the regressions past the limits, written to
    RUN/perf-report.md and returned. Nothing to say on a ticket that measured nothing."""
    try:
        after = json.loads((agent_dir / "replay.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        after = {}
    try:
        stability = json.loads((agent_dir / STABILITY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stability = {}
    comparison, problems = _valid_comparison(agent_dir, after)
    measured = {item.get("flow"): (item.get("perf") or {}) for item in after.get("flows") or []
                if isinstance(item, dict) and item.get("perf")}
    from android_workflow import perf_level

    level_line = perf_level.line(agent_dir)  # the level and why (drops included): the PR says what was measured
    if not comparison and not measured and stability.get("status") != "ok":
        if level_line and perf_level.current(agent_dir).get("drops"):
            text = f"### Performance\n\n{level_line}\n"
            (agent_dir / REPORT_FILE).write_text(text, encoding="utf-8")
            return {"status": "none", "reason": "nothing measured: the level dropped", "file": str(agent_dir / REPORT_FILE),
                    "markdown": text}
        return {"status": "none", "reason": "nothing measured: no performance level, or no traced replay yet"}
    found = regressions(comparison, thresholds(device_config))
    no_frames = frame_problem(_read_before(agent_dir), after)
    if no_frames:
        measured = {flow: {**value, "metrics": _without_frames(value.get("metrics") or {})}
                    for flow, value in measured.items()}
    lines = ["### Performance", ""] + ([level_line, ""] if level_line else [])
    device = after.get("perf_device") or {}
    runs = max((int(item.get("runs") or 0) for item in measured.values()), default=0)
    drawn = {"gpu": "GPU rendering", "software": "software rendering"}.get(str(device.get("renderer")))
    about = ", ".join(item for item in (drawn, f"API {device['api']}" if device.get("api") else None) if item)
    blocks = perf_level.level(agent_dir) != 0  # level 0 only warns: one run per build is too noisy to block on
    if runs:
        lines.append(f"Medians of {runs} run(s) per build on {device.get('serial') or 'the device'}"
                     + (" (an emulator: compare base and this change on it only)" if device.get("kind") == "emulator" else "")
                     + (f" ({about})" if about else "") + ".")
    elif comparison or measured:
        lines.append("Compose recompositions of one traced run per flow, on the base build and on this change "
                     "(same device). Indicative: no repeated runs.")
    if no_frames:
        lines += ["", f"No frames: {no_frames}. Frame time and jank are left out of the comparison; recompositions, "
                  "screen open, cold start and memory still count."
                  + (f" {device['frames_note']}" if device.get("frames_note") else "")]
    rows = []
    for flow in sorted(set(comparison) | set(measured)):
        if flow == "_cold_start":
            continue
        values = comparison.get(flow) or {key: {"after": value.get("median")}
                                          for key, value in ((measured.get(flow) or {}).get("metrics") or {}).items()}
        for key in LABELS:
            if key in values:
                value = values[key]
                flag = " ⚠️" if any(r["flow"] == flow and r["metric"] == key for r in found) else ""
                change = value.get("change_percent")
                rows.append(f"| {_flow_name(flow)} | {LABELS[key]} | {_shown(key, value.get('before'))} | "
                            f"{_shown(key, value.get('after'))}{flag} | "
                            + (f"{change:+g}%" if isinstance(change, (int, float))
                               else f"no valid base: {problems[flow]}" if flow in problems else "—") + " |")
    starts = comparison.get("_cold_start") or (
        {key: {"after": value.get("median")} for key, value in (after.get("cold_start") or {}).items()
         if isinstance(value, dict)} if "_cold_start" in problems else {})
    for key, value in starts.items():
        flag = " ⚠️" if any(r["flow"] == "app" and r["metric"] == key for r in found) else ""
        change = value.get("change_percent")
        rows.append(f"| app | {LABELS.get(key, key)} | {_shown(key, value.get('before'))} | {_shown(key, value.get('after'))}{flag} | "
                    + (f"{change:+g}%" if isinstance(change, (int, float))
                       else f"no valid base: {problems['_cold_start']}" if "_cold_start" in problems else "—") + " |")
    if rows:
        lines += ["", "| Flow | Metric | Base | This change | Change |", "|---|---|---|---|---|", *rows]
    if not comparison and measured and not problems:
        lines += ["", "_No base run yet: the base build's column fills in once its replay ran._"]
    changes = stability.get("changes") or [] if stability.get("status") == "ok" else []
    if stability.get("status") == "ok":
        lines += ["", f"Compose stability vs base: {len(changes)} change(s) got worse"
                  + (" (strong skipping on)" if stability.get("strong_skipping") else "") + "."]
        lines += [f"- {c['kind'].replace('_', ' ')}: `{c['name']}`" + (f" `{c['param']}`" if c.get("param") else "")
                  + (f" ({c['location']})" if c.get("location") else "") for c in changes[:10]]
    if found:
        lines += ["", "Regressions past the limits (the device check is PARTIAL until the developer decides):" if blocks
                  else "Past the limits in a single run (a warning for the review; it does not block):"]
        lines += [f"- {_flow_name(r['flow'])}: {LABELS.get(r['metric'], r['metric'])} {_shown(r['metric'], r['before'])} → "
                  f"{_shown(r['metric'], r['after'])}" for r in found]
    text = "\n".join(lines).rstrip() + "\n"
    (agent_dir / REPORT_FILE).write_text(text, encoding="utf-8")
    # `ok` is the proof a checklist row about recompositions needs: base and change compared with nothing past
    # the limits and no composable or class less stable. Anything less is `partial`: the PR shows it, unticked.
    status = "regressions" if found else "ok" if (comparison or measured) and not changes else "partial"
    return {"status": status, "regressions": found, "file": str(agent_dir / REPORT_FILE), "markdown": text}


SECTION = re.compile(r"^###\s+Performance\s*$")


def pr_section(body: str, agent_dir: Path) -> str:
    """`body` with its `### Performance` section replaced by RUN/perf-report.md (added before a trailing
    notes/checklist section when missing); unchanged when there is no report."""
    path = agent_dir / REPORT_FILE
    if not path.is_file():
        return body
    table = path.read_text(encoding="utf-8").rstrip("\n")
    lines = body.rstrip("\n").split("\n")
    start = next((i for i, line in enumerate(lines) if SECTION.match(line)), None)
    if start is None:
        return body.rstrip("\n") + "\n\n" + table + "\n"
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("#")), len(lines))
    return "\n".join(lines[:start] + table.split("\n") + ([""] if end < len(lines) else []) + lines[end:]) + "\n"


def device_regressions(agent_dir: Path) -> list[dict[str, Any]]:
    """The regressions past the limits on the current replay (what makes a device PASS a PARTIAL). Level 0
    traced one run per build: its rises are warnings in the report, never a PARTIAL."""
    from android_workflow import perf_level
    from android_workflow.cli import read_json

    if perf_level.level(agent_dir) == 0:
        return []
    from android_workflow.paths import CACHE_NAME

    config_path = agent_dir.parent / CACHE_NAME / "project-config.json"
    config = read_json(config_path) if config_path.is_file() else {}
    try:
        after = json.loads((agent_dir / "replay.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return regressions(_valid_comparison(agent_dir, after)[0], thresholds(config.get("device") or {}))

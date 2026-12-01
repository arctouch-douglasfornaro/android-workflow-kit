"""Performance checks of a performance ticket: Compose recompositions at runtime and stability at compile time.

Only a performance ticket runs them (`flows._perf_ticket`: the Planner picked a performance skill).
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
        if not name.endswith(".kt") or "/src/" not in name:
            continue
        root = name.split("/src/", 1)[0]
        if any((target / root / build).is_file() for build in ("build.gradle.kts", "build.gradle")):
            module = ":" + root.replace("/", ":")
            if module not in modules:
                modules.append(module)
    return modules, files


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


def stability(target: Path) -> dict[str, Any]:
    """Compose stability of the change vs its base: RUN/compose-stability.json."""
    from android_workflow import base as base_build
    from android_workflow.cli import read_json
    from android_workflow.locks import build_slot, exclusive
    from android_workflow.paths import cache_dir, run_dir

    agent_dir = run_dir(target)
    from android_workflow.flows import _perf_ticket

    if not _perf_ticket(agent_dir):
        return {"status": "skipped", "reason": "not a performance ticket (no performance skill picked)"}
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
    with build_slot("compose reports (PR)", config):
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
        with build_slot("compose reports (base)", config):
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

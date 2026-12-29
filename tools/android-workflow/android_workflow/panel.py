"""The review panel: one Reviewer or two, decided by code.

Two layers. Before the review, a risk score read from the diff alone (never the PR text) picks one or
two Reviewers, which then read the same diff with different emphases and never see each other's work.
After a lone first-round review, the CLI calls a second Reviewer when the first one says it is unsure
(`second_opinion`), raises a blocking finding it could only infer (`inferred: true`), or leaves a risky
area unverified (`unverified_risk`). The second Reviewer writes `review.second.json`; the CLI merges it
into `review.json`, so every reader of `review.json` (verdict, fix rounds, drafts) stays the same.

`review.panel` in `.ai/android-workflow.json`: `auto` (default), `single` (never two) or `always` (two on
every first round); `review.panel_threshold` moves the score that calls the second one (default 4). In a GitHub
Copilot chat an unset `review.panel` is one Reviewer, or two once `second_engine` or `second_model` is set.

`review.second_engine` puts the second Reviewer on another provider than the host: `other` (Codex when the
host is Claude Code, Claude Code when it is Codex), `codex` or `claude`; `same` (default) keeps it a subagent
of the host. A second Reviewer on another provider is not a subagent: `next` names a background command
(`CLI review second`) that runs the same `aw-reviewer` role headless (`codex exec` or `claude -p`) with the
entry's fields, from `RUN/review.second.request.json`. When that run ends with no valid review, the next
answer falls back to the host's own subagent, once.

In a GitHub Copilot chat (`_on_copilot`): `second_model` alone is another model of Copilot's own, a run on
another provider leaves the chat (`review second --detach`), and whatever could not run as configured is named
in a `warning` with who reviews instead.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from android_workflow import codex_profiles

SECOND_FILE = "review.second.json"
FIRST_FILE = "review.first.json"  # the first Reviewer's own review.json, kept when a second one is merged
REQUEST_FILE = "review.second.request.json"  # the second Reviewer's entry when the CLI runs it on another provider
REPLY_FILE = "review.second.reply.md"
MODES = ("auto", "single", "always")
ENGINES = ("same", "other", "claude", "codex")
RUNNERS = ("codex", "claude")  # the providers `CLI review second` can run; `other` in Copilot takes the first installed
COPILOT = "copilot"
NAMES = {"codex": "Codex", "claude": "Claude Code", COPILOT: "GitHub Copilot"}
CHAT_MODEL = "the chat's model"
SECOND_RUNNING = "the second Reviewer is reviewing in a process of its own"
DETACH = "CLI review second --target TARGET --detach"
SECOND_WORKER_RUN = "AW_SECOND_WORKER_RUN"  # bind the detached child to the run that claimed its PID
SECOND_TIMEOUT_SECONDS = 3600
DEFAULT_THRESHOLD = 4
FOCUS = {
    "first": "acceptance criteria, runtime behavior, concurrency and error handling",
    "second": "lifecycle, Compose, architecture and tests",
}
SEVERITIES = (("blocking", "B"), ("concerns", "C"), ("suggestions", "S"))
NEAR_LINES = 3

# Risky areas, by path and by what the changed lines do. One area counts once, whatever the hits.
AREA_PATH = (
    ("manifest", re.compile(r"AndroidManifest\.xml$", re.I)),
    ("navigation", re.compile(r"(^|/)res/navigation/|Nav(Graph|Host|igation)\w*\.kt$|DeepLink\w*\.kt$", re.I)),
    ("build", re.compile(r"\.gradle(\.kts)?$|libs\.versions\.toml$|(^|/)(buildSrc|build-logic)/|proguard|\.pro$", re.I)),
    ("persistence", re.compile(r"(^|/)schemas/|Migration\w*\.kt$|(Dao|Database|Entity)\.kt$", re.I)),
    ("di", re.compile(r"(^|/)di/|Module\.kt$", re.I)),
    ("auth/payment", re.compile(r"auth|login|logout|signin|oauth|password|payment|billing|purchase|subscription",
                                re.I)),
)
AREA_CODE = (
    ("di", re.compile(r"@(Module|Provides|Binds|InstallIn|Component|Subcomponent)\b")),
    ("persistence", re.compile(r"@(Entity|Database|Dao|TypeConverter)\b|\bMigration\b|SharedPreferences|DataStore")),
    ("serialization", re.compile(r"@(Serializable|SerializedName|Json|JsonClass|SerialName)\b")),
    ("navigation", re.compile(r"\bNavHost\b|\bNavGraph\b|deepLink")),
    ("coroutine scope", re.compile(r"\bGlobalScope\b|\brunBlocking\b|CancellationException")),
)
# Patterns a quick read gets wrong: each kind counts once.
SUBTLE = (
    ("flows", re.compile(r"\b(Mutable)?(StateFlow|SharedFlow)\b|\bstateIn\(|\bshareIn\(|\bcombine\(|\bflatMapLatest\b")),
    ("compose effects", re.compile(r"\b(LaunchedEffect|DisposableEffect|rememberSaveable|derivedStateOf)\b|\bremember\(")),
    ("lifecycle", re.compile(r"\brepeatOnLifecycle\b|\bLifecycle(Owner|Observer|\.State)\b|\bonSaveInstanceState\b")),
    ("threads", re.compile(r"\bDispatchers\.|\bwithContext\(|\bsynchronized\(|\bMutex\b|@Volatile|\bAtomic[A-Z]\w*")),
)
PUBLIC_DECLARATION = re.compile(r"^-\s*(?:@\w+\s+)*(?:(?:public|internal|open|abstract|override|suspend|inline|data|"
                                r"sealed|operator)\s+)*(fun|class|interface|object|val|var)\s")
DECLARED = re.compile(PUBLIC_DECLARATION.pattern[:-2] + r"\s+(?:<[^>]*>\s*)?(?:[\w.]+\.)?(\w+)")
WORD = re.compile(r"[a-z][a-z0-9_]{3,}")


def _git(target: Path, *args: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(target), *args], capture_output=True, text=True, timeout=120).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _module(path: str) -> str:
    """`feature/notes` for `feature/notes/src/main/...`; the top folder otherwise."""
    head = path.split("/src/", 1)[0] if "/src/" in path else path.split("/", 1)[0]
    return head or "."


def risk(target: Path, base: str, head: str | None = None, copies: int = 0) -> dict[str, Any]:
    """The diff's risk score and the signals behind it. `head` None: the working tree, untracked files too."""
    span = [base, head] if head else [base]
    files = [line for line in _git(target, "diff", "--name-only", *span).splitlines() if line]
    lines = 0
    for row in _git(target, "diff", "--numstat", *span).splitlines():
        added, deleted, *_ = row.split("\t") + ["", ""]
        if added.isdigit() and deleted.isdigit():
            lines += int(added) + int(deleted)
    added_text = [line[1:] for line in _git(target, "diff", "-U0", *span).splitlines()
                  if line.startswith("+") and not line.startswith("+++")]
    removed = [line for line in _git(target, "diff", "-U0", *span).splitlines()
               if line.startswith("-") and not line.startswith("---")]
    if not head:
        for path in _git(target, "ls-files", "--others", "--exclude-standard").splitlines():
            if not path or path.startswith(".ai/"):
                continue
            files.append(path)
            try:
                text = (target / path).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            lines += len(text)
            added_text += text
    files = [path for path in dict.fromkeys(files) if not path.startswith(".ai/")]
    changed = "\n".join(added_text + [line[1:] for line in removed])

    score, signals = 0, []
    if lines >= 400:
        score, signals = score + 2, signals + [f"size: {lines} changed lines"]
    elif lines >= 150:
        score, signals = score + 1, signals + [f"size: {lines} changed lines"]
    if len(files) >= 12:
        score, signals = score + 1, signals + [f"size: {len(files)} files"]
    areas: dict[str, str] = {}
    for path in files:
        for area, pattern in AREA_PATH:
            if pattern.search(path):
                areas.setdefault(area, path)
    for area, pattern in AREA_CODE:
        hit = pattern.search(changed)
        if hit:
            areas.setdefault(area, f"diff: {hit.group(0)}")
    if areas:
        score += min(4, 2 * len(areas))
        signals += [f"risky area {area} ({where})" for area, where in sorted(areas.items())]
    modules = sorted({_module(path) for path in files if "/src/" in path})
    if len(modules) >= 3:
        score, signals = score + 1, signals + [f"cross-module: {', '.join(modules[:5])}"]
    subtle = [kind for kind, pattern in SUBTLE if pattern.search("\n".join(added_text))]
    if subtle:
        score += min(2, len(subtle))
        signals.append(f"subtle patterns: {', '.join(subtle)}")
    if copies:
        score, signals = score + 1, signals + [f"refactor: {copies} copied file(s)"]
    # A public declaration whose name the change removes or renames (an edited body keeps its name).
    kept = {match.group(2) for line in added_text for match in [DECLARED.match("-" + line)] if match}
    public = sorted({match.group(2) for line in removed for match in [DECLARED.match(line)]
                     if match and "private " not in line and match.group(2) not in kept})
    if public:
        score, signals = score + 1, signals + [f"public API changed: {len(public)} declaration(s)"]
    return {"score": score, "signals": signals, "lines": lines, "files": len(files), "areas": sorted(areas)}


def config(target: Path) -> dict[str, Any]:
    """`review.panel`, `review.panel_threshold`, `review.second_engine` and `review.second_model` of
    `.ai/android-workflow.json`, checked."""
    from android_workflow.review_rules import main_checkout

    review: dict[str, Any] = {}
    # A worktree's copy can predate a key set later in the main checkout: the worktree's own value wins.
    for folder in dict.fromkeys([main_checkout(target), target.resolve()]):
        section = _read(folder / ".ai" / "android-workflow.json").get("review")
        if isinstance(section, dict):
            review.update(section)
    mode = str(review.get("panel") or "auto").lower() if isinstance(review, dict) else "auto"
    try:
        threshold = int(review.get("panel_threshold", DEFAULT_THRESHOLD)) if isinstance(review, dict) else DEFAULT_THRESHOLD
    except (TypeError, ValueError):
        threshold = DEFAULT_THRESHOLD
    engine = str(review.get("second_engine") or "same").lower() if isinstance(review, dict) else "same"
    model = review.get("second_model") if isinstance(review, dict) else None
    return {"mode": mode if mode in MODES else "auto", "threshold": max(1, threshold),
            "second_engine": engine if engine in ENGINES else "same",
            "second_model": model.strip() if isinstance(model, str) and model.strip() else None,
            "asked_engine": engine if review.get("second_engine") else None,
            "panel_set": str(review.get("panel") or "").lower() in MODES}


def _host() -> str | None:
    from android_workflow.cli import agent_host

    return agent_host()


def second_engine(target: Path, host: str | None = None) -> str | None:
    """The provider the second Reviewer runs on when it is not the host's own subagent, or None: `same`, the
    host itself, a host with no other provider (Cursor, Gemini) under `other`, or that provider's CLI missing."""
    choice = config(target)["second_engine"]
    if choice == "same":
        return None
    host = host or _host()
    engine = {"claude": "codex", "codex": "claude"}.get(host or "") if choice == "other" else choice
    if not engine or engine == host or not shutil.which(engine):
        return None
    return engine


def decide(target: Path, base: str, head: str | None = None, copies: int = 0) -> dict[str, Any]:
    """How many Reviewers the first round gets, and why (the stage log records `reason`)."""
    settings = config(target)
    found = risk(target, base, head, copies)
    if not settings["panel_set"] and _host() == COPILOT:
        asked = [f"review.{key}" for key, value in (("second_engine", settings["asked_engine"]),
                                                    ("second_model", settings["second_model"])) if value]
        size, reason = (2, f"{' and '.join(asked)} set") if asked else (
            1, "one Reviewer is the default in GitHub Copilot (review.second_model or review.second_engine adds one)")
        return {"size": size, "reason": reason, "mode": "always" if asked else "single",
                "threshold": settings["threshold"], **found}
    if settings["mode"] == "single":
        size, reason = 1, "review.panel is single"
    elif settings["mode"] == "always":
        size, reason = 2, "review.panel is always"
    elif found["score"] >= settings["threshold"]:
        size, reason = 2, f"risk {found['score']} ≥ {settings['threshold']}: " + "; ".join(found["signals"][:4])
    else:
        size, reason = 1, f"risk {found['score']} < {settings['threshold']}" + (
            ": " + "; ".join(found["signals"][:3]) if found["signals"] else ": small diff, no risky area")
    return {"size": size, "reason": reason, "mode": settings["mode"], "threshold": settings["threshold"], **found}


def escalation(review: dict[str, Any], mode: str = "auto") -> str | None:
    """Why a lone first review calls a second Reviewer, or None. `single` never escalates."""
    if mode == "single" or not isinstance(review, dict):
        return None
    if review.get("second_opinion") is True:
        why = str(review.get("second_opinion_reason") or "").strip()
        return "the Reviewer asked for a second opinion" + (f": {why}" if why else "")
    inferred = [str(item.get("id") or "?") for item in review.get("blocking") or []
                if isinstance(item, dict) and item.get("inferred") is True]
    if inferred:
        return f"blocking finding(s) {', '.join(inferred)} inferred, not proved on the code"
    unverified = [str(item.get("area") if isinstance(item, dict) else item) for item in review.get("unverified_risk") or []]
    unverified = [item for item in unverified if item and item != "None"]
    if unverified:
        return "risky area(s) left unverified: " + ", ".join(unverified[:4])
    return None


def second_spawn(reason: str, escalated: bool, unverified: list[str] | None = None) -> dict[str, Any]:
    """What the host spawns as the second Reviewer: the diff and the ticket, never the first review."""
    return {
        "agent": "aw-reviewer", "role": "second", "focus": FOCUS["second"], "writes": f"RUN/{SECOND_FILE}",
        "never_read": ["RUN/review.json", f"RUN/{FIRST_FILE}"],
        "why": reason, "escalated": escalated,
        **({"check_areas": unverified} if unverified else {}),
        "note": f"second reviewer ({reason}): review the diff on your own, write RUN/{SECOND_FILE} only; "
                "the CLI merges it, so never log the Reviewer stage",
    }


def remote(target: Path, agent_dir: Path, entry: dict[str, Any], host: str | None = None,
           write: bool = True, *, refresh: bool = False) -> dict[str, Any]:
    """`entry` (a second Reviewer's spawn) as a background command on another provider when
    `review.second_engine` asks for one; `entry` unchanged otherwise, or once that run has failed.
    `write` False (a dry `next`): the answer only, no request file."""
    from android_workflow.cli import run_lock

    with run_lock(target, agent_dir) if write else contextlib.nullcontext():
        if write and refresh and stale_second(agent_dir, entry.get("tree")):
            (agent_dir / REQUEST_FILE).unlink(missing_ok=True)
            (agent_dir / SECOND_FILE).unlink(missing_ok=True)
        return _remote(target, agent_dir, entry, host or _host(), write, refresh and not write)


def _remote(target: Path, agent_dir: Path, entry: dict[str, Any], host: str | None, write: bool,
            ignore_previous: bool) -> dict[str, Any]:
    if host == COPILOT:
        return _on_copilot(target, agent_dir, entry, write, ignore_previous)
    engine = second_engine(target, host)
    previous = {} if ignore_previous else _read(agent_dir / REQUEST_FILE)
    if previous.get("status") in {"failed", "fallback"}:
        return {**entry, "note": f"the second Reviewer on {previous.get('engine')} failed "
                                 f"({str(previous.get('error') or 'no review')[:160]}): spawn it here instead. "
                                 + str(entry.get("note") or "")}
    if not engine:
        return entry
    model, effort = codex_profiles.profile("aw-reviewer") if engine == "codex" else ("opus", None)
    model = config(target)["second_model"] or model
    request = {key: value for key, value in entry.items() if key not in {"agent", "note"}}
    request.update({"engine": engine, "model": model, "effort": effort, "status": "requested",
                    "requested_at": int(time.time())})
    if write:
        _write(agent_dir / REQUEST_FILE, request)
    fields = {key: value for key, value in entry.items() if key != "agent"}
    return {**fields, "engine": engine, "model": model, "command": "CLI review second --target TARGET",
            "note": f"second reviewer on {engine} ({model}): run `command` in the background (timeout 60 min) "
                    f"instead of spawning an agent; it writes RUN/{SECOND_FILE}, then CLI next --target TARGET"}


def _on_copilot(target: Path, agent_dir: Path, entry: dict[str, Any], write: bool,
                ignore_previous: bool) -> dict[str, Any]:
    """`remote` in a GitHub Copilot chat, where a command may not outlive a turn and nothing changes in silence:
    Copilot's own subagent (on `second_model` when it is set), a run in a process of its own on another
    provider, or, when that provider is missing or failed, the subagent with a `warning` that says so."""
    previous = {} if ignore_previous else _request(agent_dir)
    if previous.get("status") in {"failed", "fallback"}:
        return {**entry, "warning": _warning(previous)}
    settings = config(target)
    asked, model = settings["asked_engine"] or "same", settings["second_model"]
    wanted = RUNNERS if asked == "other" else (asked,) if asked in RUNNERS else ()
    engine = next((name for name in wanted if shutil.which(name)), None)
    base = {"host": COPILOT, "requested_at": int(time.time()), "tree": entry.get("tree")}
    if engine:
        default, effort = codex_profiles.profile("aw-reviewer") if engine == "codex" else ("opus", None)
        model = model or default
        fields = {key: value for key, value in entry.items() if key != "agent"}
        request = {**{key: value for key, value in fields.items() if key != "note"}, **base, "engine": engine,
                   "model": model, "effort": effort, "status": "requested"}
        answer = {**fields, "engine": engine, "model": model, "command": DETACH,
                  "note": f"second reviewer on {NAMES[engine]} ({model}): run `command` in the foreground before you spawn "
                          "anything. It starts the review in a process of its own and answers at once; never spawn an "
                          "agent for it: `next` waits for it"}
    elif asked in {"same", COPILOT}:
        request = {**base, "engine": COPILOT, "model": model, "status": "spawned"}
        answer = {**entry, **({"model": model, "note": (
            f"{entry.get('note') or ''}. Spawn it with the subagent tool's `model` set to `{model}`. When the tool refuses "
            "that model or takes none, spawn nothing: CLI review second --target TARGET --refused \"<what it answered>\", "
            "then go on as if this Reviewer had returned").lstrip(". ")} if model else {})}
    else:
        error = ("neither `codex` nor `claude` is installed" if asked == "other" else
                 f"`{asked}` is not installed" if wanted else
                 f"the workflow cannot run it (use {', '.join(ENGINES)} or {COPILOT})") + (" or on PATH" if wanted else "")
        request = {**base, "engine": asked, "model": model, "status": "fallback", "missing": True, "error": error}
        answer = {**entry, "warning": _warning(request)}
    already_running = previous.get("status") == "running" and all(
        previous.get(key) == request.get(key) for key in ("engine", "model", "tree")
    )
    if write and not already_running:
        _write(agent_dir / REQUEST_FILE, request)
        if answer.get("warning"):
            _log_warning(agent_dir, answer["warning"])
    return answer


def _warning(request: dict[str, Any]) -> str:
    """What the developer is told when the second Reviewer does not run as configured, and who reviews instead."""
    engine, model = str(request.get("engine") or "?"), request.get("model")
    error = " ".join(str(request.get("error") or "no review").split())[:300].rstrip(".")
    if request.get("missing"):
        why = f'review.second_engine is "{engine}", but {error}'
    elif engine == COPILOT:
        why = f"GitHub Copilot did not take the model `{model}` of review.second_model ({error})"
    else:
        why = f"the second review on {NAMES.get(engine, engine)} ({model}) failed ({error})"
    return f"{why}. The second review runs on GitHub Copilot instead, on {CHAT_MODEL}."


def _log_warning(agent_dir: Path, text: str) -> None:
    from android_workflow.cli import append_stage_log

    append_stage_log(agent_dir, "T6", "warning", "cli", text)


def _request(agent_dir: Path) -> dict[str, Any]:
    """The second Reviewer's request; a detached run whose process is gone with no result counts as failed."""
    from android_workflow.decide import _process_alive

    def running(value: dict[str, Any]) -> bool:
        return value.get("host") == COPILOT and value.get("status") == "running"

    request = _read(agent_dir / REQUEST_FILE)
    if running(request) and not _process_alive(request.get("pid")):
        current = _read(agent_dir / REQUEST_FILE)  # it may have ended well between the two looks
        if running(current) and current.get("pid") == request.get("pid"):
            return {**current, "status": "failed", "error": "its process ended with no review"}
        return current
    return request


def detached(agent_dir: Path) -> dict[str, str] | None:
    """In a GitHub Copilot chat, the second Reviewer on another provider that has no result yet: `why` the run
    waits, and the `command` that starts it when nobody did. None once it ended, and on every other host."""
    request = _request(agent_dir)
    if request.get("host") != COPILOT or request.get("engine") not in RUNNERS:
        return None
    if request.get("status") == "requested":
        return {"why": f"the second Reviewer on {NAMES[request['engine']]} was not started yet", "command": DETACH}
    return {"why": SECOND_RUNNING} if request.get("status") == "running" else None


def detach_second(target: Path, agent_dir: Path) -> dict[str, Any]:
    """`CLI review second --detach`: the run in a process of its own, for a host whose commands end with the turn
    or the editor. Answers once it is recorded as running (or already over); `next --wait` follows it."""
    from android_workflow.cli import run_lock

    then = "CLI next --target TARGET (CLI review next in a PR review)"
    with run_lock(target, agent_dir):
        request = _request(agent_dir)
        if request.get("engine") not in RUNNERS or request.get("status") not in {"requested", "running"}:
            return {"status": "error",
                    "error": f"no second Reviewer is waiting to start on another provider ({REQUEST_FILE})"}
        if request["status"] == "running":
            return {"status": "running", "pid": request.get("pid"), "then": then}
        launcher = Path(__file__).resolve().parents[3] / "bin" / "android-workflow"
        log = agent_dir / "review.second.log"
        with log.open("w", encoding="utf-8") as output:
            child = subprocess.Popen([sys.executable, str(launcher), "review", "second", "--target", str(target)],
                                     cwd=str(target), stdout=output, stderr=output, stdin=subprocess.DEVNULL,
                                     start_new_session=True,
                                     env={**os.environ, SECOND_WORKER_RUN: agent_dir.name})
        _write(agent_dir / REQUEST_FILE, {**request, "status": "running", "pid": child.pid})
    return {"status": "started", "pid": child.pid, "log": str(log), "then": then}


def refuse_model(target: Path, agent_dir: Path, said: str) -> dict[str, Any]:
    """Record a refused Copilot model so the next answer hands out a fallback."""
    from android_workflow.cli import run_lock

    with run_lock(target, agent_dir):
        request = _request(agent_dir)
        if request.get("engine") != COPILOT or request.get("status") != "spawned" or not request.get("model"):
            return {"status": "error", "error": "no second Reviewer of this run is waiting on a review.second_model of Copilot"}
        _write(agent_dir / REQUEST_FILE, {**request, "status": "failed", "error": said.strip() or "no reason given"})
    return {"status": "recorded", "model": request["model"],
            "then": "go on as if the second Reviewer had returned: CLI next --target TARGET, with --returned Reviewer when "
                    "you have not told it yet that the first one returned (CLI review next in a PR review)"}


def forget_request(target: Path, agent_dir: Path) -> None:
    """Retire the previous panel's request and artifact before deciding a new one."""
    from android_workflow.cli import run_lock

    with run_lock(target, agent_dir):
        (agent_dir / REQUEST_FILE).unlink(missing_ok=True)
        (agent_dir / SECOND_FILE).unlink(missing_ok=True)


def tell(agent_dir: Path, answer: dict[str, Any], record: bool = True) -> dict[str, Any]:
    """`answer` of `next` or `review next` in a GitHub Copilot chat, with what the developer must hear at its top:
    the second Reviewer's `warning`, and `reviewed_by` once both reviews are in. Unchanged on every other host."""
    if _host() != COPILOT:
        return answer
    for item in [answer.get("second"), *(answer.get("run") or [])]:
        if isinstance(item, dict) and item.get("warning"):
            answer["warning"] = item.pop("warning")
    request = _read(agent_dir / REQUEST_FILE)
    if request.get("status") == "merged":
        by = (_read(agent_dir / "review.json").get("panel") or {}).get("second_by") or {}
        answer["reviewed_by"] = f"first review: GitHub Copilot (`aw-reviewer`); second review: {_who(by)}"
        if record:
            _write(agent_dir / REQUEST_FILE, {**request, "status": "told"})
    return answer


def _second_by(request: dict[str, Any]) -> dict[str, Any]:
    """Who the second Reviewer in a GitHub Copilot chat was, when it was a subagent of the chat."""
    if request.get("status") != "fallback":
        return {"engine": COPILOT, "model": request.get("model") or CHAT_MODEL}
    engine = str(request.get("engine"))
    asked = " ".join(filter(None, (NAMES.get(engine, f'"{engine}"'), request.get("model"))))
    return {"engine": COPILOT, "model": CHAT_MODEL, "instead_of": asked, "why": str(request.get("error") or "")[:300]}


def _who(by: dict[str, Any]) -> str:
    return (f"{NAMES.get(str(by.get('engine')), by.get('engine'))}, {by.get('model')}"
            + (f", instead of {by['instead_of']} ({by.get('why')})" if by.get("instead_of") else ""))


def remote_failed(agent_dir: Path) -> bool:
    """The second Reviewer did not run as configured (another provider ended with no review, Copilot refused the
    model), and no fallback was spawned yet."""
    return _request(agent_dir).get("status") == "failed"


def mark_fallback(target: Path, agent_dir: Path) -> None:
    """The host's own second Reviewer was named after a failed run elsewhere: wait for it, never twice."""
    from android_workflow.cli import run_lock

    with run_lock(target, agent_dir):
        request = _request(agent_dir)
        if request.get("status") != "failed":
            return
        if _host() == COPILOT:
            (agent_dir / SECOND_FILE).unlink(missing_ok=True)
            _log_warning(agent_dir, _warning(request))
            request["host"] = COPILOT
        _write(agent_dir / REQUEST_FILE, {**request, "status": "fallback"})


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def second_prompt(target: Path, agent_dir: Path, request: dict[str, Any], output: Path | None = None) -> str:
    """What the headless second Reviewer reads: the role file, then the entry with RUN spelled out."""
    from android_workflow.paths import KIT_ROOT

    run = str(agent_dir)
    fields = {key: value for key, value in request.items()
              if key not in {"engine", "model", "effort", "status", "requested_at", "error", "finished_at",
                             "seconds", "exit_code", "host", "pid"}}
    output = output or agent_dir / SECOND_FILE
    fields["writes"] = str(output)
    text = json.dumps(fields, indent=2, ensure_ascii=False).replace("RUN/", run + "/")
    return (f"Read `{KIT_ROOT}/skills/android-workflow/agents/aw-reviewer.md` and act exactly as that role: it is "
            "the source of truth for this agent.\n\n"
            f"You are the second Reviewer (role second) of the run in `{run}` (RUN), for the app in `{target}`. "
            "TARGET in a command is that app folder; CLI is `python3 ~/.ai/bin/android-workflow`. Review the diff on "
            f"your own with this entry, write `{output}` only, never read the files under `never_read`, "
            "never log a stage and never edit source.\n\n" + text + "\n")


def run_second(target: Path, agent_dir: Path, runner: Any = None, *, worker: bool = False) -> dict[str, Any]:
    """`CLI review second`: run the requested second Reviewer headless on its provider and check that it
    wrote a valid `review.second.json`. A failure is recorded, so the next answer spawns the host's own."""
    from android_workflow.cli import run_lock
    from android_workflow.decide import _process_alive
    from android_workflow.review_inbox import child_env

    missing = {"status": "error", "error": f"no second Reviewer requested on another provider ({REQUEST_FILE})"}
    if not agent_dir.is_dir():
        return missing
    pid, started = os.getpid(), time.monotonic()
    with run_lock(target, agent_dir):
        request = _read(agent_dir / REQUEST_FILE)
        engine, status = request.get("engine"), request.get("status")
        if engine not in RUNNERS:
            return missing
        if worker:
            if status != "running" or request.get("pid") != pid:
                return {"status": "superseded"}
        elif status == "running" and _process_alive(request.get("pid")):
            return {"status": "running", "pid": request["pid"]}
        elif request.get("host") == COPILOT and status not in {"requested", "running"}:
            return missing
        request.update({"status": "running", "started_at": int(time.time()), "pid": pid})
        _write(agent_dir / REQUEST_FILE, request)
    isolated = request.get("host") == COPILOT
    artifact = agent_dir / (f".review.second.{pid}.json" if isolated else SECOND_FILE)
    reply = agent_dir / (f".review.second.{pid}.md" if isolated else REPLY_FILE)
    artifact.unlink(missing_ok=True)
    prompt = second_prompt(target, agent_dir, request, artifact)
    if engine == "codex":
        default_model, default_effort = codex_profiles.profile("aw-reviewer")
        model = str(request.get("model") or default_model)
        effort = request.get("effort") or default_effort
        command = ["codex", "exec", "-C", str(target), "--skip-git-repo-check",
                   "--dangerously-bypass-approvals-and-sandbox", "-m", model,
                   "-c", f"model_reasoning_effort={effort}", "-o", str(reply), prompt]
    else:
        model = str(request.get("model") or "opus")
        command = ["claude", "-p", "--agent", "aw-reviewer", "--model", model, "--permission-mode",
                   "bypassPermissions", "--strict-mcp-config", "--output-format", "text", "--", prompt]
    run = runner or subprocess.run
    try:
        done = run(command, text=True, capture_output=True, check=False, cwd=str(target), stdin=subprocess.DEVNULL,
                   timeout=SECOND_TIMEOUT_SECONDS, env=child_env(engine, dict(os.environ)))
        code, output = done.returncode, (done.stdout or "") + (done.stderr or "")
    except subprocess.TimeoutExpired:
        code, output = 124, f"timed out after {SECOND_TIMEOUT_SECONDS} s"
    except OSError as error:
        code, output = 127, str(error)
    seconds = round(time.monotonic() - started, 1)
    with run_lock(target, agent_dir):
        if _read(agent_dir / REQUEST_FILE) != request:
            if isolated:
                artifact.unlink(missing_ok=True)
                reply.unlink(missing_ok=True)
            return {"status": "superseded"}
        if reply.is_file() and isolated:
            reply.replace(agent_dir / REPLY_FILE)
        elif engine == "claude" and output.strip() and not (agent_dir / REPLY_FILE).is_file():
            (agent_dir / REPLY_FILE).write_text(output, encoding="utf-8")
        review = _read(artifact)
        if isolated:
            artifact.unlink(missing_ok=True)
        if review.get("status") not in {"approved", "changes_requested"}:
            error = f"{engine} exited {code} with no valid {SECOND_FILE}: " + output.strip()[-300:]
            request.update({"status": "failed", "error": error, "exit_code": code, "seconds": seconds})
            _write(agent_dir / REQUEST_FILE, request)
            (agent_dir / SECOND_FILE).unlink(missing_ok=True)
            return {"status": "failed", "engine": engine, "model": model, "error": error, "seconds": seconds,
                    "next": "CLI next --target TARGET (spawns the second Reviewer on this host instead)"}
        if request.get("tree") and not review.get("reviewed_tree"):
            review["reviewed_tree"] = request["tree"]
        review["reviewed_by"] = {"engine": engine, "model": model}
        _write(agent_dir / SECOND_FILE, review)
        request.update({"status": "done", "exit_code": code, "seconds": seconds, "finished_at": int(time.time())})
        _write(agent_dir / REQUEST_FILE, request)
    return {"status": "done", "engine": engine, "model": model, "verdict": review.get("status"),
            "blocking": len(review.get("blocking") or []), "seconds": seconds, "next": "CLI next --target TARGET"}


def _tokens(item: dict[str, Any]) -> set[str]:
    return set(WORD.findall(f"{item.get('problem') or ''} {item.get('title') or ''}".lower()))


def _location(item: dict[str, Any]) -> tuple[str, int | None]:
    path = str(item.get("file") or item.get("path") or "")
    line = item.get("line")
    if ":" in path and line is None:
        path, _, rest = path.partition(":")
        line = rest.split("-")[0]
    try:
        return path.strip(), int(line) if line is not None else None
    except (TypeError, ValueError):
        return path.strip(), None


def same_problem(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Same file, lines at most NEAR_LINES apart, and the same problem (shared words, or one category)."""
    path_a, line_a = _location(a)
    path_b, line_b = _location(b)
    if not path_a or path_a != path_b or line_a is None or line_b is None or abs(line_a - line_b) > NEAR_LINES:
        return False
    if a.get("category") and a.get("category") == b.get("category"):
        return True
    left, right = _tokens(a), _tokens(b)
    return bool(left and right) and len(left & right) / len(left | right) >= 0.15


def merge(first: dict[str, Any], second: dict[str, Any], panel: dict[str, Any]) -> dict[str, Any]:
    """`first` with `second` folded in: a finding both raised is one finding with `raised_by: 2` and the higher
    severity; one only the second raised joins with a new id; the status follows the merged blocking list."""
    merged = {key: value for key, value in first.items() if key not in {k for k, _ in SEVERITIES}}
    buckets: dict[str, list[dict[str, Any]]] = {key: [] for key, _ in SEVERITIES}
    for key, _ in SEVERITIES:
        for item in first.get(key) or []:
            item = dict(item) if isinstance(item, dict) else {"problem": str(item)}
            buckets[key].append({**item, "raised_by": 1, "reviewer": "first"})
    rank = [key for key, _ in SEVERITIES]
    confirmed, added = 0, 0
    for key, prefix in SEVERITIES:
        for index, item in enumerate(second.get(key) or [], start=1):
            item = dict(item) if isinstance(item, dict) else {"problem": str(item)}
            match = next(((where, found) for where in rank for found in buckets[where]
                          if found["reviewer"] == "first" and found["raised_by"] == 1 and same_problem(found, item)), None)
            if match:
                where, found = match
                confirmed += 1
                found["raised_by"] = 2
                found["second_problem"] = str(item.get("problem") or "")
                if item.get("ac") and not found.get("ac"):
                    found["ac"] = item["ac"]
                if rank.index(key) < rank.index(where):  # the second one saw it as more severe: that severity wins
                    buckets[where].remove(found)
                    buckets[key].append(found)
                continue
            added += 1
            buckets[key].append({**item, "id": f"R2-{item.get('id') or f'{prefix}{index}'}", "raised_by": 1,
                                 "reviewer": "second"})
    merged.update(buckets)
    merged["status"] = "changes_requested" if buckets["blocking"] else "approved"
    merged["acceptance"] = _merge_acceptance(first.get("acceptance") or [], second.get("acceptance") or [])
    verified = [str(item) for item in (first.get("verified") or []) + (second.get("verified") or [])]
    if verified:
        merged["verified"] = list(dict.fromkeys(verified))[:10]
    merged["panel"] = {**panel, "confirmed": confirmed, "added_by_second": added,
                       "second_status": second.get("status"),
                       **({"second_by": second["reviewed_by"]} if isinstance(second.get("reviewed_by"), dict) else {})}
    return merged


def _merge_acceptance(first: list[Any], second: list[Any]) -> list[Any]:
    """Per AC: `unmet` when either Reviewer proves it unmet, `met` when either proves it and none refutes it."""
    others = {str(row.get("id")): row for row in second if isinstance(row, dict) and row.get("id")}
    rows = []
    for row in first:
        if not isinstance(row, dict) or str(row.get("id")) not in others:
            rows.append(row)
            continue
        other = others[str(row.get("id"))]
        if other.get("status") == "unmet" and row.get("status") != "unmet" and not other.get("on_base"):
            row = {**row, "status": "unmet", "evidence": other.get("evidence") or row.get("evidence"),
                   "second_status": row.get("status")}
        elif other.get("status") == "met" and row.get("status") == "unverified":
            row = {**row, "status": "met", "evidence": other.get("evidence") or row.get("evidence")}
        rows.append(row)
    return rows


def stale_second(agent_dir: Path, tree: str | None) -> bool:
    """The request or the second review describes a different source tree."""
    if not tree:
        return False
    request = _read(agent_dir / REQUEST_FILE)
    reviewed = _read(agent_dir / SECOND_FILE).get("reviewed_tree")
    return any(value and value != tree for value in (request.get("tree"), reviewed))


def merge_files(agent_dir: Path, panel: dict[str, Any], *, tree: str | None = None) -> dict[str, Any] | None:
    """Fold `review.second.json` into `review.json` (the first review is kept as `review.first.json`).
    None while either file is missing or unreadable, or while `CLI review second` is still running (its
    Reviewer writes the file before the CLI checks it and stamps `reviewed_by`); the merged review otherwise."""
    first_path, second_path = agent_dir / "review.json", agent_dir / SECOND_FILE
    request = _read(agent_dir / REQUEST_FILE)
    if request.get("status") in {"requested", "running"}:
        return None
    try:
        first = json.loads(first_path.read_text(encoding="utf-8"))
        second = json.loads(second_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(first, dict) or not isinstance(second, dict):
        return None
    expected = tree or first.get("reviewed_tree")
    if expected and any(value and value != expected for value in (request.get("tree"), second.get("reviewed_tree"))):
        return None
    if isinstance(first.get("panel"), dict) and first["panel"].get("confirmed") is not None:
        return first  # already merged
    in_copilot = request.get("host") == COPILOT and request.get("status") in {"spawned", "fallback", "done"}
    if in_copilot and request["status"] != "done":
        second["reviewed_by"] = _second_by(request)
    shutil.copyfile(first_path, agent_dir / FIRST_FILE)
    merged = merge(first, second, panel)
    temporary = first_path.with_name(".review.json.merge")
    temporary.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(first_path)
    if in_copilot:
        _write(agent_dir / REQUEST_FILE, {**request, "status": "merged"})
    return merged


def summary(merged: dict[str, Any]) -> str:
    panel = merged.get("panel") or {}
    by = panel.get("second_by") or {}
    on = f", second on {by.get('engine')} {by.get('model')}" if by.get("engine") else ""
    on += f" instead of {by['instead_of']}: {by.get('why')}" if by.get("instead_of") else ""
    return (f"panel of 2 ({panel.get('reason') or panel.get('why') or ''}{on}): {panel.get('confirmed', 0)} finding(s) "
            f"confirmed by both, {panel.get('added_by_second', 0)} added by the second; {merged.get('status')}, "
            f"{len(merged.get('blocking') or [])} blocking")

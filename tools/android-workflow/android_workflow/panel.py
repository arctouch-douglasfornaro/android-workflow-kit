"""The review panel: one Reviewer or two, decided by code.

Two layers. Before the review, a risk score read from the diff alone (never the PR text) picks one or
two Reviewers, which then read the same diff with different emphases and never see each other's work.
After a lone first-round review, the CLI calls a second Reviewer when the first one says it is unsure
(`second_opinion`), raises a blocking finding it could only infer (`inferred: true`), or leaves a risky
area unverified (`unverified_risk`). The second Reviewer writes `review.second.json`; the CLI merges it
into `review.json`, so every reader of `review.json` (verdict, fix rounds, drafts) stays the same.

`review.panel` in `.ai/android-workflow.json`: `auto` (default), `single` (never two) or `always` (two on
every first round); `review.panel_threshold` moves the score that calls the second one (default 4).

`review.second_engine` puts the second Reviewer on another provider than the host: `other` (Codex when the
host is Claude Code, Claude Code when it is Codex), `codex` or `claude`; `same` (default) keeps it a subagent
of the host. A second Reviewer on another provider is not a subagent: `next` names a background command
(`CLI review second`) that runs the same `aw-reviewer` role headless (`codex exec` or `claude -p`) with the
entry's fields, from `RUN/review.second.request.json`. When that run ends with no valid review, the next
answer falls back to the host's own subagent, once.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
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
            "second_model": model.strip() if isinstance(model, str) and model.strip() else None}


def second_engine(target: Path, host: str | None = None) -> str | None:
    """The provider the second Reviewer runs on when it is not the host's own subagent, or None: `same`, the
    host itself, a host with no other provider (Cursor, Gemini) under `other`, or that provider's CLI missing."""
    choice = config(target)["second_engine"]
    if choice == "same":
        return None
    if host is None:
        from android_workflow.cli import agent_host

        host = agent_host()
    engine = {"claude": "codex", "codex": "claude"}.get(host or "") if choice == "other" else choice
    if not engine or engine == host or not shutil.which(engine):
        return None
    return engine


def decide(target: Path, base: str, head: str | None = None, copies: int = 0) -> dict[str, Any]:
    """How many Reviewers the first round gets, and why (the stage log records `reason`)."""
    settings = config(target)
    found = risk(target, base, head, copies)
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
           write: bool = True) -> dict[str, Any]:
    """`entry` (a second Reviewer's spawn) as a background command on another provider when
    `review.second_engine` asks for one; `entry` unchanged otherwise, or once that run has failed.
    `write` False (a dry `next`): the answer only, no request file."""
    engine = second_engine(target, host)
    previous = _read(agent_dir / REQUEST_FILE)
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


def remote_failed(agent_dir: Path) -> bool:
    """The second Reviewer's run on another provider ended with no review, and no fallback was spawned yet."""
    return _read(agent_dir / REQUEST_FILE).get("status") == "failed"


def mark_fallback(agent_dir: Path) -> None:
    """The host's own second Reviewer was named after a failed run elsewhere: wait for it, never twice."""
    request = _read(agent_dir / REQUEST_FILE)
    if request:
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


def second_prompt(target: Path, agent_dir: Path, request: dict[str, Any]) -> str:
    """What the headless second Reviewer reads: the role file, then the entry with RUN spelled out."""
    from android_workflow.paths import KIT_ROOT

    run = str(agent_dir)
    fields = {key: value for key, value in request.items()
              if key not in {"engine", "model", "effort", "status", "requested_at", "error", "finished_at",
                             "seconds", "exit_code"}}
    text = json.dumps(fields, indent=2, ensure_ascii=False).replace("RUN/", run + "/")
    return (f"Read `{KIT_ROOT}/skills/android-workflow/agents/aw-reviewer.md` and act exactly as that role: it is "
            "the source of truth for this agent.\n\n"
            f"You are the second Reviewer (role second) of the run in `{run}` (RUN), for the app in `{target}`. "
            "TARGET in a command is that app folder; CLI is `python3 ~/.ai/bin/android-workflow`. Review the diff on "
            f"your own with this entry, write `{run}/{SECOND_FILE}` only, never read the files under `never_read`, "
            "never log a stage and never edit source.\n\n" + text + "\n")


def run_second(target: Path, agent_dir: Path, runner: Any = None) -> dict[str, Any]:
    """`CLI review second`: run the requested second Reviewer headless on its provider and check that it
    wrote a valid `review.second.json`. A failure is recorded, so the next answer spawns the host's own."""
    request = _read(agent_dir / REQUEST_FILE)
    engine = request.get("engine")
    if engine not in ("claude", "codex"):
        return {"status": "error", "error": f"no second Reviewer requested on another provider ({REQUEST_FILE})"}
    from android_workflow.review_inbox import child_env

    prompt = second_prompt(target, agent_dir, request)
    reply = agent_dir / REPLY_FILE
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
    (agent_dir / SECOND_FILE).unlink(missing_ok=True)
    started = time.monotonic()
    request.update({"status": "running", "started_at": int(time.time())})
    _write(agent_dir / REQUEST_FILE, request)
    run = runner or subprocess.run
    try:
        done = run(command, text=True, capture_output=True, check=False, cwd=str(target), stdin=subprocess.DEVNULL,
                   timeout=SECOND_TIMEOUT_SECONDS, env=child_env(engine, dict(os.environ)))
        code, output = done.returncode, (done.stdout or "") + (done.stderr or "")
    except subprocess.TimeoutExpired:
        code, output = 124, f"timed out after {SECOND_TIMEOUT_SECONDS} s"
    except OSError as error:
        code, output = 127, str(error)
    if engine == "claude" and output.strip() and not reply.is_file():
        reply.write_text(output, encoding="utf-8")
    review = _read(agent_dir / SECOND_FILE)
    seconds = round(time.monotonic() - started, 1)
    if review.get("status") not in {"approved", "changes_requested"}:
        error = f"{engine} exited {code} with no valid {SECOND_FILE}: " + output.strip()[-300:]
        request.update({"status": "failed", "error": error, "exit_code": code, "seconds": seconds})
        _write(agent_dir / REQUEST_FILE, request)
        (agent_dir / SECOND_FILE).unlink(missing_ok=True)
        return {"status": "failed", "engine": engine, "model": model, "error": error, "seconds": seconds,
                "next": "CLI next --target TARGET (spawns the second Reviewer on this host instead)"}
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


def merge_files(agent_dir: Path, panel: dict[str, Any]) -> dict[str, Any] | None:
    """Fold `review.second.json` into `review.json` (the first review is kept as `review.first.json`).
    None while either file is missing or unreadable, or while `CLI review second` is still running (its
    Reviewer writes the file before the CLI checks it and stamps `reviewed_by`); the merged review otherwise."""
    first_path, second_path = agent_dir / "review.json", agent_dir / SECOND_FILE
    if _read(agent_dir / REQUEST_FILE).get("status") in {"requested", "running"}:
        return None
    try:
        first = json.loads(first_path.read_text(encoding="utf-8"))
        second = json.loads(second_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(first, dict) or not isinstance(second, dict):
        return None
    if isinstance(first.get("panel"), dict) and first["panel"].get("confirmed") is not None:
        return first  # already merged
    shutil.copyfile(first_path, agent_dir / FIRST_FILE)
    merged = merge(first, second, panel)
    temporary = first_path.with_name(".review.json.merge")
    temporary.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(first_path)
    return merged


def summary(merged: dict[str, Any]) -> str:
    panel = merged.get("panel") or {}
    by = panel.get("second_by") or {}
    on = f", second on {by.get('engine')} {by.get('model')}" if by.get("engine") else ""
    return (f"panel of 2 ({panel.get('reason') or panel.get('why') or ''}{on}): {panel.get('confirmed', 0)} finding(s) "
            f"confirmed by both, {panel.get('added_by_second', 0)} added by the second; {merged.get('status')}, "
            f"{len(merged.get('blocking') or [])} blocking")

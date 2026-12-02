"""The review panel: one Reviewer or two, decided by code.

Two layers. Before the review, a risk score read from the diff alone (never the PR text) picks one or
two Reviewers, which then read the same diff with different emphases and never see each other's work.
After a lone first-round review, the CLI calls a second Reviewer when the first one says it is unsure
(`second_opinion`), raises a blocking finding it could only infer (`inferred: true`), or leaves a risky
area unverified (`unverified_risk`). The second Reviewer writes `review.second.json`; the CLI merges it
into `review.json`, so every reader of `review.json` (verdict, fix rounds, drafts) stays the same.

`review.panel` in `.ai/android-workflow.json`: `auto` (default), `single` (never two) or `always` (two on
every first round); `review.panel_threshold` moves the score that calls the second one (default 4).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

SECOND_FILE = "review.second.json"
FIRST_FILE = "review.first.json"  # the first Reviewer's own review.json, kept when a second one is merged
MODES = ("auto", "single", "always")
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
    """`review.panel` and `review.panel_threshold` of `.ai/android-workflow.json`, checked."""
    import json

    try:
        review = json.loads((target / ".ai" / "android-workflow.json").read_text(encoding="utf-8")).get("review") or {}
    except (OSError, ValueError, AttributeError):
        review = {}
    mode = str(review.get("panel") or "auto").lower() if isinstance(review, dict) else "auto"
    try:
        threshold = int(review.get("panel_threshold", DEFAULT_THRESHOLD)) if isinstance(review, dict) else DEFAULT_THRESHOLD
    except (TypeError, ValueError):
        threshold = DEFAULT_THRESHOLD
    return {"mode": mode if mode in MODES else "auto", "threshold": max(1, threshold)}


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
                       "second_status": second.get("status")}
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
    None while either file is missing or unreadable; the merged review otherwise."""
    import json

    first_path, second_path = agent_dir / "review.json", agent_dir / SECOND_FILE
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
    return (f"panel of 2 ({panel.get('reason') or panel.get('why') or ''}): {panel.get('confirmed', 0)} finding(s) "
            f"confirmed by both, {panel.get('added_by_second', 0)} added by the second; {merged.get('status')}, "
            f"{len(merged.get('blocking') or [])} blocking")

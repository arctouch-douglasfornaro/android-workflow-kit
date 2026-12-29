"""Retro: what each run of the three workflows says about the workflow itself, kept on this machine.

When a run ends (development: `finish`, `deliver`, the PR merged or closed; review: a review posted;
triage: the ticket comment posted, or the triage done), the CLI writes one record per run to
`~/.cache/android-workflow/retro/runs/<key>.json` (`$AW_RETRO_DIR` moves it). A record holds only
counts, enums, the kit commit and short notes scrubbed by `redaction.scrub`: never a ticket's text,
a path or a name of the app, a person, a log, a capture or code. The app is a salted hash, so a report
can say "in 2 apps" and nothing else about them.

`report` groups the records' signals (a fix round, a partial device check, a question to the developer,
a change a human reviewer asked for that our Reviewer missed…) and names, for each signal seen in
`--min` runs or more, the kit files it points at and the eval cases that cover them. `plan` writes the
skeleton of an improvement plan from it; `/android-workflow-improve` fills it, and changes the kit only
with the developer's OK. `guard` refuses a kit change that names an app the workflow has run on.

Nothing here leaves the machine: no network, no git push, no PR.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from android_workflow.paths import KIT_ROOT, development_run_id, state_home
from android_workflow.redaction import leftovers, scrub, secret_findings

SCHEMA_VERSION = 1
STORE_ENV = "AW_RETRO_DIR"
SWITCH_ENV = "AW_RETRO"
NOTES_FILE = "retro-notes.json"
EVENTS_FILE = "retro-events.jsonl"
KEEP_DAYS = 180
CHECKPOINT_COST_SECONDS = 5.0
MIN_RUNS = 3
MAX_NOTES = 5
MAX_NOTE_CHARS = 300

WORKFLOWS = ("development", "review", "triage")
OUTCOMES = frozenset({"merged", "closed", "pr_open", "draft", "completed", "no_pr", "unfinished",
                      "posted", "unposted", "skipped"})
NOTE_STAGES = ("setup", "planner", "tech_lead", "implementer", "gate", "reviewer", "device", "media", "delivery",
               "pr_watcher", "orchestrator", "triage", "review")
NOTE_CAUSES = ("instructions_unclear", "instructions_missing", "instructions_wrong", "tool_gap", "wrong_routing",
               "wasted_time", "false_positive", "missed_issue", "flaky_environment", "developer_correction", "other")
ATTEMPT_REASONS = frozenset({"first", "resumed", "continued", "rework", "fix_round", "repeat"})
STAGE_NAMES = {"T0": "setup", "T1": "workspace", "T2": "start", "T3": "planner", "T4": "implementer",
               "T4L": "tech_lead", "T5": "gate", "T6": "reviewer", "T7": "device", "T8": "delivery",
               "T9": "finish", "T10": "pr_watcher"}
TICKET_TYPES = frozenset({"bug", "feature", "chore"})
LEVELS = frozenset({"express", "standard", "full"})
RISKS = frozenset({"low", "medium", "high"})
WORD = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

# What a decision's `why` means, by its fixed wording in decide.py / review.py / triage.py. Only the
# category is kept: the `why` itself can carry an emulator name or a count.
DECISION_SIGNALS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("ask_user", re.compile(r"business question"), "ask.business_question"),
    ("ask_user", re.compile(r"reproduction"), "ask.reproduction_needed"),
    ("ask_user", re.compile(r"open_pr=ask"), "ask.open_pr_policy"),
    ("ask_user", re.compile(r"gate could not run|Gradle infrastructure"), "ask.gate_infrastructure"),
    ("ask_user", re.compile(r"quality gate is blocked"), "ask.gate_blocked"),
    ("ask_user", re.compile(r"no more device rounds"), "ask.device_rounds_exhausted"),
    ("ask_user", re.compile(r"device check is partial"), "ask.device_partial"),
    ("ask_user", re.compile(r"no device boots|waited more than|USB-debugging"), "ask.device_unavailable"),
    ("ask_user", re.compile(r"."), "ask.other"),
    ("spawn", re.compile(r"gate or the review found problems"), "fix.gate_or_review"),
    ("spawn", re.compile(r"device check failed"), "fix.device"),
    ("spawn", re.compile(r"reported done but implementation-notes"), "agent.incomplete_notes"),
    ("finish", re.compile(r"fix round ended without changing the code"), "fix.no_change"),
    ("finish", re.compile(r"quality gate is blocked"), "gate.blocked"),
    ("finish", re.compile(r"device check is blocked"), "device.blocked"),
    ("finish", re.compile(r"device check is partial"), "device.partial"),
)

# Where a signal points in the kit: the files an improvement would change, and the agent whose eval
# cases cover them. `report` lists the cases from evals/cases/*/case.json.
SIGNAL_TARGETS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("ask.business_question", ("skills/android-workflow/agents/aw-planner.md",), ("aw-planner",)),
    ("spec.", ("skills/android-workflow/agents/aw-planner.md", "tools/android-workflow/"), ("aw-planner",)),
    ("ask.reproduction_needed", ("skills/android-workflow/agents/aw-planner.md",), ("aw-planner",)),
    ("ask.gate_", ("tools/android-workflow/", "skills/android-workflow/execute.md"), ()),
    ("ask.device_", ("skills/android-workflow/agents/aw-device.md", "skills/device-driving/SKILL.md"), ("aw-device",)),
    ("ask.other", ("skills/android-workflow/execute.md",), ("android-workflow",)),
    ("fix.gate_or_review", ("skills/android-workflow/agents/aw-implementer.md",), ("aw-implementer",)),
    ("fix.device", ("skills/android-workflow/agents/aw-implementer.md", "skills/android-workflow/agents/aw-device.md"),
     ("aw-implementer", "aw-device")),
    ("fix.no_change", ("skills/android-workflow/agents/aw-implementer.md",), ("aw-implementer",)),
    ("agent.incomplete_notes", ("skills/android-workflow/agents/aw-implementer.md",), ("aw-implementer",)),
    ("gate.", ("skills/android-workflow/agents/aw-implementer.md", "tools/android-workflow/"), ("aw-implementer",)),
    ("device.", ("skills/android-workflow/agents/aw-device.md", "skills/device-driving/SKILL.md"), ("aw-device",)),
    ("replay.", ("skills/android-workflow/agents/aw-device.md", "tools/android-workflow/android_workflow/replay.py"),
     ("aw-device",)),
    ("review.changes_requested", ("skills/android-workflow/agents/aw-implementer.md",), ("aw-implementer",)),
    ("review.escape", ("skills/android-workflow/agents/aw-reviewer.md",), ("aw-reviewer",)),
    ("review.unaddressed_threads", ("skills/android-workflow/agents/aw-reviewer.md", "skills/android-review/SKILL.md"),
     ("aw-reviewer", "android-review")),
    ("review.not_posted", ("skills/android-review/SKILL.md",), ("android-review",)),
    ("review.request_changes", ("skills/android-workflow/agents/aw-reviewer.md",), ("aw-reviewer",)),
    ("pr.", ("skills/android-workflow/agents/aw-pr-watcher.md",), ("aw-pr-watcher",)),
    ("ci.ours", ("skills/android-workflow/agents/aw-implementer.md", "skills/android-workflow/agents/aw-setup.md"),
     ("aw-implementer", "aw-setup")),
    ("triage.", ("skills/android-bug-triage/SKILL.md", "skills/android-workflow/agents/aw-device.md"),
     ("aw-planner", "aw-device")),
    ("stage.setup.", ("skills/android-workflow/agents/aw-setup.md",), ("aw-setup",)),
    ("stage.planner.", ("skills/android-workflow/agents/aw-planner.md",), ("aw-planner",)),
    ("stage.tech_lead.", ("skills/android-workflow/agents/aw-tech-lead.md",), ("aw-tech-lead",)),
    ("stage.implementer.", ("skills/android-workflow/agents/aw-implementer.md",), ("aw-implementer",)),
    ("stage.reviewer.", ("skills/android-workflow/agents/aw-reviewer.md",), ("aw-reviewer",)),
    ("stage.device.", ("skills/android-workflow/agents/aw-device.md",), ("aw-device",)),
    ("stage.delivery.", ("skills/android-workflow/agents/aw-delivery.md",), ("aw-delivery",)),
    ("stage.pr_watcher.", ("skills/android-workflow/agents/aw-pr-watcher.md",), ("aw-pr-watcher",)),
    ("outcome.", ("skills/android-workflow/SKILL.md", "skills/android-workflow/execute.md"), ("android-workflow",)),
)
NOTE_TARGETS = {
    "setup": "aw-setup", "planner": "aw-planner", "tech_lead": "aw-tech-lead", "implementer": "aw-implementer",
    "gate": "aw-implementer", "reviewer": "aw-reviewer", "device": "aw-device", "media": "aw-media",
    "delivery": "aw-delivery", "pr_watcher": "aw-pr-watcher", "orchestrator": "android-workflow",
    "triage": "android-bug-triage", "review": "android-review",
}
SKILL_FILES = {"android-workflow": "skills/android-workflow/execute.md",
               "android-review": "skills/android-review/SKILL.md",
               "android-bug-triage": "skills/android-bug-triage/SKILL.md"}

# Words of an app's name that say nothing about the app: never treated as its identifier.
GENERIC_WORDS = frozenset({
    "android", "app", "apps", "application", "com", "org", "net", "io", "dev", "debug", "release", "beta", "alpha",
    "staging", "prod", "production", "internal", "mobile", "client", "main", "master", "kit", "sdk", "test", "tests",
    "demo", "example", "sample", "github", "gitlab", "the", "and", "for", "lib", "core", "feature", "features",
    "ui", "data", "domain", "common", "shared", "base", "build", "workflow", "android-workflow-kit", "notes", "tasks",
    "origin", "team", "teams", "token", "co", "inc", "labs", "studio", "studios", "group", "corp", "company", "tech",
    "software", "digital", "media", "games", "cloud", "web", "api", "service", "services", "platform", "local",
})


def _distinct(part: str) -> bool:
    """A piece of a name worth matching on its own: not a generic word, a number or a hex chunk."""
    return len(part) >= 4 and part.lower() not in GENERIC_WORDS and not re.fullmatch(r"[0-9a-f]+|\d+", part.lower())


# ---------------------------------------------------------------- small helpers

def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _lines(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}.{secrets.token_hex(4)}.tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _word(value: Any, allowed: Iterable[str] | None = None) -> str | None:
    """An enum value, or None: free text never enters a record."""
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if allowed is not None:
        return value if value in set(allowed) else None
    return value if WORD.match(value) else None


def _int(value: Any) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _git(cwd: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", "-C", str(cwd), *args], text=True, capture_output=True, check=False,
                              stdin=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def store_dir(store: Path | None = None) -> Path:
    if store:
        return Path(store).expanduser()
    configured = os.environ.get(STORE_ENV)
    return Path(configured).expanduser() if configured else state_home() / "retro"


def enabled(target: Path | None) -> bool:
    """Off with `AW_RETRO=0`, or `"retro": {"enabled": false}` in the developer's config or the project's."""
    if os.environ.get(SWITCH_ENV, "").strip().lower() in {"0", "off", "false", "no"}:
        return False
    from android_workflow.autonomy import user_config_path

    for path in ([Path(target) / ".ai" / "android-workflow.json"] if target else []) + [user_config_path()]:
        section = _read(path).get("retro")
        if isinstance(section, dict) and section.get("enabled") is False:
            return False
    return True


def kit_commit(kit: Path = KIT_ROOT) -> str:
    head = _git(kit, "rev-parse", "--short", "HEAD") or "unknown"
    dirty = _git(kit, "status", "--porcelain", "--", "skills", "bin", "tools")
    return head + ("+dirty" if dirty else "")


def main_checkout(target: Path) -> Path:
    common = _git(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).parent if common else Path(target).resolve()


def _salt(store: Path) -> str:
    path = store / "salt"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        store.mkdir(parents=True, exist_ok=True)
        value = secrets.token_hex(16)
        path.write_text(value + "\n", encoding="utf-8")
        return value


def app_hash(target: Path, store: Path) -> str:
    """The app as a salted hash of its remote (else its main checkout): the same in every worktree."""
    main = main_checkout(target)
    origin = _git(main, "remote", "get-url", "origin") or str(main)
    return hashlib.sha256((_salt(store) + "\n" + origin).encode("utf-8")).hexdigest()[:12]


def run_key(app: str, workflow: str, folder: str, store: Path) -> str:
    return hashlib.sha256(f"{_salt(store)}\n{app}\n{workflow}\n{folder}".encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- what names an app

def _strings_app_name(root: Path) -> list[str]:
    found = []
    for path in list(root.glob("*/src/main/res/values/strings.xml"))[:6]:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        match = re.search(r'<string name="app_name"[^>]*>([^<]{2,60})</string>', text)
        if match and not match.group(1).startswith("@"):
            found.append(match.group(1).strip())
    return found


def identifiers(target: Path) -> list[str]:
    """Words that name this app: its application id and its distinctive parts, the repository's name and
    owner, the launcher label. Used to scrub notes and to refuse a kit change that names the app."""
    main = main_checkout(target)
    names: set[str] = set()
    config = _read(main / ".ai" / "android-workflow.json")
    application_id = str((config.get("device") or {}).get("application_id") or "").strip()
    if application_id:
        names.add(application_id)
        names.update(part for part in application_id.split(".") if _distinct(part))
    origin = _git(main, "remote", "get-url", "origin")
    match = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?$", origin)
    if match and not origin.startswith(("/", "file:")):  # a local path is no name of the app
        names.update({match.group(1), match.group(2)})
        names.update(part for part in re.split(r"[-_.]", match.group(1)) + re.split(r"[-_.]", match.group(2))
                     if _distinct(part))
    names.add(main.name)
    names.update(part for part in re.split(r"[-_.]", main.name) if _distinct(part))
    for label in _strings_app_name(main):
        names.add(label)
    return sorted(name for name in names if len(name) >= 3 and name.lower() not in GENERIC_WORDS)


def ticket_prefixes(target: Path) -> list[str]:
    """Ticket key prefixes of this app's runs (folder names like ABC-123): a kit change never quotes one."""
    root = main_checkout(target) / ".ai" / "workflow"
    found = set()
    for folder in list(root.glob("*")) + list(root.glob("_archive/*")):
        match = re.match(r"^([A-Z][A-Z0-9]{1,9})-\d+", folder.name)
        if match and match.group(1) not in {"PR", "BUG"}:
            found.add(match.group(1))
    return sorted(found)


def _eval_workspace(path: Path) -> bool:
    """A synthetic app an eval prepared (`<state>/ws/<name>/<fixture>`, next to `<state>/evals`), also when
    that eval ran with another ANDROID_WORKFLOW_STATE_HOME than this process."""
    return any(parent.name == "ws" and (parent.parent / "evals").is_dir() for parent in path.resolve().parents)


def known_apps() -> list[Path]:
    """Every app checkout the office has seen on this machine (one per main checkout)."""
    try:
        from android_workflow.hub import INDEX_JSON, hub_dir

        index = _read(hub_dir() / INDEX_JSON)
    except Exception:  # noqa: BLE001 - the office is optional
        return []
    seen: dict[str, Path] = {}
    scratch = state_home().resolve()  # eval workspaces and base checkouts: the kit's own, not an app
    for app in (index.get("apps") or {}).values():
        path = Path(str((app or {}).get("path") or ""))
        # A folder left behind by a removed worktree is no checkout: its name would read as an app's.
        if (path.is_dir() and scratch not in path.resolve().parents and not _eval_workspace(path)
                and _git(path, "rev-parse", "--git-common-dir")):
            seen.setdefault(str(main_checkout(path)), main_checkout(path))
    return list(seen.values())


# ---------------------------------------------------------------- building a record

def detect_workflow(agent_dir: Path) -> str:
    if (agent_dir / "review-state.json").is_file():
        return "review"
    if (agent_dir / "triage-state.json").is_file() or (agent_dir / "bug-report.json").is_file():
        return "triage"
    return "development"


def _stages(agent_dir: Path) -> dict[str, dict[str, Any]]:
    metrics = _read(agent_dir / "stage-metrics.json").get("stages") or {}
    state = _read(agent_dir / "run-state.json").get("stages") or {}
    out: dict[str, dict[str, Any]] = {}
    for code in sorted(set(metrics) | set(state)):
        name = STAGE_NAMES.get(code)
        if not name:
            continue
        item = metrics.get(code) if isinstance(metrics.get(code), dict) else {}
        entry = {
            "status": _word((state.get(code) or {}).get("status") or item.get("status")),
            "attempts": _int(item.get("attempts")),
            "seconds": round(item["wall_time_seconds"]) if isinstance(item.get("wall_time_seconds"), (int, float)) else None,
            "tokens": _int(item.get("tokens")),
            "reasons": _reasons(item.get("attempt_reasons")),
        }
        out[name] = {key: value for key, value in entry.items() if value is not None}
    return out


def _reasons(raw: Any) -> dict[str, int] | None:
    """Why each attempt ran (`attempt_reasons` in stage-metrics.json): fixed words and counts only."""
    if not isinstance(raw, dict):
        return None
    kept = {key: value for key, value in raw.items()
            if key in ATTEMPT_REASONS and isinstance(value, int) and not isinstance(value, bool) and value > 0}
    return kept or None


def _decisions(agent_dir: Path) -> dict[str, int]:
    """Decision categories, counted once per transition (`next` is asked again while waiting)."""
    counts: Counter[str] = Counter()
    previous: tuple[str, str] | None = None
    for name in ("decisions.jsonl", "review-decisions.jsonl", "triage-decisions.jsonl"):
        for item in _lines(agent_dir / name):
            current = (str(item.get("next") or ""), str(item.get("why") or ""))
            if current == previous:
                continue
            previous = current
            for kind, pattern, signal in DECISION_SIGNALS:
                if current[0] == kind and pattern.search(current[1]):
                    counts[signal] += 1
                    break
    return dict(counts)


def _history_count(agent_dir: Path, stage: str, verdicts: set[str]) -> int:
    stage_state = (_read(agent_dir / "run-state.json").get("stages") or {}).get(stage) or {}
    return sum(1 for item in stage_state.get("history") or [] if isinstance(item, dict) and item.get("verdict") in verdicts)


def _verdict(agent_dir: Path, stage: str) -> str | None:
    try:
        from android_workflow.cli import recorded_verdict

        return _word(recorded_verdict(agent_dir, stage))
    except Exception:  # noqa: BLE001 - a record never fails a command
        return None


def _review_counts(review: dict[str, Any]) -> dict[str, int]:
    threads = [item for item in review.get("threads") or [] if isinstance(item, dict)]
    acceptance = [item for item in review.get("acceptance") or [] if isinstance(item, dict)]
    counts = {
        "blocking": len(review.get("blocking") or []),
        "concerns": len(review.get("concerns") or []),
        "suggestions": len(review.get("suggestions") or []),
        "threads": len(threads),
        "threads_addressed": sum(1 for item in threads if item.get("addressed") is True),
        "threads_unaddressed": sum(1 for item in threads if item.get("addressed") is False),
        "ac_met": sum(1 for item in acceptance if item.get("status") == "met"),
        "ac_unmet": sum(1 for item in acceptance if item.get("status") == "unmet"),
        "ac_unverified": sum(1 for item in acceptance if item.get("status") == "unverified"),
    }
    return {key: value for key, value in counts.items() if value}


FLOW_CAUSES = frozenset({"step", "device", "timeout", "app_crash", "flow", "account", "events"})


def _flow_causes(flows: Any) -> dict[str, int] | None:
    """Why the replay's flows failed, by the fixed cause `replay` gives each one: counts only."""
    counts = Counter(str(item.get("cause")) for item in flows or []
                     if isinstance(item, dict) and item.get("status") == "failed" and item.get("cause") in FLOW_CAUSES)
    return dict(sorted(counts.items())) or None


def _replay(agent_dir: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for phase in ("before", "after"):
        # The new build's replay is `replay.json` (replay.REPLAY_FILE); the base build's, `replay-before.json`.
        replay = _read(agent_dir / ("replay.json" if phase == "after" else f"replay-{phase}.json"))
        if not replay:
            continue
        out[phase] = {key: value for key, value in {
            "status": _word(replay.get("status")),
            "cause": _word(replay.get("cause")),
            "flows": len(replay.get("flows") or []),
            "missing": len(replay.get("missing") or []),
            "identical_to_before": len(replay.get("identical_to_before") or []),
            "video_missing": len(replay.get("video_missing") or []),
            "video_unmapped": len(replay.get("video_unmapped") or []),
            "causes": _flow_causes(replay.get("flows")),
            "failure_videos": sum(1 for item in replay.get("flows") or [] if isinstance(item, dict) and item.get("failure_video")),
            "over_budget": bool(replay.get("over_budget")),
            "host_slept_seconds": _int(replay.get("host_slept_seconds")),
            "seconds": round(replay["duration_seconds"]) if isinstance(replay.get("duration_seconds"), (int, float)) else None,
        }.items() if value not in (None, 0, False)}
    return out


def _evidence_counts(agent_dir: Path, spec: dict[str, Any]) -> dict[str, int]:
    """How the AC were to be captured (video, still, events, none) and how many clips and stills the new
    build filed: counts only."""
    try:
        from android_workflow.video import evidence_plan

        plan = Counter(evidence_plan(spec)["by_ac"].values()) if spec.get("acceptance_criteria") else Counter()
    except Exception:  # noqa: BLE001
        plan = Counter()
    after = agent_dir / "media" / "after"
    files = list(after.iterdir()) if after.is_dir() else []
    out = {**{f"ac_{kind}": count for kind, count in plan.items()},
           "clips": sum(1 for path in files if path.suffix.lower() in {".mp4", ".webm"}),
           "stills": sum(1 for path in files if path.suffix.lower() == ".png")}
    return {key: value for key, value in out.items() if value}


def _pr(agent_dir: Path) -> dict[str, Any]:
    watch = _read(agent_dir / "pr-watch.json")
    events = [item for item in _lines(agent_dir / EVENTS_FILE) if item.get("kind") == "pr_feedback"]
    if not watch and not events:
        return {}
    handled = [item for item in (watch.get("handled") or {}).values() if isinstance(item, dict)]
    ci = Counter(_word(value) for value in (watch.get("ci") or {}).values())
    totals: Counter[str] = Counter()
    for event in events:
        for key in ("changes", "change_items", "device_changes", "answered", "skipped", "ask_user", "rerequest"):
            totals[key] += _int(event.get(key)) or 0
    out = {
        "watch_rounds": _int(watch.get("rounds")),
        "comments_replied": sum(1 for item in handled if item.get("how") == "replied"),
        "comments_skipped": sum(1 for item in handled if item.get("how") == "skipped"),
        "ci_ours": ci.get("ours", 0), "ci_unrelated": ci.get("unrelated", 0), "ci_rerun": ci.get("rerun", 0),
        "feedback_rounds": len(events),
        **dict(totals),
    }
    return {key: value for key, value in out.items() if value}


def _notes(agent_dir: Path) -> list[dict[str, Any]]:
    notes = _read(agent_dir / NOTES_FILE).get("notes") or []
    return [item for item in notes if isinstance(item, dict)][:MAX_NOTES]


def _development(agent_dir: Path, outcome: str | None) -> dict[str, Any]:
    spec = _read(agent_dir / "ticket-spec.json")
    state = _read(agent_dir / "run-state.json")
    gate = _read(agent_dir / "gate-report.json")
    delivery = _read(agent_dir / "delivery.json")
    pr = delivery.get("pr") if isinstance(delivery.get("pr"), dict) else {}
    try:
        from android_workflow.cli import SURFACES

        surfaces = set(SURFACES)
    except Exception:  # noqa: BLE001
        surfaces = set()
    gate_failures = sum(1 for item in gate.get("prior_runs") or [] if isinstance(item, dict) and item.get("status") == "failed")
    gate_failures += 1 if gate.get("status") == "failed" else 0
    if not outcome:
        watch = _read(agent_dir / "pr-watch.json")
        if watch.get("ended") in {"merged", "closed"}:
            outcome = watch["ended"]
        elif (agent_dir / "pr-watch.json").is_file():
            outcome = "pr_open"
        elif pr.get("draft"):
            outcome = "draft"
        elif delivery and not pr:
            outcome = "no_pr"
        elif state.get("status") == "completed":
            outcome = "completed"
        else:
            outcome = "unfinished"
    return {
        "ticket_type": _word(spec.get("type"), TICKET_TYPES),
        "level": _word(spec.get("level"), LEVELS),
        "risk": _word(spec.get("risk"), RISKS),
        "surfaces": sorted(item for item in spec.get("surfaces") or [] if item in surfaces),
        # Only the count: an unknown name is free text an agent wrote. Before `parse_surfaces` refused them,
        # one such name ("ui|analytics") dropped the Device from the route without a word.
        "invalid_surfaces": sum(1 for item in spec.get("surfaces") or [] if item not in surfaces) if surfaces else 0,
        "device_from_diff": bool(spec.get("device_from_diff")),
        "acceptance_criteria": len(spec.get("acceptance_criteria") or []),
        "outcome": outcome,
        "draft": bool(pr.get("draft") or (state.get("draft") or {}).get("issues")),
        "verdicts": {key: value for key, value in {
            "gate": _word(gate.get("status")), "review": _verdict(agent_dir, "T6"),
            "device": _verdict(agent_dir, "T7") if (agent_dir / "device-report.md").is_file() else None,
        }.items() if value},
        "rounds": {key: value for key, value in {
            "gate_failures": gate_failures,
            "review_changes_requested": _history_count(agent_dir, "T6", {"changes_requested"}),
            "device_not_passed": _history_count(agent_dir, "T7", {"fail", "partial", "blocked"}),
        }.items() if value},
        "review": _review_counts(_read(agent_dir / "review.json")),
        "evidence": _evidence_counts(agent_dir, spec),
        "replay": _replay(agent_dir),
        "pr": _pr(agent_dir),
    }


def _review(agent_dir: Path, outcome: str | None) -> dict[str, Any]:
    state = _read(agent_dir / "review-state.json")
    posted = [item for item in state.get("posted") or [] if isinstance(item, dict)]
    events = Counter(_word(item.get("event")) for item in posted)
    media = _read(agent_dir / "media-review.json")
    return {
        # The PR's own fate (merged, closed) is the author's, not our review's.
        "outcome": outcome if outcome in {"posted", "unposted", "unfinished"} else ("posted" if posted else "unposted"),
        "rounds": _int(state.get("round")),
        "published_reviews": sum(events[name] for name in ("approve", "comment", "request_changes")),
        "posted": {key: value for key, value in {
            "reviews": len(posted), "comments": sum(_int(item.get("comments")) or 0 for item in posted),
            "approve": events.get("approve", 0), "comment": events.get("comment", 0),
            "request_changes": events.get("request_changes", 0),
            "threads_resolved": len(state.get("resolved_threads") or []),
            "thread_replies": len(state.get("thread_replies") or []),
        }.items() if value},
        "ticket_skipped": bool(state.get("ticket_skipped")),
        "verdicts": {key: value for key, value in {
            "review": _word(_read(agent_dir / "review.json").get("status")),
            "media": _word(media.get("status")) if media else None,
            "device": _verdict(agent_dir, "T7") if (agent_dir / "device-report.md").is_file() else None,
        }.items() if value},
        "review": _review_counts(_read(agent_dir / "review.json")),
        "replay": _replay(agent_dir),
    }


def _triage(agent_dir: Path, outcome: str | None) -> dict[str, Any]:
    state = _read(agent_dir / "triage-state.json")
    try:
        from android_workflow.triage import repro_status

        repro = repro_status(agent_dir)
    except Exception:  # noqa: BLE001
        repro = None
    posted = state.get("posted") if isinstance(state.get("posted"), dict) else {}
    if outcome not in {"posted", "unposted", "skipped"}:
        outcome = "posted" if posted.get("draft_id") else ("skipped" if state.get("post_skipped") else "unposted")
    return {
        "outcome": outcome,
        "repro": _word(repro),
        "repro_skipped": bool(state.get("repro_skipped")),
        "cause_written": (agent_dir / "cause.md").is_file(),
        "planned": (agent_dir / "plan.md").is_file(),
        "replied": bool(state.get("replied")),
        "replay": _replay(agent_dir),
    }


MODEL = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def run_started(agent_dir: Path) -> float | None:
    """When the run began: its state file's `created_at`, else the oldest file in its folder."""
    for name in ("run-state.json", "review-state.json", "triage-state.json"):
        created = _int(_read(agent_dir / name).get("created_at"))
        if created:
            return float(created)
    try:
        times = [path.stat().st_mtime for path in agent_dir.iterdir() if path.is_file()]
    except OSError:
        return None
    return min(times) if times else None


def prices(target: Path | None) -> dict[str, dict[str, float]]:
    """US$ per million tokens per model: the kit's table, then the developer's config, then the project's."""
    from android_workflow.autonomy import user_config_path
    from android_workflow.usage import DEFAULT_PRICES

    table = {model: dict(rate) for model, rate in DEFAULT_PRICES.items()}
    for path in [user_config_path()] + ([Path(target) / ".ai" / "android-workflow.json"] if target else []):
        section = _read(path).get("cost")
        given = section.get("prices_per_mtok") if isinstance(section, dict) else None
        if isinstance(given, dict):
            for model, rate in given.items():
                if isinstance(rate, dict):
                    table[str(model)] = {**table.get(str(model), {}), **rate}
    return table


def _retain_claude_usage(cost: dict, previous: dict) -> None:
    """A checkpoint may time out mid-scan. Keep the latest available count for each stage."""
    if not cost.get("incomplete"):
        return
    for field in ("stages", "attempts"):
        for key, stage in (previous.get(field) or {}).items():
            if stage.get("host") != "claude":
                continue
            current = cost.setdefault(field, {})
            if (stage.get("requests") or 0) > (current.get(key) or {}).get("requests", 0):
                current[key] = stage
    stages = cost["stages"]
    priced = [stage["cost_usd"] for stage in stages.values() if stage.get("cost_usd") is not None]
    cost["cost_usd"] = round(sum(priced), 4) if priced else None
    cost["unpriced"] = [key for key, stage in stages.items() if stage.get("cost_usd") is None]
    cost["processed_tokens"] = sum(sum(stage["processed_tokens"].values()) for stage in stages.values())
    cost["processed_tokens"] += sum(((cost.get("codex") or {}).get("tokens") or {}).values())


def record_cost(target: Path, agent_dir: Path, budget: float | None = None) -> dict[str, Any] | None:
    """Measure what the run cost from the hosts' transcripts and keep it as `cost` in its stage-metrics.json.
    Never raises; None when nothing was found (the file is then left as it was)."""
    try:
        from android_workflow.cli import run_lock
        from android_workflow.usage import run_cost

        since = run_started(agent_dir)
        if since is None:
            return None
        ident = development_run_id(agent_dir)
        review_started = _int(_read(agent_dir / "review-state.json").get("usage_started_at"))
        if review_started:
            since = min(since, review_started)
        options = {"budget": budget} if budget is not None else {}
        cost = run_cost(Path(target), agent_dir, since, prices(target), **options)
        if not cost:
            return None
        if review_started:
            cost["usage_started_at"] = review_started
        path = agent_dir / "stage-metrics.json"
        if not agent_dir.is_dir():
            return None
        with run_lock(target, agent_dir):
            if development_run_id(agent_dir) != ident:
                return None
            metrics = _read(path) if path.exists() else {"schema_version": 1, "stages": {}}
            preceding = metrics.get("cost") or {}
            if (preceding.get("measured_at") or 0) > (cost.get("measured_at") or time.time()):
                return preceding
            _retain_claude_usage(cost, preceding)
            earlier = _codex_cost(preceding.get("codex"))
            current = cost.get("codex")
            # Once a session is known to be shared, the old total may already include its tokens.
            if earlier and (not current or (current.get("partial") and not current.get("coordination"))):
                earlier_total = sum(earlier["tokens"].values())
                current_total = sum((current or {}).get("tokens", {}).values())
                if earlier_total > current_total or (not current and earlier.get("coordination")):
                    cost["codex"] = {**earlier, "partial": True}
                    cost["processed_tokens"] += earlier_total - current_total
            if latest := cost.get("codex"):
                shared = dict((earlier or {}).get("coordination") or {})
                for key, values in ((current or {}).get("coordination") or {}).items():
                    if values["requests"] >= (shared.get(key) or {}).get("requests", 0):
                        shared[key] = values
                if shared:
                    latest["coordination"] = shared
            metrics["cost"] = cost
            _write(path, metrics)
        return cost
    except Exception:  # noqa: BLE001 - a host's file format changed: the run goes on without a cost
        return None


def _cost(agent_dir: Path) -> dict[str, Any] | None:
    """The record's copy of stage-metrics.json `cost`: numbers and stage names only."""
    cost = _read(agent_dir / "stage-metrics.json").get("cost")
    if not isinstance(cost, dict) or not isinstance(cost.get("stages"), dict):
        return None
    stages = {}
    for code, item in cost["stages"].items():
        name = _word(STAGE_NAMES.get(code, code))
        if not name or not isinstance(item, dict):
            continue
        tokens = item.get("processed_tokens") if isinstance(item.get("processed_tokens"), dict) else {}
        entry = {
            "usd": round(float(item["cost_usd"]), 4) if isinstance(item.get("cost_usd"), (int, float)) else None,
            "tokens": {kind: _int(value) for kind, value in tokens.items() if _word(kind) and _int(value) is not None},
            "requests": _int(item.get("requests")),
            "model": item.get("model") if isinstance(item.get("model"), str) and MODEL.match(item["model"]) else None,
            "host": _word(item.get("host"), ("claude", "codex")),
        }
        stages[name] = {key: value for key, value in entry.items() if value not in (None, {})}
    codex = _codex_cost(cost.get("codex"))
    if not stages and not codex:
        return None
    usd = cost.get("cost_usd")
    return {
        "usd": round(float(usd), 4) if isinstance(usd, (int, float)) else None,
        "tokens": _int(cost.get("processed_tokens")),
        "stages": stages,
        **({"claude_stages_attributed": True} if cost.get("claude_stages_attributed") is True else {}),
        "unpriced": sorted(name for name in (_word(STAGE_NAMES.get(code, code)) for code in cost.get("unpriced") or [])
                           if name),
        **({"codex": codex} if codex else {}),
        **({"attempts": attempts} if (attempts := _cost_attempts(cost.get("attempts"))) else {}),
        **({"usage_started_at": start} if (start := _int(cost.get("usage_started_at"))) else {}),
        **({"measured_at": at} if (at := _int(cost.get("measured_at"))) else {}),
        **({"incomplete": True} if cost.get("incomplete") else {}),
    }


def _cost_attempts(value: Any) -> dict[str, Any]:
    attempts = {}
    for ident, item in (value.items() if isinstance(value, dict) else ()):
        if not re.fullmatch(r"[0-9a-f]{32}", ident) or not isinstance(item, dict):
            continue
        stage = item.get("stage")
        stage = (_word(STAGE_NAMES.get(stage, stage)) if isinstance(stage, str) else None) or "unattributed"
        head = item.get("head")
        counters = _cost_counts(item, ("input", "cache_read", "output", "cache_write_5m", "cache_write_1h"))
        if counters:
            attempts[ident] = {**counters, "stage": stage, **({"head": head} if isinstance(head, str)
                                and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) else {})}
    return attempts


def _cost_counts(value: Any, kinds: tuple[str, ...]) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not isinstance(value.get("tokens"), dict):
        return None

    def tokens(counts: dict) -> dict:
        return {kind: counts[kind] for kind in kinds if type(counts.get(kind)) is int and counts[kind] >= 0}

    credits = value.get("credits")
    models = value.get("models") or {}
    return {
        "tokens": tokens(value["tokens"]),
        "requests": _int(value.get("requests")) or 0,
        "credits": credits if isinstance(credits, (int, float)) and math.isfinite(credits) and credits >= 0 else None,
        "models": {name: tokens(counts) for name, counts in models.items()
                   if MODEL.fullmatch(name) and isinstance(counts, dict)} if isinstance(models, dict) else {},
        **({"usd": round(float(usd), 4)} if isinstance(usd := value.get("usd"), (int, float))
           and math.isfinite(usd) and usd >= 0 else {}),
    }


def _codex_cost(value: Any) -> dict[str, Any] | None:
    from android_workflow.codex_usage import KINDS

    if (cost := _cost_counts(value, KINDS)) is None:
        return None
    stages = value.get("stages")
    clean_stages = {label: counters for name, item in (stages.items() if isinstance(stages, dict) else ())
                    if (label := _word(STAGE_NAMES.get(name, name))) and (counters := _cost_counts(item, KINDS))}
    shared = value.get("coordination")
    coordination = {ident: {**counters, "at": at} for ident, item in (shared.items() if isinstance(shared, dict) else ())
                    if re.fullmatch(r"[0-9a-f]{16}", ident)
                    and (counters := _cost_counts(item, KINDS)) and (at := _int(item.get("at")))}
    return {**cost, "partial": value.get("partial") is True,
            **({"stages": clean_stages} if clean_stages else {}),
            **({"coordination": coordination} if coordination else {}),
            **({"attempts": attempts} if (attempts := _cost_attempts(value.get("attempts"))) else {})}


def build_record(agent_dir: Path, workflow: str, outcome: str | None, app: str, key: str) -> dict[str, Any]:
    body = {"development": _development, "review": _review, "triage": _triage}[workflow](agent_dir, outcome)
    if body.get("outcome") not in OUTCOMES:
        body["outcome"] = "unfinished"
    record = {
        "schema_version": SCHEMA_VERSION,
        "key": key,
        "workflow": workflow,
        "app": app,
        "kit": kit_commit(),
        "captured_at": int(time.time()),
        "started_at": _int(_read(agent_dir / "run-state.json").get("created_at")),
        **body,
        "stages": _stages(agent_dir),
        "decisions": _decisions(agent_dir),
        "notes": _notes(agent_dir),
    }
    from android_workflow.friction import friction_counts, gripes

    found_gripes = [{key: item[key] for key in ("stage", "cause", "text", "step", "fix", "cost_turns", "seen")
                     if key in item} for item in gripes(agent_dir)]
    if found_gripes:
        record["gripes"] = found_gripes  # optional: what the agents themselves said got in their way
    friction = friction_counts(agent_dir)
    if friction:
        record["friction"] = friction  # optional: per stage, what its transcript shows (counts only)
    cost = _cost(agent_dir)
    if cost:
        record["cost"] = cost  # optional: records written before it was measured have none
    from android_workflow.host_sleep import MIN_SECONDS, slept_seconds

    started = record.get("started_at") or run_started(agent_dir)
    slept = slept_seconds(started, record["captured_at"])
    if slept and slept >= MIN_SECONDS:
        record["host_slept_seconds"] = slept  # the stages' wall-clock times include it: nothing ran then
    record["signals"] = signals(record)
    return record


def signals(record: dict[str, Any]) -> list[str]:
    """The record's problems, as ids `report` can count across runs."""
    found: set[str] = set(record.get("decisions") or {})
    found.discard("ask.open_pr_policy")  # the developer's own policy, not a problem
    rounds = record.get("rounds") if isinstance(record.get("rounds"), dict) else {}
    if rounds.get("gate_failures"):
        found.add("gate.failed")
    if rounds.get("review_changes_requested"):
        found.add("review.changes_requested")
    if rounds.get("device_not_passed"):
        found.add("device.not_passed")
    if record.get("invalid_surfaces"):
        found.add("spec.invalid_surface")
    if record.get("device_from_diff"):
        found.add("spec.device_from_diff")  # the Planner's surfaces left the Device out of a change it can see
    verdicts = record.get("verdicts") or {}
    if verdicts.get("device") in {"partial", "blocked", "fail"}:
        found.add(f"device.{verdicts['device']}")
    review = record.get("review") or {}
    if review.get("threads_unaddressed"):
        found.add("review.unaddressed_threads")
    pr = record.get("pr") or {}
    if pr.get("change_items") or pr.get("changes"):
        found.add("review.escape")  # a human asked for a change our Reviewer approved
    if pr.get("ci_ours"):
        found.add("ci.ours")
    if record.get("host_slept_seconds"):
        found.add("host.slept")  # the run's times include the Mac's sleep: leave it out of timing comparisons
    for phase, replay in (record.get("replay") or {}).items():
        if replay.get("host_slept_seconds"):
            found.add("host.slept")
    if pr.get("ask_user"):
        found.add("pr.ask_user")
    for phase, replay in (record.get("replay") or {}).items():
        if replay.get("status") and replay["status"] not in {"replayed", "passed", "ok"}:
            found.add(f"replay.{phase}.{replay.get('cause') or replay['status']}")
        if replay.get("over_budget"):
            found.add(f"replay.{phase}.over_budget")
        if replay.get("missing"):
            found.add(f"replay.{phase}.missing_captures")
        for cause in replay.get("causes") or {}:
            found.add(f"replay.{phase}.flow_{cause}")  # a flow failed this way: step, device, flow (lint)…
        if replay.get("video_missing") or replay.get("video_unmapped"):
            found.add("device.video_missing")  # a behavior AC proved by stills, or not at all
    for name, stage in (record.get("stages") or {}).items():
        if name not in {"reviewer", "device", "implementer", "gate", "pr_watcher"}:
            reasons = stage.get("reasons")
            if isinstance(reasons, dict):
                if reasons.get("rework"):  # the last round failed or was refused: real rework
                    found.add(f"stage.{name}.retried")
            elif (stage.get("attempts") or 0) > 1:
                # Captured before attempt reasons existed: ran more than once, why unknown.
                found.add(f"stage.{name}.repeated")
        if stage.get("status") in {"failed", "blocked"}:
            found.add(f"stage.{name}.{stage['status']}")
    workflow = record.get("workflow")
    outcome = record.get("outcome")
    if workflow == "development" and outcome in {"closed", "draft"}:
        found.add(f"outcome.{outcome}")
    if workflow == "development" and record.get("draft"):
        found.add("outcome.draft")
    if workflow == "review":
        if outcome == "unposted":
            found.add("review.not_posted")
        if (record.get("posted") or {}).get("request_changes"):
            found.add("review.request_changes")
    if workflow == "triage":
        if record.get("repro") in {"not_reproduced", "blocked", "no_ui_path"}:
            found.add(f"triage.{record['repro']}")
        if record.get("repro_skipped"):
            found.add("triage.repro_skipped")
        if outcome == "unposted":
            found.add("triage.not_posted")
    for note in record.get("notes") or []:
        found.add(f"note.{note.get('stage')}.{note.get('cause')}")
    from android_workflow.friction import friction_signals

    found.update(friction_signals(record))
    return sorted(found)


# ---------------------------------------------------------------- capture, notes, events

def _agent_dir(target: Path) -> Path:
    from android_workflow.paths import run_dir

    return run_dir(target)


def prune(store: Path, keep_days: int = KEEP_DAYS) -> int:
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for path in (store / "runs").glob("*.json"):
        if (_int(_read(path).get("captured_at")) or 0) < cutoff:
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def capture(target: Path, agent_dir: Path | None = None, outcome: str | None = None, store: Path | None = None,
            workflow: str | None = None, cost_budget: float | None = None) -> dict[str, Any]:
    """Write (or refresh) this run's record. Same run, same key: a later capture replaces the earlier one."""
    from android_workflow.dashboard_live import refresh
    from android_workflow.cli import run_lock

    target = Path(target)
    if not enabled(target):
        return {"status": "disabled", "why": f"{SWITCH_ENV}=0 or retro.enabled false"}
    agent_dir = Path(agent_dir) if agent_dir else _agent_dir(target)
    if not agent_dir.is_dir():
        return {"status": "no_run", "why": "no run folder to read"}
    folder = store_dir(store)
    workflow = workflow if workflow in WORKFLOWS else detect_workflow(agent_dir)
    outcome = outcome if outcome in OUTCOMES else None
    app = app_hash(target, folder)
    ticket_key = run_key(app, workflow, agent_dir.name, folder)
    ident = development_run_id(agent_dir) if workflow == "development" else None
    key = run_key(app, workflow, ident, folder) if ident else ticket_key
    if cost_budget is None:
        record_cost(target, agent_dir)
    else:
        record_cost(target, agent_dir, budget=cost_budget)
    path = folder / "runs" / f"{key}.json"
    with run_lock(target, agent_dir):
        if workflow == "development" and development_run_id(agent_dir) != ident:
            return {"status": "changed", "why": "another run started in this folder during capture"}
        previous = _read(path)
        if ident and not previous:
            legacy = _read(folder / "runs" / f"{ticket_key}.json")
            if legacy.get("started_at") and legacy["started_at"] == run_started(agent_dir):
                previous = legacy
        if ident and outcome is None and previous.get("outcome") in {"merged", "closed"}:
            outcome = previous["outcome"]
        record = build_record(agent_dir, workflow, outcome, app, key)
        if ident:
            record["ticket_key"] = ticket_key
        if "cost" not in record and previous.get("cost"):
            record["cost"] = previous["cost"]
        _write(path, record)
    pruned = prune(folder)
    refresh(folder, workflow)
    return {"status": "captured", "key": key, "workflow": workflow, "outcome": record["outcome"],
            "signals": record["signals"], "store": str(folder), "pruned": pruned}


def auto_capture(target: Path, agent_dir: Path | None = None, outcome: str | None = None,
                 workflow: str | None = None, cost_budget: float | None = None) -> dict[str, Any] | None:
    """`capture` from a command's end: never raises, never prints, never fails the command."""
    try:
        return capture(target, agent_dir=agent_dir, outcome=outcome, workflow=workflow, cost_budget=cost_budget)
    except Exception as error:  # noqa: BLE001
        return {"status": "error", "why": type(error).__name__}


def checkpoint_cost(target: Path, agent_dir: Path | None = None) -> None:
    """Refresh development spend at a resume or PR action without holding up normal polling."""
    if not os.environ.get("ANDROID_WORKFLOW_NO_USAGE"):
        auto_capture(target, agent_dir=agent_dir, workflow="development", cost_budget=CHECKPOINT_COST_SECONDS)


def capture_worktree(path: Path, outcome: str | None) -> list[dict[str, Any]]:
    """Every run in a worktree that is about to be removed (cleanup, PR merged or closed)."""
    root = Path(path) / ".ai" / "workflow"
    if root.is_dir():
        from android_workflow.rule_mining import auto_collect

        auto_collect(Path(path))  # the worktree's review findings outlive it in the rule-mining store
    results = []
    for agent_dir in sorted(root.glob("*/run-state.json")) + sorted(root.glob("*/review-state.json")):
        folder = agent_dir.parent
        if folder.name.startswith("_") or any(item.get("dir") == str(folder) for item in results):
            continue
        result = auto_capture(Path(path), agent_dir=folder, outcome=outcome)
        if result:
            results.append({**result, "dir": str(folder)})
    return results


def record_event(agent_dir: Path, kind: str, counts: dict[str, int], fingerprint: str | None = None) -> None:
    """A per-round count the run's files overwrite later (a PR round's feedback), kept for the record.
    The same `fingerprint` (the same round validated twice) is counted once."""
    try:
        if fingerprint and any(item.get("fingerprint") == fingerprint for item in _lines(Path(agent_dir) / EVENTS_FILE)):
            return
        entry = {"kind": _word(kind) or "other", "at": int(time.time()),
                 **({"fingerprint": fingerprint} if fingerprint else {}),
                 **{key: int(value) for key, value in counts.items() if _word(key) and isinstance(value, int)}}
        with (Path(agent_dir) / EVENTS_FILE).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, sort_keys=True) + "\n")
    except Exception:  # noqa: BLE001 - never fails the command that records it
        return


def feedback_counts(feedback: dict[str, Any]) -> dict[str, int]:
    changes = [item for item in feedback.get("changes") or [] if isinstance(item, dict)]
    return {
        "changes": len(changes),
        "change_items": sum(len(item.get("items") or []) or 1 for item in changes),
        "device_changes": sum(1 for item in changes if item.get("device")),
        "answered": len(feedback.get("answered") or []),
        "skipped": len(feedback.get("skipped") or []),
        "ask_user": len(feedback.get("ask_user") or []),
        "rerequest": len(feedback.get("rerequest") or []),
    }


def note(target: Path, stage: str, cause: str, text: str, store: Path | None = None) -> dict[str, Any]:
    """A short note on what got in the workflow's way, scrubbed before it is kept, then a fresh capture."""
    stage_word = _word(stage, NOTE_STAGES)
    cause_word = _word(cause, NOTE_CAUSES)
    if not stage_word or not cause_word:
        raise ValueError(f"note needs --stage one of {', '.join(NOTE_STAGES)} and --cause one of {', '.join(NOTE_CAUSES)}")
    agent_dir = _agent_dir(Path(target))
    names = identifiers(Path(target))
    clean, replaced = scrub(" ".join(str(text or "").split())[:1000], names)
    clean = clean[:MAX_NOTE_CHARS].strip()
    left = leftovers(clean, names)
    if left or not clean:
        return {"status": "refused", "why": "the note still looks like it holds a secret, personal data or the app's "
                "name after scrubbing: say it about the workflow, without names, links or code", "kinds": left}
    data = _read(agent_dir / NOTES_FILE)
    notes = [item for item in data.get("notes") or [] if isinstance(item, dict)]
    if len(notes) >= MAX_NOTES:
        return {"status": "refused", "why": f"this run already has {MAX_NOTES} notes: keep the ones that matter most"}
    notes.append({"stage": stage_word, "cause": cause_word, "text": clean, "at": int(time.time())})
    _write(agent_dir / NOTES_FILE, {"notes": notes})
    captured = capture(Path(target), agent_dir=agent_dir, store=store)
    return {"status": "noted", "text": clean, "replaced": replaced, "captured": captured.get("status"),
            "key": captured.get("key")}


# ---------------------------------------------------------------- report and plan

def records(store: Path | None = None, since_days: int | None = None, workflow: str | None = None) -> list[dict[str, Any]]:
    folder = store_dir(store)
    cutoff = time.time() - since_days * 86400 if since_days else 0
    out = []
    for path in sorted((folder / "runs").glob("*.json")):
        record = _read(path)
        if record.get("schema_version") != SCHEMA_VERSION:
            continue
        if (_int(record.get("captured_at")) or 0) < cutoff:
            continue
        if workflow and record.get("workflow") != workflow:
            continue
        out.append(record)
    migrated = {(record["ticket_key"], record["started_at"]) for record in out
                if record.get("ticket_key") and record.get("started_at")}
    return [record for record in out if (record.get("key"), record.get("started_at")) not in migrated]


def eval_cases(kit: Path = KIT_ROOT) -> dict[str, list[str]]:
    """Agent (or skill) → the eval cases that run it."""
    found: dict[str, list[str]] = defaultdict(list)
    for path in sorted((kit / "evals" / "cases").glob("*/case.json")):
        case = _read(path)
        if case.get("agent"):
            found[str(case["agent"])].append(str(case.get("id") or path.parent.name))
    return dict(found)


def targets_for(signal: str) -> tuple[list[str], list[str]]:
    if signal.startswith(("note.", "gripe.", "friction.")):
        stage = signal.split(".")[1]
        agent = NOTE_TARGETS.get(stage, "android-workflow")
        path = SKILL_FILES.get(agent) or f"skills/android-workflow/agents/{agent}.md"
        return [path], [agent]
    for prefix, files, agents in SIGNAL_TARGETS:
        if signal == prefix or signal.startswith(prefix):
            return list(files), list(agents)
    return ["skills/android-workflow/SKILL.md", "skills/android-workflow/execute.md"], []


def report(store: Path | None = None, since_days: int | None = 30, minimum: int = MIN_RUNS,
           workflow: str | None = None, signal: str | None = None, kit: Path = KIT_ROOT) -> dict[str, Any]:
    found = records(store, since_days, workflow)
    by_signal: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in found:
        # Derived again from the record, so a sharper rule applies to past runs too: a `stage.X.retried`
        # kept from before attempt reasons existed becomes `stage.X.repeated` (ran again, why unknown).
        fresh = set(signals(record))
        stored = {item for item in record.get("signals") or []
                  if not (item.startswith("stage.") and item.endswith(".retried")) or item in fresh}
        record["signals"] = sorted(stored | fresh)
        for item in record["signals"]:
            by_signal[item].append(record)
    cases = eval_cases(kit)
    totals = Counter((record.get("workflow"), record.get("outcome")) for record in found)
    result: dict[str, Any] = {
        "store": str(store_dir(store)),
        "since_days": since_days,
        "runs": len(found),
        "apps": len({record.get("app") for record in found}),
        "kits": sorted({str(record.get("kit")) for record in found})[-5:],
        "outcomes": {f"{flow}/{outcome}": count for (flow, outcome), count in sorted(totals.items(), key=str)},
    }
    if signal:
        chosen = by_signal.get(signal, [])
        result["signal"] = signal
        result["records"] = [{key: record.get(key) for key in (
            "key", "workflow", "outcome", "kit", "level", "ticket_type", "surfaces", "verdicts", "rounds", "review",
            "replay", "pr", "posted", "repro", "stages", "cost", "decisions", "notes", "gripes", "friction")
            if record.get(key) not in (None, {}, [])} for record in chosen]
        return result
    candidates, below = [], []
    for name, items in sorted(by_signal.items(), key=lambda pair: (-len(pair[1]), pair[0])):
        files, agents = targets_for(name)
        entry = {
            "signal": name,
            "runs": len(items),
            "share": round(len(items) / max(len(found), 1), 2),
            "apps": len({record.get("app") for record in items}),
            "workflows": sorted({str(record.get("workflow")) for record in items}),
            "kits": sorted({str(record.get("kit")) for record in items})[-3:],
            "files": files,
            "eval_cases": sorted({case for agent in agents for case in cases.get(agent, [])}),
        }
        if name.startswith("note."):
            entry["notes"] = [note_item["text"] for record in items for note_item in record.get("notes") or []
                              if f"note.{note_item.get('stage')}.{note_item.get('cause')}" == name][:5]
        if name.startswith("gripe."):
            said = [item for record in items for item in record.get("gripes") or []
                    if f"gripe.{item.get('stage')}.{item.get('cause')}" == name]
            entry["gripes"] = [item["text"] + (f" (fix: {item['fix']})" if item.get("fix") else "") for item in said][:5]
            entry["turns_lost"] = sum(int(item.get("cost_turns") or 0) * int(item.get("seen") or 1) for item in said)
        if not entry["eval_cases"] and not any(path.startswith("tools/") for path in files):
            entry["uncovered"] = True
        (candidates if len(items) >= minimum else below).append(entry)
    stage_cost: dict[str, dict[str, float]] = {}
    for record in found:
        for name, stage in (record.get("stages") or {}).items():
            cost = stage_cost.setdefault(name, {"runs": 0, "attempts": 0, "seconds": 0, "tokens": 0})
            cost["runs"] += 1
            cost["attempts"] += stage.get("attempts") or 0
            cost["seconds"] += stage.get("seconds") or 0
            cost["tokens"] += stage.get("tokens") or 0
    result["stages"] = {name: {"runs": int(cost["runs"]), "mean_attempts": round(cost["attempts"] / cost["runs"], 2),
                               "mean_minutes": round(cost["seconds"] / cost["runs"] / 60, 1),
                               "mean_tokens": int(cost["tokens"] / cost["runs"])}
                        for name, cost in sorted(stage_cost.items()) if cost["runs"]}
    result["cost"] = cost_summary(found)
    result["minimum"] = minimum
    result["candidates"] = candidates
    result["below_minimum"] = [{"signal": item["signal"], "runs": item["runs"]} for item in below][:20]
    return result


def cost_summary(found: list[dict[str, Any]]) -> dict[str, Any]:
    """US$ per workflow: runs measured, total, mean per run and mean per stage (over the measured runs)."""
    out: dict[str, Any] = {}
    for record in found:
        cost = record.get("cost")
        if not isinstance(cost, dict) or not isinstance(cost.get("usd"), (int, float)):
            continue
        flow = out.setdefault(str(record.get("workflow")), {"runs": 0, "usd": 0.0, "tokens": 0, "stages": {}})
        flow["runs"] += 1
        flow["usd"] += cost["usd"]
        flow["tokens"] += cost.get("tokens") or 0
        for name, stage in (cost.get("stages") or {}).items():
            if isinstance(stage.get("usd"), (int, float)):
                flow["stages"][name] = flow["stages"].get(name, 0.0) + stage["usd"]
    for flow in out.values():
        runs = flow["runs"]
        flow["total_usd"] = round(flow.pop("usd"), 2)
        flow["mean_usd_per_run"] = round(flow["total_usd"] / runs, 2)
        flow["mean_tokens_per_run"] = int(flow.pop("tokens") / runs)
        flow["mean_usd_per_stage"] = {name: round(usd / runs, 2) for name, usd in
                                      sorted(flow.pop("stages").items(), key=lambda pair: -pair[1])}
    return dict(sorted(out.items()))


PLAN_TEMPLATE = """# Workflow improvement plan ({day})

Data: {runs} runs in {apps} app(s), last {since} days, kits {kits}. Store: local only.
Signals seen in {minimum}+ runs are candidates; each item says what would change and how it is proved.

{items}
## Not now

{below}
"""

ITEM_TEMPLATE = """## {index}. {signal}

- Evidence: {runs} of {total} runs ({share:.0%}), {apps} app(s), workflows {workflows}, kits {kits}.{notes}
- Files: {files}
- Eval cases: {cases}
- Cause (from the records): _to fill_
- Deterministic: _to fill: yes, the run artifact and field a CLI check would read, and what it blocks; or no, why only an agent can judge it_
- Change: _to fill: the CLI check when Deterministic is yes, else the smallest instruction change; generic, never an app's name, path, ticket or code_
- Proof: _to fill: which cases run, and the new case when none covers it_
- Risk: _to fill_
"""


def plan(store: Path | None = None, since_days: int | None = 30, minimum: int = MIN_RUNS, limit: int = 3,
         kit: Path = KIT_ROOT) -> dict[str, Any]:
    data = report(store, since_days, minimum, kit=kit)
    day = datetime.now().strftime("%Y%m%d")
    path = store_dir(store) / "plans" / f"{day}.md"
    chosen = data["candidates"][:limit]
    items = "\n".join(ITEM_TEMPLATE.format(
        index=index, signal=item["signal"], runs=item["runs"], total=data["runs"], share=item["share"],
        apps=item["apps"], workflows=", ".join(item["workflows"]), kits=", ".join(item["kits"]),
        notes=(("\n- Notes: " + " | ".join(item["notes"])) if item.get("notes") else "")
        + (("\n- Gripes: " + " | ".join(item["gripes"]) + f" ({item.get('turns_lost', 0)} turns lost)")
           if item.get("gripes") else ""),
        files=", ".join(f"`{name}`" for name in item["files"]),
        cases=", ".join(item["eval_cases"]) or "none: add one (skills/eval-playbook/SKILL.md, Add a case)",
    ) for index, item in enumerate(chosen, 1)) or "No signal reached the minimum: nothing to change yet.\n"
    below = "\n".join(f"- {item['signal']}: {item['runs']} run(s)" for item in data["below_minimum"]) or "- nothing"
    text = PLAN_TEMPLATE.format(day=day, runs=data["runs"], apps=data["apps"], since=since_days or "all",
                                kits=", ".join(data["kits"]) or "none", minimum=minimum, items=items, below=below)
    if path.exists():
        return {"status": "exists", "plan_file": str(path), "candidates": chosen,
                "next": "the plan of today is already written: read it and fill it instead of starting another"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return {"status": "written", "plan_file": str(path), "candidates": chosen, "runs": data["runs"]}


# ---------------------------------------------------------------- guard

TEST_PATH = re.compile(r"(^|/)tests?/|_test\.py$|(^|/)test_[\w]+\.py$|(^|/)evals/cases/[^/]+/(?!case\.json)")


def _changed(kit: Path) -> list[tuple[str, int, str]]:
    """Added lines of the kit's uncommitted change, untracked files included: (path, line, text)."""
    out: list[tuple[str, int, str]] = []
    diff = _git(kit, "diff", "HEAD", "--unified=0", "--no-color")
    current, line_no = "", 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else ""
        elif line.startswith("@@"):
            match = re.search(r"\+(\d+)", line)
            line_no = int(match.group(1)) if match else 0
        elif line.startswith("+") and current:
            out.append((current, line_no, line[1:]))
            line_no += 1
    for name in _git(kit, "ls-files", "--others", "--exclude-standard").splitlines():
        path = kit / name
        if path.is_file() and path.stat().st_size <= 1_000_000:
            try:
                for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    out.append((name, number, text))
            except (OSError, UnicodeDecodeError):
                continue
    return out


def _tracked(kit: Path) -> list[tuple[str, int, str]]:
    out = []
    for name in _git(kit, "ls-files").splitlines():
        path = kit / name
        if not path.is_file() or path.stat().st_size > 1_000_000:
            continue
        try:
            for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                out.append((name, number, text))
        except (OSError, UnicodeDecodeError):
            continue
    return out


def guard(kit: Path = KIT_ROOT, apps: Iterable[Path] = (), whole: bool = False) -> dict[str, Any]:
    """Refuse a kit change that names an app the workflow ran on (its id, repository, label, ticket keys)
    or holds a secret or personal data. `whole` reads every tracked file instead of the change."""
    app_paths = list(apps) or known_apps()
    names: set[str] = set()
    prefixes: set[str] = set()
    for app in app_paths:
        names.update(identifiers(app))
        prefixes.update(ticket_prefixes(app))
    word = re.compile(r"(?i)(?<![\w])(?:" + "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
                      + r")(?![\w])") if names else None
    ticket = re.compile(r"\b(?:" + "|".join(sorted(prefixes)) + r")-\d+\b") if prefixes else None
    findings = []
    for path, line, text in (_tracked(kit) if whole else _changed(kit)):
        kinds = []
        if word and word.search(text):
            kinds.append("app_identifier")
        if ticket and ticket.search(text):
            kinds.append("app_ticket_key")
        if not TEST_PATH.search(path) and secret_findings(text):
            kinds.append("secret_or_personal_data")
        for kind in kinds:
            hint = ""
            if kind == "app_identifier" and word:
                match = word.search(text)
                hint = match.group(0)[:2] + "…" if match else ""
            findings.append({"file": path, "line": line, "kind": kind, **({"hint": hint} if hint else {})})
    return {"status": "failed" if findings else "passed", "scope": "tracked files" if whole else "uncommitted change",
            "apps": len(app_paths), "identifiers": len(names), "ticket_prefixes": len(prefixes),
            "findings": findings[:200],
            **({"next": "rewrite those lines about the workflow, without the app's names, tickets or data"}
               if findings else {})}


# ---------------------------------------------------------------- CLI

def dispatch(args: Any) -> tuple[dict[str, Any], int]:
    action = args.retro_action
    store = getattr(args, "store", None)
    if action == "capture":
        if not args.target:
            raise ValueError("retro capture needs --target")
        result = capture(args.target, outcome=getattr(args, "outcome", None), store=store)
        return result, 0 if result["status"] in {"captured", "disabled"} else 1
    if action == "note":
        if not args.target or not args.text:
            raise ValueError("retro note needs --target, --stage, --cause and --text")
        result = note(args.target, args.stage or "", args.cause or "", args.text, store=store)
        return result, 0 if result["status"] == "noted" else 1
    if action == "gripe":
        if not args.target or not args.text:
            raise ValueError("retro gripe needs --target, --stage, --cause and --text (--step, --fix, --cost optional)")
        from android_workflow.friction import gripe

        result = gripe(args.target, args.stage or "", args.cause or "", args.text, getattr(args, "step", None) or "",
                       getattr(args, "fix", None) or "", getattr(args, "cost", None), store=store)
        return result, 0 if result["status"] in {"kept", "counted"} else 1
    if action == "digest":
        if not args.target or not args.stage:
            raise ValueError("retro digest needs --target and --stage")
        from android_workflow.friction import digest

        return digest(args.target, args.stage, getattr(args, "slice", None)), 0
    if action == "report":
        return report(store, args.since or None, max(1, args.minimum), args.workflow, args.signal), 0
    if action == "plan":
        return plan(store, args.since or None, max(1, args.minimum), max(1, args.limit)), 0
    if action == "guard":
        kit = Path(args.kit).expanduser() if getattr(args, "kit", None) else KIT_ROOT
        result = guard(kit, [Path(item).expanduser() for item in args.app or []], whole=args.all)
        return result, 0 if result["status"] == "passed" else 1
    raise ValueError(f"unknown retro action: {action}")

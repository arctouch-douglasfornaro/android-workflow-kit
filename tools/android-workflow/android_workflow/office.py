"""The office: an isometric, pixel-art page that shows the agents of a run at their desks.

One page for every app and run (`hub.py` writes it, outside any repository): a Project and a
Workflow selector pick the run, and the page loads that run's data script and redraws in place.
The data is rebuilt after every CLI command from the files the run already writes, so it costs no
tokens and needs no server. A browser cannot read sibling files from a local page, so the readable
run files are embedded (size-capped); big Gradle logs are links only. While a run is going the page
reloads its script every two seconds (no reload, an open panel stays open); a small watcher
(``live.py``) keeps it current between commands, so clocks, file edits and new activity show up as
they happen.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from android_workflow import alerts
from android_workflow.paths import current_ticket_id, list_runs, workflow_root

OFFICE_NAME = "office.html"
DATA_NAME = "office-data.js"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VIDEO_SUFFIXES = {".mp4", ".webm"}
MAX_EMBED_BYTES = 80_000

# (stage, role, kind, shirt colour): desks in the order the work flows. A team adds the Tech Lead
# and Implementers 2 and 3 (slices S2, S3; the usual Implementer desk is slice S1).
DESKS = (
    ("T0", "Setup", "agent", "#8e6bd8"),
    ("T3", "Planner", "agent", "#3d8bfd"),
    ("T4L", "Tech Lead", "agent", "#c0392b"),
    ("T4", "Implementer", "agent", "#2fb36d"),
    ("T4:S2", "Implementer 2", "agent", "#1f9e8f"),
    ("T4:S3", "Implementer 3", "agent", "#7cb342"),
    ("T5", "Quality gate", "machine", "#9aa4b2"),
    ("T6", "Reviewer", "agent", "#e8913a"),
    ("T7", "Device", "agent", "#e2557b"),
    ("T8", "Delivery", "agent", "#18a5a7"),
    ("T10", "PR Watcher", "agent", "#5c6bc0"),
)
TEAM_ROLES = {"T4L", "T4:S2", "T4:S3"}
# What each desk opens: (path relative to the run folder, label).
ROLE_FILES = {
    "Orchestrator": (("run-state.json", "Run state"), ("stage-metrics.json", "Time & tokens"),
                     ("stage-log.md", "Stage log"), ("retro-gripes.json", "Agents' gripes")),
    "Setup": (("../../project-profile.md", "Project profile"), ("../../android-workflow.json", "Project overrides")),
    "Planner": (("plan.md", "Plan"), ("ticket-spec.json", "Ticket"), ("change-set-map.json", "Likely files")),
    "Tech Lead": (("team-plan.json", "Team plan"), ("team-report.json", "Who touched what")),
    "Implementer": (("implementation-notes.md", "Notes"), ("skills.json", "Skills"), ("t4-files.json", "Changed files"),
                    ("slices/S1.md", "Slice notes")),
    "Implementer 2": (("slices/S2.md", "Slice notes"),),
    "Implementer 3": (("slices/S3.md", "Slice notes"),),
    "Quality gate": (("gate-report.json", "Gate report"),),
    "Reviewer": (("review.json", "Review"),),
    "Device": (("device-report.md", "Device report"), ("prebuild.json", "Base build")),
    "Delivery": (("pr-description.md", "PR description"), ("delivery.json", "Delivery"),
                 ("commit-message.txt", "Commit message")),
    "PR Watcher": (("pr-watch.json", "PR status"), ("pr-inbox.json", "Comments & checks"),
                   ("pr-feedback.json", "What it decided")),
}
WORKING = {"started", "running"}
FAILED = {"escalated", "failed", "blocked"}


def office_path(target: Path) -> Path:
    return workflow_root(target) / OFFICE_NAME


def _alive(pid: Any) -> bool:
    """True unless `pid` names a process that is gone (an unknown pid counts as alive)."""
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


LIVE_AGENT_SECONDS = 4 * 3600
LIVE_IDLE_SECONDS = 2 * 3600  # an unfinished run nobody touched this long was left behind (a closed session)


def run_status(run: Path, state: dict[str, Any]) -> tuple[str, float | None]:
    """`(status, since)`: the run's status as the office shows it and, when its clock has stopped, when.

    A review whose verdict is posted only follows the PR: `watching`, its clock stopped at the post. Runs
    from before the status existed are read the same way from `review-state.json`."""
    status = str(state.get("status") or "idle")
    if status == "watching":
        return status, _number(state.get("watching_since")) or _number(state.get("updated_at"))
    if status == "completed":
        return status, _number(state.get("finished_at"))
    working = any(isinstance(entry, dict) and str(entry.get("status") or "") in WORKING
                  for entry in (state.get("stages") or {}).values())
    if status in {"running", "awaiting_host"} and not working:
        posted = [item for item in _json(run / "review-state.json").get("posted") or [] if isinstance(item, dict)]
        head = _json(run / "pr-context.json").get("head")
        if posted and (not head or posted[-1].get("head") == head):
            return "watching", _number(posted[-1].get("at")) or _number(state.get("updated_at"))
    return status, None


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


def run_is_live(run: Path, current: bool = True) -> bool:
    """A run is live while it is going: an agent works on it (for up to a few hours: one left `started`
    by a crashed session stops counting), so several tickets in one checkout can be live at once and
    the Delivery agent after `finish` counts again. The app's `current` ticket is live between agents
    too, while it is unfinished and was touched recently; a ticket the app moved on from is not."""
    state = _json(run / "run-state.json")
    metrics = (_json(run / "stage-metrics.json").get("stages")) or {}
    now = time.time()
    updated = float(state.get("updated_at") or 0)
    for stage, entry in (state.get("stages") or {}).items():
        if not isinstance(entry, dict) or str(entry.get("status") or "") not in WORKING:
            continue
        since = (metrics.get(stage) or {}).get("running_since")
        if now - float(since if isinstance(since, (int, float)) else updated) < LIVE_AGENT_SECONDS:
            return True
    # A posted review only follows its PR: nothing works on it, so it is not live (and its clock stopped).
    unfinished = run_status(run, state)[0] not in {"completed", "idle", "moved", "watching"}
    return current and unfinished and now - updated < LIVE_IDLE_SECONDS


def _json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _timeline(run: Path, limit: int = 60) -> list[dict[str, str]]:
    try:
        lines = (run / "stage-log.md").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        match = re.match(r"^\| (\S+Z) \| (.+?) \| (.+?) \| (.+?) \| (.*?) \|$", line)
        if match:
            stamp, role, status, _actor, note = match.groups()
            rows.append({"time": stamp[11:19], "role": role, "status": status, "note": note.replace("\\|", "|")})
    return rows[-limit:]


ROLE_ALIASES = {"Triage": "Planner", "Localizer": "Planner", "Bootstrap": "Orchestrator", "Telemetry": "Orchestrator"}


def _events(run: Path) -> list[tuple[float, str, str, str]]:
    """The stage log as `(epoch, role, status, note)` rows, roles folded into the office's desks."""
    try:
        lines = (run / "stage-log.md").read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    events: list[tuple[float, str, str, str]] = []
    for line in lines:
        match = re.match(r"^\| (\S+Z) \| (.+?) \| (.+?) \| (?:.+?) \| (.*?) \|$", line)
        if not match:
            continue
        try:
            stamp = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        role = ROLE_ALIASES.get(match.group(2), match.group(2))
        events.append((stamp, role, match.group(3), match.group(4).replace("\\|", "|")))
    return events


def _work(run: Path, state: dict[str, Any], desks: list[dict[str, Any]], now: float,
          events: list[tuple[float, str, str, str]] | None = None) -> dict[str, list[list[float | None]]]:
    """When each agent was working, as [start, end] epoch intervals (end None = still working).

    Built from `started` and the next event of the same role in the stage log. The office uses it to
    keep working agents at their desk and to let the others follow their routine. A desk can say when
    an agent that never logged its end stopped (`ended_at`, e.g. Setup once the profile is written).
    """
    events = _events(run) if events is None else events
    states = {desk["role"]: desk["state"] for desk in desks}
    ended = {desk["role"]: desk["ended_at"] for desk in desks if desk.get("ended_at")}
    work: dict[str, list[list[float | None]]] = {}
    open_at: dict[str, float] = {}
    previous: float | None = None
    for stamp, role, status, _note in events:
        if status in WORKING:
            open_at.setdefault(role, stamp)
        elif role in open_at:
            work.setdefault(role, []).append([open_at.pop(role), stamp])
        elif status == "completed" and role != "Orchestrator" and previous is not None and stamp > previous:
            # A round logged only at its end (a PR fix, a conflict): it ran since the event before it.
            work.setdefault(role, []).append([previous, stamp])
        previous = stamp
    last = events[-1][0] if events else now
    for role, start in open_at.items():
        end = None if states.get(role) == "working" else max(start, min(ended.get(role, last), last))
        work.setdefault(role, []).append([start, end])
    for role, desk_state in states.items():  # working without a `started` row (an older run)
        if desk_state == "working" and not any(end is None for _, end in work.get(role, [])):
            work.setdefault(role, []).append([float(state.get("updated_at") or now), None])
    created = state.get("created_at")
    if created:  # the Orchestrator coordinates for the whole run
        live = (state.get("status") or "") not in {"completed", "idle"}
        work["Orchestrator"] = [[float(created), None if live else last]]
    return work


def _active(work: dict[str, list[list[float | None]]]) -> dict[str, float | None]:
    """The run's working time: the union of every agent's working stretches (the Orchestrator's own whole-run
    stretch left out). Waiting on CI, a reviewer or the developer, with nobody at work, does not count.

    `seconds` is the closed part; `since` is the start of the stretch still open (an agent is working now)."""
    spans = sorted(((float(start), end) for role, items in work.items() if role != "Orchestrator"
                    for start, end in items if start is not None),
                   key=lambda span: (span[0], float("inf") if span[1] is None else float(span[1])))
    seconds, since = 0.0, None
    cur_start: float | None = None
    cur_end: float | None = None
    for start, end in spans:
        if cur_start is not None and (cur_end is None or start <= cur_end):
            cur_end = None if cur_end is None or end is None else max(cur_end, float(end))
            continue
        if cur_start is not None and cur_end is not None:
            seconds += cur_end - cur_start
        cur_start, cur_end = start, (None if end is None else float(end))
    if cur_start is not None:
        if cur_end is None:
            since = cur_start
        else:
            seconds += cur_end - cur_start
    return {"seconds": round(seconds, 3), "since": since}


def _setup_finished_at(target: Path) -> float | None:
    """When Setup last wrote a complete project profile (`_setup/profile-state.json`), if it did."""
    path = workflow_root(target) / "_setup" / "profile-state.json"
    if not _json(path).get("complete"):
        return None
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _link(path: Path, page_dir: Path) -> dict[str, Any]:
    """A file as the page sees it: `src` is relative to the folder the page is written in."""
    resolved = path.resolve()
    relative = Path(os.path.relpath(resolved, page_dir.resolve())).as_posix()
    stat = path.stat()
    return {"name": path.name, "src": relative, "uri": resolved.as_uri(), "size": stat.st_size, "mtime": round(stat.st_mtime, 3)}


def _media(run: Path, root: Path) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for phase in ("before", "after"):
        folder = run / "media" / phase
        items = []
        if folder.is_dir():
            for path in sorted(folder.iterdir()):
                suffix = path.suffix.lower()
                if suffix in IMAGE_SUFFIXES or suffix in VIDEO_SUFFIXES:
                    kind = "video" if suffix in VIDEO_SUFFIXES else "image"
                    items.append({**_link(path, root), "name": path.stem, "kind": kind})
        found[phase] = items
    return found


def _artifact(path: Path, label: str, root: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    raw = path.read_bytes()
    text = raw[:MAX_EMBED_BYTES].decode("utf-8", errors="replace")
    kind = {".md": "md", ".json": "json", ".yaml": "yaml", ".yml": "yaml"}.get(path.suffix.lower(), "text")
    return {**_link(path, root), "label": label, "kind": kind, "content": text, "truncated": len(raw) > MAX_EMBED_BYTES}


def _artifacts(run: Path, root: Path) -> dict[str, list[dict[str, Any]]]:
    found: dict[str, list[dict[str, Any]]] = {}
    for role, files in ROLE_FILES.items():
        found[role] = [item for item in (_artifact(run / rel, label, root) for rel, label in files) if item]
    flows = run / "media" / "flows"
    if flows.is_dir():
        found["Device"].extend(
            item for item in (_artifact(path, f"Flow · {path.stem}", root) for path in sorted(flows.glob("*.y*ml"))) if item
        )
    return found


def _desk_state(stage: str, entry: dict[str, Any], route: list[str], gate: dict[str, Any], review: dict[str, Any]) -> str:
    status = str(entry.get("status") or "")
    if stage == "T5" and gate.get("status") in {"passed", "failed", "blocked"} and status not in WORKING:
        return {"passed": "done", "failed": "failed", "blocked": "failed"}[gate["status"]]
    if status in WORKING:
        return "working"
    if status in FAILED:
        return "failed"
    if status == "watching":
        return "waiting"
    if status == "skipped" or (not status and stage not in route and stage not in {"T0", "T10"}):
        return "skipped"
    if status == "completed":
        if stage == "T6" and (review.get("status") != "approved" or review.get("blocking")):
            return "failed"
        verdict = str(entry.get("verdict") or "pass")
        # A PARTIAL device check the developer accepted (`finish --accept-partial`) shipped: it is done.
        if stage == "T7" and verdict not in {"pass", "passed"} and not (verdict == "partial" and entry.get("accepted")):
            return "failed"
        return "done"
    if status == "awaiting_host":
        return "waiting"
    return "idle"


def _note_build_wait(target: Path, desks: list[dict[str, Any]]) -> None:
    """A gate or Device desk whose build waits in the machine's build queue says so: the agent is not
    slow and holds no device, a build slot is busy."""
    from android_workflow.locks import build_wait, wait_text

    try:
        wait = build_wait(target)
    except OSError:
        return
    if not wait:
        return
    label = str(wait.get("label") or "")
    stage = "T5" if label.startswith("gate ") else "T7" if label.startswith(("device ", "scenario ")) else None
    for desk in desks:
        if desk["stage"] == stage and desk["state"] == "working":
            desk.update({"state": "waiting", "note": wait_text(wait)[:200], "build_wait": wait})


def _team(run: Path, stages: dict[str, Any]) -> dict[str, Any] | None:
    """The engineering team of this run, when the Tech Lead worked or split the plan into slices."""
    from android_workflow.team import owners, read_plan

    plan = read_plan(run)
    slices = [item for item in (plan or {}).get("slices") or [] if isinstance(item.get("id"), str)]
    if len(slices) < 2 and not stages.get("T4L"):
        return None
    return {
        "slices": [{"id": item["id"], "goal": str(item.get("goal") or "")[:200]} for item in slices[:3]],
        "owners": owners(plan) if len(slices) >= 2 else {},
    }


def _live_tokens(target: Path, run: Path, desks: list[dict[str, Any]], measured_stages: dict[str, Any],
                 state: dict[str, Any]) -> int:
    """Tokens the working agents have used in their current round, read from the host's transcript.

    Added to their desk (on top of the rounds already logged) and returned for the run's total. When the
    round is logged as completed the desk stops working, and the logged figure (the same number) takes over.
    """
    from android_workflow.usage import agent_tokens, transcripts

    working = [desk for desk in desks if desk["state"] == "working" and desk["kind"] == "agent"]
    if not working or os.environ.get("ANDROID_WORKFLOW_NO_USAGE"):
        return 0
    created = state.get("created_at") or 0
    team = any(desk["stage"].startswith("T4:") for desk in desks)
    rounds = []
    for desk in working:
        stage, _, slice_id = desk["stage"].partition(":")
        measured = measured_stages.get(stage) or {}
        if stage == "T4" and (slice_id or team):
            slice_id = slice_id or "S1"
            measured = (measured.get("slices") or {}).get(slice_id) or {}
        since = measured.get("running_since") or measured.get("last_logged_at") or created
        rounds.append((desk, stage, slice_id or None, float(since)))
    try:
        found = transcripts(target, run, min(since for *_, since in rounds))
    except OSError:
        return 0
    total = 0
    for desk, stage, slice_id, since in rounds:
        measured = agent_tokens(found, stage, slice_id, since)
        if not measured:
            continue
        tokens, host = measured
        desk["tokens"] = (desk.get("tokens") or 0) + tokens
        desk["tokens_live"] = host
        total += tokens
    return total


def collect(target: Path, ticket: str | None = None, page_dir: Path | None = None, live_src: str | None = None,
            full_scan: bool = False, snapshot: bool = False) -> dict[str, Any]:
    """The page data for one run (the current one by default), with links relative to `page_dir`.

    `live_src` is the run's data script the page reloads to stay current.
    """
    root = workflow_root(target)
    current = current_ticket_id(target)
    ticket = ticket or current
    page_dir = (page_dir or root).resolve()
    now = time.time()
    data: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "ticket": ticket,
        "live": False,
        "live_src": live_src,
    }
    if not ticket:
        data.update({"status": "idle", "desks": [], "timeline": [], "media": {"before": [], "after": []},
                     "artifacts": {}, "logs": [], "files": [], "draft": [], "totals": {}, "changes": []})
        return data
    run = root / ticket
    state = _json(run / "run-state.json")
    spec = _json(run / "ticket-spec.json")
    metrics = _json(run / "stage-metrics.json")
    gate = _json(run / "gate-report.json")
    review = _json(run / "review.json")
    delivery = _json(run / "delivery.json")
    stages = state.get("stages") or {}
    measured_stages = metrics.get("stages") or {}
    route = list(spec.get("route") or [])
    team = _team(run, stages)
    team_slices = {item["id"] for item in (team or {}).get("slices") or []}
    events = _events(run)
    last_event = {role: (stamp, status, note) for stamp, role, status, note in events}
    accepted_partial = bool(state.get("device_partial")) or any(
        role == "Device" and status == "accepted" for _, role, status, _ in events)
    setup_done = _setup_finished_at(target)
    desks = []
    for stage, role, kind, colour in DESKS:
        if stage in TEAM_ROLES and (not team or (stage.startswith("T4:") and stage[3:] not in team_slices)):
            continue
        if stage.startswith("T4:") or (stage == "T4" and len(team_slices) >= 2):
            # One Implementer of the team: its slice has its own state, clock and tokens.
            slice_id = stage[3:] if stage.startswith("T4:") else "S1"
            entry = (((stages.get("T4") or {}).get("slices") or {}).get(slice_id)) or {}
            measured = (((measured_stages.get("T4") or {}).get("slices") or {}).get(slice_id)) or {}
            state_name = _desk_state("T4", entry, route + ["T4"], gate, review)
        else:
            entry = stages.get(stage) or {}
            if stage == "T7" and accepted_partial:
                entry = {**entry, "accepted": True}
            measured = measured_stages.get(stage) or {}
            state_name = _desk_state(stage, entry, route + (["T4L"] if team else []), gate, review)
        note = entry.get("note") or entry.get("reason") or ""
        ended_at = None
        since = measured.get("running_since")
        if stage == "T0" and state_name == "working" and setup_done and setup_done >= float(since or 0):
            # Setup wrote a complete profile but never logged `completed`: it finished then.
            state_name, note, ended_at = "done", "project profile ready", setup_done
        if stage == "T10" and state_name == "working":
            # The watcher's agent logs `started` once and then only polls: between its turns (the last
            # PR Watcher row is a `wait`, `sync`…) it waits on CI or a reviewer, not working.
            stamp, status, last_note = last_event.get(role, (0.0, "started", ""))
            if status not in WORKING:
                state_name, note = "waiting", last_note or note
        if stage == "T5" and state_name == "working" and not _alive(entry.get("pid")):
            # The gate was killed (a host's command timeout): it is not running any more.
            state_name, note = "failed", "the gate stopped before it finished"
        if stage == "T5" and state_name == "working":
            note = entry.get("note") or "running the checks"  # not the previous run's verdict
        elif stage == "T5" and gate.get("status") and gate["status"] != "not_run":
            note = note or f"gate {gate['status']}"
        desks.append({
            "stage": stage, "role": role, "kind": kind, "colour": colour,
            "state": state_name,
            "note": str(note)[:200],
            "seconds": measured.get("wall_time_seconds"),
            "tokens": measured.get("tokens"),
            "running_since": since if state_name == "working" and isinstance(since, (int, float)) else None,
            "ended_at": ended_at,
        })
    running = run_is_live(run, current=ticket == current)
    if running and not snapshot:
        _note_build_wait(target, desks)
    shown_status, stopped_at = run_status(run, state)
    live_tokens = _live_tokens(target, run, desks, measured_stages, state) if running and not snapshot else 0
    final_totals = dict(metrics.get("totals") or {})
    totals = final_totals
    if not totals:  # mid-run: add up what the stages reported so far, and what working agents used until now
        reported = [item.get("tokens") for item in measured_stages.values()
                    if isinstance(item, dict) and isinstance(item.get("tokens"), int)]
        created = state.get("created_at")
        # The clock stops when the run does: at the post (watching), at the end, or, for a run left
        # unfinished that nothing works on any more, at its last update.
        end = stopped_at or (now if running else float(state.get("updated_at") or now))
        totals = {
            "wall_time_seconds": max(end - created, 0) if created else None,
            "tokens": sum(reported) + live_tokens if reported or live_tokens else None,
            "tokens_live": bool(live_tokens),
        }
    elif live_tokens:  # a finished run an agent works on again (Delivery after `finish`): count it too
        totals = {**totals, "tokens": (totals.get("tokens") or 0) + live_tokens, "tokens_live": True}
    work = _work(run, state, desks, now, events)
    pr = delivery.get("pr") or {}
    draft = state.get("draft") or {}
    # A snapshot (a run the app has moved on from) never follows the run live.
    live = running and not snapshot
    changes: list[dict[str, Any]] = []
    patches: dict[str, Any] = {}
    if live:
        from android_workflow.live import live_changes, live_patches

        changes = live_changes(target, full=full_scan)
        patches = live_patches(target, changes)
    data.update({
        "title": (spec.get("ticket") or {}).get("title") or "",
        "status": shown_status,
        "stopped_at": stopped_at,
        "current": state.get("current_stage"),
        "question": (state.get("pending_question") or {}).get("question"),
        # The run waits on the developer (a question, or `next` answered ask_user): the page alerts once.
        "needs_you": alerts.needs_you(run, state),
        "alerts": alerts.settings(target),
        "draft": draft.get("issues") or [],
        "pr": pr.get("url") or pr.get("compare_url"),
        "totals": totals,
        "totals_final": bool(final_totals),
        "created_at": state.get("created_at"),
        "desks": desks,
        "team": team,
        "changes": changes,
        "patches": patches,
        "timeline": _timeline(run),
        "media": _media(run, page_dir),
        "artifacts": _artifacts(run, page_dir),
        "logs": [_link(path, page_dir) for path in sorted(run.glob("gate-run*.log"))],
        "files": [{**_link(path, page_dir), "rel": path.relative_to(run).as_posix()} for path in sorted(run.rglob("*"))
                  if path.is_file() and "media" not in path.relative_to(run).parts
                  and path.name not in {OFFICE_NAME, DATA_NAME, f"{Path(OFFICE_NAME).stem}.tmp"}
                  and not path.name.endswith(".tmp") and not path.name.startswith(".")],
        "work": work,
        # The Orchestrator's clock: time some agent was working, not the hours spent waiting on CI or people.
        "active": _active(work),
        # Only the run that is going right now keeps updating; a past run's page is a snapshot.
        "live": live,
    })
    return data


def render(target: Path) -> Path:
    """Publish TARGET's runs to the one office and point the app's own pages at it.

    `office.html` in the app (and in each run folder) only opens the office at that run; the page
    itself, with every app and run, lives in the office folder (`hub.py`)."""
    from android_workflow import hub

    hub.publish(target)
    current = current_ticket_id(target)
    main = office_path(target)
    hub.write_if_changed(main, hub.stub(target, current))
    for item in list_runs(target):
        hub.write_if_changed(Path(item["path"]) / OFFICE_NAME, hub.stub(target, item["ticket_id"]))
    (main.parent / DATA_NAME).unlink(missing_ok=True)  # the data script the app's own page used to poll
    return main


def write_live_data(target: Path, last_key: str | None = None, full_scan: bool = False) -> tuple[str, bool]:
    """The watcher's tick: rewrite the current run's data in the office only when something changed."""
    from android_workflow import hub

    ticket = current_ticket_id(target)
    if not ticket:
        return "", False
    data = hub.run_data(target, ticket, full_scan=full_scan)
    stable = {k: v for k, v in data.items() if k != "generated_at"}
    if not data.get("totals_final") and isinstance(stable.get("totals"), dict):
        # Mid-run the total is "now minus the start": it changes every tick but the page counts it itself.
        stable["totals"] = {**stable["totals"], "wall_time_seconds": None}
    key = json.dumps(stable, sort_keys=True, ensure_ascii=False)
    if key != last_key:
        hub.publish(target, live=data)
    return key, bool(data.get("live"))


SIM_JS = r"""/* Pure office model: plan, furniture, points of interest, walkable cells and paths. No DOM.
   `SIM` is the usual office; `SIM.build(roster)` builds the same office for another set of agents
   (an engineering team adds the Tech Lead and more Implementers, each with a desk). */
const SIM = (() => {
  const W = 17, D = 10, CELL = 0.5;
  const COLS = Math.round(W / CELL), ROWS = Math.round(D / CELL);
  // Desks: [x, y, width]; the agent sits on a chair just behind the desk (smaller y), facing the viewer.
  const LAYOUT = { Orchestrator: [5.6, 1.4, 2.4], "Tech Lead": [2.3, 1.4, 2], "Implementer 3": [8.6, 1.4, 1.8],
    Setup: [1.0, 3.9, 2], Planner: [4.4, 3.9, 2], Implementer: [7.8, 3.9, 2], "Implementer 2": [9.8, 3.9, 1.8],
    "Quality gate": [0.6, 7.4, 2], Reviewer: [2.7, 7.6, 1.8], Device: [4.9, 7.6, 1.8], Delivery: [7.1, 7.6, 1.8],
    "PR Watcher": [9.3, 7.6, 1.8] };
  const BASE = ["Orchestrator", "Setup", "Planner", "Implementer", "Reviewer", "Device", "Delivery", "PR Watcher"];
  const ORDER = ["Orchestrator", "Setup", "Planner", "Tech Lead", "Implementer", "Implementer 2", "Implementer 3", "Reviewer", "Device", "Delivery", "PR Watcher"];
  const p = (x, y, face, pose) => ({ x, y, face, pose: pose || { x, y } });
  // Where agents go when idle. `at` is where they stand to arrive; `pose` is where they are drawn.
  const POIS = {
    coffee: [p(13.6, 1.15, "-y"), p(14.4, 1.15, "-y")],
    copa: [p(14.77, 2.97, "+y"), p(14.77, 4.77, "-y"), p(13.87, 3.87, "+x"), p(15.72, 3.87, "-x")],
    sofa: [p(14.1, 7.1, "-y", { x: 14.1, y: 7.88 }), p(15.3, 7.1, "-y", { x: 15.3, y: 7.88 })],
    chat: [[p(12.5, 4.4, "+y"), p(12.5, 5.4, "-y")], [p(12.5, 7.6, "+y"), p(12.5, 8.6, "-y")], [p(6.1, 6.1, "+x"), p(7.1, 6.1, "-x")]],
    window: [p(2.3, 0.75, "-y"), p(10.6, 0.75, "-y")],
    cooler: [p(12.35, 3.1, "-y")],
  };
  const SLOT = 24, SPEED = 2.2;  // seconds per routine slot; tiles walked per second
  const ACTIVITIES = [["coffee", 3], ["copa", 2], ["sofa", 2], ["chat", 3], ["window", 1], ["cooler", 1], ["game", 2], ["desk", 2]];
  const TOTAL = ACTIVITIES.reduce((sum, [, w]) => sum + w, 0);
  function hash(text) {  // FNV-1a, 32 bit
    let h = 0x811c9dc5;
    for (let i = 0; i < text.length; i++) { h ^= text.charCodeAt(i); h = Math.imul(h, 0x01000193) >>> 0; }
    return h >>> 0;
  }
  const rand = (...parts) => hash(parts.join("|")) / 4294967296;

  function build(roster) {
    const AGENTS = ORDER.filter(role => (roster || BASE).includes(role));
    const FURNITURE = [];
    const add = item => { FURNITURE.push(item); return item; };
    for (const [role, [x, y, w]] of Object.entries(LAYOUT)) {
      if (role === "Quality gate") { add({ id: "gate", kind: "machine", role, x: x + 0.3, y: y - 0.2, w: 1.1, d: 0.9, h: 54 }); continue; }
      if (!AGENTS.includes(role)) continue;
      add({ id: `desk:${role}`, kind: "desk", role, x, y, w, d: 0.9, h: 17 });
      add({ id: `chair:${role}`, kind: "chair", role, x: x + w / 2 - 0.25, y: y - 0.82, w: 0.5, d: 0.52, h: 28, walkable: true });
    }
    add({ id: "plant:1", kind: "plant", x: 0.3, y: 0.3, w: 0.45, d: 0.45, h: 40 });
    add({ id: "plant:2", kind: "plant", x: 11.05, y: 0.3, w: 0.45, d: 0.45, h: 40 });
    add({ id: "plant:3", kind: "plant", x: 0.3, y: 9.25, w: 0.45, d: 0.45, h: 40 });
    add({ id: "plant:4", kind: "plant", x: 16.35, y: 9.25, w: 0.45, d: 0.45, h: 40 });
    add({ id: "cooler", kind: "cooler", x: 12.1, y: 2.2, w: 0.5, d: 0.5, h: 44 });
    add({ id: "counter", kind: "counter", x: 13.1, y: 0.05, w: 2.6, d: 0.65, h: 22 });
    add({ id: "fridge", kind: "fridge", x: 16.0, y: 0.1, w: 0.85, d: 0.8, h: 54 });
    add({ id: "table", kind: "table", x: 14.2, y: 3.4, w: 1.2, d: 1.0, h: 16 });
    for (const [id, x, y] of [["N", 14.55, 2.75], ["S", 14.55, 4.55], ["W", 13.65, 3.65], ["E", 15.5, 3.65]]) {
      add({ id: `stool:${id}`, kind: "stool", x, y, w: 0.45, d: 0.45, h: 10, walkable: true });
    }
    add({ id: "tv", kind: "tv", x: 13.7, y: 5.95, w: 2.0, d: 0.5, h: 46 });
    add({ id: "sofa-arm-l", kind: "sofa-arm", x: 13.25, y: 7.6, w: 0.15, d: 0.75, h: 15 });
    add({ id: "sofa-seat", kind: "sofa-seat", x: 13.4, y: 7.6, w: 2.6, d: 0.53, h: 10 });
    add({ id: "sofa-back", kind: "sofa-back", x: 13.4, y: 8.13, w: 2.6, d: 0.22, h: 24 });
    add({ id: "sofa-arm-r", kind: "sofa-arm", x: 16.0, y: 7.6, w: 0.15, d: 0.75, h: 15 });
    const SEATS = {};
    for (const role of AGENTS) {
      const [x, y, w] = LAYOUT[role];
      SEATS[role] = p(x + w / 2, y - 0.55, "+y");
    }
    // Walkable cells: inside the room and not covered by solid furniture (chairs and stools can be sat on).
    const blocked = new Uint8Array(COLS * ROWS);
    for (let c = 0; c < COLS; c++) for (let r = 0; r < ROWS; r++) {
      const x0 = c * CELL, y0 = r * CELL;
      for (const f of FURNITURE) {
        if (f.walkable) continue;
        const ox = Math.min(x0 + CELL, f.x + f.w) - Math.max(x0, f.x), oy = Math.min(y0 + CELL, f.y + f.d) - Math.max(y0, f.y);
        if (ox > 0.02 && oy > 0.02 && ox * oy > 0.04) { blocked[r * COLS + c] = 1; break; }
      }
    }
    const cellOf = (x, y) => [Math.min(COLS - 1, Math.max(0, Math.floor(x / CELL))), Math.min(ROWS - 1, Math.max(0, Math.floor(y / CELL)))];
    const centre = (c, r) => ({ x: (c + 0.5) * CELL, y: (r + 0.5) * CELL });
    const walkable = (x, y) => { const [c, r] = cellOf(x, y); return x >= 0 && y >= 0 && x < W && y < D && !blocked[r * COLS + c]; };
    // Shortest walk between two points over the cell grid (4 directions, the isometric axes). Deterministic.
    const routes = new Map();
    function path(from, to) {
      const [sc, sr] = cellOf(from.x, from.y), [gc, gr] = cellOf(to.x, to.y);
      const start = sr * COLS + sc, goal = gr * COLS + gc;
      if (start === goal) return [{ x: from.x, y: from.y }, { x: to.x, y: to.y }];
      const cached = routes.get(start * 100000 + goal);
      if (cached !== undefined) return cached && [{ x: from.x, y: from.y }, ...cached, { x: to.x, y: to.y }];
      const prev = new Int32Array(COLS * ROWS).fill(-1), queue = [start];
      prev[start] = start;
      for (let i = 0; i < queue.length && prev[goal] < 0; i++) {
        const cur = queue[i], c = cur % COLS, r = (cur - c) / COLS;
        for (const [dc, dr] of [[1, 0], [0, 1], [-1, 0], [0, -1]]) {
          const nc = c + dc, nr = r + dr, n = nr * COLS + nc;
          if (nc < 0 || nr < 0 || nc >= COLS || nr >= ROWS || prev[n] >= 0) continue;
          if (blocked[n] && n !== goal) continue;
          prev[n] = cur; queue.push(n);
        }
      }
      if (prev[goal] < 0) { routes.set(start * 100000 + goal, null); return null; }
      const cells = [];
      for (let n = goal; n !== start; n = prev[n]) cells.push(n);
      cells.reverse();
      const middle = cells.slice(0, -1).map(n => { const c = n % COLS; return centre(c, (n - c) / COLS); });
      if (routes.size > 4000) routes.clear();
      routes.set(start * 100000 + goal, middle);
      return [{ x: from.x, y: from.y }, ...middle, { x: to.x, y: to.y }];
    }
    const pathLength = pts => pts.slice(1).reduce((sum, q, i) => sum + Math.abs(q.x - pts[i].x) + Math.abs(q.y - pts[i].y), 0);

    /* ---- the routine: deterministic, a pure function of (seed, time, work intervals) ---- */
    const working = (work, role, t) => (work[role] || []).some(([s, e]) => s <= t && t < (e == null ? Infinity : e));
    const workedDuring = (work, role, a, b) => (work[role] || []).some(([s, e]) => s < b && a < (e == null ? Infinity : e));
    const seatSpot = role => ({ ...SEATS[role], activity: "desk" });
    const planCache = new Map();
    // Who does what in one slot. Depends only on the seed, the slot and who is idle at its start.
    function plan(seed, slot, work) {
      const idle = AGENTS.filter(role => !working(work, role, slot * SLOT));
      const key = `${seed}|${slot}|${idle.join(",")}`;
      if (planCache.has(key)) return planCache.get(key);
      const order = idle.slice().sort((a, b) => hash(`${seed}|${slot}|${a}`) - hash(`${seed}|${slot}|${b}`) || (a < b ? -1 : 1));
      const free = { coffee: POIS.coffee.slice(), copa: POIS.copa.slice(), sofa: POIS.sofa.slice(), window: POIS.window.slice(),
        cooler: POIS.cooler.slice(), chat: POIS.chat.slice() };
      const out = {};
      let waiting = null;
      for (const role of order) {
        let roll = rand(seed, slot, role, "activity") * TOTAL, activity = "desk";
        for (const [name, weight] of ACTIVITIES) { if (roll < weight) { activity = name; break; } roll -= weight; }
        if (activity === "chat") {
          if (waiting && free.chat.length) {
            const [a, b] = free.chat.shift();
            out[waiting] = { ...a, activity: "chat", partner: role };
            out[role] = { ...b, activity: "chat", partner: waiting };
            waiting = null;
          } else if (!waiting && free.chat.length) waiting = role;
          else out[role] = seatSpot(role);
          continue;
        }
        if (activity === "game" || activity === "desk") { out[role] = { ...seatSpot(role), activity }; continue; }
        out[role] = free[activity].length ? { ...free[activity].shift(), activity } : seatSpot(role);
      }
      if (waiting) out[waiting] = free.coffee.length ? { ...free.coffee.shift(), activity: "coffee" } : seatSpot(waiting);
      if (planCache.size > 500) planCache.clear();
      planCache.set(key, out);
      return out;
    }
    // Where an agent stands at the end of slot k: at the desk if it worked at all in that slot.
    function slotEnd(seed, role, k, work) {
      if (workedDuring(work, role, k * SLOT, (k + 1) * SLOT)) return seatSpot(role);
      return plan(seed, k, work)[role] || seatSpot(role);
    }
    function along(points, distance) {
      for (let i = 1; i < points.length; i++) {
        const a = points[i - 1], b = points[i], len = Math.abs(b.x - a.x) + Math.abs(b.y - a.y);
        if (distance <= len || i === points.length - 1) {
          const f = len ? Math.min(1, distance / len) : 1;
          const face = b.x > a.x ? "+x" : b.x < a.x ? "-x" : b.y > a.y ? "+y" : "-y";
          return { x: a.x + (b.x - a.x) * f, y: a.y + (b.y - a.y) * f, face };
        }
        distance -= len;
      }
      return { ...points[points.length - 1], face: "+y" };
    }
    // From where the agent is drawn now to where it will be drawn on arrival (`to.pose`), over walkable cells.
    function walk(from, to, elapsed) {
      const pose = to.pose || to, route = (path(from, to) || [{ x: from.x, y: from.y }, { x: to.x, y: to.y }]).slice();
      if (pose.x !== to.x || pose.y !== to.y) route.push({ x: pose.x, y: pose.y });
      const length = pathLength(route), duration = length / SPEED;
      if (elapsed >= duration) return null;
      const at = along(route, elapsed * SPEED);
      return { mode: "walk", x: at.x, y: at.y, face: at.face, step: Math.floor(elapsed * SPEED * 2) % 2 };
    }
    const arrived = spot => ({ mode: spot.activity, x: spot.pose.x, y: spot.pose.y, face: spot.face, partner: spot.partner || null });
    // Idle logic only: where an idle agent is at time t (used for itself and as the start of a walk to work).
    function idleState(seed, role, t, work) {
      const k = Math.floor(t / SLOT), start = k * SLOT;
      if (workedDuring(work, role, start, t)) return { ...arrived(seatSpot(role)), mode: "desk" };
      const from = slotEnd(seed, role, k - 1, work), to = plan(seed, k, work)[role] || seatSpot(role);
      return walk(from.pose || from, to, t - start) || arrived(to);
    }
    // The full answer for one agent at time t: working agents walk back and sit at their desk.
    function stateAt(seed, role, t, work) {
      const interval = (work[role] || []).find(([s, e]) => s <= t && t < (e == null ? Infinity : e));
      if (!interval) return { ...idleState(seed, role, t, work), working: false };
      const begin = interval[0], from = idleState(seed, role, begin, work);
      const moving = walk({ x: from.x, y: from.y }, seatSpot(role), t - begin);
      return moving ? { ...moving, working: true } : { ...arrived(seatSpot(role)), mode: "desk", working: true };
    }
    return { W, D, CELL, COLS, ROWS, LAYOUT, AGENTS, FURNITURE, POIS, SEATS, blocked, cellOf, walkable, path, pathLength,
      SLOT, SPEED, hash, plan, stateAt, build, ORDER, BASE };
  }
  return build(BASE);
})();
if (typeof module !== "undefined") module.exports = { SIM };
"""

SEASON_JS = r"""/* Pure calendar for the office's decoration: the season of a date in either hemisphere and the
   holiday it falls in. No DOM. The page draws what `SEASON.resolve` answers. */
const SEASON = (() => {
  const SEASONS = ["spring", "summer", "autumn", "winter"];
  const HOLIDAYS = ["christmas", "halloween", "easter", "valentine"];
  const day = (y, m, d) => Date.UTC(y, m - 1, d) / 86400000;
  // Easter Sunday (Gregorian), anonymous computus: [month, day].
  function easter(year) {
    const a = year % 19, b = Math.floor(year / 100), c = year % 100, d = Math.floor(b / 4), e = b % 4;
    const f = Math.floor((b + 8) / 25), g = Math.floor((b - f + 1) / 3), h = (19 * a + b - d - g + 15) % 30;
    const i = Math.floor(c / 4), k = c % 4, l = (32 + 2 * e + 2 * i - h - k) % 7, m = Math.floor((a + 11 * h + 22 * l) / 451);
    const month = Math.floor((h + l - 7 * m + 114) / 31), dayOf = ((h + l - 7 * m + 114) % 31) + 1;
    return [month, dayOf];
  }
  // Meteorological-astronomical boundaries, the same every year: Mar 20, Jun 21, Sep 22, Dec 21.
  function seasonOf(y, m, d, hemisphere) {
    const md = m * 100 + d;
    const north = md >= 1221 || md < 320 ? "winter" : md < 621 ? "spring" : md < 922 ? "summer" : "autumn";
    if (hemisphere !== "south") return north;
    return { winter: "summer", spring: "autumn", summer: "winter", autumn: "spring" }[north];
  }
  // The holiday a date is in, if any. `valentine` is the day lovers are celebrated where the office is:
  // [6, 12] in Brazil, [2, 14] elsewhere.
  function holidayOf(y, m, d, valentine = [2, 14]) {
    const t = day(y, m, d);
    if ((m === 12) || (m === 1 && d <= 6)) return "christmas";
    if ((m === 10 && d >= 17) || (m === 11 && d === 1)) return "halloween";
    const [em, ed] = easter(y), e = day(y, em, ed);
    if (t >= e - 7 && t <= e + 1) return "easter";
    const v = day(y, valentine[0], valentine[1]);
    if (t >= v - 6 && t <= v) return "valentine";
    return null;
  }
  // Where the office is, from the browser's time zone: which hemisphere and which lovers' day.
  const BRAZIL = /^America\/(Sao_Paulo|Bahia|Fortaleza|Recife|Maceio|Belem|Araguaina|Santarem|Manaus|Cuiaba|Campo_Grande|Porto_Velho|Boa_Vista|Rio_Branco|Eirunepe|Noronha)$/;
  const SOUTH = /^(America\/(Argentina\/.*|Buenos_Aires|Santiago|Montevideo|Asuncion|La_Paz|Lima)|Australia\/.*|Pacific\/(Auckland|Chatham|Fiji|Tongatapu|Noumea)|Africa\/(Johannesburg|Maputo|Harare|Lusaka|Windhoek|Gaborone|Maseru|Mbabane|Luanda|Lubumbashi|Blantyre)|Indian\/(Mauritius|Reunion|Antananarivo)|Antarctica\/.*)$/;
  function placeOf(timeZone) {
    const tz = String(timeZone || "");
    const brazil = BRAZIL.test(tz);
    return { hemisphere: SOUTH.test(tz) || (brazil && tz !== "America/Boa_Vista") ? "south" : "north", valentine: brazil ? [6, 12] : [2, 14] };
  }
  // pref: "auto" | "off" | a season | a holiday. A forced holiday keeps the date's season under it.
  function resolve(date, pref, place) {
    const p = place || { hemisphere: "north", valentine: [2, 14] };
    const y = date.getFullYear(), m = date.getMonth() + 1, d = date.getDate();
    const season = seasonOf(y, m, d, p.hemisphere);
    if (pref === "off") return { season: null, holiday: null, key: "off" };
    if (SEASONS.includes(pref)) return { season: pref, holiday: null, key: pref };
    const holiday = HOLIDAYS.includes(pref) ? pref : holidayOf(y, m, d, p.valentine);
    return { season, holiday, key: `${season}:${holiday || ""}` };
  }
  return { SEASONS, HOLIDAYS, easter, seasonOf, holidayOf, placeOf, resolve };
})();
if (typeof module !== "undefined") module.exports = { ...(module.exports || {}), SEASON };
"""

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Office</title>
<link rel="icon" id="favicon" href="">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Press+Start+2P&family=Inter:wght@400;600;700&display=swap" rel="stylesheet">
<style>
:root {
  --bg: #15161f; --panel: #1d1f2b; --panel-2: #252838; --line: #343850; --ink: #eef0f6; --muted: #9aa1b8;
  --ok: #4fd07d; --bad: #ff6262; --warn: #ffc94d; --info: #6cb7ff; --accent: #ffc94d;
  --pixel: "Press Start 2P", ui-monospace, Menlo, monospace;
  --sans: Inter, -apple-system, "Segoe UI", Roboto, sans-serif;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
html, body { margin: 0; background: var(--bg); color: var(--ink); font-family: var(--sans); font-size: 14px; }
button { font: inherit; color: inherit; }
a { color: var(--info); }
code { font-family: ui-monospace, Menlo, monospace; }
.app { display: grid; grid-template-columns: minmax(0, 1fr) 400px; height: 100vh; overflow: hidden; }
@media (max-width: 1000px) { .app { grid-template-columns: 1fr; height: auto; overflow: visible; } }
.stage { display: flex; flex-direction: column; min-width: 0; min-height: 0; }
.topbar { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 16px; padding: 14px 18px;
  border-bottom: 1px solid var(--line); background: var(--panel); }
.brand { font-family: var(--pixel); font-size: 12px; letter-spacing: .5px; }
.ticket-title { color: var(--muted); font-size: 13px; overflow-wrap: anywhere; }
.grow { flex: 1 1 260px; min-width: 200px; }
@keyframes twinkle { 0%, 100% { opacity: 1; } 50% { opacity: .45; } }
.room .twinkle { animation: twinkle 1.6s ease-in-out infinite; }
.room .twinkle:nth-of-type(2n) { animation-delay: .8s; }
@media (prefers-reduced-motion: reduce) { .room .twinkle { animation: none; } }
.picker { display: inline-flex; align-items: center; gap: 8px; color: var(--muted); font-size: 12px; }
.picker select { background: var(--panel-2); color: var(--ink); border: 1px solid var(--line); border-radius: 8px;
  padding: 6px 8px; font: inherit; font-size: 13px; max-width: 260px; }
.chip { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px;
  background: var(--panel-2); border: 1px solid var(--line); font-size: 12px; white-space: nowrap; }
@keyframes wave { 0%, 100% { transform: translateY(0); } 50% { transform: translateY(-1.5px); } }
.hand-up { animation: wave 1.2s ease-in-out infinite; transform-box: fill-box; }
.chip.running, .chip.awaiting_host, .chip.working, .chip.started { color: #0b1020; background: var(--warn); border-color: transparent; }
.chip.completed, .chip.done, .chip.passed, .chip.approved, .chip.pass { color: #062012; background: var(--ok); border-color: transparent; }
.chip.escalated, .chip.failed, .chip.blocked, .chip.changes_requested, .chip.fail, .chip.needs { color: #fff; background: #c53b3b; border-color: transparent; }
.chip.watching { color: #04131f; background: #5aa9e6; border-color: transparent; }
.chip.unfinished { color: var(--muted, #aab); background: transparent; }
.chip.paused, .chip.waiting, .chip.draft, .chip.waived { color: #1a1300; background: #e2a92b; border-color: transparent; }
.chip.skipped, .chip.not_run, .chip.idle, .chip.not { color: var(--muted); }
.room-wrap { flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center; padding: 12px;
  background: radial-gradient(ellipse at 50% 40%, #232637 0%, #15161f 70%); min-height: 380px; }
.room { width: 100%; height: 100%; max-width: 1100px; display: block; }
@media (max-width: 1000px) { .room { height: auto; } }
@media (max-width: 700px) { .room-wrap { min-height: 0; padding: 4px; } .hint { padding-top: 6px; } }
.room text { font-family: var(--pixel); }
.spot { cursor: pointer; outline: none; }
.spot .hit { fill: transparent; }
.ring { fill: transparent; stroke: transparent; }
.ring.hover { fill: rgba(255, 201, 77, .10); stroke: var(--accent); stroke-width: 2; stroke-dasharray: 6 4; }
.typing .arm { animation: type .32s steps(2) infinite; }
.typing .arm.r { animation-delay: .16s; }
@keyframes type { 50% { transform: translateY(-1.5px); } }
.screen-on { animation: glow 1.2s steps(2) infinite; }
@keyframes glow { 50% { opacity: .65; } }
.zz { animation: float 2.4s steps(4) infinite; }
@keyframes float { 50% { transform: translateY(-3px); } }
.lamp-on { animation: blink .7s steps(2) infinite; }
@keyframes blink { 50% { opacity: .25; } }
.hint { text-align: center; color: var(--muted); font-size: 12px; padding: 0 12px 14px; }
aside.side { background: var(--panel); border-left: 1px solid var(--line); display: flex; flex-direction: column; min-width: 0; min-height: 0; height: 100vh; }
@media (max-width: 1000px) { aside.side { border-left: 0; border-top: 1px solid var(--line); height: auto; } }
.section { padding: 16px 18px; border-bottom: 1px solid var(--line); }
.section h2 { margin: 0 0 10px; font-size: 11px; letter-spacing: 1px; text-transform: uppercase; color: var(--muted); font-weight: 700; }
.stats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
.stat { background: var(--panel-2); border: 1px solid var(--line); border-radius: 10px; padding: 10px; min-width: 0; }
.stat b { display: block; font-size: 17px; margin-top: 4px; }
.stat span { color: var(--muted); font-size: 11px; }
.alert { margin-top: 10px; padding: 10px 12px; border-radius: 10px; font-size: 13px; line-height: 1.45; overflow-wrap: anywhere; }
.alert.ok { background: rgba(79, 208, 125, .12); border: 1px solid #4fd07d; }
.alert.warn { background: rgba(226, 169, 43, .15); border: 1px solid #e2a92b; }
.alert.bad { background: rgba(197, 59, 59, .15); border: 1px solid #c53b3b; }
.alert ul { margin: 6px 0 0; padding-left: 18px; }
.files { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.filebtn { display: flex; align-items: center; gap: 10px; text-align: left; padding: 10px; border-radius: 10px;
  border: 1px solid var(--line); background: var(--panel-2); cursor: pointer; min-width: 0; }
.filebtn:hover, .filebtn:focus-visible { border-color: var(--accent); outline: none; }
.filebtn.busy { border-color: var(--warn); box-shadow: 0 0 0 1px var(--warn) inset, 0 0 14px rgba(255, 201, 77, .22); }
.filebtn.fresh { border-color: var(--warn); box-shadow: 0 0 0 1px var(--warn) inset; animation: freshglow 1s ease-in-out infinite; }
@keyframes freshglow { 50% { box-shadow: 0 0 0 1px rgba(255, 201, 77, .25) inset; } }
.pulse { animation: pulse .9s ease-in-out infinite; }
@keyframes pulse { 50% { opacity: .45; } }
.tokdot { margin: 0 0 0 6px; }
.livedot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--ok); margin-right: 5px; vertical-align: middle; animation: pulse 1.6s ease-in-out infinite; }
.change { display: grid; grid-template-columns: 48px minmax(0, 1fr) auto auto; gap: 4px 10px; align-items: center; padding: 7px 0; border-bottom: 1px dashed var(--line); font-size: 13px; }
.change code { overflow-wrap: anywhere; }
.change .chip { justify-content: center; }
.change .plus { color: var(--ok); font-variant-numeric: tabular-nums; } .change .minus { color: var(--bad); font-variant-numeric: tabular-nums; }
.change .ago { color: var(--muted); font-size: 11px; white-space: nowrap; }
.change.fresh code { color: var(--warn); }
details.file { margin: 0; border-bottom: 1px dashed var(--line); }
details.file > summary { list-style: none; cursor: pointer; border-bottom: 0; }
details.file > summary::-webkit-details-marker { display: none; }
details.file > summary:hover code { color: var(--info); }
details.file[open] > summary { position: sticky; top: -18px; background: var(--panel); z-index: 1; }
.caret { display: inline-block; width: 10px; color: var(--muted); transition: transform .1s; }
details.file[open] .caret { transform: rotate(90deg); }
.diff { width: 100%; border-collapse: collapse; font-family: ui-monospace, Menlo, monospace; font-size: 12px; line-height: 1.5;
  margin: 4px 0 14px; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; table-layout: fixed; }
.diff td { padding: 0 8px; border: 0; vertical-align: top; white-space: pre-wrap; overflow-wrap: anywhere; }
.diff td.n { width: 46px; text-align: right; color: #6b7290; user-select: none; padding: 0 6px; }
.diff tr.add td { background: rgba(46, 160, 67, .16); } .diff tr.add td.n { background: rgba(46, 160, 67, .26); color: #9fe0ae; }
.diff tr.del td { background: rgba(248, 81, 73, .14); } .diff tr.del td.n { background: rgba(248, 81, 73, .24); color: #ffb3ae; }
.diff tr.hunk td { background: rgba(108, 183, 255, .12); color: #8fb8e8; padding: 2px 8px; }
.diff .s { color: var(--muted); user-select: none; }
.filebtn .who { font-weight: 600; font-size: 13px; }
.filebtn .what { color: var(--muted); font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.filebtn > div { min-width: 0; }
.avatar { flex: none; width: 28px; height: 28px; border-radius: 8px; display: grid; place-items: center;
  font-family: var(--pixel); font-size: 10px; color: #0b1020; position: relative; }
.avatar .dot { position: absolute; right: -3px; bottom: -3px; width: 10px; height: 10px; border-radius: 50%;
  border: 2px solid var(--panel-2); background: #666; }
.dot.working { background: var(--warn); } .dot.done { background: var(--ok); } .dot.failed { background: var(--bad); }
.dot.waiting { background: #e2a92b; } .dot.skipped { background: #444; }
.feed { flex: 1; overflow: auto; padding: 4px 10px 16px; min-height: 120px; }
.msg { display: flex; gap: 10px; padding: 10px 8px; border-radius: 10px; cursor: pointer; }
.msg:hover, .msg:focus-visible { background: var(--panel-2); outline: none; }
.msg .body { min-width: 0; flex: 1; }
.msg .head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; font-size: 12px; }
.msg .head b { font-size: 13px; }
.msg .time { color: var(--muted); font-size: 11px; margin-left: auto; }
.msg .text { margin-top: 4px; color: #d6d9e6; font-size: 13px; line-height: 1.45; overflow-wrap: anywhere; }
.msg .chip { padding: 1px 8px; font-size: 11px; }
.empty { color: var(--muted); font-size: 13px; padding: 8px; }
.foot { color: var(--muted); font-size: 11px; padding: 10px 18px; border-top: 1px solid var(--line); }
.scrim { position: fixed; inset: 0; background: rgba(5, 6, 12, .55); opacity: 0; pointer-events: none; transition: opacity .15s; z-index: 9; }
.scrim.open { opacity: 1; pointer-events: auto; }
.drawer { position: fixed; top: 0; right: 0; height: 100vh; width: min(760px, 100vw); background: var(--panel);
  border-left: 1px solid var(--line); transform: translateX(100%); transition: transform .18s ease-out;
  display: flex; flex-direction: column; z-index: 10; }
.drawer.open { transform: none; }
.instant { transition: none !important; }
.dhead { display: flex; align-items: center; gap: 12px; padding: 16px 18px; border-bottom: 1px solid var(--line); }
.dhead .avatar { width: 40px; height: 40px; font-size: 13px; }
.dhead h3 { margin: 0; font-size: 17px; }
.dhead .sub { color: var(--muted); font-size: 12px; margin-top: 4px; display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.close { margin-left: auto; width: 34px; height: 34px; border-radius: 8px; border: 1px solid var(--line);
  background: var(--panel-2); cursor: pointer; font-size: 18px; flex: none; }
.dnote { padding: 12px 18px; border-bottom: 1px solid var(--line); background: var(--panel-2); font-size: 13px; line-height: 1.5; overflow-wrap: anywhere; }
.tabs { display: flex; gap: 4px; padding: 8px 14px 0; border-bottom: 1px solid var(--line); overflow-x: auto; }
.tab { padding: 9px 12px; border: 0; border-bottom: 2px solid transparent; background: none; cursor: pointer;
  color: var(--muted); white-space: nowrap; font-size: 13px; }
.tab.on { color: var(--ink); border-bottom-color: var(--accent); }
.dbody { flex: 1; overflow: auto; padding: 18px; line-height: 1.55; }
.dfoot { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; padding: 12px 18px; border-top: 1px solid var(--line);
  color: var(--muted); font-size: 12px; }
.btn { display: inline-flex; align-items: center; gap: 6px; padding: 7px 12px; border-radius: 8px; border: 1px solid var(--line);
  background: var(--panel-2); color: var(--ink); text-decoration: none; cursor: pointer; font-size: 12px; }
.btn:hover { border-color: var(--accent); }
.paused { margin-left: auto; }
.md h1, .md h2, .md h3, .md h4 { margin: 18px 0 8px; line-height: 1.3; }
.md h1 { font-size: 20px; } .md h2 { font-size: 16px; } .md h3 { font-size: 14px; } .md h4 { font-size: 13px; }
.md > :first-child { margin-top: 0; }
.md p { margin: 8px 0; } .md ul, .md ol { margin: 6px 0; padding-left: 22px; }
.md code, .kv code, .item code, td code, .card code { background: #11131c; border: 1px solid var(--line); padding: 1px 5px; border-radius: 5px; font-size: 12px; overflow-wrap: anywhere; }
pre { background: #11131c; border: 1px solid var(--line); border-radius: 10px; padding: 12px; overflow: auto; font-size: 12px; line-height: 1.5; }
pre code { background: none; border: 0; padding: 0; }
table { border-collapse: collapse; width: 100%; font-size: 13px; margin: 8px 0; }
th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--line); vertical-align: top; }
th { color: var(--muted); font-weight: 600; font-size: 12px; }
.md blockquote { margin: 8px 0; padding: 4px 12px; border-left: 3px solid var(--line); color: var(--muted); }
.card { background: var(--panel-2); border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; margin: 12px 0; }
.card h4 { margin: 0 0 8px; font-size: 13px; }
.item { padding: 8px 0; border-bottom: 1px dashed var(--line); font-size: 13px; overflow-wrap: anywhere; }
.item:last-child { border-bottom: 0; }
.item .loc { color: var(--muted); font-size: 12px; margin-top: 2px; }
.kv { display: grid; grid-template-columns: 140px minmax(0, 1fr); gap: 8px 12px; font-size: 13px; margin-bottom: 8px; }
.kv > span:nth-child(odd) { color: var(--muted); }
details { margin-top: 14px; } summary { cursor: pointer; color: var(--muted); font-size: 12px; }
.j-key { color: #8fd0ff; } .j-str { color: #b9e88a; } .j-num { color: #ffbf7a; } .j-lit { color: #ff8fb3; }
.pair { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 18px; }
.pair figure { margin: 0; }
.pair img, .pair video { width: 100%; max-height: 460px; object-fit: contain; background: #000; border-radius: 8px; border: 1px solid var(--line); }
figcaption { color: var(--muted); font-size: 11px; margin-top: 4px; }
.seg { display: inline-flex; border: 1px solid var(--line); border-radius: 9px; overflow: hidden; margin-bottom: 14px; }
.seg button { border: 0; background: var(--panel-2); padding: 7px 12px; cursor: pointer; font-size: 12px; color: var(--muted); }
.seg button.on { background: var(--accent); color: #1a1300; font-weight: 600; }
.compare { --pos: 50%; position: relative; height: min(520px, 68vh); background: #000; border-radius: 10px;
  border: 1px solid var(--line); overflow: hidden; touch-action: pan-y; user-select: none; cursor: ew-resize; margin-bottom: 6px; }
.compare img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; pointer-events: none; }
.compare .c-before { clip-path: inset(0 calc(100% - var(--pos)) 0 0); }
.compare .c-line { position: absolute; top: 0; bottom: 0; left: var(--pos); width: 2px; margin-left: -1px; background: var(--accent); pointer-events: none; }
.compare .c-knob { position: absolute; top: 50%; left: var(--pos); width: 30px; height: 30px; margin: -15px 0 0 -15px; border-radius: 50%;
  background: var(--accent); color: #1a1300; display: grid; place-items: center; font-size: 13px; font-weight: 700; pointer-events: none; box-shadow: 0 2px 8px rgba(0,0,0,.5); }
.compare input { position: absolute; inset: auto 0 0 0; width: 100%; opacity: 0; height: 100%; margin: 0; cursor: ew-resize; }
.compare:focus-within .c-knob { outline: 3px solid #fff; outline-offset: 2px; }
.compare .c-tag { position: absolute; top: 8px; padding: 2px 8px; border-radius: 6px; background: rgba(0,0,0,.65); font-size: 11px; pointer-events: none; }
.compare .c-tag.l { left: 8px; } .compare .c-tag.r { right: 8px; }
.muted { color: var(--muted); }
</style>
</head>
<body>
<div class="app">
  <section class="stage">
    <div class="topbar">
      <div class="brand">AGENT OFFICE</div>
      <div class="grow"><b id="ticket"></b> <span class="ticket-title" id="ticketTitle"></span></div>
      <label class="picker" id="projectWrap" hidden><span>Project</span><select id="projectPicker" aria-label="Project"></select></label>
      <label class="picker" id="pickerWrap" hidden><span>Workflow</span><select id="runPicker" aria-label="Workflow run"></select></label>
      <label class="picker" id="themeWrap" title="The office dresses for the season and the holiday"><span>Decor</span><select id="themePicker" aria-label="Office decoration">
        <option value="auto">Auto</option><option value="off">Off</option>
        <optgroup label="Season"><option value="spring">Spring</option><option value="summer">Summer</option><option value="autumn">Autumn</option><option value="winter">Winter</option></optgroup>
        <optgroup label="Holiday"><option value="christmas">Christmas</option><option value="halloween">Halloween</option><option value="easter">Easter</option><option value="valentine">Valentine's</option></optgroup>
      </select></label>
      <button class="picker" id="soundToggle" type="button" title="A short sound when a run starts waiting for you"></button>
      <span id="statusChip"></span>
    </div>
    <div class="room-wrap"><svg class="room" id="room" role="img" aria-label="The agents at their desks"></svg></div>
    <div class="hint">Click a desk, a file card or a message to read what that agent produced.</div>
  </section>
  <aside class="side">
    <div class="section" id="summary"></div>
    <div class="section"><h2>Workflow files</h2><div class="files" id="files"></div></div>
    <div class="section" style="padding-bottom:4px;border-bottom:0"><h2>Activity</h2></div>
    <div class="feed" id="feed"></div>
    <div class="foot" id="foot"></div>
  </aside>
</div>
<div class="scrim" id="scrim"></div>
<aside class="drawer" id="drawer" aria-hidden="true" role="dialog" aria-label="Agent details">
  <div class="dhead" id="dhead"></div>
  <div class="dnote" id="dnote"></div>
  <div class="tabs" id="tabs" role="tablist"></div>
  <div class="dbody" id="dbody"></div>
  <div class="dfoot" id="dfoot"></div>
</aside>
<script>
let DATA = __DATA__;
// The run on screen ("<app>/<ticket>"), kept in the address so a reload or a link reopens it.
const hashParams = () => new URLSearchParams(location.hash.slice(1));
let RUN_KEY = hashParams().get("run") || null;
function setHash(agent, tab) {
  const h = new URLSearchParams();
  if (RUN_KEY) h.set("run", RUN_KEY);
  if (agent) { h.set("agent", agent); if (tab) h.set("tab", tab); }
  const text = h.toString();
  history.replaceState(null, "", text ? `#${text}` : location.pathname);
}
__SIM__
__SEASON__
const ROLE_OF_STAGE = { T0: "Setup", T1: "Planner", T2: "Planner", T3: "Planner", T4: "Implementer", T4L: "Tech Lead",
  T5: "Quality gate", T6: "Reviewer", T7: "Device", T8: "Delivery", T9: "Orchestrator", T10: "PR Watcher" };
const ROLE_ALIAS = { Triage: "Planner", Localizer: "Planner", Telemetry: "Orchestrator", Bootstrap: "Orchestrator" };
const LOOK = { Orchestrator: ["#2a1d14", "#f1c27d"], Setup: ["#c24d2c", "#e0ac69"], Planner: ["#1d1d1d", "#f6d1b0"],
  Implementer: ["#6b3e1e", "#c68642"], Reviewer: ["#e7c35a", "#f6d1b0"], Device: ["#3a2a5a", "#8d5524"], Delivery: ["#111", "#ffdbac"],
  "Tech Lead": ["#4a2c2a", "#e0ac69"], "Implementer 2": ["#d35400", "#f6d1b0"], "Implementer 3": ["#2c3e50", "#a1665e"],
  "PR Watcher": ["#3949ab", "#c68642"] };
const STATE_LABEL = { working: "working", done: "done", failed: "needs a fix", skipped: "not needed", waiting: "waiting", idle: "idle" };
// The roles on this page, in the order the work flows (a team adds the Tech Lead and more Implementers).
const roles = () => DATA.ticket ? ["Orchestrator", ...(DATA.desks || []).map(d => d.role)] : [];
const EDITORS = ["Implementer", "Implementer 2", "Implementer 3", "Tech Lead"];

const esc = t => String(t ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const fmtS = v => { if (v == null) return "—"; const s = Math.round(v); return s >= 3600 ? `${Math.floor(s / 3600)}h${String(Math.floor(s % 3600 / 60)).padStart(2, "0")}m` : s >= 60 ? `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s` : `${s}s`; };
const fmtT = v => v == null ? "—" : v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1000 ? `${(v / 1000).toFixed(1)}k` : String(v);
// Tokens still growing: an agent is working and its count so far comes from the host's transcript.
const liveTok = on => on ? `<i class="livedot tokdot" title="So far: still working (read from the ${on === true ? "host" : esc(on)} transcript)"></i>` : "";
const fmtB = v => v == null ? "" : v >= 1e6 ? `${(v / 1e6).toFixed(1)} MB` : v >= 1000 ? `${Math.round(v / 1000)} KB` : `${v} B`;
// The run's own data says live, unless the index already knows nothing works on it any more (a run whose
// worktree was removed keeps its last data script, written while it was live).
const live = () => {
  if (!DATA.live) return false;
  try { const entry = runOf(RUN_KEY); return !entry || entry.live !== false; } catch (e) { return true; }
};
// The run waits for the host while its agents work: show that as running.
// A run left running that nothing works on any more (a closed session, a removed worktree) is "unfinished".
const runStatus = () => DATA.status === "awaiting_host" && (DATA.desks || []).some(d => d.state === "working") ? "running"
  : ["running", "awaiting_host"].includes(DATA.status) && !live() ? "unfinished" : (DATA.status || "idle");
const now = () => Date.now() / 1000;
// Seconds an agent has worked: what was recorded, plus the open stretch while it is working right now.
function liveSeconds(desk) {
  if (!desk) return null;
  let since = desk.running_since;
  if (since == null && desk.state === "working" && live() && desk.stage !== "boss") {
    const open = ((DATA.work || {})[desk.role] || []).find(([, e]) => e == null);
    if (open) since = open[0];
  }
  if (since == null || !live()) return desk.seconds;
  return (desk.seconds || 0) + Math.max(0, now() - since);
}
const ago = s => s < 5 ? "just now" : s < 60 ? `${Math.floor(s)}s ago` : s < 3600 ? `${Math.floor(s / 60)}m ago` : `${Math.floor(s / 3600)}h ago`;
// Files the change touches, attributed to the agent who owns them (a team splits files by slice).
function changesFor(role) {
  const all = DATA.changes || [], team = DATA.team || null, owners = (team && team.owners) || {};
  const sliceRole = id => id === "S1" ? "Implementer" : `Implementer ${String(id).slice(1)}`;
  const present = new Set((DATA.desks || []).map(d => d.role));
  if (role === "Tech Lead") return all;
  if (!EDITORS.includes(role)) return [];
  return all.filter(c => {
    const owner = owners[c.path] ? sliceRole(owners[c.path]) : (present.has("Tech Lead") && Object.keys(owners).length ? "Tech Lead" : "Implementer");
    return owner === role;
  });
}
// The card of an agent at work is always highlighted; it also pulses right after it wrote something.
function cardMarks(role, t) {
  const busy = live() && deskOf(role).state === "working";
  return { busy, fresh: live() && t - lastTouch(role) < 10 };
}
function lastTouch(role) {
  let t = 0;
  for (const a of (DATA.artifacts || {})[role] || []) t = Math.max(t, a.mtime || 0);
  if (role !== "Tech Lead") for (const c of changesFor(role)) t = Math.max(t, c.mtime || 0);
  return t;
}
const chip = (s, label) => `<span class="chip ${esc(String(s).toLowerCase().split(" ")[0])}">${esc(label || s)}</span>`;

function bossDesk() {
  const s = DATA.status || "idle";
  const current = (DATA.desks || []).find(d => d.stage === DATA.current);
  const busy = (DATA.desks || []).filter(d => d.state === "working").map(d => d.role);
  // Running with nobody at work (CI, a reviewer, the developer): the Orchestrator waits too.
  const state = s === "completed" ? "done" : s === "escalated" ? "failed" : s === "paused" ? "waiting" : s === "idle" ? "idle"
    : busy.length ? "working" : "waiting";
  const note = DATA.needs_you ? `Waiting for your answer: ${DATA.needs_you.why || DATA.question || ""}`
    : s === "paused" ? `Waiting for your answer: ${DATA.question || ""}`
    : busy.length ? `Coordinating · now ${busy.length > 2 ? `${busy.length} agents` : busy.join(" + ")}`
    : s === "completed" ? (DATA.pr ? ((DATA.draft || []).length ? "Draft PR delivered" : "PR delivered") : "Run finished")
    : (DATA.desks || []).some(d => d.role === "PR Watcher" && d.state === "waiting") ? "Waiting on the PR"
    : current ? `Coordinating · next ${current.role}` : "";
  // Its clock is the time some agent worked (`active`); older data without it falls back to the wall clock.
  const active = DATA.active;
  const running = !active && live() && !DATA.totals_final && DATA.created_at;
  return { stage: "boss", role: "Orchestrator", kind: "agent", colour: "#d4a72c", state: DATA.needs_you ? "waiting" : state, note,
    raise: !!DATA.needs_you,
    seconds: active ? active.seconds : running ? 0 : (DATA.totals || {}).wall_time_seconds,
    running_since: active ? active.since : running ? DATA.created_at : null,
    tokens: (DATA.totals || {}).tokens, tokens_live: (DATA.totals || {}).tokens_live };
}
const desks = () => DATA.ticket ? [bossDesk(), ...(DATA.desks || [])] : [];
const deskOf = role => desks().find(d => d.role === role) || { role, colour: role === "Orchestrator" ? "#d4a72c" : "#888", state: "idle" };

/* ---------- seasons and holidays: the office's own decoration ---------- */
// What the room wears today: the season where the office is, with the holiday of the week on top.
// The picker can force one or turn it off ("off" draws the plain office).
const PLACE = (() => {
  let tz = "";
  try { tz = Intl.DateTimeFormat().resolvedOptions().timeZone; } catch (e) { /* no Intl: northern defaults */ }
  const place = SEASON.placeOf(tz);
  try { const h = localStorage.getItem("office.hemisphere"); if (h === "north" || h === "south") place.hemisphere = h; } catch (e) { /* storage blocked */ }
  return place;
})();
let THEME_PREF = "auto";
try { THEME_PREF = localStorage.getItem("office.theme") || "auto"; } catch (e) { /* storage blocked: automatic */ }
let THEME = SEASON.resolve(new Date(), THEME_PREF, PLACE);
const THEME_NAME = { spring: "spring", summer: "summer", autumn: "autumn", winter: "winter", christmas: "Christmas",
  halloween: "Halloween", easter: "Easter", valentine: "Valentine's" };

/* ---------- isometric room ---------- */
const TW = 56, TH = 28, W = SIM.W, D = SIM.D, WALL = 112, PAD = 26;
// The office for the agents on this page; rebuilt when a team joins (more desks, other walkways).
const rosterOf = () => roles().filter(r => SIM.ORDER.includes(r));
let OFFICE = SIM.build(rosterOf()), ROSTER_KEY = rosterOf().join();
const OX = D * TW / 2 + PAD, OY = WALL + PAD + 10;
const VW = (W + D) * TW / 2 + PAD * 2, VH = (W + D) * TH / 2 + WALL + PAD * 2 + 20;
const iso = (x, y, z = 0) => [OX + (x - y) * TW / 2, OY + (x + y) * TH / 2 - z];
const pts = a => a.map(p => p.map(n => n.toFixed(1)).join(",")).join(" ");
const poly = (a, fill, extra = "") => `<polygon points="${pts(a)}" fill="${fill}" stroke="rgba(0,0,0,.35)" stroke-width="1" stroke-linejoin="round" ${extra}/>`;
function shade(hex, f) {
  const n = parseInt(hex.slice(1), 16), c = [n >> 16, (n >> 8) & 255, n & 255].map(v => Math.max(0, Math.min(255, Math.round(v * f))));
  return `#${c.map(v => v.toString(16).padStart(2, "0")).join("")}`;
}
function box(x, y, z, w, d, h, color, extra = "") {
  const top = [iso(x, y, z + h), iso(x + w, y, z + h), iso(x + w, y + d, z + h), iso(x, y + d, z + h)];
  const right = [iso(x + w, y, z), iso(x + w, y + d, z), iso(x + w, y + d, z + h), iso(x + w, y, z + h)];
  const front = [iso(x, y + d, z), iso(x + w, y + d, z), iso(x + w, y + d, z + h), iso(x, y + d, z + h)];
  return `<g ${extra}>${poly(front, shade(color, .72))}${poly(right, shade(color, .86))}${poly(top, color)}</g>`;
}
const tile = (x, y, fill, stroke) => `<polygon points="${pts([iso(x, y), iso(x + 1, y), iso(x + 1, y + 1), iso(x, y + 1)])}" fill="${fill}" stroke="${stroke}" stroke-width=".6"/>`;
function floorTiles() {
  let out = "";
  for (let x = 0; x < W; x++) for (let y = 0; y < D; y++) {
    if (x < 12) out += tile(x, y, (x + y) % 2 ? "#c9b896" : "#d6c7a5", "#b9a885");          // office
    else if (x === 12) out += tile(x, y, y % 2 ? "#a77b52" : "#b0845a", "#8e6642");        // corridor planks
    else out += tile(x, y, (x + y) % 2 ? "#cfe3e6" : "#eef6f7", "#b5cdd1");                // copa tiles
  }
  out += poly([iso(5.0, 0.5), iso(9.2, 0.5), iso(9.2, 2.6), iso(5.0, 2.6)], "#7a4e9c", 'opacity=".5"');
  out += poly([iso(13.5, 6.55), iso(16.0, 6.55), iso(16.0, 7.55), iso(13.5, 7.55)], "#d98b5f", 'opacity=".55"');
  return out;
}
function walls() {
  const H = WALL;
  let out = poly([iso(0, 0), iso(W, 0), iso(W, 0, H), iso(0, 0, H)], "#8fa9c8");
  out += poly([iso(12, 0), iso(W, 0), iso(W, 0, H), iso(12, 0, H)], "#9cc5b9");
  out += poly([iso(0, 0), iso(0, D), iso(0, D, H), iso(0, 0, H)], "#7591b4");
  out += poly([iso(0, 0, H), iso(W, 0, H), iso(W, -0.25, H), iso(0, -0.25, H)], "#5b6f8c");
  out += poly([iso(0, 0, H), iso(0, D, H), iso(-0.25, D, H), iso(-0.25, 0, H)], "#4f6280");
  // light falls from the windows: walls brighter at the top, darker near the floor
  out += `<polygon points="${pts([iso(0, 0), iso(W, 0), iso(W, 0, H), iso(0, 0, H)])}" fill="url(#g-wall)"/>`;
  out += `<polygon points="${pts([iso(0, 0), iso(0, D), iso(0, D, H), iso(0, 0, H)])}" fill="url(#g-wall)"/>`;
  out += poly([iso(0, 0, 10), iso(W, 0, 10), iso(W, 0, 0), iso(0, 0, 0)], "#5e4a3a");
  out += poly([iso(0, 0, 10), iso(0, D, 10), iso(0, D, 0), iso(0, 0, 0)], "#4f3e31");
  for (const wx of [1.4, 9.0]) {
    out += poly([iso(wx, 0, 86), iso(wx + 1.8, 0, 86), iso(wx + 1.8, 0, 40), iso(wx, 0, 40)], windowGlass());
    out += windowView(wx);
    out += poly([iso(wx + 0.88, 0, 86), iso(wx + 0.92, 0, 86), iso(wx + 0.92, 0, 40), iso(wx + 0.88, 0, 40)], "#6d86a8");
    out += poly([iso(wx, 0, 64), iso(wx + 1.8, 0, 64), iso(wx + 1.8, 0, 62), iso(wx, 0, 62)], "#6d86a8");
  }
  out += poly([iso(3.5, 0, 94), iso(5.5, 0, 94), iso(5.5, 0, 58), iso(3.5, 0, 58)], "#2f3d33");
  out += poly([iso(3.6, 0, 92), iso(5.4, 0, 92), iso(5.4, 0, 60), iso(3.6, 0, 60)], "#36513f");
  const [bx, by] = iso(4.5, 0, 74);
  out += `<g transform="matrix(1 0.5 0 1 ${bx} ${by})"><text x="0" y="0" font-size="7.5" fill="#e8f1df" text-anchor="middle">${esc((DATA.ticket || "NO RUN").slice(0, 10))}</text></g>`;
  // copa sign and menu board over the counter
  out += poly([iso(13.3, 0, 96), iso(15.5, 0, 96), iso(15.5, 0, 74), iso(13.3, 0, 74)], "#5b3a29");
  const [sx, sy] = iso(14.4, 0, 82);
  out += `<g transform="matrix(1 0.5 0 1 ${sx} ${sy})"><text x="0" y="0" font-size="6.5" fill="#ffe7b0" text-anchor="middle">COFFEE</text></g>`;
  out += poly([iso(0, 2.2, 88), iso(0, 3.6, 88), iso(0, 3.6, 48), iso(0, 2.2, 48)], "#ffcf5a");
  out += poly([iso(0, 2.45, 80), iso(0, 3.35, 80), iso(0, 3.35, 58), iso(0, 2.45, 58)], "#3d8bfd");
  const [cx, cy] = iso(0, 6, 76);
  out += `<g transform="matrix(1 -0.5 0 1 ${cx} ${cy})"><ellipse cx="0" cy="0" rx="10" ry="10" fill="#f4f1de" stroke="#222" stroke-width="1.5"/><path d="M0 0 V-6 M0 0 H4" stroke="#222" stroke-width="1.4"/></g>`;
  return out + wallDecor();
}
function bubble(x, y, text, bad) {
  const words = String(text || "").slice(0, 48).split(" "), lines = [""];
  for (const w of words) {
    const next = (lines[lines.length - 1] + " " + w).trim();
    if (next.length > 22 && lines[lines.length - 1] && lines.length < 2) lines.push(w); else lines[lines.length - 1] = next;
  }
  const width = Math.max(...lines.map(l => l.length)) * 5.3 + 14, height = lines.length * 9 + 10, fill = bad ? "#ffe1e1" : "#ffffff";
  let out = `<g><rect x="${(x - width / 2).toFixed(1)}" y="${(y - height).toFixed(1)}" width="${width.toFixed(1)}" height="${height}" rx="4" fill="${fill}" stroke="#222" stroke-width="1.2"/>`;
  out += `<polygon points="${x - 4},${y - 0.6} ${x + 4},${y - 0.6} ${x},${y + 5}" fill="${fill}" stroke="#222" stroke-width="1.2"/><rect x="${x - 3.4}" y="${y - 2.2}" width="6.8" height="2.6" fill="${fill}"/>`;
  lines.forEach((l, i) => out += `<text x="${x}" y="${(y - height + 12 + i * 9).toFixed(1)}" font-size="5.6" text-anchor="middle" fill="#111">${esc(l)}</text>`);
  return out + "</g>";
}
function tag(x, y, desk) {
  const width = desk.role.length * 6 + 18;
  const colour = { working: "#ffc94d", done: "#4fd07d", failed: "#ff6262", waiting: "#e2a92b" }[desk.state] || "#9aa1b8";
  return `<g><rect x="${(x - width / 2).toFixed(1)}" y="${y - 12}" width="${width}" height="13" rx="6.5" fill="rgba(10,12,20,.85)"/><circle cx="${(x - width / 2 + 7.5).toFixed(1)}" cy="${y - 5.5}" r="2.7" fill="${colour}"/><text x="${x + 3.5}" y="${y - 3}" font-size="5.8" text-anchor="middle" fill="#fff">${esc(desk.role)}</text></g>`;
}
function statusMark(x, y, desk) {
  if (desk.state === "done") return `<g><circle cx="${x}" cy="${y}" r="7" fill="#4fd07d" stroke="#173" stroke-width="1.2"/><path d="M${x - 3.5} ${y} l2.4 2.6 l4.6 -5" stroke="#fff" stroke-width="1.8" fill="none"/></g>`;
  if (desk.state === "failed") return `<g><circle cx="${x}" cy="${y}" r="7" fill="#ff6262" stroke="#611" stroke-width="1.2"/><rect x="${x - 1}" y="${y - 4.5}" width="2" height="5.5" fill="#fff"/><rect x="${x - 1}" y="${y + 2}" width="2" height="2" fill="#fff"/></g>`;
  if (desk.state === "idle") return `<g class="zz"><text x="${x}" y="${y + 3}" font-size="7" fill="#fff" text-anchor="middle" stroke="#222" stroke-width=".5">z z</text></g>`;
  if (desk.state === "waiting") return `<g class="zz"><text x="${x}" y="${y + 3}" font-size="8" fill="#ffc94d" text-anchor="middle" stroke="#222" stroke-width=".5">?</text></g>`;
  return "";
}
const EXTRAS = {
  Planner: (tx, ty, w) => box(tx + w - 0.75, ty + 0.25, 17, 0.45, 0.32, 1.5, "#f4f1de") + box(tx + w - 0.7, ty + 0.3, 18.5, 0.45, 0.32, 1.5, "#ffe39a"),
  Setup: (tx, ty, w) => box(tx + w - 0.7, ty + 0.25, 17, 0.4, 0.3, 4, "#c0392b") + box(tx + w - 0.7, ty + 0.25, 21, 0.4, 0.3, 4, "#2980b9") + box(tx + w - 0.7, ty + 0.25, 25, 0.4, 0.3, 4, "#27ae60"),
  Implementer: (tx, ty, w) => box(tx + w - 0.62, ty + 0.35, 17, 0.25, 0.25, 7, "#f4f1de"),
  Reviewer: (tx, ty, w) => box(tx + w - 0.75, ty + 0.25, 17, 0.45, 0.32, 1.5, "#f4f1de") + box(tx + w - 0.5, ty + 0.3, 18.5, 0.12, 0.12, 6, "#c0392b"),
  Device: (tx, ty, w, on) => box(tx + w - 0.6, ty + 0.3, 17, 0.22, 0.4, 2, "#111") + poly([iso(tx + w - 0.57, ty + 0.34, 19.2), iso(tx + w - 0.41, ty + 0.34, 19.2), iso(tx + w - 0.41, ty + 0.66, 19.2), iso(tx + w - 0.57, ty + 0.66, 19.2)], on ? "#7fe0ff" : "#2c3b47"),
  Delivery: (tx, ty, w) => box(tx + w - 0.8, ty + 0.2, 17, 0.55, 0.45, 9, "#c8a46a") + box(tx + w - 0.8, ty + 0.2, 26, 0.55, 0.45, 1, "#a8844a"),
  Orchestrator: (tx, ty, w) => box(tx + w - 0.6, ty + 0.3, 17, 0.25, 0.25, 7, "#f4f1de") + box(tx + 0.95, ty + 0.35, 17, 0.5, 0.3, 1.2, "#2c3e50"),
  "Tech Lead": (tx, ty, w) => box(tx + 0.15, ty + 0.3, 17, 0.3, 0.3, 0.8, "#ffe39a") + box(tx + 0.2, ty + 0.5, 17.8, 0.3, 0.3, 0.8, "#9ad0ff") + box(tx + w - 0.6, ty + 0.3, 17, 0.25, 0.25, 7, "#f4f1de"),
  "Implementer 2": (tx, ty, w) => box(tx + w - 0.55, ty + 0.35, 17, 0.25, 0.25, 7, "#ffd6a5"),
  "Implementer 3": (tx, ty, w) => box(tx + w - 0.55, ty + 0.35, 17, 0.25, 0.25, 7, "#caffbf"),
};
// A soft contact shadow on the floor, offset away from the light (top-left).
const floorShadow = (f, spread = 0.22) => poly([iso(f.x + 0.06, f.y + 0.06), iso(f.x + f.w + spread, f.y + 0.06), iso(f.x + f.w + spread, f.y + f.d + spread), iso(f.x + 0.06, f.y + f.d + spread)], "rgba(25,20,35,.16)", 'stroke="none"');
// One drawing per furniture kind, from the SIM plan (the single source of positions).
function drawFurniture(f, ctx) {
  const shadowed = ["desk", "machine", "counter", "fridge", "table", "sofa-seat", "plant", "cooler", "tv"].includes(f.kind);
  return (shadowed ? floorShadow(f) : "") + drawFurnitureBody(f, ctx);
}
function drawFurnitureBody(f, ctx) {
  const desk = f.role ? deskOf(f.role) : null, working = desk && desk.state === "working";
  const dim = desk && desk.state === "skipped" ? 'opacity=".42"' : "";
  if (f.kind === "desk") {
    const { x: tx, y: ty, w: wide } = f, screen = ctx.screenFor(f.role);
    let d = box(tx, ty, 0, wide, 0.9, 17, f.role === "Orchestrator" ? "#6d3f22" : "#9a6a3f", dim);
    // The monitor faces its owner, who faces the front of the room: we see its back, Habbo style.
    // A screen in use lights the monitor's edges and the desk around it.
    const mx = tx + wide / 2 - 0.27, my = ty + 0.06;
    if (screen.lines) {
      const [gx, gy] = iso(mx + 0.27, my + 0.42, 17);  // light spilling on the desktop, in front of the monitor
      d += `<ellipse cx="${gx.toFixed(1)}" cy="${gy.toFixed(1)}" rx="15" ry="6" fill="${screen.fill}" opacity=".2" ${screen.cls}/>`;
    }
    d += box(mx + 0.2, my + 0.04, 17, 0.14, 0.08, 4, "#2b2e38", dim);
    d += box(mx, my, 21, 0.54, 0.12, 12, "#2b2e38", dim);
    d += poly([iso(mx + 0.2, my + 0.12, 28.5), iso(mx + 0.34, my + 0.12, 28.5), iso(mx + 0.34, my + 0.12, 26.5), iso(mx + 0.2, my + 0.12, 26.5)], "#6b7080");
    if (screen.lines) d += poly([iso(mx, my, 33), iso(mx + 0.54, my, 33), iso(mx + 0.54, my + 0.12, 33), iso(mx, my + 0.12, 33)], screen.fill, screen.cls);
    if (EXTRAS[f.role] && !dim) d += EXTRAS[f.role](tx, ty, wide, working);
    return d;
  }
  if (f.kind === "chair") return box(f.x, f.y + 0.07, 0, 0.5, 0.45, 10, "#454a5c", dim) + box(f.x, f.y, 10, 0.5, 0.08, 18, "#3a3e4e", dim);
  if (f.kind === "machine") {
    const lamp = desk.state === "done" ? "#4fd07d" : desk.state === "failed" ? "#ff6262" : working ? "#ffc94d" : "#555";
    const { x, y } = f, fy = y + 0.9;
    let m = box(x, y, 0, 1.1, 0.9, 54, "#9aa4b2", dim);
    m += poly([iso(x + 0.12, fy, 46), iso(x + 0.98, fy, 46), iso(x + 0.98, fy, 30), iso(x + 0.12, fy, 30)], working ? "#1d4a5e" : "#13212b", working ? 'class="screen-on"' : "");
    m += poly([iso(x + 0.2, fy, 24), iso(x + 0.36, fy, 24), iso(x + 0.36, fy, 18), iso(x + 0.2, fy, 18)], lamp, working ? 'class="lamp-on"' : "");
    for (let i = 0; i < 3; i++) m += poly([iso(x + 0.5, fy, 24 - i * 4), iso(x + 0.95, fy, 24 - i * 4), iso(x + 0.95, fy, 22.6 - i * 4), iso(x + 0.5, fy, 22.6 - i * 4)], "#5d6673");
    return m;
  }
  if (f.kind === "plant") return drawPlant(f);
  if (f.kind === "cooler") {
    const [px, py] = iso(f.x + 0.25, f.y + 0.25, 26);
    return box(f.x, f.y, 0, 0.5, 0.5, 26, "#e8e8ee") + `<ellipse cx="${px}" cy="${py - 9}" rx="8" ry="10" fill="#8fd3ff" stroke="rgba(0,0,0,.3)"/>`;
  }
  if (f.kind === "counter") {
    let c = box(f.x, f.y, 0, f.w, f.d, 22, "#7b5a43") + box(f.x - 0.02, f.y - 0.02, 22, f.w + 0.04, f.d + 0.04, 2, "#e9e4da");
    c += box(f.x + 0.3, f.y + 0.12, 24, 0.55, 0.42, 20, "#2d2f36") + poly([iso(f.x + 0.38, f.y + 0.54, 38), iso(f.x + 0.78, f.y + 0.54, 38), iso(f.x + 0.78, f.y + 0.54, 31), iso(f.x + 0.38, f.y + 0.54, 31)], "#ff9f43");
    c += box(f.x + 1.15, f.y + 0.2, 24, 0.16, 0.16, 5, "#fff") + box(f.x + 1.4, f.y + 0.2, 24, 0.16, 0.16, 5, "#fff") + box(f.x + 1.9, f.y + 0.12, 24, 0.5, 0.4, 7, "#c0392b");
    return c;
  }
  if (f.kind === "fridge") return box(f.x, f.y, 0, f.w, f.d, 54, "#dfe6ee") + poly([iso(f.x + 0.1, f.y + f.d, 46), iso(f.x + 0.14, f.y + f.d, 46), iso(f.x + 0.14, f.y + f.d, 32), iso(f.x + 0.1, f.y + f.d, 32)], "#8a96a3");
  if (f.kind === "table") return box(f.x + 0.5, f.y + 0.4, 0, 0.2, 0.2, 14, "#5c4033") + box(f.x, f.y, 14, f.w, f.d, 3, "#c98d5a") + box(f.x + 0.3, f.y + 0.35, 17, 0.14, 0.14, 4, "#fff");
  if (f.kind === "stool") return box(f.x + 0.16, f.y + 0.16, 0, 0.12, 0.12, 8, "#555") + box(f.x, f.y, 8, f.w, f.d, 3, "#e67e22");
  if (f.kind === "sofa-seat") return box(f.x, f.y, 0, f.w, f.d, 10, "#3f6fb5") + box(f.x + 0.05, f.y + 0.05, 10, f.w / 2 - 0.08, f.d - 0.1, 2.5, "#4a7cc4") + box(f.x + f.w / 2 + 0.03, f.y + 0.05, 10, f.w / 2 - 0.08, f.d - 0.1, 2.5, "#4a7cc4");
  if (f.kind === "sofa-back") return box(f.x, f.y, 0, f.w, f.d, 24, "#355f9c");
  if (f.kind === "sofa-arm") return box(f.x, f.y, 0, f.w, f.d, 15, "#2f5590");
  if (f.kind === "tv") {  // low stand, console and a TV whose screen faces the room (+y)
    const playing = Object.values(PLACED).some(pl => pl && pl.mode === "sofa");
    let tv = box(f.x, f.y, 0, f.w, f.d, 12, "#5d4037") + box(f.x + 0.15, f.y + 0.1, 12, 0.45, 0.3, 4, "#1c1c22");
    tv += poly([iso(f.x + 0.22, f.y + 0.4, 14.5), iso(f.x + 0.32, f.y + 0.4, 14.5), iso(f.x + 0.32, f.y + 0.4, 13.5), iso(f.x + 0.22, f.y + 0.4, 13.5)], playing ? "#2ecc71" : "#555");
    tv += box(f.x + 0.95, f.y + 0.28, 12, 0.22, 0.12, 2, "#2d3436") + box(f.x + 1.35, f.y + 0.2, 12, 0.14, 0.1, 4, "#2d3436");
    tv += box(f.x + 0.75, f.y + 0.15, 12, 0.5, 0.15, 6, "#111");
    tv += box(f.x + 0.05, f.y + 0.12, 18, 1.9, 0.12, 28, "#15151b");
    const sy = f.y + 0.24, screen = [iso(f.x + 0.14, sy, 44), iso(f.x + 1.86, sy, 44), iso(f.x + 1.86, sy, 20), iso(f.x + 0.14, sy, 20)];
    tv += poly(screen, playing ? "#2c3e8f" : "#20232b", playing ? 'class="screen-on"' : "");
    if (playing) {  // a little platform game
      tv += poly([iso(f.x + 0.14, sy, 25), iso(f.x + 1.86, sy, 25), iso(f.x + 1.86, sy, 20), iso(f.x + 0.14, sy, 20)], "#27ae60");
      tv += poly([iso(f.x + 0.55, sy, 31), iso(f.x + 0.75, sy, 31), iso(f.x + 0.75, sy, 25), iso(f.x + 0.55, sy, 25)], "#e74c3c", 'class="zz"');
      tv += poly([iso(f.x + 1.2, sy, 36), iso(f.x + 1.5, sy, 36), iso(f.x + 1.5, sy, 33), iso(f.x + 1.2, sy, 33)], "#f1c40f");
      tv += poly([iso(f.x + 1.6, sy, 41), iso(f.x + 1.72, sy, 41), iso(f.x + 1.72, sy, 39), iso(f.x + 1.6, sy, 39)], "#fff");
    }
    return tv;
  }
  return "";
}
// Painter's order for an isometric scene: a dependency sort on footprints, so a walking agent can be
// in front of one desk and behind the next. Items whose screen boxes do not overlap need no order.
function screenBox(it) {
  const h = it.h || 40;
  return { x0: iso(it.x, it.y + it.d)[0], x1: iso(it.x + it.w, it.y)[0], y0: iso(it.x, it.y, h)[1], y1: iso(it.x + it.w, it.y + it.d)[1] };
}
function behind(a, b) {
  const e = 1e-3;
  const ax = a.x + a.w <= b.x + e, ay = a.y + a.d <= b.y + e, bx = b.x + b.w <= a.x + e, by = b.y + b.d <= a.y + e;
  if ((ax || ay) && !(bx || by)) return true;
  if ((bx || by) && !(ax || ay)) return false;
  if (!(ax || ay || bx || by)) return (a.prio || 0) < (b.prio || 0) || ((a.prio || 0) === (b.prio || 0) && a.x + a.y < b.x + b.y);
  return a.x + a.w / 2 + a.y + a.d / 2 < b.x + b.w / 2 + b.y + b.d / 2;
}
function depthSort(items) {
  const n = items.length, boxes = items.map(screenBox), after = items.map(() => []), indeg = new Array(n).fill(0);
  for (let i = 0; i < n; i++) for (let j = i + 1; j < n; j++) {
    const a = boxes[i], b = boxes[j];
    if (a.x1 <= b.x0 || b.x1 <= a.x0 || a.y1 <= b.y0 || b.y1 <= a.y0) continue;
    const [first, second] = behind(items[i], items[j]) ? [i, j] : [j, i];
    after[first].push(second); indeg[second]++;
  }
  const key = i => items[i].x + items[i].w + items[i].y + items[i].d, done = new Array(n).fill(false), out = [];
  while (out.length < n) {
    let pick = -1;
    for (let i = 0; i < n; i++) if (!done[i] && indeg[i] === 0 && (pick < 0 || key(i) < key(pick))) pick = i;
    if (pick < 0) for (let i = 0; i < n; i++) if (!done[i] && (pick < 0 || key(i) < key(pick))) pick = i;  // cycle: break it
    done[pick] = true; out.push(items[pick]);
    for (const j of after[pick]) indeg[j]--;
  }
  return out;
}
// Where every agent is at time `now` (seconds): the deterministic routine in SIM decides.
function placements(now) {
  const out = {}, seed = DATA.ticket || "office", work = DATA.work || {};
  for (const role of OFFICE.AGENTS) out[role] = { role, ...OFFICE.stateAt(seed, role, now, work) };
  return out;
}
/* ---------- decoration for the season and the holiday (THEME); "off" draws none of it ---------- */
const GLASS = { spring: "#d7efff", summer: "#a9dcff", autumn: "#ffe0b8", winter: "#e3ebf3" };
const windowGlass = () => THEME.holiday === "halloween" ? "#3b2d5c" : GLASS[THEME.season] || "#cfe9ff";
const onBack = (x, z, body) => { const [bx, by] = iso(x, 0, z); return `<g transform="matrix(1 0.5 0 1 ${n1(bx)} ${n1(by)})">${body}</g>`; };
const dot = (x, y, r, fill, extra = "") => `<circle cx="${n1(x)}" cy="${n1(y)}" r="${r}" fill="${fill}" ${extra}/>`;
const heart = (x, y, r, fill) => `<path d="M${n1(x)} ${n1(y + r * 0.9)} C${n1(x - r * 1.6)} ${n1(y - r * 0.2)} ${n1(x - r * 0.7)} ${n1(y - r * 1.3)} ${n1(x)} ${n1(y - r * 0.45)} C${n1(x + r * 0.7)} ${n1(y - r * 1.3)} ${n1(x + r * 1.6)} ${n1(y - r * 0.2)} ${n1(x)} ${n1(y + r * 0.9)} Z" fill="${fill}" stroke="rgba(0,0,0,.35)" stroke-width=".6"/>`;
const bat = (x, y, s = 1) => `<path d="M${n1(x)} ${n1(y)} q${-3 * s} ${-3 * s} ${-7 * s} ${-1 * s} q${1.5 * s} ${1 * s} ${1 * s} ${3 * s} q${2 * s} ${-1.4 * s} ${3 * s} ${0.6 * s} q${1 * s} ${-1.6 * s} ${3 * s} ${-0.6 * s} q${2 * s} ${-1 * s} ${3 * s} ${0.6 * s} q${1 * s} ${-2 * s} ${3 * s} ${-0.6 * s} q${-0.5 * s} ${-2 * s} ${1 * s} ${-3 * s} q${-4 * s} ${-2 * s} ${-7 * s} ${1 * s} Z" fill="#1c1426"/>`;
// Points on the window pane (u across 0..1, z height), for what is seen outside.
function windowView(wx) {
  const at = (u, z) => iso(wx + u * 1.8, 0, z);
  let out = "";
  if (THEME.holiday === "halloween") {
    const [mx, my] = at(0.74, 76);
    out += dot(mx, my, 6, "#fff3b0") + dot(mx + 2.6, my - 1.6, 5, "#3b2d5c");
    const [b1x, b1y] = at(0.3, 72), [b2x, b2y] = at(0.48, 80);
    return out + bat(b1x, b1y, 0.8) + bat(b2x, b2y, 0.6);
  }
  if (THEME.season === "summer") {
    const [sx, sy] = at(0.78, 77);
    out += dot(sx, sy, 6, "#ffd23f", 'stroke="#e8a317" stroke-width=".8"');
    out += poly([at(0, 40), at(1, 40), at(1, 45), at(0.5, 48), at(0, 44)], "#7cc36a", 'stroke="none"');
  } else if (THEME.season === "spring") {
    const [ax, ay] = at(0, 80), [bx, by] = at(0.55, 72);
    out += `<path d="M${n1(ax)} ${n1(ay)} L${n1(bx)} ${n1(by)}" stroke="#6b4a32" stroke-width="1.6"/>`;
    for (const [u, z] of [[0.12, 81], [0.24, 77], [0.36, 76], [0.48, 72], [0.3, 73], [0.55, 75]]) { const [x, y] = at(u, z); out += dot(x, y, 1.8, "#f7a8c8", 'stroke="#d9729c" stroke-width=".4"'); }
  } else if (THEME.season === "autumn") {
    for (const [u, z, c] of [[0.15, 78, "#d9662b"], [0.4, 66, "#e39a3b"], [0.62, 80, "#b8441f"], [0.82, 58, "#d9662b"], [0.3, 50, "#e39a3b"]]) {
      const [x, y] = at(u, z);
      out += `<ellipse cx="${n1(x)}" cy="${n1(y)}" rx="2.2" ry="1.1" fill="${c}" transform="rotate(${Math.round(u * 140 - 40)} ${n1(x)} ${n1(y)})"/>`;
    }
  } else if (THEME.season === "winter") {
    out += poly([at(0, 40), at(1, 40), at(1, 44), at(0, 46)], "#ffffff", 'stroke="none"');
    for (const [u, z] of [[0.1, 82], [0.3, 74], [0.52, 84], [0.7, 68], [0.88, 78], [0.2, 58], [0.62, 54], [0.42, 64], [0.85, 50]]) { const [x, y] = at(u, z); out += dot(x, y, 1.1, "#ffffff"); }
  }
  return out;
}
// A string sagging along the top of the back and left walls, hung with the holiday's ornaments.
function garland() {
  const kind = THEME.holiday;
  const colours = { christmas: ["#e74c3c", "#f1c40f", "#2ecc71", "#3498db"], halloween: ["#ff8c1a", "#6c3483"],
    easter: ["#f8b4d9", "#b8e0f6", "#fff3b0", "#c7f0bd"], valentine: ["#e74c6f", "#ff9eb5"] }[kind];
  const runs = [[[0.25, 0], [12.8, 0]], [[0, 0.25], [0, 9.8]]];
  let out = "", n = 0;
  for (const [[ax, ay], [bx, by]] of runs) {
    const length = Math.hypot(bx - ax, by - ay), swags = Math.max(1, Math.round(length / 2.2)), steps = swags * 8;
    const point = i => { const u = i / steps, sag = Math.sin(Math.PI * ((u * swags) % 1)); return iso(ax + (bx - ax) * u, ay + (by - ay) * u, 104 - 6 * sag); };
    out += `<path d="M${Array.from({ length: steps + 1 }, (_, i) => point(i).map(n1).join(" ")).join(" L")}" fill="none" stroke="${kind === "christmas" ? "#2e7d32" : "#3a3340"}" stroke-width="${kind === "christmas" ? 2.4 : 0.9}"/>`;
    for (let i = 2; i < steps; i += 4) {
      const [x, y] = point(i), c = colours[n++ % colours.length];
      if (kind === "christmas") out += `<rect x="${n1(x - 0.9)}" y="${n1(y + 0.4)}" width="1.8" height="1.6" fill="#6d6d6d"/>` + `<ellipse cx="${n1(x)}" cy="${n1(y + 4)}" rx="1.9" ry="2.6" fill="${c}" stroke="rgba(0,0,0,.35)" stroke-width=".5" class="twinkle"/>`;
      else if (kind === "valentine") out += heart(x, y + 3.6, 2.6, c);
      else out += `<polygon points="${n1(x - 3.2)},${n1(y)} ${n1(x + 3.2)},${n1(y)} ${n1(x)},${n1(y + 7.5)}" fill="${c}" stroke="rgba(0,0,0,.35)" stroke-width=".5"/>`;
    }
  }
  return out;
}
// The holiday's piece on the free stretch of the back wall, between the second window and the copa.
function wallDecor() {
  if (!THEME.holiday) return "";
  let out = garland();
  if (THEME.holiday === "christmas") {
    out += onBack(11.4, 78, `<circle r="9" fill="none" stroke="#1e5e2f" stroke-width="6.5"/><circle r="9" fill="none" stroke="#2e8b47" stroke-width="3.6" stroke-dasharray="2 2.4"/>${[[0, -9], [7.8, -4.5], [7.8, 4.5], [-7.8, 4.5], [-7.8, -4.5]].map(([x, y]) => dot(x, y, 1.5, "#e74c3c")).join("")}<path d="M-4 10 L0 7 L4 10 L4 6 L0 7 L-4 6 Z" fill="#d63031" stroke="#7a1414" stroke-width=".5"/>`);
  } else if (THEME.holiday === "halloween") {
    out += onBack(11.4, 82, bat(-6, 0, 0.9) + bat(5, -6, 0.7) + bat(2, 8, 0.6));
    out += onBack(11.4, 64, `<path d="M-10 -14 L10 -14 M-6 -14 L-6 -6 M4 -14 L4 -2" stroke="#d9d9d9" stroke-width=".6"/><circle cx="-6" cy="-5" r="1.6" fill="#1c1426"/><circle cx="4" cy="-1" r="1.4" fill="#1c1426"/>`);
  } else if (THEME.holiday === "easter") {
    out += onBack(11.4, 76, `<ellipse rx="7.5" ry="10" fill="#fbe7a1" stroke="rgba(0,0,0,.4)" stroke-width=".8"/><path d="M-7.3 -2 l3 -3 l3 3 l3 -3 l3 3 l3 -3 l2.6 2.6" fill="none" stroke="#e17ab0" stroke-width="1.6"/><path d="M-7 4 h14" stroke="#7ec8e3" stroke-width="2"/>${dot(-3, 7.5, 1, "#9b59b6")}${dot(1, 7.8, 1, "#9b59b6")}${dot(4, 6.4, 1, "#9b59b6")}`);
  } else if (THEME.holiday === "valentine") {
    out += onBack(11.4, 76, heart(0, 0, 8, "#e74c6f") + heart(-8, -9, 3, "#ff9eb5") + heart(9, -7, 2.6, "#ff9eb5"));
  }
  return out;
}
function pumpkin(x, y) {
  return `<g transform="translate(${n1(x)} ${n1(y)}) scale(1.6) translate(${n1(-x)} ${n1(-y)})"><ellipse cx="${n1(x)}" cy="${n1(y - 4)}" rx="6.5" ry="4.8" fill="#f07f13" stroke="#7a3b05" stroke-width=".8"/><path d="M${n1(x - 2.2)} ${n1(y - 8.4)} Q${n1(x - 3)} ${n1(y - 4)} ${n1(x - 2.2)} ${n1(y + 0.4)} M${n1(x + 2.2)} ${n1(y - 8.4)} Q${n1(x + 3)} ${n1(y - 4)} ${n1(x + 2.2)} ${n1(y + 0.4)}" stroke="#c0600c" stroke-width=".7" fill="none"/><rect x="${n1(x - 0.8)}" y="${n1(y - 11)}" width="1.6" height="2.8" fill="#4e7d2a"/><path d="M${n1(x - 3.8)} ${n1(y - 5)} l1.4 -1.8 l1.4 1.8 Z M${n1(x + 1)} ${n1(y - 5)} l1.4 -1.8 l1.4 1.8 Z M${n1(x - 3)} ${n1(y - 2.6)} q3 2 6 0 l-1.2 .9 l-1 -.6 l-1 .7 l-1 -.7 l-1 .6 Z" fill="#ffd54a" stroke="#5a2a00" stroke-width=".4"/></g>`;
}
function drawPlant(f) {
  const [px, py] = iso(f.x + 0.22, f.y + 0.22, 14);
  const pot = box(f.x, f.y, 0, 0.45, 0.45, 14, "#b5643a");
  if (THEME.holiday === "christmas") {  // the potted plants become little decorated pines
    let tree = pot;
    for (const [w, top, bottom, fill] of [[15, 34, 4, "#1e6b35"], [12, 26, -4, "#26824a"], [8, 16, -12, "#2e9656"]]) {
      tree += `<polygon points="${n1(px - w)},${n1(py - bottom)} ${n1(px + w)},${n1(py - bottom)} ${n1(px)},${n1(py - top - 10)}" fill="${fill}" stroke="rgba(0,0,0,.3)" stroke-width=".8" stroke-linejoin="round"/>`;
    }
    tree += [[-6, -2, "#e74c3c"], [5, -4, "#f1c40f"], [-2, -11, "#3498db"], [4, -15, "#e74c3c"], [-3, -21, "#f1c40f"]].map(([dx, dy, c]) => dot(px + dx, py + dy, 1.7, c, 'class="twinkle"')).join("");
    return tree + `<polygon points="${[0, 1, 2, 3, 4, 5, 6, 7, 8, 9].map(i => { const r = i % 2 ? 1.6 : 4, a = -Math.PI / 2 + i * Math.PI / 5; return `${n1(px + r * Math.cos(a))},${n1(py - 45 + r * Math.sin(a))}`; }).join(" ")}" fill="#ffd23f" stroke="#c9a227" stroke-width=".5"/>`;
  }
  const leaf = { autumn: ["#c8642b", "#e39a3b"], winter: ["#2f7d4a", "#3f8f58"] }[THEME.season] || ["#3f9b4b", "#57b864"];
  let out = pot + `<ellipse cx="${px}" cy="${py - 10}" rx="13" ry="12" fill="${leaf[0]}" stroke="rgba(0,0,0,.3)"/><ellipse cx="${px - 5}" cy="${py - 16}" rx="7" ry="7" fill="${leaf[1]}"/>`;
  const spots = [[-7, -6], [4, -15], [6, -4], [-2, -19], [-9, -14]];
  if (THEME.season === "spring") out += spots.map(([dx, dy]) => dot(px + dx, py + dy, 1.8, "#f7a8c8", 'stroke="#d9729c" stroke-width=".4"')).join("");
  if (THEME.season === "summer") out += spots.slice(0, 3).map(([dx, dy]) => dot(px + dx, py + dy, 2, "#ffd23f", 'stroke="#c98d1a" stroke-width=".4"')).join("");
  if (THEME.season === "winter") out += `<path d="M${n1(px - 11)} ${n1(py - 16)} Q${n1(px - 5)} ${n1(py - 26)} ${n1(px + 4)} ${n1(py - 22)} Q${n1(px + 10)} ${n1(py - 20)} ${n1(px + 12)} ${n1(py - 13)} Q${n1(px)} ${n1(py - 17)} ${n1(px - 11)} ${n1(py - 16)} Z" fill="#fff" stroke="rgba(0,0,0,.2)" stroke-width=".5"/>`;
  if (THEME.holiday === "valentine") out += spots.map(([dx, dy]) => dot(px + dx, py + dy, 2, "#c0392b", 'stroke="#7a1414" stroke-width=".4"')).join("") + heart(px + 9, py - 24, 3.2, "#e74c6f");
  const [gx, gy] = iso(f.x + 0.75, f.y + 0.3, 0);
  if (THEME.holiday === "halloween") out += pumpkin(gx, gy);
  if (THEME.holiday === "easter") out += [[-3, 0, "#f8b4d9"], [2, 1.5, "#b8e0f6"], [6, -0.5, "#fff3b0"]].map(([dx, dy, c]) => `<ellipse cx="${n1(gx + dx * 1.5)}" cy="${n1(gy + dy - 4)}" rx="3.3" ry="4.3" fill="${c}" stroke="rgba(0,0,0,.4)" stroke-width=".6"/>`).join("");
  return out;
}
// The holiday's hat over an agent's head (head centre cx, cy; radius about 10). None outside a holiday.
const HAT_LIFT = { "": 0, christmas: 6, halloween: 14, easter: 12, valentine: 10 };
function holidayHat(cx, cy, back) {
  const h = THEME.holiday;
  if (h === "christmas") return shape(`M${cx - 10.4} ${cy - 4} C${cx - 9} ${cy - 15} ${cx + 3} ${cy - 20} ${cx + 13} ${cy - 13} L${cx + 9.6} ${cy - 4} Z`, "#d63031")
    + `<rect x="${n1(cx - 11)}" y="${n1(cy - 6)}" width="22" height="4.4" rx="2.2" fill="#f5f5f5" stroke="${OL}" stroke-width="${OW}"/>` + oval(cx + 13, cy - 13, 2.6, 2.6, "#f5f5f5");
  if (h === "halloween") return oval(cx, cy - 6, 15, 3.4, "#3d2a5c")
    + shape(`M${cx - 7.5} ${cy - 7} L${cx + 1} ${cy - 26} Q${cx + 4} ${cy - 27} ${cx + 6} ${cy - 23} L${cx + 7.5} ${cy - 7} Z`, "#4a3470")
    + `<rect x="${n1(cx - 7.4)}" y="${n1(cy - 10.6)}" width="14.8" height="3" fill="#ff8c1a" stroke="${OL}" stroke-width=".6"/>`;
  if (h === "easter") {
    const ear = (x, tilt) => `<g transform="rotate(${tilt} ${n1(x)} ${n1(cy - 9)})">${oval(x, cy - 18, 3, 8.6, "#fafafa")}<ellipse cx="${n1(x)}" cy="${n1(cy - 18)}" rx="1.4" ry="6" fill="#f8b4d9"/></g>`;
    return ear(cx - 4.5, -12) + ear(cx + 4.5, 12) + `<path d="M${n1(cx - 9.6)} ${n1(cy - 2)} C${n1(cx - 9.6)} ${n1(cy - 13)} ${n1(cx + 9.6)} ${n1(cy - 13)} ${n1(cx + 9.6)} ${n1(cy - 2)}" fill="none" stroke="#f8b4d9" stroke-width="2"/>`;
  }
  if (h === "valentine") return `<path d="M${n1(cx - 9.6)} ${n1(cy - 2)} C${n1(cx - 9.6)} ${n1(cy - 13)} ${n1(cx + 9.6)} ${n1(cy - 13)} ${n1(cx + 9.6)} ${n1(cy - 2)} M${n1(cx - 4)} ${n1(cy - 9)} L${n1(cx - 6)} ${n1(cy - 18)} M${n1(cx + 4)} ${n1(cy - 9)} L${n1(cx + 6)} ${n1(cy - 18)}" fill="none" stroke="${OL}" stroke-width="1.2"/>` + heart(cx - 6, cy - 19, 3.2, "#e74c6f") + heart(cx + 6, cy - 19, 3.2, "#e74c6f");
  return "";
}

/* ---------- characters: cute Habbo-style people seen three-quarters ---------- */
// Base drawing faces south-west (+y, toward the front of the room); south-east (+x) mirrors it.
// North-east (-y) and north-west (-x) are the back views. Rounded limbs with an outline, big head.
const STYLE = {  // per agent: accessory and hair, so each one is recognisable anywhere in the room
  Orchestrator: { acc: "tie", hair: "short" }, Setup: { acc: "beanie", hair: "short" }, Planner: { acc: "glasses", hair: "side" },
  Implementer: { acc: "headphones", hair: "messy" }, Reviewer: { acc: "glasses", hair: "long" }, Device: { acc: "bun", hair: "bun" },
  Delivery: { acc: "cap", hair: "short" }, "Tech Lead": { acc: "tie", hair: "side" },
  "Implementer 2": { acc: "headphones", hair: "long" }, "Implementer 3": { acc: "beanie", hair: "messy", tint: "#8e44ad" },
};
const OL = "#2a2733", OW = 1, PANTS = "#3f5a78", SHOE = "#2b2b33";
function palette(desk) {
  const [hair, skin] = LOOK[desk.role] || ["#3b2a20", "#f2c39b"];
  return { hair, hairD: shade(hair, .75), skin, skinD: shade(skin, .86), shirt: desk.colour, shirtD: shade(desk.colour, .76),
    pants: PANTS, pantsD: shade(PANTS, .78) };
}
const n1 = v => (+v).toFixed(1);
const oval = (cx, cy, rx, ry, fill, extra = "") => `<ellipse cx="${n1(cx)}" cy="${n1(cy)}" rx="${rx}" ry="${ry}" fill="${fill}" stroke="${OL}" stroke-width="${OW}" ${extra}/>`;
const shape = (d, fill, extra = "") => `<path d="${d}" fill="${fill}" stroke="${OL}" stroke-width="${OW}" stroke-linejoin="round" ${extra}/>`;
// A rounded limb: an outline stroke under a coloured stroke, both with round caps.
function limb(points, width, colour) {
  const d = "M" + points.map(([x, y]) => `${n1(x)} ${n1(y)}`).join(" L");
  return `<path d="${d}" fill="none" stroke="${OL}" stroke-width="${width + 2 * OW}" stroke-linecap="round" stroke-linejoin="round"/><path d="${d}" fill="none" stroke="${colour}" stroke-width="${width}" stroke-linecap="round" stroke-linejoin="round"/>`;
}
function chibiHead(desk, pal, back, cx, cy) {
  const st = STYLE[desk.role] || {}, hat = holidayHat(cx, cy, back);
  let h = "";
  if (st.hair === "bun") h += oval(cx + (back ? -3 : 4), cy - 9.6, 3.6, 3.4, pal.hair);
  if (st.hair === "long") h += shape(`M${cx - (back ? 9 : -3)} ${cy - 2} L${cx - (back ? 9.6 : -2)} ${cy + 13} Q${cx} ${cy + 15} ${cx + (back ? 9.6 : 9.8)} ${cy + 12} L${cx + 9.6} ${cy - 2} Z`, pal.hairD);
  h += oval(cx, cy, 9.6, 9, pal.skin);
  if (back) {  // seen from behind: the back of the head is hair, an ear peeks out on the left
    h += oval(cx - 8.6, cy + 1.6, 1.8, 2.4, pal.skinD);
    h += shape(`M${cx - 9.7} ${cy + 1.5} C${cx - 10.4} ${cy - 12.5} ${cx + 10.4} ${cy - 12.5} ${cx + 9.7} ${cy + 1.5} C${cx + 9} ${cy + 7.8} ${cx - 7.6} ${cy + 8.4} ${cx - 9.7} ${cy + 1.5} Z`, pal.hair);
    h += `<path d="M${cx - 4} ${cy - 6} q4 -3 8 -1" stroke="${shade(pal.hair, 1.3)}" stroke-width="1.2" fill="none" stroke-linecap="round" opacity=".7"/>`;
  } else {
    h += `<path d="M${cx + 4} ${cy - 7.6} C${cx + 10.6} ${cy - 4} ${cx + 10.6} ${cy + 4.6} ${cx + 3.6} ${cy + 8.6} C${cx + 7} ${cy + 3} ${cx + 7} ${cy - 3} ${cx + 4} ${cy - 7.6} Z" fill="${pal.skinD}" opacity=".7"/>`;
    h += oval(cx + 8.2, cy + 1.2, 1.8, 2.4, pal.skinD);
    const hair = {
      side: `M${cx - 9.8} ${cy - 0.5} C${cx - 10.4} ${cy - 13} ${cx + 10.6} ${cy - 13.5} ${cx + 9.8} ${cy + 1} L${cx + 9.3} ${cy + 4.5} C${cx + 7.8} ${cy + 2.4} ${cx + 7} ${cy - 0.6} ${cx + 6.3} ${cy - 3} C${cx + 3} ${cy - 5.4} ${cx - 1} ${cy - 3.8} ${cx - 4.2} ${cy - 5.8} C${cx - 6} ${cy - 3.4} ${cx - 8} ${cy - 1.8} ${cx - 9.8} ${cy - 0.5} Z`,
      messy: `M${cx - 10} ${cy} L${cx - 9} ${cy - 9} L${cx - 5.8} ${cy - 7.4} L${cx - 3.6} ${cy - 12.6} L${cx - 0.2} ${cy - 9.2} L${cx + 3.2} ${cy - 12.4} L${cx + 5.4} ${cy - 8.6} L${cx + 9.4} ${cy - 8} L${cx + 10.2} ${cy + 1.5} L${cx + 9.4} ${cy + 4.5} C${cx + 7.8} ${cy + 2} ${cx + 7} ${cy - 1} ${cx + 6.2} ${cy - 3.2} C${cx + 2} ${cy - 6} ${cx - 4} ${cy - 4.6} ${cx - 10} ${cy} Z`,
    }[st.hair] || `M${cx - 9.8} ${cy - 1} C${cx - 10.4} ${cy - 13} ${cx + 10.6} ${cy - 13.2} ${cx + 9.8} ${cy + 0.6} L${cx + 9.3} ${cy + 4.4} C${cx + 7.8} ${cy + 2.2} ${cx + 7} ${cy - 0.8} ${cx + 6.2} ${cy - 3.2} C${cx + 2.4} ${cy - 6.6} ${cx - 4} ${cy - 5.4} ${cx - 9.8} ${cy - 1} Z`;
    h += shape(hair, pal.hair);
    h += `<path d="M${cx - 2} ${cy - 9} q4 -2.4 8 0" stroke="${shade(pal.hair, 1.35)}" stroke-width="1.2" fill="none" stroke-linecap="round" opacity=".75"/>`;
    for (const ex of [cx - 6, cx - 1.4]) {
      h += `<ellipse cx="${n1(ex)}" cy="${n1(cy + 1)}" rx="1.55" ry="2.15" fill="#1f1d26"/><circle cx="${n1(ex + 0.5)}" cy="${n1(cy + 0.2)}" r=".6" fill="#fff"/>`;
    }
    h += `<path d="M${n1(cx - 5.2)} ${n1(cy + 5.2)} Q${n1(cx - 3.7)} ${n1(cy + 6.6)} ${n1(cx - 2.2)} ${n1(cy + 5.2)}" stroke="${OL}" stroke-width=".9" fill="none" stroke-linecap="round"/>`;
    h += `<ellipse cx="${n1(cx - 8)}" cy="${n1(cy + 4)}" rx="1.5" ry=".9" fill="#ff8a8a" opacity=".55"/><ellipse cx="${n1(cx + 0.8)}" cy="${n1(cy + 4.2)}" rx="1.4" ry=".85" fill="#ff8a8a" opacity=".5"/>`;
    if (st.acc === "glasses") h += `<g fill="none" stroke="${OL}" stroke-width=".9"><circle cx="${n1(cx - 6)}" cy="${n1(cy + 1)}" r="2.6"/><circle cx="${n1(cx - 1.4)}" cy="${n1(cy + 1)}" r="2.6"/><path d="M${n1(cx - 3.4)} ${n1(cy + 0.8)} h-.1 M${n1(cx + 1.2)} ${n1(cy + 0.6)} L${n1(cx + 7)} ${n1(cy - 0.2)}"/></g>`;
  }
  if (st.acc === "beanie" && !hat) h += shape(`M${cx - 10} ${cy - 2.4} C${cx - 9.8} ${cy - 15.5} ${cx + 9.8} ${cy - 15.5} ${cx + 10} ${cy - 2.4} Z`, st.tint || "#e67e22")
    + `<rect x="${n1(cx - 10.2)}" y="${n1(cy - 4)}" width="20.4" height="3.4" rx="1.6" fill="${shade(st.tint || "#e67e22", .87)}" stroke="${OL}" stroke-width="${OW}"/>` + oval(cx, cy - 14.4, 2.2, 2.2, "#f5f0e6");
  if (st.acc === "cap" && !hat) h += shape(`M${cx - 9.9} ${cy - 2.6} C${cx - 9.8} ${cy - 14.6} ${cx + 9.8} ${cy - 14.6} ${cx + 9.9} ${cy - 2} Z`, "#1abc9c")
    + (back ? "" : `<ellipse cx="${n1(cx - 10.5)}" cy="${n1(cy - 2.6)}" rx="6.4" ry="2.2" fill="#16a085" stroke="${OL}" stroke-width="${OW}" transform="rotate(-14 ${n1(cx - 10.5)} ${n1(cy - 2.6)})"/>`);
  if (st.acc === "headphones") h += `<path d="M${n1(cx - 9.6)} ${n1(cy - 1)} C${n1(cx - 10.4)} ${n1(cy - 15.5)} ${n1(cx + 10.4)} ${n1(cy - 15.5)} ${n1(cx + 9.6)} ${n1(cy)}" fill="none" stroke="${OL}" stroke-width="2.6"/>` + oval(back ? cx - 8.8 : cx + 8.6, cy + 1, 2.6, 3.4, "#34495e");
  return h + hat;
}
function chibiTorso(desk, pal, back, top, bottom) {
  const st = STYLE[desk.role] || {};
  const front = back ? pal.shirtD : pal.shirt, side = back ? pal.shirt : pal.shirtD;
  let t = shape(`M-6.6 ${top + 3.4} Q-6.6 ${top} -3.4 ${top} L3 ${top} L3 ${bottom} L-6.6 ${bottom} Z`, front);
  t += shape(`M3 ${top} L4.2 ${top} Q6.4 ${top} 6.4 ${top + 3} L6.4 ${bottom - 0.8} L3 ${bottom} Z`, side);
  t += `<rect x="-6.6" y="${bottom - 2}" width="13" height="2" fill="${pal.pantsD}" stroke="${OL}" stroke-width=".8"/>`;
  if (!back) t += `<path d="M-4.6 ${top + 0.3} L-2 ${top + 3} L0.6 ${top + 0.3}" fill="${shade(pal.shirt, 1.2)}" stroke="${OL}" stroke-width=".8"/>`;
  if (!back && st.acc === "tie") t += shape(`M-2 ${top + 2.8} L-3.2 ${top + 5} L-2 ${top + 11} L-0.8 ${top + 5} Z`, "#c0392b");
  return t;
}
// pose: stand | stepA | stepB | sit | desk | type. Feet (or the seat, when sitting) at (fx, fy).
// At a desk (desk, type) the legs are under the desktop, so they are not drawn.
function figure(desk, fx, fy, face, pose, s = 1.12) {
  const pal = palette(desk), back = face === "-x" || face === "-y", flip = face === "+x" || face === "-x" ? -1 : 1;
  const atDesk = pose === "desk" || pose === "type", sitting = pose === "sit" || atDesk, walking = pose === "stepA" || pose === "stepB";
  const lift = sitting ? 11 : 0, a = walking ? (pose === "stepA" ? 1 : -1) : 0;
  const top = -26 + lift, bottom = -11 + lift, hy = -35 + lift;
  const shoe = (x, y, dir) => oval(x + dir * 1.2, y, 3.3, 1.9, SHOE);
  let g = sitting ? "" : `<ellipse cx="0" cy="0" rx="10.5" ry="3.9" fill="url(#g-shadow)"/>`;
  const legsStanding = () => limb([[2.4, bottom - 1], [2.6 + 2 * a, -2.6 - a]], 4.6, pal.pantsD) + shoe(2.6 + 2 * a, -1.8 - a, back ? 1 : -1)
    + limb([[-2.4, bottom - 1], [-2.6 - 2.2 * a, -1.6 + a]], 4.6, pal.pants) + shoe(-2.6 - 2.2 * a, -1 + a, back ? 1 : -1);
  const thighsFront = () => limb([[2.4, bottom - 1.5], [-3.6, bottom + 2], [-3.9, bottom + 8.6]], 4.6, pal.pantsD) + shoe(-4.2, bottom + 9.4, -1)
    + limb([[-1.8, bottom - 1], [-7.6, bottom + 2.6], [-7.9, bottom + 9.4]], 4.6, pal.pants) + shoe(-8.4, bottom + 10.2, -1);
  const thighsBack = () => limb([[-2, bottom - 1.5], [4.4, bottom - 4.2], [4.8, bottom + 2.6]], 4.6, pal.pantsD)
    + limb([[2.2, bottom - 1.5], [7.8, bottom - 3.4], [8.2, bottom + 3.4]], 4.6, pal.pants) + shoe(8.6, bottom + 4, 1);
  const armNear = () => {
    // Waiting for the developer: the near arm goes up, hand open, above the head.
    if (desk.raise && pose !== "type") return limb([[-6, top + 2.6], [-9.4, top - 5], [-8.6, top - 14]], 3.8, pal.shirt)
      + oval(-8.6, top - 15.4, 2.6, 2.9, pal.skin, 'class="hand-up"');
    if (pose === "type") return limb([[-5.6, top + 2.6], [-9.6, top + 8.2]], 3.8, pal.shirt) + oval(-10.2, top + 9, 2.1, 2.1, pal.skin, 'class="arm l"');
    const hx = -7.6 - 2.4 * a * (back ? -1 : 1), hy2 = top + 11 - Math.abs(a);
    return limb([[-6, top + 2.6], [hx, hy2]], 3.8, back ? pal.shirtD : pal.shirt) + oval(hx, hy2 + 0.6, 2.1, 2.1, pal.skin);
  };
  const armFar = () => {
    if (pose === "type") return limb([[4.6, top + 2.6], [-1.6, top + 8.6]], 3.8, pal.shirtD) + oval(-2.2, top + 9.4, 2.1, 2.1, pal.skinD, 'class="arm r"');
    const hx = 6.2 + 2.2 * a * (back ? -1 : 1), hy2 = top + 10.6 - Math.abs(a);
    return limb([[5, top + 2.6], [hx, hy2]], 3.8, back ? pal.shirt : pal.shirtD) + oval(hx, hy2 + 0.6, 2.1, 2.1, pal.skinD);
  };
  if (back) {
    g += sitting ? (atDesk ? "" : thighsBack()) : legsStanding();
    g += armFar() + chibiTorso(desk, pal, true, top, bottom) + armNear();
  } else {
    if (!sitting) g += legsStanding();
    g += (pose === "type" ? "" : armFar()) + chibiTorso(desk, pal, false, top, bottom);
    if (sitting && !atDesk) g += thighsFront();
    g += (pose === "type" ? armFar() : "") + armNear();
  }
  g += chibiHead(desk, pal, back, -0.6, hy);
  const near = pose === "type" ? [-10.2, top + 9] : [-7.6, top + 11];
  const hand = [fx + flip * near[0] * s, fy + near[1] * s];
  return { svg: `<g transform="translate(${n1(fx)} ${n1(fy)}) scale(${(flip * s).toFixed(2)} ${s})">${g}</g>`, top: fy + (hy - 14 - HAT_LIFT[THEME.holiday || ""]) * s, hand };
}

// Small pictograms for what an idle agent is doing (drawn, so they look the same in every browser).
function icon(mode, x, y) {
  const g = body => `<g transform="translate(${x.toFixed(1)} ${y.toFixed(1)})">${body}</g>`;
  if (mode === "coffee" || mode === "copa") return g('<rect x="-4" y="-3" width="7" height="6" rx="1" fill="#fff" stroke="#5b3a29" stroke-width="1"/><path d="M3 -1.5 h1.6 v3 h-1.6" fill="none" stroke="#5b3a29" stroke-width="1"/><path d="M-2 -5 q1 -1.5 0 -3 M1 -5 q1 -1.5 0 -3" stroke="#ddd" stroke-width=".8" fill="none"/>');
  if (mode === "game" || mode === "sofa") return g('<rect x="-6" y="-3" width="12" height="6" rx="3" fill="#2c3e50" stroke="#111" stroke-width=".8"/><rect x="-4" y="-.5" width="3" height="1" fill="#fff"/><rect x="-3" y="-1.5" width="1" height="3" fill="#fff"/><circle cx="3" cy="-1" r=".9" fill="#e74c3c"/><circle cx="4.4" cy=".6" r=".9" fill="#f1c40f"/>');
  if (mode === "cooler") return g('<path d="M0 -5 C3 -1 3.5 1 0 3.5 C-3.5 1 -3 -1 0 -5 Z" fill="#5dade2" stroke="#1f618d" stroke-width=".8"/>');
  if (mode === "window") return g('<circle r="3.4" fill="#f9d342" stroke="#c9a227" stroke-width=".8"/><path d="M0 -6 v1.6 M0 4.4 v1.6 M-6 0 h1.6 M4.4 0 h1.6" stroke="#f9d342" stroke-width="1"/>');
  return "";
}
let PLACED = {};
function screenFor(role) {
  const pl = PLACED[role], desk = deskOf(role);
  if (desk.state === "working" && pl && pl.mode === "desk") return { fill: "#7fe0ff", cls: 'class="screen-on"', lines: "#0f3a4a" };
  if (pl && pl.mode === "game") return { fill: "#2ecc71", cls: 'class="screen-on"', lines: "#f1c40f" };
  return { fill: "#2c3b47", cls: "", lines: null };
}
function agentItem(desk, pl) {
  const base = { id: `agent:${desk.role}`, x: pl.x - 0.2, y: pl.y - 0.2, w: 0.4, d: 0.4, h: 50, prio: 3, desk, pl };
  if (pl.mode === "desk" || pl.mode === "game") {
    const [ax, ay] = iso(pl.x, pl.y, 10), typing = desk.state === "working" && pl.mode === "desk" && pl.working;
    const p = figure(desk, ax, ay, pl.face || "+y", typing || pl.mode === "game" ? "type" : "desk");
    return { ...base, svg: `<g class="${typing ? "typing" : ""}">${p.svg}</g>`, anchor: [ax, ay], top: p.top };
  }
  const seated = pl.mode === "copa" || pl.mode === "sofa";
  const [fx, fy] = iso(pl.x, pl.y, seated ? 10 : 0);
  const legs = pl.mode === "walk" ? (pl.step ? "stepA" : "stepB") : seated ? "sit" : "stand";
  const f = figure(desk, fx, fy, pl.face, legs);
  let props = "";
  const back = pl.face === "-x" || pl.face === "-y";
  if ((pl.mode === "coffee" || pl.mode === "copa") && !back) {
    const [hx, hy] = f.hand;
    props += `<rect x="${(hx - 2.5).toFixed(1)}" y="${(hy - 5).toFixed(1)}" width="5" height="5.2" rx="1" fill="#fff" stroke="${OL}" stroke-width=".8"/><path d="M${(hx - 1).toFixed(1)} ${(hy - 7).toFixed(1)} q1.5 -2 0 -4" stroke="#fff" stroke-width=".8" fill="none" class="zz"/>`;
  }
  if (pl.mode === "chat") props += `<g class="zz"><rect x="${(fx + 4).toFixed(1)}" y="${(f.top - 13).toFixed(1)}" width="17" height="10" rx="3" fill="#fff" stroke="#222" stroke-width=".8"/><text x="${(fx + 12.5).toFixed(1)}" y="${(f.top - 6).toFixed(1)}" font-size="6" text-anchor="middle" fill="#111">\u2026</text></g>`;
  return { ...base, svg: f.svg + props, anchor: [fx, fy], top: f.top - (pl.mode === "chat" ? 14 : 0) };
}
function overlayFor(desk, anchor, top, pl, lifted) {
  const [ax, ay] = anchor, working = desk.state === "working";
  const above = lifted != null ? lifted : Math.min(top, ay - 30) - 6, floating = ["idle", "waiting"].includes(desk.state);
  if (pl && pl.mode !== "desk") {  // away from the desk: a light name tag and what they are up to
    return tag(ax, above, desk) + icon(pl.mode, ax, above - 20);
  }
  let over = tag(ax, above, desk) + (floating ? statusMark(ax, above - 20, desk) : statusMark(ax + desk.role.length * 3 + 17, above - 6, desk));
  if (working && desk.note) over += bubble(ax, above - 16, desk.note);
  if (desk.state === "failed" && desk.note) over += bubble(ax, above - 16, desk.note, true);
  if (desk.raise) over += bubble(ax, above - 16, "Needs you");
  return over;
}
// Two walkers about to bump into each other each step aside, across the way they are going (drawing only).
function separateWalkers(placed) {
  const walkers = OFFICE.AGENTS.filter(r => placed[r] && placed[r].mode === "walk");
  for (let i = 0; i < walkers.length; i++) for (let j = i + 1; j < walkers.length; j++) {
    const a = placed[walkers[i]], b = placed[walkers[j]];
    if (Math.abs(a.x - b.x) + Math.abs(a.y - b.y) >= 0.4) continue;
    for (const [w, side] of [[a, 1], [b, -1]]) {
      if (w.face === "+x" || w.face === "-x") w.y += 0.18 * side; else w.x += 0.18 * side;
    }
  }
  return placed;
}
// The room is layered: walls, floor, hover rings and desk hit areas are built once; furniture and agents
// (depth-sorted), overlays and the agents' own hit areas are redrawn only when someone moved.
let FURNITURE_ITEMS = null, FURNITURE_KEY = "", SCENE_KEY = "", CLOCKS_KEY = "", animTimer = null;
// Where each name tag was drawn last, so the clocks and file cards can sit next to it.
let TAGS = {};
function renderRoom() {
  const svg = document.getElementById("room");
  svg.setAttribute("viewBox", `0 0 ${VW} ${VH}`);
  const present = new Set(desks().map(d => d.role)), rings = [];
  for (const f of OFFICE.FURNITURE) {
    if (!(f.kind === "desk" || f.kind === "machine") || !present.has(f.role)) continue;
    const ring = [iso(f.x - 0.2, f.y - 1.05), iso(f.x + f.w + 0.2, f.y - 1.05), iso(f.x + f.w + 0.2, f.y + f.d + 0.3), iso(f.x - 0.2, f.y + f.d + 0.3)];
    rings.push(`<polygon class="ring" data-ring="${esc(f.role)}" points="${pts(ring)}"/>`);
  }
  const deskHits = deskHitAreas();
  svg.innerHTML = `<defs id="roomDefs"><radialGradient id="g-shadow"><stop offset="0" stop-color="#000" stop-opacity=".32"/><stop offset="1" stop-color="#000" stop-opacity="0"/></radialGradient><linearGradient id="g-wall" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fff" stop-opacity=".16"/><stop offset="1" stop-color="#000" stop-opacity=".12"/></linearGradient></defs><g id="bg">${walls()}${floorTiles()}${rings.join("")}</g><g id="scene"></g><g id="overlay"></g><g id="clocks"></g><g id="deskHits">${deskHits.join("")}</g><g id="agentHits"></g>`;
  bindRoomEvents(svg);
  FURNITURE_ITEMS = null; SCENE_KEY = ""; CLOCKS_KEY = "";
  drawScene();
  clearTimeout(animTimer);
  const tick = () => { if (!document.hidden) drawScene(); animTimer = setTimeout(() => requestAnimationFrame(tick), 80); };
  animTimer = setTimeout(() => requestAnimationFrame(tick), 80);
}
function drawScene() {
  const svg = document.getElementById("room");
  PLACED = separateWalkers(placements(Date.now() / 1000));
  const key = OFFICE.AGENTS.map(r => { const p = PLACED[r]; return p ? `${p.mode}:${p.x.toFixed(2)}:${p.y.toFixed(2)}:${p.face}:${p.step || 0}:${p.working ? 1 : 0}` : ""; }).join("|");
  if (key === SCENE_KEY) return;  // nobody moved: keep the DOM as it is
  SCENE_KEY = key;
  const furnitureKey = OFFICE.AGENTS.map(r => PLACED[r] ? `${PLACED[r].mode}${PLACED[r].working ? 1 : 0}` : "").join();
  if (!FURNITURE_ITEMS || furnitureKey !== FURNITURE_KEY) {
    const present = new Set(desks().map(d => d.role));
    FURNITURE_ITEMS = OFFICE.FURNITURE.filter(f => !f.role || present.has(f.role))
      .map(f => ({ ...f, prio: f.kind === "chair" || f.kind === "stool" ? 0 : 2, svg: drawFurniture(f, { screenFor }) }));
    FURNITURE_KEY = furnitureKey;
  }
  const items = [...FURNITURE_ITEMS], overlays = [], agentHits = [], labels = [], placedTags = [];
  TAGS = {};
  for (const desk of desks()) {
    if (desk.kind === "machine") {
      const f = OFFICE.FURNITURE.find(x => x.id === "gate"), [hx, hy] = iso(f.x + 0.55, f.y + 0.45, 54);
      let over = tag(hx, hy - 8, desk) + statusMark(hx + desk.role.length * 3 + 17, hy - 14, desk);
      TAGS[desk.role] = { x: hx, y: hy - 8, w: desk.role.length * 6 + 18, at: null };
      if (desk.note && (desk.state === "failed" || desk.state === "working")) over += bubble(hx, hy - 24, desk.note, desk.state === "failed");
      overlays.push(over);
      continue;
    }
    const pl = PLACED[desk.role];
    if (!pl) continue;
    const it = agentItem(desk, pl);
    items.push(it);
    labels.push({ desk, it, pl });
    if (pl.mode !== "desk" && pl.mode !== "game") agentHits.push(agentHit(desk, it.anchor[0], it.anchor[1]));
  }
  // Labels must not cover each other: a name tag with what sits on its line (clock, file card) and the
  // speech bubble above it. The ones further back move up until they are clear.
  labels.sort((a, b) => b.it.anchor[1] - a.it.anchor[1]);
  const gate = TAGS["Quality gate"];
  if (gate) placedTags.push({ x0: gate.x - gate.w / 2, x1: gate.x + gate.w / 2 + 40, y0: gate.y - 13, y1: gate.y + 1 });
  for (const { desk, it, pl } of labels) {
    const width = desk.role.length * 6 + 18, x = it.anchor[0];
    const natural = Math.min(it.top, it.anchor[1] - 30) - 6;
    let above = natural;
    const extra = lineWidth(desk, pl), bubbleH = pl.mode === "desk" && desk.note && ["working", "failed"].includes(desk.state) ? 30 : 0;
    const box = y => ({ x0: x - width / 2, x1: x + width / 2 + extra, y0: y - 13 - bubbleH, y1: y + 1 });
    const hits = () => { const b = box(above); return placedTags.some(o => b.x0 < o.x1 + 2 && o.x0 < b.x1 + 2 && b.y0 < o.y1 && o.y0 < b.y1); };
    for (let i = 0; i < 8 && hits(); i++) above -= 14;
    placedTags.push(box(above));
    // A tag lifted clear of the others keeps a dotted line down to its agent.
    if (natural - above > 10) overlays.push(`<path d="M${n1(x)} ${n1(above + 1)} V${n1(natural + 6)}" stroke="rgba(10,12,20,.75)" stroke-width="1.2" stroke-dasharray="2 2"/>`);
    TAGS[desk.role] = { x, y: above, w: width, at: pl.mode };
    overlays.push(overlayFor(desk, it.anchor, it.top, pl, above));
  }
  svg.querySelector("#scene").innerHTML = depthSort(items).map(i => i.svg).join("");
  svg.querySelector("#overlay").innerHTML = overlays.join("");
  svg.querySelector("#agentHits").innerHTML = agentHits.join("");
  tickClocks();
}
// How far right of the name tag its line goes while the agent works (clock, then the file card).
function lineWidth(desk, pl) {
  if (desk.state !== "working" || !live()) return 0;
  let w = 46;
  const files = EDITORS.includes(desk.role) && pl && pl.mode === "desk" ? changesFor(desk.role) : [];
  if (files.length) {
    const latest = files[0], name = latest.path.split("/").pop();
    w += (Math.min(name.length, 24) + 16 + (files.length > 1 ? 10 : 0)) * 4.7 + 21;
  }
  return w;
}
// Once a second: the working agents' clocks next to their name tags, and the file each editor is
// changing, on its desk. Redrawn on their own layer, so the scene itself is left alone.
function tickClocks() {
  const svg = document.getElementById("room");
  if (!svg || !svg.querySelector("#clocks")) return;
  const t = now();
  let out = "";
  for (const desk of desks()) {
    const pos = TAGS[desk.role];
    if (!pos || desk.state !== "working" || !live()) continue;
    // Right of the name tag (free while an agent works): its clock, then the file it is editing.
    let x = pos.x + pos.w / 2 + 3;
    const secs = liveSeconds(desk);
    if (secs != null) {
      const text = fmtS(secs), width = text.length * 5.6 + 10;
      out += `<g><rect x="${n1(x)}" y="${n1(pos.y - 12)}" width="${n1(width)}" height="13" rx="6.5" fill="#ffc94d" stroke="#1a1300" stroke-width=".6"/><text x="${n1(x + width / 2)}" y="${n1(pos.y - 3)}" font-size="5.8" text-anchor="middle" fill="#1a1300">${esc(text)}</text></g>`;
      x += width + 3;
    }
    if (!EDITORS.includes(desk.role) || pos.at !== "desk") continue;
    const files = changesFor(desk.role);
    if (!files.length) continue;
    const latest = files[0], fresh = latest.mtime && t - latest.mtime < 6;
    const name = latest.path.split("/").pop(), label = name.length > 24 ? name.slice(0, 23) + "…" : name;
    const delta = latest.status === "??" || latest.status === "A" ? "new" : latest.status === "D" ? "deleted" : `+${latest.added ?? "?"} −${latest.removed ?? "?"}`;
    const more = files.length > 1 ? ` · ${files.length} files` : "";
    const text = `${label} ${delta}${more}`, width = text.length * 4.7 + 18, top = pos.y - 12;
    out += `<g class="${fresh ? "pulse" : ""}"><rect x="${n1(x)}" y="${n1(top)}" width="${n1(width)}" height="13" rx="4" fill="${fresh ? "#fff7d6" : "#f4f1de"}" stroke="#2a2733" stroke-width=".7"/>`
      + `<path d="M${n1(x + 4)} ${n1(top + 2.5)} h4.6 l2 2 v6 h-6.6 Z" fill="#fff" stroke="#2a2733" stroke-width=".6"/>`
      + `<text x="${n1(x + 14)}" y="${n1(top + 8.8)}" font-size="4.9" fill="#1a1a22">${esc(text)}</text></g>`;
  }
  if (out !== CLOCKS_KEY) { svg.querySelector("#clocks").innerHTML = out; CLOCKS_KEY = out; }
  document.querySelectorAll("[data-clock]").forEach(el => { const v = fmtS(liveSeconds(deskOf(el.dataset.clock))); if (el.textContent !== v) el.textContent = v; });
  document.querySelectorAll("[data-ago]").forEach(el => { const v = ago(t - Number(el.dataset.ago)); if (el.textContent !== v) el.textContent = v; });
  document.querySelectorAll(".filebtn").forEach(b => {
    const marks = cardMarks(b.dataset.role, t);
    b.classList.toggle("busy", marks.busy);
    b.classList.toggle("fresh", marks.fresh);
  });
}
function deskHitAreas() {
  const hits = [];
  for (const desk of desks()) {
    if (desk.kind === "machine") {
      const f = OFFICE.FURNITURE.find(x => x.id === "gate"), [hx, hy] = iso(f.x + 0.55, f.y + 0.45, 54);
      hits.push(hitArea(desk, hx, hy + 30));
    } else if (OFFICE.SEATS[desk.role]) {
      const seat = OFFICE.SEATS[desk.role], [sx, sy] = iso(seat.x, seat.y, 12);
      hits.push(hitArea(desk, sx, sy));
    }
  }
  return hits;
}
// Only the labels change with a desk's state; keep the elements (and keyboard focus) when nothing did.
function refreshDeskHits() { setHTML(document.querySelector("#deskHits"), deskHitAreas().join("")); }
function hitArea(desk, hx, hy) {
  return `<g class="spot" data-role="${esc(desk.role)}" tabindex="0" role="button" aria-label="${esc(desk.role)}: ${esc(STATE_LABEL[desk.state] || desk.state)}. Open details."><rect class="hit" x="${(hx - 64).toFixed(1)}" y="${(hy - 96).toFixed(1)}" width="128" height="132" rx="10"/></g>`;
}
function agentHit(desk, x, y) {
  return `<g class="spot" data-role="${esc(desk.role)}" aria-label="${esc(desk.role)}"><rect class="hit" x="${(x - 16).toFixed(1)}" y="${(y - 52).toFixed(1)}" width="32" height="56" rx="6"/></g>`;
}
// One set of listeners on the room (delegation), so redrawing the scene never drops them or the focus.
function bindRoomEvents(svg) {
  if (svg.dataset.bound) return;
  svg.dataset.bound = "1";
  const spotOf = e => e.target && e.target.closest ? e.target.closest(".spot") : null;
  const ringOf = role => svg.querySelector(`.ring[data-ring="${CSS.escape(role)}"]`);
  const clear = () => svg.querySelectorAll(".ring.hover").forEach(r => r.classList.remove("hover"));
  svg.addEventListener("click", e => { const s = spotOf(e); if (s) openDrawer(s.dataset.role); });
  svg.addEventListener("keydown", e => { const s = spotOf(e); if (s && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openDrawer(s.dataset.role); } });
  svg.addEventListener("mouseover", e => { const s = spotOf(e); clear(); const r = s && ringOf(s.dataset.role); if (r) r.classList.add("hover"); });
  svg.addEventListener("mouseleave", clear);
  svg.addEventListener("focusin", e => { const s = spotOf(e); const r = s && ringOf(s.dataset.role); if (r) r.classList.add("hover"); });
  svg.addEventListener("focusout", clear);
}

/* ---------- side panel ---------- */
function avatar(role, state) {
  return `<span class="avatar" style="background:${deskOf(role).colour}">${esc(role[0])}${state ? `<span class="dot ${esc(state)}"></span>` : ""}</span>`;
}
function renderSide() {
  const t = DATA.totals || {};
  let html;
  if (!DATA.ticket) {
    html = `<div class="empty">No run yet. Start <code>/android-workflow</code> in this app and the office comes alive.</div>`;
  } else {
    html = `<div class="stats"><div class="stat"><span>Status</span><b>${chip(runStatus())}</b></div><div class="stat"><span>Time</span><b data-clock="Orchestrator">${fmtS(liveSeconds(deskOf("Orchestrator")))}</b></div><div class="stat"><span>Tokens</span><b>${fmtT(t.tokens)}${liveTok(t.tokens_live)}</b></div></div>`;
    if (DATA.pr) html += `<div class="alert ${(DATA.draft || []).length ? "warn" : "ok"}"><b>${(DATA.draft || []).length ? "Draft PR" : "Pull request"}:</b> <a href="${esc(DATA.pr)}" target="_blank" rel="noopener">${esc(DATA.pr)}</a></div>`;
    if (DATA.status === "paused") html += `<div class="alert warn"><b>Waiting for you in the chat.</b><br>${esc(DATA.question || "")}</div>`;
    if ((DATA.draft || []).length) html += `<div class="alert bad"><b>Still open:</b><ul>${DATA.draft.map(i => `<li>${esc(i)}</li>`).join("")}</ul></div>`;
  }
  setHTML(document.getElementById("summary"), html);
  setHTML(document.getElementById("files"), DATA.ticket ? roles().map(role => {
    const desk = deskOf(role), files = (DATA.artifacts || {})[role] || [];
    const media = (DATA.media.before || []).length + (DATA.media.after || []).length;
    const bits = files.map(f => f.label);
    if (role === "Device" && media) bits.unshift(`${media} screenshot(s)`);
    if (role === "Quality gate" && (DATA.logs || []).length) bits.push(`${DATA.logs.length} log(s)`);
    const edits = role === "Tech Lead" ? 0 : changesFor(role).length;
    if (edits) bits.unshift(`${edits} changed file(s)`);
    const marks = cardMarks(role, now());
    return `<button class="filebtn${marks.busy ? " busy" : ""}${marks.fresh ? " fresh" : ""}" data-role="${esc(role)}">${avatar(role, desk.state)}<div><div class="who">${esc(role)}</div><div class="what">${esc(bits.join(" · ") || "nothing yet")}</div></div></button>`;
  }).join("") : "");
  const rows = (DATA.timeline || []).slice().reverse();
  const feed = document.getElementById("feed"), scroll = feed.scrollTop;
  setHTML(feed, rows.length ? rows.map(r => {
    const role = ROLE_ALIAS[r.role] || r.role;
    return `<div class="msg" tabindex="0" data-role="${esc(role)}">${avatar(role)}<div class="body"><div class="head"><b>${esc(r.role)}</b>${chip(r.status)}<span class="time">${esc(r.time)}</span></div>${r.note ? `<div class="text">${esc(r.note)}</div>` : ""}</div></div>`;
  }).join("") : `<div class="empty">Nothing has happened yet.</div>`);
  feed.scrollTop = scroll;
  setHTML(document.getElementById("foot"), live() ? `<span class="livedot"></span>Live · updated ${esc(DATA.generated_at)}` : `Updated ${esc(DATA.generated_at)}`);
}
// Replace only what changed, so a refresh never flickers or drops the reader's place.
const LAST_HTML = new WeakMap();
function setHTML(el, html) { if (el && LAST_HTML.get(el) !== html) { el.innerHTML = html; LAST_HTML.set(el, html); } }
function bindSide() {  // delegated once: the side panel is redrawn in place
  const open = e => { const el = e.target.closest && e.target.closest(".filebtn, .msg"); if (el) openDrawer(el.dataset.role); };
  document.getElementById("files").addEventListener("click", open);
  document.getElementById("feed").addEventListener("click", open);
  document.getElementById("feed").addEventListener("keydown", e => { if (e.key === "Enter") open(e); });
}

/* ---------- renderers ---------- */
function inline(t) {
  return t.replace(/`([^`]+)`/g, "<code>$1</code>").replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/(^|[\s(])\*([^*\s][^*]*)\*/g, "$1<i>$2</i>")
    .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
}
function markdown(src) {
  const lines = esc(String(src || "").replace(/^---\n[\s\S]*?\n---\n/, "")).split("\n");
  let out = "", i = 0, list = null;
  const close = () => { if (list) { out += `</${list}>`; list = null; } };
  const isRow = s => /^\s*\|.*\|\s*$/.test(s);
  while (i < lines.length) {
    const l = lines[i];
    let m;
    if (/^```/.test(l)) { close(); let code = ""; i++; while (i < lines.length && !/^```/.test(lines[i])) code += lines[i++] + "\n"; out += `<pre><code>${code}</code></pre>`; i++; continue; }
    if (isRow(l)) {
      close(); const rows = [];
      while (i < lines.length && isRow(lines[i])) rows.push(lines[i++]);
      const cells = r => r.trim().replace(/^\|/, "").replace(/\|$/, "").split(/(?<!\\)\|/).map(c => inline(c.trim().replace(/\\\|/g, "|")));
      const body = rows.filter(r => !/^\s*\|[\s|:-]+\|\s*$/.test(r));
      if (body.length) out += `<table><thead><tr>${cells(body[0]).map(c => `<th>${c}</th>`).join("")}</tr></thead><tbody>${body.slice(1).map(r => `<tr>${cells(r).map(c => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
      continue;
    }
    if ((m = l.match(/^(#{1,6})\s+(.*)/))) { close(); const n = Math.min(m[1].length + 1, 4); out += `<h${n}>${inline(m[2])}</h${n}>`; }
    else if ((m = l.match(/^\s*[-*+]\s+(.*)/))) { if (list !== "ul") { close(); out += "<ul>"; list = "ul"; } out += `<li>${inline(m[1].replace(/^\[ \]/, "☐").replace(/^\[x\]/i, "☑"))}</li>`; }
    else if ((m = l.match(/^\s*\d+[.)]\s+(.*)/))) { if (list !== "ol") { close(); out += "<ol>"; list = "ol"; } out += `<li>${inline(m[1])}</li>`; }
    else if ((m = l.match(/^&gt;\s?(.*)/))) { close(); out += `<blockquote>${inline(m[1])}</blockquote>`; }
    else if (/^\s*(---|\*\*\*)\s*$/.test(l)) { close(); out += "<hr>"; }
    else if (!l.trim()) { close(); }
    else { close(); out += `<p>${inline(l)}</p>`; }
    i++;
  }
  close();
  return `<div class="md">${out || '<p class="muted">Empty.</p>'}</div>`;
}
function highlight(value) {
  return esc(JSON.stringify(value, null, 2)).replace(/(&quot;(?:[^&\\]|\\.|&(?!quot;))*&quot;)(\s*:)?|\b(true|false|null)\b|-?\b\d+(?:\.\d+)?\b/g,
    (m, str, colon, lit) => str ? `<span class="${colon ? "j-key" : "j-str"}">${str}</span>${colon || ""}` : lit ? `<span class="j-lit">${m}</span>` : `<span class="j-num">${m}</span>`);
}
const SKIP_KEYS = ["id", "file", "path", "line", "summary", "message", "text", "detail", "description", "finding", "title"];
function finding(f) {
  if (typeof f !== "object" || f === null) return `<div class="item">${esc(f)}</div>`;
  const loc = [f.file || f.path, f.line].filter(v => v != null).join(":");
  const text = f.summary || f.title || f.message || f.text || f.detail || f.description || f.finding || "";
  const rest = Object.entries(f).filter(([k]) => !SKIP_KEYS.includes(k));
  return `<div class="item">${f.id ? `<b>${esc(f.id)}</b> ` : ""}${esc(text)}${loc ? `<div class="loc"><code>${esc(loc)}</code></div>` : ""}${rest.length ? `<div class="loc">${rest.map(([k, v]) => `${esc(k)}: ${esc(typeof v === "object" ? JSON.stringify(v) : v)}`).join(" · ")}</div>` : ""}</div>`;
}
const list = (title, items, render = x => `<div class="item"><code>${esc(x)}</code></div>`) =>
  `<div class="card"><h4>${title} (${(items || []).length})</h4>${(items || []).length ? items.map(render).join("") : '<div class="muted">None.</div>'}</div>`;
const VIEWS = {
  "gate-report.json": g => {
    let h = `<div class="kv"><span>Result</span><span>${chip(g.status || "not_run")}</span><span>Gate run</span><span>${esc(g.run ?? "—")}</span><span>Duration</span><span>${fmtS(g.duration_seconds)}</span>${g.reason ? `<span>Reason</span><span>${esc(g.reason)}</span>` : ""}</div>`;
    const steps = g.steps || [];
    h += steps.length ? `<table><thead><tr><th>Check</th><th>Result</th><th>Time</th></tr></thead><tbody>${steps.map(s => `<tr><td><code>${esc(String(s.command || "").replace(/^\.\/gradlew\s+/, ""))}</code>${(s.output_excerpt || []).length && !["passed", "waived"].includes(s.outcome) ? `<details><summary>What failed</summary><pre>${esc(s.output_excerpt.join("\n"))}</pre></details>` : ""}</td><td>${chip(s.outcome || "?")}</td><td>${fmtS(s.duration_seconds)}</td></tr>`).join("")}</tbody></table>` : `<p class="muted">The gate has not run yet. It runs after the Implementer.</p>`;
    if ((g.waivers || []).length) h += list("Waived (only in files this change does not touch)", g.waivers, w => `<div class="item"><code>${esc(w.command)}</code> — ${esc(w.count)} finding(s) in ${esc(w.file_count)} file(s)</div>`);
    if ((g.consumer_modules || []).length) h += list("Modules that use the change (compiled and tested too)", g.consumer_modules);
    if ((g.warnings || []).length) h += list("Warnings", g.warnings, finding);
    if (g.auto_format && (g.auto_format.formatted || []).length) h += list("Auto-formatted", g.auto_format.formatted);
    if (g.secret_scan && g.secret_scan.status) h += `<div class="kv"><span>Secret scan</span><span>${chip(g.secret_scan.status)}</span></div>`;
    return h;
  },
  "review.json": r => `<div class="kv"><span>Verdict</span><span>${chip(r.status || "not_run")}</span></div>` +
    list("Blocking", r.blocking, finding) + list("Concerns", r.concerns, finding) + list("Suggestions", r.suggestions, finding),
  "ticket-spec.json": s => {
    const t = s.ticket || {}, route = [...new Set((s.route || []).map(x => ROLE_OF_STAGE[x] || x))];
    let h = `<div class="kv"><span>Ticket</span><span><b>${esc(t.id)}</b> ${esc(t.title)}</span><span>Type</span><span>${chip(s.type || "?")}</span><span>Risk · complexity</span><span>${esc(s.risk)} · ${esc(s.complexity)}</span><span>Surfaces</span><span>${(s.surfaces || []).map(x => `<code>${esc(x)}</code>`).join(" ") || "—"}</span><span>Route</span><span>${route.map(esc).join(" → ")}</span>${s.pr_template ? `<span>PR template</span><span><code>${esc(s.pr_template)}</code></span>` : ""}</div>`;
    if (t.description) h += `<div class="card"><h4>Description</h4>${markdown(t.description)}</div>`;
    h += `<div class="card"><h4>Acceptance criteria (${(s.acceptance_criteria || []).length})</h4>${(s.acceptance_criteria || []).length ? `<ol>${s.acceptance_criteria.map(a => `<li>${esc(typeof a === "object" ? (a.text || a.criterion || JSON.stringify(a)) : a)}</li>`).join("")}</ol>` : '<div class="muted">None yet.</div>'}</div>`;
    if (s.reproduction) h += `<div class="card"><h4>Steps to reproduce</h4>${markdown(s.reproduction)}</div>`;
    if ((s.business_questions || []).length) h += list("Business questions", s.business_questions, q => `<div class="item"><b>${esc(q.question)}</b><div class="loc">${esc(q.answer || "unanswered")}</div></div>`);
    return h;
  },
  "change-set-map.json": c => list("Likely files", c.candidate_files, f => `<div class="item"><code>${esc(f.path || f)}</code>${f.reason || f.score != null ? `<div class="loc">${esc(f.reason || "")}${f.score != null ? ` · score ${esc(f.score)}` : ""}</div>` : ""}</div>`) +
    ((c.affected_modules || []).length ? list("Modules", c.affected_modules) : ""),
  "delivery.json": d => {
    const url = d.pr && (d.pr.url || d.pr.compare_url);
    return `<div class="kv"><span>Pull request</span><span>${url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(url)}</a> ${d.pr.draft ? chip("draft") : ""}` : "—"}</span><span>Branch</span><span><code>${esc(d.branch)}</code> → <code>${esc(d.base)}</code></span><span>Commit</span><span><code>${esc((d.sha || "").slice(0, 12))}</code> ${esc(d.subject || "")}</span><span>Pushed</span><span>${esc(d.pushed ?? "—")}</span></div>` +
      list("Files in the commit", d.files) + ((d.warnings || []).length ? list("Warnings", d.warnings, finding) : "");
  },
  "retro-gripes.json": g => list("What got in the agents' way", g.gripes, x => `<div class="item">${chip(x.stage)} ${chip(x.cause)} ${esc(x.text)}${x.step || x.fix || x.cost_turns ? `<div class="loc">${x.step ? `while ${esc(x.step)}` : ""}${x.fix ? ` · fix: ${esc(x.fix)}` : ""}${x.cost_turns ? ` · ${esc(x.cost_turns)} turns` : ""}${(x.seen || 1) > 1 ? ` · seen ${esc(x.seen)}×` : ""}</div>` : ""}</div>`),
  "run-state.json": s => `<div class="kv"><span>Status</span><span>${chip(s.status || "?")}</span><span>Now</span><span>${esc(ROLE_OF_STAGE[s.current_stage] || s.current_stage || "—")}</span></div><table><thead><tr><th>Stage</th><th>Status</th><th>Note</th></tr></thead><tbody>${Object.entries(s.stages || {}).map(([k, v]) => `<tr><td>${esc(ROLE_OF_STAGE[k] || k)} <span class="muted">${esc(k)}</span></td><td>${chip(v.status || "?")}</td><td>${esc(v.note || v.reason || "")}</td></tr>`).join("")}</tbody></table>`,
  "stage-metrics.json": m => `<table><thead><tr><th>Stage</th><th>Time</th><th>Tokens</th><th>Attempts</th></tr></thead><tbody>${Object.entries(m.stages || {}).map(([k, v]) => `<tr><td>${esc(ROLE_OF_STAGE[k] || k)}</td><td>${fmtS(v.wall_time_seconds)}</td><td>${fmtT(v.tokens)}</td><td>${esc(v.attempts ?? "—")}</td></tr>`).join("")}</tbody></table>` + (m.totals ? `<div class="kv"><span>Total time</span><span>${fmtS(m.totals.wall_time_seconds)}</span><span>Total tokens</span><span>${fmtT(m.totals.tokens)}</span></div>` : ""),
  "t4-files.json": f => list("Files the Implementer changed", f.files),
  "skills.json": k => {
    const skill = s => `<div class="item"><b>${esc(s.name)}</b> ${chip(s.source === "project" ? "project" : "kit")}${(s.why || []).length ? `<div class="loc">${esc(s.why.join(" · "))}</div>` : ""}${s.description ? `<div class="loc">${esc(s.description)}</div>` : ""}</div>`;
    return `<p class="muted">Chosen by the CLI from the ticket and the code, so nobody has to ask; the app's own skills win over the kit's.</p>`
      + list("Implementer reads", k.implementer, skill) + ((k.device || []).length ? list("Device reads", k.device, skill) : "")
      + `<details><summary>Signals</summary>${Object.entries(k.signals || {}).map(([t, why]) => `<div class="item"><code>${esc(t)}</code> <span class="loc">${esc((why || []).join(" · "))}</span></div>`).join("")}</details>`;
  },
  "prebuild.json": p => `<div class="kv"><span>Status</span><span>${chip(p.status || "?")}</span>${p.reason ? `<span>Reason</span><span>${esc(p.reason)}</span>` : ""}</div>` + list("APKs", p.apks),
};
function renderArtifact(a) {
  if (a.kind === "md") return markdown(a.content);
  if (a.kind === "json") {
    let value;
    try { value = JSON.parse(a.content); } catch (e) { return `<pre>${esc(a.content)}</pre>`; }
    const view = VIEWS[a.name];
    return view ? view(value) + `<details><summary>Raw JSON</summary><pre>${highlight(value)}</pre></details>` : `<pre>${highlight(value)}</pre>`;
  }
  return `<pre>${esc(a.content)}</pre>`;
}
let mediaMode = "side";
try { mediaMode = localStorage.getItem("office.mediaMode") || "side"; } catch (e) { /* storage blocked: keep the default */ }
function compareView(name, before, after) {
  return `<div class="compare" data-name="${esc(name)}"><img class="c-after" src="${esc(after.src)}" alt="${esc(name)} after"><img class="c-before" src="${esc(before.src)}" alt="${esc(name)} before">
    <div class="c-line"></div><div class="c-knob">⇆</div><span class="c-tag l">before</span><span class="c-tag r">after</span>
    <input type="range" min="0" max="100" value="50" step="1" aria-label="Drag to compare before and after: ${esc(name)}"></div><figcaption>${esc(name)} · drag, tap or use the arrow keys</figcaption>`;
}
function bindCompare() {
  document.querySelectorAll(".compare").forEach(box => {
    const input = box.querySelector("input");
    const set = v => { const pos = Math.max(0, Math.min(100, v)); box.style.setProperty("--pos", pos + "%"); input.value = pos; };
    input.addEventListener("input", () => set(Number(input.value)));
    const fromPointer = e => { const r = box.getBoundingClientRect(); set((e.clientX - r.left) / r.width * 100); };
    box.addEventListener("pointerdown", e => { box.setPointerCapture(e.pointerId); fromPointer(e); input.focus({ preventScroll: true }); });
    box.addEventListener("pointermove", e => { if (box.hasPointerCapture(e.pointerId)) fromPointer(e); });
  });
  document.querySelectorAll(".seg button").forEach(b => b.onclick = () => {
    mediaMode = b.dataset.mode;
    try { localStorage.setItem("office.mediaMode", mediaMode); } catch (e) { /* storage blocked */ }
    document.getElementById("dbody").innerHTML = mediaView();
    bindCompare();
  });
}
function mediaView() {
  const m = DATA.media || { before: [], after: [] };
  const names = [...new Set([...m.before, ...m.after].map(x => x.name))];
  if (!names.length) return `<p class="muted">No screenshots or videos yet. The Device agent captures <b>before</b> while the Implementer works and <b>after</b> once the change is reviewed.</p>`;
  const pairOf = name => [m.before.find(x => x.name === name), m.after.find(x => x.name === name)];
  const comparable = names.filter(n => { const [b, a] = pairOf(n); return b && a && b.kind === "image" && a.kind === "image"; });
  const toggle = comparable.length ? `<div class="seg" role="group" aria-label="Comparison mode"><button data-mode="side" class="${mediaMode !== "slider" ? "on" : ""}" aria-pressed="${mediaMode !== "slider"}">Side by side</button><button data-mode="slider" class="${mediaMode === "slider" ? "on" : ""}" aria-pressed="${mediaMode === "slider"}">Slider</button></div>` : "";
  const cell = (phase, name) => {
    const it = m[phase].find(x => x.name === name);
    if (!it) return `<figure><div class="empty">no ${phase}</div></figure>`;
    const media = it.kind === "video" ? `<video src="${esc(it.src)}" controls muted playsinline></video>` : `<a href="${esc(it.src)}" target="_blank"><img src="${esc(it.src)}" alt="${esc(name)} ${phase}"></a>`;
    return `<figure>${media}<figcaption>${phase} · ${esc(name)}</figcaption></figure>`;
  };
  return toggle + names.map(n => {
    const [b, a] = pairOf(n);
    if (mediaMode === "slider" && comparable.includes(n)) return `<div style="margin-bottom:18px">${compareView(n, b, a)}</div>`;
    return `<div class="pair">${cell("before", n)}${cell("after", n)}</div>`;
  }).join("");
}
// GitHub-like view of one file's change: old and new line numbers, added in green, removed in red.
const OPEN_DIFFS = new Set();
function diffView(path) {
  const patch = (DATA.patches || {})[path];
  if (!patch) return `<p class="muted">No diff for this file yet.</p>`;
  if (patch.binary) return `<p class="muted">Binary file: no text diff.</p>`;
  if (!(patch.lines || []).length) return `<p class="muted">${patch.truncated ? "Too large to show here; open it in your editor." : "No text change."}</p>`;
  let oldNo = 0, newNo = 0, rows = "";
  for (const line of patch.lines) {
    const hunk = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/);
    if (hunk) { oldNo = +hunk[1]; newNo = +hunk[2]; rows += `<tr class="hunk"><td class="n"></td><td class="n"></td><td>${esc(line)}</td></tr>`; continue; }
    if (line.startsWith("\\")) continue;  // "\ No newline at end of file"
    const sign = line[0], text = esc(line.slice(1));
    if (sign === "+") rows += `<tr class="add"><td class="n"></td><td class="n">${newNo++}</td><td><span class="s">+</span>${text}</td></tr>`;
    else if (sign === "-") rows += `<tr class="del"><td class="n">${oldNo++}</td><td class="n"></td><td><span class="s">-</span>${text}</td></tr>`;
    else rows += `<tr><td class="n">${oldNo++}</td><td class="n">${newNo++}</td><td><span class="s"> </span>${text}</td></tr>`;
  }
  return `<table class="diff">${rows}</table>${patch.truncated ? `<p class="muted">Only the first lines are shown.</p>` : ""}`;
}
function changesView(role) {
  const items = changesFor(role), t = now();
  if (!items.length) return `<p class="muted">No file changed yet.</p>`;
  const owners = (DATA.team && DATA.team.owners) || {};
  const intro = (role === "Tech Lead" ? "Every file the team's change touches, with the slice that owns it." : "Files this agent is changing, newest edit first. The list updates by itself.")
    + " Click a file to see its diff.";
  return `<p class="muted">${intro}</p>` + items.map(c => {
    const delta = c.status === "??" || c.status === "A" ? `<span class="plus">new${c.added != null ? ` +${c.added}` : ""}</span>` : c.status === "D" ? `<span class="minus">deleted</span>`
      : `<span><span class="plus">+${c.added ?? "?"}</span> <span class="minus">−${c.removed ?? "?"}</span></span>`;
    const owner = role === "Tech Lead" ? `<span class="ago">${esc(owners[c.path] || "unowned")}</span>` : "";
    const row = `<span class="chip">${esc(c.status === "??" ? "new" : c.status)}</span><code><span class="caret">›</span> ${esc(c.path)}</code>${delta}${owner || `<span class="ago" ${c.mtime ? `data-ago="${c.mtime}"` : ""}>${c.mtime ? ago(t - c.mtime) : ""}</span>`}`;
    return `<details class="file" data-path="${esc(c.path)}" ${OPEN_DIFFS.has(c.path) ? "open" : ""}><summary class="change ${c.mtime && t - c.mtime < 6 ? "fresh" : ""}">${row}</summary>${OPEN_DIFFS.has(c.path) ? diffView(c.path) : `<div class="lazy"></div>`}</details>`;
  }).join("");
}
function tabsFor(role) {
  const tabs = ((DATA.artifacts || {})[role] || []).map(a => ({ id: a.name, label: a.label, a }));
  if (EDITORS.includes(role) && changesFor(role).length) tabs.unshift({ id: "changes", label: `Live changes (${changesFor(role).length})`, render: () => changesView(role) });
  if (role === "Device") tabs.unshift({ id: "media", label: "Before / after", render: mediaView });
  if (role === "Quality gate" && (DATA.logs || []).length) tabs.push({ id: "logs", label: `Gradle logs (${DATA.logs.length})`, render: () => `<p class="muted">Full Gradle output of each gate run; opens in a new tab.</p>${DATA.logs.map(l => `<div class="item"><a href="${esc(l.src)}" target="_blank">${esc(l.name)}</a> <span class="loc">${fmtB(l.size)}</span></div>`).join("")}` });
  if (role === "Orchestrator") tabs.push({ id: "files", label: `All run files (${(DATA.files || []).length})`, render: () => (DATA.files || []).map(f => `<div class="item"><a href="${esc(f.src)}" target="_blank">${esc(f.rel || f.name)}</a> <span class="loc">${fmtB(f.size)}</span></div>`).join("") });
  return tabs;
}

/* ---------- drawer ---------- */
const drawer = document.getElementById("drawer"), scrim = document.getElementById("scrim");
let OPEN = null;
const drawerOpen = () => drawer.classList.contains("open");
// `refresh`: the run moved while the panel is open. Only the parts that changed are replaced and the
// reader keeps their scroll position (and the before/after slider its place).
function openDrawer(role, tabId, refresh) {
  const desk = deskOf(role), tabs = tabsFor(role), active = tabs.find(t => t.id === tabId) || tabs[0];
  setHTML(document.getElementById("dhead"), `${avatar(role, desk.state)}<div><h3>${esc(role)}</h3><div class="sub">${chip(desk.state || "idle", STATE_LABEL[desk.state] || desk.state || "idle")}<span data-clock="${esc(role)}">${fmtS(liveSeconds(desk))}</span><span>· ${fmtT(desk.tokens)} tokens${liveTok(desk.tokens_live)}</span></div></div><button class="close" aria-label="Close">×</button>`);
  setHTML(document.getElementById("dnote"), desk.note ? esc(desk.note) : `<span class="muted">No note from this agent yet.</span>`);
  setHTML(document.getElementById("tabs"), tabs.map(t => `<button class="tab ${t === active ? "on" : ""}" role="tab" aria-selected="${t === active}" data-tab="${esc(t.id)}">${esc(t.label)}</button>`).join(""));
  const body = document.getElementById("dbody"), scroll = body.scrollTop, before = LAST_HTML.get(body);
  setHTML(body, active ? (active.render ? active.render() : renderArtifact(active.a)) : `<p class="muted">This agent has not written anything yet.</p>`);
  const changed = LAST_HTML.get(body) !== before;
  if (!refresh) body.scrollTop = 0; else body.scrollTop = scroll;
  if (changed || !refresh) bindCompare();
  const a = active && active.a;
  setHTML(document.getElementById("dfoot"), (a ? `<a class="btn" href="${esc(a.src)}" target="_blank">Open file ↗</a><button class="btn" id="copy">Copy path</button><span>${esc(a.name)} · ${fmtB(a.size)}${a.truncated ? " · preview truncated" : ""}</span>` : "") + (live() ? `<span class="paused"><span class="livedot"></span>Live</span>` : ""));
  const copy = document.getElementById("copy");
  if (copy && a) copy.onclick = () => navigator.clipboard && navigator.clipboard.writeText(decodeURIComponent(new URL(a.uri).pathname)).then(() => { copy.textContent = "Copied"; });
  document.querySelector("#dhead .close").onclick = closeDrawer;
  document.querySelectorAll(".tab").forEach(b => b.onclick = () => openDrawer(role, b.dataset.tab));
  OPEN = { role, tab: active ? active.id : null };
  if (refresh) return;
  drawer.classList.add("open"); scrim.classList.add("open"); drawer.setAttribute("aria-hidden", "false");
  setHash(role, active ? active.id : null);
}
function closeDrawer() {
  drawer.classList.remove("open"); scrim.classList.remove("open"); drawer.setAttribute("aria-hidden", "true");
  setHash();
  OPEN = null;
}
scrim.onclick = closeDrawer;
document.getElementById("dbody").addEventListener("toggle", e => {
  const box = e.target;
  if (!box.matches || !box.matches("details.file")) return;
  const path = box.dataset.path;
  if (box.open) {
    OPEN_DIFFS.add(path);
    const lazy = box.querySelector(".lazy");
    if (lazy) lazy.outerHTML = diffView(path);
  } else OPEN_DIFFS.delete(path);
}, true);
document.addEventListener("keydown", e => { if (e.key === "Escape" && drawerOpen()) closeDrawer(); });

/* ---------- live updates: load the data script, redraw in place ---------- */
const keyOf = d => JSON.stringify({ ...d, generated_at: 0 });
let LAST_KEY = keyOf(DATA), pollTimer = null, pollFailures = 0;
function applyData(next) {
  if (!next || typeof next !== "object") return;
  const key = keyOf(next);
  if (key === LAST_KEY) return;
  const newTicket = (next.run_key || next.ticket || null) !== (DATA.run_key || DATA.ticket || null);
  DATA = next; LAST_KEY = key;
  checkWaits(); renderSoundToggle();
  if (newTicket) { OPEN = null; if (drawerOpen()) closeDrawer(); ROSTER_KEY = ""; }
  renderHeader();
  renderHistory();
  renderSide();
  const roster = rosterOf().join();
  if (roster !== ROSTER_KEY) { ROSTER_KEY = roster; OFFICE = SIM.build(rosterOf()); renderRoom(); }
  else { FURNITURE_ITEMS = null; SCENE_KEY = ""; refreshDeskHits(); drawScene(); }
  if (OPEN && drawerOpen()) openDrawer(OPEN.role, OPEN.tab, true);
  else if (PENDING_AGENT && DATA.ticket) {
    const [role, tab] = PENDING_AGENT; PENDING_AGENT = null;
    drawer.classList.add("instant"); scrim.classList.add("instant");  // no slide-in after a reload
    openDrawer(role, tab);
    requestAnimationFrame(() => requestAnimationFrame(() => { drawer.classList.remove("instant"); scrim.classList.remove("instant"); }));
  }
  tickClocks();
}
// A script of the run shown before the reader picked another one may still arrive: it is ignored.
window.officeData = next => { pollFailures = 0; if (next && next.run_key && next.run_key !== RUN_KEY) return; try { applyData(next); } catch (e) { console.error(e); } };
function schedulePoll() { clearTimeout(pollTimer); pollTimer = setTimeout(poll, live() ? 2000 : 6000); }
function poll() {
  if (!DATA.live_src) return;
  const script = document.createElement("script");
  script.src = `${DATA.live_src}?t=${Date.now()}`;
  script.onload = () => { script.remove(); schedulePoll(); };
  script.onerror = () => {
    script.remove();
    // The browser refuses the data script: reload the page instead, as long as no panel is open.
    if (++pollFailures >= 3 && live() && !drawerOpen()) location.reload(); else schedulePoll();
  };
  document.head.appendChild(script);
}

/* ---------- boot ---------- */
function renderHeader() {
  document.getElementById("ticket").textContent = DATA.ticket || "";
  document.getElementById("ticketTitle").textContent = DATA.ticket ? (DATA.title || "")
    : INDEX ? ((INDEX.runs || []).length ? "Pick a workflow" : "No workflow has run yet: start one and it shows up here") : "Loading…";
  setHTML(document.getElementById("statusChip"), chip(runStatus()));
  const waiting = waitingCount();
  document.title = `${waiting ? `(${waiting}) ` : ""}${DATA.ticket ? `${DATA.ticket} · Agent Office` : "Agent Office"}`;
  setFavicon(waiting > 0);
}
/* ---------- "needs you": tab title, favicon and one sound per new wait ---------- */
// Runs waiting for the developer right now: a live run of the index that asks, and the run on screen.
// An abandoned run that stopped on a question asks no one.
function waitingCount() {
  const asking = new Set(((INDEX || {}).runs || []).filter(r => r.question && r.live).map(r => r.key));
  if (DATA.needs_you && live() && (DATA.run_key || DATA.ticket)) asking.add(DATA.run_key || DATA.ticket);
  return asking.size;
}
const FAVICON = alert => "data:image/svg+xml," + encodeURIComponent(
  `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect x="3" y="6" width="26" height="22" rx="3" fill="#252838" stroke="#d4a72c" stroke-width="2"/>`
  + `<rect x="8" y="11" width="6" height="5" fill="#d4a72c"/><rect x="18" y="11" width="6" height="5" fill="#d4a72c"/><rect x="13" y="20" width="6" height="8" fill="#d4a72c"/>`
  + (alert ? `<circle cx="25" cy="8" r="7" fill="#e5484d"/><text x="25" y="12" font-size="11" font-weight="700" text-anchor="middle" fill="#fff" font-family="sans-serif">!</text>` : "")
  + `</svg>`);
let FAVICON_ALERT = null;
function setFavicon(alert) {
  if (alert === FAVICON_ALERT) return;
  FAVICON_ALERT = alert;
  const link = document.getElementById("favicon");
  if (link) link.href = FAVICON(alert);
}
let SOUND_ON = true;
try { SOUND_ON = localStorage.getItem("office.sound") !== "off"; } catch (e) { /* storage blocked: on */ }
const soundAllowed = () => SOUND_ON && (DATA.alerts || {}).sound !== false;
function renderSoundToggle() {
  const b = document.getElementById("soundToggle");
  if (b) { b.textContent = soundAllowed() ? "\u{1F514}" : "\u{1F515}"; b.setAttribute("aria-label", soundAllowed() ? "Sound on" : "Sound off"); }
}
let AUDIO = null;
// Browsers start audio only after the reader touched the page once; the first click or key unlocks it.
const unlockAudio = () => { try { AUDIO = AUDIO || new (window.AudioContext || window.webkitAudioContext)(); if (AUDIO.state === "suspended") AUDIO.resume(); } catch (e) { AUDIO = null; } };
["pointerdown", "keydown"].forEach(t => window.addEventListener(t, unlockAudio, { once: true, capture: true }));
function chime() {
  if (!soundAllowed() || !AUDIO || AUDIO.state !== "running") return false;
  const now = AUDIO.currentTime;
  [[880, 0], [1320, 0.16]].forEach(([freq, at]) => {
    const osc = AUDIO.createOscillator(), gain = AUDIO.createGain();
    osc.type = "sine"; osc.frequency.value = freq;
    gain.gain.setValueAtTime(0.0001, now + at);
    gain.gain.exponentialRampToValueAtTime(0.18, now + at + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + at + 0.3);
    osc.connect(gain).connect(AUDIO.destination);
    osc.start(now + at); osc.stop(now + at + 0.32);
  });
  return true;
}
// The waits already seen: what the page found when it opened never rings, only a wait that starts later.
let SEEN_WAITS = null;
function currentWaits() {
  const keys = ((INDEX || {}).runs || []).filter(r => r.question && r.live).map(r => r.key);
  if (DATA.needs_you && live()) keys.push(`${DATA.run_key || DATA.ticket}@${DATA.needs_you.since || ""}`);
  return keys;
}
function checkWaits() {
  const now = currentWaits();
  if (SEEN_WAITS === null) { SEEN_WAITS = new Set(now); return; }
  const fresh = now.filter(k => !SEEN_WAITS.has(k));
  SEEN_WAITS = new Set(now);
  if (fresh.length) chime();
}
/* ---------- the selectors: every app (Project) and its runs (Workflow) ---------- */
let INDEX = null, INDEX_KEY = "", indexTimer = null, PENDING_AGENT = null;
const runOf = key => ((INDEX || {}).runs || []).find(r => r.key === key);
// The ticket title, short: its "Android |" style prefix dropped and cut to fit the selector.
const shortTitle = t => { const s = String(t || "").replace(/^[^|:]{1,20}\|\s*/, "").trim(); return s.length > 48 ? `${s.slice(0, 47).trimEnd()}…` : s; };
const runLabel = r => `${r.ticket}${shortTitle(r.title) ? ` · ${shortTitle(r.title)}` : ""}${r.question ? " · needs your answer" : r.live ? (r.working.length ? ` · ${r.working.join(" + ")}` : " · running") : ` · ${["running", "awaiting_host"].includes(r.status) ? "unfinished" : r.status}`}${r.worktree ? ` · ${r.worktree}` : ""}${r.pr ? (r.draft ? " · draft PR" : " · PR") : ""}${r.updated_at ? ` · ${new Date(r.updated_at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}` : ""}${r.gone ? " · folder removed" : ""}`;
function selectRun(key) {
  if (!key || key === RUN_KEY) return;
  if (drawerOpen()) closeDrawer();
  RUN_KEY = key;
  setHash();
  const run = runOf(key);
  DATA = { ...DATA, live_src: run ? run.src : null };
  renderHistory();
  clearTimeout(pollTimer);
  poll();
}
window.officeIndex = next => {
  if (!next || typeof next !== "object") return;
  const key = JSON.stringify({ ...next, generated_at: 0 });
  if (key === INDEX_KEY) return;
  const firstIndex = INDEX === null;
  INDEX = next; INDEX_KEY = key;
  // The first index the page reads is what it found on opening: its waits are seen, not new.
  if (firstIndex && SEEN_WAITS !== null) currentWaits().forEach(k => SEEN_WAITS.add(k));
  else if (SEEN_WAITS !== null) checkWaits();
  const runs = INDEX.runs || [];
  // First the run in the address, else one at work right now, else the latest.
  const wanted = runOf(RUN_KEY) ? RUN_KEY : runs[0] && runs[0].key;
  if (wanted && (wanted !== RUN_KEY || !DATA.live_src)) { RUN_KEY = null; selectRun(wanted); }
  renderHistory();
  renderHeader();
};
function pollIndex() {
  clearTimeout(indexTimer);
  const script = document.createElement("script");
  script.src = `${DATA.index_src}?t=${Date.now()}`;
  script.onload = () => { script.remove(); indexTimer = setTimeout(pollIndex, 3000); };
  script.onerror = () => { script.remove(); indexTimer = setTimeout(pollIndex, 6000); };
  document.head.appendChild(script);
}
function renderHistory() {
  const runs = (INDEX || {}).runs || [], projects = (INDEX || {}).projects || [];
  const run = runOf(RUN_KEY), project = run ? run.project : (projects[0] || {}).id;
  const projectPicker = document.getElementById("projectPicker"), runPicker = document.getElementById("runPicker");
  document.getElementById("projectWrap").hidden = !projects.length;
  document.getElementById("pickerWrap").hidden = !runs.length;
  if (document.activeElement !== projectPicker) {
    setHTML(projectPicker, projects.map(p => `<option value="${esc(p.id)}" ${p.id === project ? "selected" : ""}>${esc(p.name)}${p.live ? ` (${p.live} running)` : ""}</option>`).join(""));
  }
  if (document.activeElement !== runPicker) {
    const mine = runs.filter(r => r.project === project);
    const group = (label, items) => items.length ? `<optgroup label="${esc(label)}">${items.map(r => `<option value="${esc(r.key)}" title="${esc(r.title)}" ${r.key === RUN_KEY ? "selected" : ""}>${esc(runLabel(r))}</option>`).join("")}</optgroup>` : "";
    setHTML(runPicker, group("Running", mine.filter(r => r.live)) + group("Past", mine.filter(r => !r.live)));
  }
  projectPicker.onchange = () => { const first = runs.find(r => r.project === projectPicker.value); if (first) selectRun(first.key); };
  runPicker.onchange = () => selectRun(runPicker.value);
}
renderHeader();
renderHistory();
renderRoom();
// The decoration picker; on Auto the room changes by itself when the date crosses into another season or holiday.
function setupThemePicker() {
  const picker = document.getElementById("themePicker");
  const label = () => { const t = SEASON.resolve(new Date(), "auto", PLACE); picker.options[0].textContent = `Auto (${[THEME_NAME[t.season], t.holiday && THEME_NAME[t.holiday]].filter(Boolean).join(" · ")})`; };
  picker.value = [...picker.options].some(o => o.value === THEME_PREF) ? THEME_PREF : "auto";
  label();
  const apply = () => {
    const next = SEASON.resolve(new Date(), THEME_PREF, PLACE);
    if (next.key !== THEME.key) { THEME = next; renderRoom(); }
    label();
  };
  picker.onchange = () => {
    THEME_PREF = picker.value;
    try { localStorage.setItem("office.theme", THEME_PREF); } catch (e) { /* storage blocked: this visit only */ }
    apply();
  };
  setInterval(apply, 10 * 60 * 1000);
}
setupThemePicker();
renderSoundToggle();
document.getElementById("soundToggle").addEventListener("click", () => {
  SOUND_ON = !SOUND_ON;
  try { localStorage.setItem("office.sound", SOUND_ON ? "on" : "off"); } catch (e) { /* storage blocked: this visit only */ }
  renderSoundToggle();
  if (SOUND_ON) { unlockAudio(); chime(); }  // a sample of the sound, right when it is turned on
});
setFavicon(false);
checkWaits();  // what the page opens with is already seen: it never rings
renderSide();
bindSide();
setInterval(() => { if (!document.hidden) tickClocks(); }, 1000);
// Reopened after a reload: the panel in the address opens as soon as its run has loaded.
if (hashParams().get("agent")) PENDING_AGENT = [hashParams().get("agent"), hashParams().get("tab")];
if (DATA.index_src) pollIndex(); else poll();
</script>
</body>
</html>
"""

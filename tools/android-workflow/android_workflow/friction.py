"""Friction: what got in a workflow agent's way, said by the agent itself while it works.

Two parts, both kept in the run folder and carried into the retro record (`retro.build_record`):

- `gripe`: the agent writes one when an instruction misled it, a tool was missing, a command failed
  twice, or it waited for nothing. Each gripe says what it was doing (`step`), what got in the way
  (`text`), what would have helped (`fix`) and how many turns it cost. Text is scrubbed exactly like a
  retro note: about the workflow, never the app. At most `MAX_PER_STAGE` per stage, `MAX_GRIPES` per run;
  the same gripe twice is counted, not stored twice.
- `digest`: what the agent's own host transcript shows about the round it is in (tool errors,
  commands run again, files read again and again, long waits, refused tools). The agent reads it
  before it returns and decides whether one of them deserves a gripe, by the `gripe_rules` the answer
  carries (the agents' own files only point here). Only the counts are kept (by
  round); the details (commands, paths, errors) are shown to the agent and never stored.

Nothing here leaves the machine.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

GRIPES_FILE = "retro-gripes.json"
DIGESTS_FILE = "retro-digests.json"
MAX_PER_STAGE = 3
MAX_GRIPES = 15
MAX_FIELD_CHARS = 240
LONG_WAIT_SECONDS = 120
DETAIL_ITEMS = 5

# Agent stage names (retro.NOTE_STAGES) → the stage id the host transcript is matched by (usage.ROLE_STAGES).
STAGE_IDS = {"setup": "T0", "planner": "T3", "tech_lead": "T4L", "implementer": "T4", "reviewer": "T6",
             "device": "T7", "delivery": "T8", "pr_watcher": "T10"}
# The Media analyst has no stage of its own in the transcripts: its digest answers the gripe rules alone.
RULES_ONLY = ("media",)
# What a digest count must reach before it is a retro signal (`friction.<stage>.<count>`).
THRESHOLDS = {"tool_errors": 3, "repeated_commands": 3, "reread_files": 3, "long_waits": 2, "denied": 1}
COUNT_KEYS = ("tool_calls", "tool_errors", "repeated_commands", "reread_files", "long_waits", "denied", "minutes")

DENIED = re.compile(r"(?i)permission (?:to use .* )?(?:was )?denied|user (?:doesn't|does not) want|"
                    r"requires approval|was blocked by|hook .* blocked")
CODEX_EXIT = re.compile(r"(?i)(?:exit code|exited with code|process exited with code)[:\s]+([1-9]\d*)")


# ---------------------------------------------------------------- files

def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def gripes(agent_dir: Path) -> list[dict[str, Any]]:
    items = _read(agent_dir / GRIPES_FILE).get("gripes") or []
    return [item for item in items if isinstance(item, dict)][:MAX_GRIPES]


def friction_counts(agent_dir: Path) -> dict[str, dict[str, int]]:
    """Per stage, the digest counts summed over its rounds (each round counted once)."""
    out: dict[str, dict[str, int]] = {}
    for stage, rounds in (_read(agent_dir / DIGESTS_FILE).get("stages") or {}).items():
        if not isinstance(rounds, dict):
            continue
        total: Counter[str] = Counter()
        for counts in rounds.values():
            if isinstance(counts, dict):
                total.update({key: int(value) for key, value in counts.items()
                              if key in COUNT_KEYS and isinstance(value, (int, float))})
        total["rounds"] = len(rounds)
        out[stage] = {key: value for key, value in total.items() if value}
    return out


def friction_signals(record: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for item in record.get("gripes") or []:
        found.add(f"gripe.{item.get('stage')}.{item.get('cause')}")
    for stage, counts in (record.get("friction") or {}).items():
        for key, minimum in THRESHOLDS.items():
            if (counts.get(key) or 0) >= minimum:
                found.add(f"friction.{stage}.{key}")
    return found


# ---------------------------------------------------------------- gripe

def _clean(text: Any, names: list[str]) -> tuple[str, int, list[str]]:
    from android_workflow.redaction import leftovers, scrub

    raw = " ".join(str(text or "").split())[:1000]
    if not raw:
        return "", 0, []
    clean, replaced = scrub(raw, names)
    clean = clean[:MAX_FIELD_CHARS].strip()
    return clean, replaced, leftovers(clean, names)


def gripe(target: Path, stage: str, cause: str, text: str, step: str = "", fix: str = "",
          cost_turns: int | None = None, store: Path | None = None) -> dict[str, Any]:
    from android_workflow import retro

    stage_word = retro._word(stage, retro.NOTE_STAGES)
    cause_word = retro._word(cause, retro.NOTE_CAUSES)
    if not stage_word or not cause_word:
        raise ValueError(f"gripe needs --stage one of {', '.join(retro.NOTE_STAGES)} and --cause one of "
                         f"{', '.join(retro.NOTE_CAUSES)}")
    agent_dir = retro._agent_dir(Path(target))
    names = retro.identifiers(Path(target))
    fields: dict[str, str] = {}
    replaced = 0
    left: list[str] = []
    for key, value in (("text", text), ("step", step), ("fix", fix)):
        clean, count, kinds = _clean(value, names)
        replaced += count
        left.extend(kinds)
        if clean:
            fields[key] = clean
    if left or not fields.get("text"):
        return {"status": "refused", "why": "the gripe still looks like it holds a secret, personal data or the app's "
                "name after scrubbing (or has no --text): say it about the workflow, without names, links or code",
                "kinds": sorted(set(left))}
    fingerprint = hashlib.sha1(f"{stage_word}|{cause_word}|{fields['text'][:80].lower()}".encode()).hexdigest()[:12]
    data = _read(agent_dir / GRIPES_FILE)
    items = [item for item in data.get("gripes") or [] if isinstance(item, dict)]
    for item in items:
        if item.get("fingerprint") == fingerprint:
            item["seen"] = int(item.get("seen") or 1) + 1
            _write(agent_dir / GRIPES_FILE, {"gripes": items})
            return {"status": "counted", "seen": item["seen"], "why": "the same gripe was already kept: counted again"}
    if sum(1 for item in items if item.get("stage") == stage_word) >= MAX_PER_STAGE:
        return {"status": "refused", "why": f"this stage already has {MAX_PER_STAGE} gripes in this run: keep the ones "
                "that cost most"}
    if len(items) >= MAX_GRIPES:
        return {"status": "refused", "why": f"this run already has {MAX_GRIPES} gripes"}
    entry: dict[str, Any] = {"stage": stage_word, "cause": cause_word, **fields, "fingerprint": fingerprint,
                             "at": int(time.time())}
    if isinstance(cost_turns, int) and cost_turns > 0:
        entry["cost_turns"] = min(cost_turns, 999)
    items.append(entry)
    _write(agent_dir / GRIPES_FILE, {"gripes": items})
    captured = retro.capture(Path(target), agent_dir=agent_dir, store=store)
    return {"status": "kept", **{key: entry[key] for key in ("text", "step", "fix") if key in entry},
            "replaced": replaced, "captured": captured.get("status")}


# ---------------------------------------------------------------- digest

def gripe_rules(target: Path, stage: str) -> dict[str, str]:
    """When an agent keeps a gripe and how: the one copy of the rules, which every `aw-*.md` points to."""
    from android_workflow import retro

    return {
        "keep_one_when": "an instruction misled you or was missing; a workflow file you were handed was wrong (a stale "
                         "feature-map row, a profile or recipe that no longer matches the code); a tool or command you "
                         "needed did not exist; the environment cost you turns; or you waited for nothing. One gripe "
                         f"per cause, right when it happens or before you return, at most {MAX_PER_STAGE}; none is a fine answer",
        "command": f"CLI retro gripe --target {target} --stage {stage} --cause <{'|'.join(retro.NOTE_CAUSES)}> "
                   "--step \"<what you were doing>\" --text \"<what got in the way>\" --fix \"<the instruction, tool or "
                   "check that would have helped>\" --cost <turns lost>",
        "write_about": "the workflow (a kit file, a CLI command, a step), never the app: no names, paths, links or "
                       "code. `refused`: say it more generically once",
        "not_a_gripe": "your own slip you fixed at once; a defect of the app or the change (that goes in your report); "
                       "a step that worked as written",
        "report": "a gripe never replaces your report: what the report or plan must say still goes there. The return "
                  "names the gripes in one line (`Gripes: 2 kept` / `Gripes: none`)",
    }


def _epoch(value: Any) -> float | None:
    from android_workflow.usage import _epoch as parse

    return parse(value)


def _summary(name: str, data: Any) -> str:
    """One line for a tool call: the command, the file, or the first argument."""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return " ".join(data.split())[:120]
    if not isinstance(data, dict):
        return name
    for key in ("command", "cmd", "file_path", "path", "pattern", "url", "query", "code"):
        value = data.get(key)
        if isinstance(value, list):
            value = " ".join(str(part) for part in value)
        if value:
            return " ".join(str(value).split())[:120]
    return name


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(item.get("text") or "") for item in content if isinstance(item, dict))
    return ""


def _calls_claude(path: Path, since: float) -> list[dict[str, Any]]:
    calls: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    with path.open(encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") not in {"assistant", "user"}:
                continue
            when = _epoch(obj.get("timestamp"))
            if when is None or when < since:
                continue
            content = (obj.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("id"):
                    calls[block["id"]] = {"tool": str(block.get("name") or "?"), "what": _summary(
                        str(block.get("name") or ""), block.get("input")), "start": when,
                        "file": str((block.get("input") or {}).get("file_path") or "")
                        if block.get("name") == "Read" and isinstance(block.get("input"), dict) else ""}
                    order.append(block["id"])
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                    call = calls[block["tool_use_id"]]
                    text = _result_text(block.get("content"))
                    call["end"] = when
                    call["error"] = bool(block.get("is_error"))
                    call["denied"] = bool(DENIED.search(text[:400]))
                    if call["error"] or call["denied"]:
                        call["message"] = " ".join(text.split())[:160]
    return [calls[key] for key in order]


def _calls_codex(path: Path, since: float) -> list[dict[str, Any]]:
    calls: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    start = 0
    with path.open(encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            payload = obj.get("payload") or {}
            if obj.get("type") == "session_meta":
                start = int(payload.get("subagent_history_start_ordinal") or 0)
                continue
            ordinal = obj.get("ordinal")
            if isinstance(ordinal, int) and ordinal < start:
                continue  # the parent's forked history
            when = _epoch(obj.get("timestamp"))
            if obj.get("type") != "response_item" or when is None or when < since:
                continue
            kind = payload.get("type")
            if kind in {"function_call", "custom_tool_call"} and payload.get("call_id"):
                name = str(payload.get("name") or "?")
                arguments = payload.get("arguments") if kind == "function_call" else payload.get("input")
                calls[payload["call_id"]] = {"tool": name, "what": _summary(name, arguments), "start": when, "file": ""}
                order.append(payload["call_id"])
            elif kind in {"function_call_output", "custom_tool_call_output"} and payload.get("call_id") in calls:
                call = calls[payload["call_id"]]
                output = payload.get("output")
                text = output if isinstance(output, str) else _result_text(output)
                call["end"] = when
                call["error"] = bool(CODEX_EXIT.search(text[:600]))
                call["denied"] = bool(DENIED.search(text[:400]))
                if call["error"] or call["denied"]:
                    call["message"] = " ".join(text.split())[:160]
    return [calls[key] for key in order]


def _round_start(agent_dir: Path, stage_id: str) -> float:
    metrics = _read(agent_dir / "stage-metrics.json")
    entry = (metrics.get("stages") or {}).get(stage_id) or {}
    for key in ("running_since", "last_logged_at"):
        if isinstance(entry.get(key), (int, float)):
            return float(entry[key])
    created = _read(agent_dir / "run-state.json").get("created_at")
    return float(created) if isinstance(created, (int, float)) else 0.0


def analyze(calls: list[dict[str, Any]]) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Counts (kept) and details (shown to the agent only) of one round's tool calls."""
    commands = Counter(call["what"] for call in calls if call["tool"] in {"Bash", "exec", "shell", "exec_command"})
    files = Counter(call["file"] for call in calls if call.get("file"))
    errors = [call for call in calls if call.get("error")]
    denied = [call for call in calls if call.get("denied")]
    waits = sorted(((call["end"] - call["start"], call) for call in calls
                    if call.get("end") and call["end"] - call["start"] >= LONG_WAIT_SECONDS), key=lambda pair: -pair[0])
    starts = [call["start"] for call in calls]
    ends = [call.get("end") or call["start"] for call in calls]
    counts = {
        "tool_calls": len(calls),
        "tool_errors": len(errors),
        "repeated_commands": sum(count - 1 for count in commands.values() if count > 1),
        "reread_files": sum(1 for count in files.values() if count >= 3),
        "long_waits": len(waits),
        "denied": len(denied),
        "minutes": int(round((max(ends) - min(starts)) / 60)) if calls else 0,
    }
    details = {
        "errors": [f"{call['tool']}: {call['what'][:80]} → {call.get('message', '')[:120]}" for call in errors[:DETAIL_ITEMS]],
        "repeated_commands": [f"{count}× {what[:100]}" for what, count in commands.most_common(DETAIL_ITEMS) if count > 1],
        "reread_files": [f"{count}× {name}" for name, count in files.most_common(DETAIL_ITEMS) if count >= 3],
        "long_waits": [f"{int(seconds)} s {call['tool']}: {call['what'][:80]}" for seconds, call in waits[:DETAIL_ITEMS]],
        "denied": [f"{call['tool']}: {call['what'][:80]}" for call in denied[:DETAIL_ITEMS]],
    }
    return counts, {key: value for key, value in details.items() if value}


def digest(target: Path, stage: str, slice_id: str | None = None, since: float | None = None,
           keep: bool = True) -> dict[str, Any]:
    """What this stage's agent did in its current round, read from its own host transcript, and the gripe rules
    (`gripe_rules`), which come back also when no transcript is found."""
    from android_workflow import retro

    stage_word = retro._word(stage, retro.NOTE_STAGES) or ""
    if stage_word in RULES_ONLY:
        result: dict[str, Any] = {"status": "unavailable", "why": "this stage's transcript is not read"}
    elif stage_word in STAGE_IDS:
        result = _round_digest(target, stage_word, slice_id, since, keep)
    else:
        raise ValueError(f"digest needs --stage one of {', '.join(sorted((*STAGE_IDS, *RULES_ONLY)))}")
    return {**result, "gripe_rules": gripe_rules(target, stage_word)}


def _round_digest(target: Path, stage_word: str, slice_id: str | None, since: float | None,
                  keep: bool) -> dict[str, Any]:
    from android_workflow import retro
    from android_workflow.usage import _matches, transcripts

    stage_id = STAGE_IDS[stage_word]
    if os.environ.get("ANDROID_WORKFLOW_NO_USAGE"):
        return {"status": "unavailable", "why": "transcript reading is off (ANDROID_WORKFLOW_NO_USAGE)"}
    target = Path(target)
    agent_dir = retro._agent_dir(target)
    start = since if since is not None else _round_start(agent_dir, stage_id)
    try:
        found = [item for item in transcripts(target, agent_dir, start) if _matches(item, stage_id, slice_id)]
    except OSError:
        found = []
    calls: list[dict[str, Any]] = []
    for item in found:
        try:
            calls.extend(_calls_claude(item.path, start) if item.host == "claude" else _calls_codex(item.path, start))
        except OSError:
            continue
    if not found:
        return {"status": "unavailable", "why": "no transcript of this stage's agent was found for this round "
                "(a host that keeps none, or the agent was not spawned with RUN=<path> in its prompt)"}
    counts, details = analyze(calls)
    if keep:
        data = _read(agent_dir / DIGESTS_FILE)
        stages = data.setdefault("stages", {})
        stages.setdefault(stage_word, {})[f"{int(start)}{':' + slice_id if slice_id else ''}"] = counts
        _write(agent_dir / DIGESTS_FILE, data)
    over = [key for key, minimum in THRESHOLDS.items() if counts.get(key, 0) >= minimum]
    result: dict[str, Any] = {"status": "ok", "stage": stage_word, "counts": counts, "details": details}
    result["next"] = (
        f"{', '.join(over)} reached the retro threshold: if an instruction, a missing tool or the environment caused "
        "it (not your own slip), keep one gripe per cause (`gripe_rules`); the details above are not stored"
        if over else "nothing over the thresholds: a gripe only if something else got in your way")
    return result


def auto_digest(target: Path, agent_dir: Path, stage_id: str, since: Any, slice_id: str | None = None) -> None:
    """At a round's `completed`: keep its counts even when the agent never ran `retro digest`."""
    stage_word = next((word for word, value in STAGE_IDS.items() if value == stage_id), None)
    if not stage_word or not isinstance(since, (int, float)) or os.environ.get("ANDROID_WORKFLOW_NO_USAGE"):
        return
    try:
        digest(target, stage_word, slice_id, float(since), keep=True)
    except Exception:  # noqa: BLE001 - a host's file format changed: counts are a bonus, never a failure
        return

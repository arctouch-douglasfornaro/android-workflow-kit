"""Tokens an agent has used so far, read from the host's own transcript, while it is still working.

An agent cannot count its own tokens, and the orchestrator only learns the total when the agent
returns. The hosts already write every request's usage to disk, so the office (and `log`, when the
orchestrator passes no `--tokens`) reads it from there. One adapter per host, one shared rule:

- **Which agent**: the transcript names the run (`RUN=<path>` in its first prompt, Claude Code) or
  works in the app's folder (`cwd`, Codex), and its role comes from the host's agent type
  (`aw-<role>`) or the agent's name (Codex: `aw_<role>[_s<n>]`), or from an `AW_STAGE=<Role>[/S<n>]`
  line in the prompt where the host keeps the prompt readable.
- **Which number**: the same one the host reports when the agent returns, so the live figure turns
  into the final one without a jump: the tokens of the agent's latest request (its whole context
  plus what it wrote). Claude Code: `usage` of the last assistant message. Codex: `last_token_usage`
  of the last `token_count` event.

Cursor and Gemini write no per-agent token log that can be read: they keep the reported total only.
Files are read incrementally (only what was appended since the last tick), and never written.

`run_cost` adds up requests from attributed agents and orchestrators. Claude costs use
`DEFAULT_PRICES` (or the `cost.prices_per_mtok` config). Codex uses the Standard credits in
`codex_usage`.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

ROLE_STAGES = (
    ("watcher", "T10"),
    ("tech_lead", "T4L"), ("tech-lead", "T4L"), ("techlead", "T4L"), ("tech lead", "T4L"),
    ("setup", "T0"), ("planner", "T3"), ("implementer", "T4"), ("reviewer", "T6"),
    ("device", "T7"), ("delivery", "T8"), ("media", "media"),
)
MARKER = re.compile(r"AW_STAGE=([A-Za-z][A-Za-z _-]*?)(?:/(S[1-9]))?(?=\s|$|[\\\"',;])")
ATTEMPT = re.compile(r"^AW_ATTEMPT=([0-9a-f]{32})(?: ([0-9a-f]{40}|[0-9a-f]{64}))?[ \t]*$", re.M)
TWO_WORDS = re.compile(r"([A-Za-z][A-Za-z_-]* [A-Za-z][A-Za-z_-]*?)(?:/(S[1-9]))?(?=\s|$|[\\\"',;])")
SLICE_TEXT = re.compile(r"(?:--slice|\bslice)\s+(S[1-9])\b", re.IGNORECASE)
SLICE_NAME = re.compile(r"(?:^|[_\-\s])s([1-9])$", re.IGNORECASE)
CODEX_HEAD_LINES = 400  # where a Codex child's own task (after the forked history) starts


def stage_of(name: str | None) -> str | None:
    """`aw-planner`, `/root/reviewer_delta`, `Implementer` → its stage id."""
    text = str(name or "").strip().lower()
    for word, stage in ROLE_STAGES:
        if word in text:
            return stage
    return None


def _marker(text: str) -> tuple[str | None, str | None]:
    found = MARKER.search(text)
    if not found:
        return None, None
    stage = stage_of(found.group(1))
    if stage is None:  # a two-word role: `AW_STAGE=PR Watcher`, `AW_STAGE=Tech Lead/S2`
        pair = TWO_WORDS.match(text, found.start(1))
        if pair:
            return stage_of(pair.group(1)), pair.group(2) or found.group(2)
    return stage, found.group(2)


def _epoch(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


@dataclass
class Transcript:
    host: str
    path: Path
    stage: str | None = None
    slice_id: str | None = None
    bound: bool | None = None  # None: not decided yet (the first prompt was not written yet)
    records: list[tuple[float, int]] = field(default_factory=list)  # (when, tokens of that request)
    offset: int = 0
    lines: int = 0
    size: int = 0
    mtime: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


# Kept between ticks of the watcher (one process): a transcript is parsed once, then only its tail.
_CACHE: dict[str, Transcript] = {}


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(item.get("text") or "") for item in content if isinstance(item, dict))
    return ""


def _names_run(text: str, target: Path, run: Path) -> bool:
    """`RUN=<path>`, or `RUN=TARGET/.ai/workflow/<ticket>` next to `TARGET=<path>`."""
    if str(run) in text:
        return True
    return f".ai/workflow/{run.name}" in text and str(target) in text


def _claude_line(item: Transcript, obj: dict[str, Any], target: Path, run: Path) -> None:
    message = obj.get("message") or {}
    if item.bound is None and obj.get("type") == "user":
        # The orchestrator's prompt: it names the run, and maybe the role and slice.
        text = _text(message.get("content"))
        item.bound = _names_run(text, target, run)
        stage, slice_id = _marker(text)
        item.stage = stage or item.stage
        found = SLICE_TEXT.search(text)
        item.slice_id = slice_id or (found.group(1).upper() if found else None)
        return
    usage = message.get("usage")
    when = _epoch(obj.get("timestamp"))
    if obj.get("type") == "assistant" and isinstance(usage, dict) and when is not None:
        total = sum(int(usage.get(key) or 0) for key in (
            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))
        if total:
            item.records.append((when, total))


def _codex_line(item: Transcript, obj: dict[str, Any], target: Path) -> None:
    payload = obj.get("payload") or {}
    kind = obj.get("type")
    if item.bound is None and kind == "session_meta":
        spawn = ((payload.get("source") or {}).get("subagent") or {}) if isinstance(payload.get("source"), dict) else {}
        spawn = spawn.get("thread_spawn") if isinstance(spawn, dict) else None
        cwd = payload.get("cwd")
        if not isinstance(spawn, dict) or not cwd:
            item.bound = False  # the orchestrator's own thread, or another tool's session
            return
        try:
            item.bound = Path(cwd).resolve() == target
        except OSError:
            item.bound = False
        name = spawn.get("agent_role") or payload.get("agent_role") or spawn.get("agent_path") or payload.get("agent_path")
        item.stage = stage_of(name)
        short = str(spawn.get("agent_path") or payload.get("agent_path") or "").rstrip("/").rsplit("/", 1)[-1]
        found = SLICE_NAME.search(short)
        item.slice_id = f"S{found.group(1)}" if found else None
        item.extra["start"] = int(payload.get("subagent_history_start_ordinal") or 0)
        return
    ordinal = obj.get("ordinal")
    own = not isinstance(ordinal, int) or ordinal >= item.extra.get("start", 0)  # not the forked history
    if not own:
        return
    if kind == "response_item" and item.lines < CODEX_HEAD_LINES and not item.extra.get("marked"):
        stage, slice_id = _marker(_text(payload.get("content")))
        if stage:
            item.stage, item.slice_id, item.extra["marked"] = stage, slice_id, True
    if kind == "event_msg" and payload.get("type") == "token_count":
        last = ((payload.get("info") or {}).get("last_token_usage") or {}).get("total_tokens")
        when = _epoch(obj.get("timestamp"))
        if isinstance(last, int) and last and when is not None:
            item.records.append((when, last))


def _read(item: Transcript, parse) -> None:
    """Parse only what was appended since the last read (whole lines only)."""
    try:
        stat = item.path.stat()
    except OSError:
        return
    if stat.st_size < item.offset:
        item.offset, item.records, item.bound, item.lines = 0, [], None, 0  # rewritten: start over
    elif stat.st_size == item.size and stat.st_mtime == item.mtime:
        return
    try:
        with item.path.open("rb") as handle:
            handle.seek(item.offset)
            chunk = handle.read()
    except OSError:
        return
    end = chunk.rfind(b"\n")
    if end < 0:
        return
    for raw in chunk[:end].splitlines():
        item.lines += 1
        if item.bound is False:
            break
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            parse(item, obj)
    item.offset += end + 1
    item.size, item.mtime = stat.st_size, stat.st_mtime


def _claude(target: Path, run: Path, since: float) -> Iterable[Transcript]:
    for path in _claude_home().glob("projects/*/*/subagents/*.jsonl"):
        try:
            if path.stat().st_mtime < since:
                continue
        except OSError:
            continue
        key = f"claude:{run}:{path}"
        item = _CACHE.get(key)
        if item is None:
            item = _CACHE[key] = Transcript("claude", path)
            try:
                meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
                item.stage = stage_of(meta.get("agentType")) or stage_of(meta.get("description"))
            except (OSError, ValueError):
                pass
        if item.bound is False:
            continue
        _read(item, lambda entry, obj: _claude_line(entry, obj, target, run))
        if item.bound:
            yield item


def _codex(target: Path, since: float) -> Iterable[Transcript]:
    root = _codex_home() / "sessions"
    # Sessions are filed by local date: only the days the run could have used.
    day = 86_400
    first = datetime.fromtimestamp(since - day).date()
    last = datetime.fromtimestamp(max(since, datetime.now().timestamp()) + day).date()
    days = []
    current = first
    while current <= last and len(days) < 60:
        days.append(root / f"{current.year:04d}" / f"{current.month:02d}" / f"{current.day:02d}")
        current = datetime.fromordinal(current.toordinal() + 1).date()
    for folder in days:
        for path in folder.glob("rollout-*.jsonl"):
            try:
                if path.stat().st_mtime < since:
                    continue
            except OSError:
                continue
            key = f"codex:{target}:{path}"
            item = _CACHE.get(key)
            if item is None:
                item = _CACHE[key] = Transcript("codex", path)
            if item.bound is False:
                continue
            _read(item, lambda entry, obj: _codex_line(entry, obj, target))
            if item.bound:
                yield item


def transcripts(target: Path, run: Path, since: float) -> list[Transcript]:
    """Every host transcript of an agent of this run that was written to after `since`."""
    try:
        target = target.resolve()
    except OSError:
        pass
    found: list[Transcript] = []
    for source in (lambda: _claude(target, run, since), lambda: _codex(target, since)):
        try:
            found.extend(item for item in source() if item.stage)
        except OSError:
            continue
    return found


def _matches(item: Transcript, stage: str, slice_id: str | None) -> bool:
    if item.stage != stage:
        return False
    if slice_id is None:
        return True
    # The usual Implementer desk is slice S1: an Implementer that names no slice is that one.
    return item.slice_id == slice_id or (slice_id == "S1" and item.slice_id is None)


def agent_tokens(found: list[Transcript], stage: str, slice_id: str | None, since: float) -> tuple[int, str] | None:
    """The tokens of the latest request of this stage's agent made after `since`, and the host."""
    best: tuple[float, int, str] | None = None
    for item in found:
        if not _matches(item, stage, slice_id):
            continue
        for when, tokens in reversed(item.records):
            if when < since:
                break
            if best is None or when > best[0]:
                best = (when, tokens, item.host)
            break
    return (best[1], best[2]) if best else None


def processed_tokens(found: list[Transcript], stage: str, slice_id: str | None, since: float) -> int | None:
    """Every token this stage's agents sent and received since `since`, summed over their requests
    (cached input included): what the round cost the host, beside the context size `agent_tokens` gives."""
    total = 0
    seen = False
    for item in found:
        if not _matches(item, stage, slice_id):
            continue
        for when, tokens in item.records:
            if when >= since:
                total += tokens
                seen = True
    return total if seen else None


def measure_round(target: Path, run: Path, stage: str, slice_id: str | None, since: float) -> dict[str, Any] | None:
    """`{tokens, host, processed}` for one stage's round, or None when no transcript names it."""
    if os.environ.get("ANDROID_WORKFLOW_NO_USAGE"):
        return None
    found = transcripts(target, run, since)
    latest = agent_tokens(found, stage, slice_id, since)
    if not latest:
        return None
    return {"tokens": latest[0], "host": latest[1], "processed": processed_tokens(found, stage, slice_id, since)}


def measure(target: Path, run: Path, stage: str, slice_id: str | None, since: float) -> tuple[int, str] | None:
    """One stage's agent, for `log`: what it used in the round that began at `since`."""
    if os.environ.get("ANDROID_WORKFLOW_NO_USAGE"):
        return None
    return agent_tokens(transcripts(target, run, since), stage, slice_id, since)


# ---------------------------------------------------------------- what a whole run cost

TOKEN_KINDS = ("input", "cache_write_1h", "cache_write_5m", "cache_read", "output")
# US$ per million tokens. Claude Code caches with a 1 h TTL: a 1 h cache write is 2x the input price,
# a 5 min one 1.25x, a cache read 0.05x. A model missing here leaves its stage's `cost_usd` null.
DEFAULT_PRICES: dict[str, dict[str, float]] = {
    "claude-fable-5-2": {"input": 8.0, "cache_write_1h": 16.0, "cache_write_5m": 10.0, "cache_read": 0.2, "output": 40.0},
    "claude-opus-5-6": {"input": 4.0, "cache_write_1h": 8.0, "cache_write_5m": 5.0, "cache_read": 0.2, "output": 20.0},
    "claude-sonnet-5-6": {"input": 2.0, "cache_write_1h": 4.0, "cache_write_5m": 2.5, "cache_read": 0.1, "output": 10.0},
    "claude-opus-5-5": {"input": 4.0, "cache_write_1h": 8.0, "cache_write_5m": 5.0, "cache_read": 0.2, "output": 20.0},
    "claude-sonnet-5-5": {"input": 2.0, "cache_write_1h": 4.0, "cache_write_5m": 2.5, "cache_read": 0.1, "output": 10.0},
    "claude-haiku-5-5": {"input": 0.1, "cache_write_1h": 0.2, "cache_write_5m": 0.125, "cache_read": 0.01, "output": 0.5},
}
ORCHESTRATOR = "orchestrator"
DRIVER_AGENT = "AW_DRIVER=1"  # the first prompt of an agent the driver started headless (`driver.py`)
DRIVER_STEP = "AW_DRIVER=step"  # one step of the driver's cheap model
# The skill invoked as a slash command, or loaded through the Skill tool: what makes a session an orchestrator.
WORKFLOW_SKILL = re.compile(rb'<command-(?:name|message)>/?android-workflow</command-|"skill":\s*"android-workflow"')
SETUP_STAGE = "AW_STAGE=Setup"
COST_BUDGET_SECONDS = 90.0  # `finish` and `retro` wait on this: past it the cost is kept as measured so far
RUN_NAME = re.compile(r"\.ai/workflow/([A-Za-z0-9][A-Za-z0-9_.-]*)")
ROOT_STOP = set(" \t\r\n\"'=`(")
ROOT_MAX = 4096


def run_mentions(text: str) -> list[tuple[str, str]]:
    """Each `<root>/.ai/workflow/<name>` in `text` as (root, name), root "" when the path starts at `.ai`.
    The root is read backwards from each mention: a regex with an optional root prefix tried at every
    position went quadratic on a transcript line holding a base64 screenshot (minutes per line)."""
    found = []
    for match in RUN_NAME.finditer(text):
        start = match.start()
        if start == 0 or text[start - 1] != "/":
            found.append(("", match.group(1)))
            continue
        end = start - 1
        begin = end
        while begin > 0 and end - begin < ROOT_MAX and text[begin - 1] not in ROOT_STOP:
            begin -= 1
        found.append((text[begin:end], match.group(1)))
    return found
PRE_START_SECONDS = 1800  # the orchestrator's turns before `start` (reading the ticket) belong to the run


@dataclass
class Session:
    """One Claude Code transcript, parsed once and then only its tail: requests and run mentions."""
    path: Path
    first_prompt: str | None = None
    attempt: tuple[str, str | None] | None = None
    request_attempts: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    requests: dict[str, tuple[float, str, dict[str, int]]] = field(default_factory=dict)  # id -> (when, model, tokens)
    mentions: list[tuple[float, str]] = field(default_factory=list)  # (when, run folder named)
    roots: set[str] = field(default_factory=set)  # the app folders those mentions were under
    workflow: bool = False  # the session loaded the android-workflow skill: an orchestrator, not a bystander
    offset: int = 0
    size: int = 0
    mtime: float = 0.0


_SESSIONS: dict[str, Session] = {}
_FIRST_PROMPTS: dict[str, str | None] = {}  # a subagent's first prompt never changes
_NAMED: dict[tuple[str, str], tuple[int, bool]] = {}  # (file, text) -> (bytes searched, found)
FIRST_PROMPT_BYTES = 262_144


def _first_prompt(path: Path) -> str | None:
    """A subagent's first prompt, read from the head of its file only."""
    key = str(path)
    if key in _FIRST_PROMPTS:
        return _FIRST_PROMPTS[key]
    try:
        with path.open("rb") as handle:
            head = handle.read(FIRST_PROMPT_BYTES)
    except OSError:
        return None
    for raw in head.split(b"\n")[:-1]:  # whole lines only
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "user":
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            _FIRST_PROMPTS[key] = _text(message.get("content"))
            return _FIRST_PROMPTS[key]
    return None  # not written yet: asked again next time


def _names(path: Path, text: str) -> bool:
    """Whether the file holds `text`, searching only the bytes appended since the last search."""
    needle = text.encode("utf-8")
    key = (str(path), text)
    searched, found = _NAMED.get(key, (0, False))
    if found:
        return True
    try:
        size = path.stat().st_size
        if size < searched:
            searched = 0  # rewritten
        with path.open("rb") as handle:
            start = max(searched - len(needle), 0)
            handle.seek(start)
            found = needle in handle.read(size - start)
    except OSError:
        return False
    _NAMED[key] = (size, found)
    return found


def claude_tokens(usage: dict[str, Any]) -> dict[str, int]:
    """One request's `usage`, by kind. A write with no 1 h / 5 min split counts as 1 h (Claude Code's TTL)."""
    write = int(usage.get("cache_creation_input_tokens") or 0)
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    five = int(split.get("ephemeral_5m_input_tokens") or 0)
    hour = int(split.get("ephemeral_1h_input_tokens") or 0) if split else write
    if split and five + hour < write:
        hour = write - five
    return {
        "input": int(usage.get("input_tokens") or 0),
        "cache_write_1h": hour,
        "cache_write_5m": five,
        "cache_read": int(usage.get("cache_read_input_tokens") or 0),
        "output": int(usage.get("output_tokens") or 0),
    }


def _runs_workflow(raw: bytes) -> bool:
    """A transcript line where the session itself starts the workflow: the developer's `/android-workflow`
    (a prompt, not a tool's output that quotes one) or the model's Skill call for it."""
    try:
        obj = json.loads(raw)
    except ValueError:
        return False
    message = obj.get("message") if isinstance(obj, dict) and isinstance(obj.get("message"), dict) else {}
    content = message.get("content")
    if obj.get("type") == "user":
        if isinstance(content, list):
            if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
                return False
            content = " ".join(str(block.get("text") or "") for block in content if isinstance(block, dict))
        return isinstance(content, str) and (content.lstrip().startswith("/android-workflow")
                                             or bool(WORKFLOW_SKILL.search(content.encode("utf-8"))))
    if obj.get("type") == "assistant" and isinstance(content, list):
        return any(isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill"
                   and isinstance(block.get("input"), dict) and block["input"].get("skill") == "android-workflow"
                   for block in content)
    return False


def _session(path: Path) -> Session:
    key = str(path)
    item = _SESSIONS.get(key)
    if item is None:
        item = _SESSIONS[key] = Session(path)
    try:
        stat = path.stat()
    except OSError:
        return item
    if stat.st_size < item.offset:
        item = _SESSIONS[key] = Session(path)  # rewritten: start over
    elif stat.st_size == item.size and stat.st_mtime == item.mtime:
        return item
    try:
        with path.open("rb") as handle:
            handle.seek(item.offset)
            chunk = handle.read()
    except OSError:
        return item
    end = chunk.rfind(b"\n")
    if end < 0:
        return item
    for raw in chunk[:end].splitlines():
        if not item.workflow and b"android-workflow" in raw:
            item.workflow = _runs_workflow(raw)
        if item.first_prompt is not None and b'"usage"' not in raw and b".ai/workflow/" not in raw and b"AW_ATTEMPT=" not in raw:
            continue  # tool output and text with nothing to count: not worth parsing
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        when = _epoch(obj.get("timestamp"))
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        if obj.get("type") == "user" and (item.first_prompt is None or b"AW_ATTEMPT=" in raw):
            prompt = _text(message.get("content"))
            if item.first_prompt is None:
                item.first_prompt = prompt
            if (attempt := ATTEMPT.search(prompt)) and DRIVER_AGENT in prompt and "RUN=" in prompt:
                item.attempt = (attempt[1], attempt[2])
        if when is not None and b".ai/workflow/" in raw:
            named = set()
            for root, name in run_mentions(raw.decode("utf-8", "replace")):
                if name.startswith("_"):  # `_cache`, `_base`: the kit's own folders, not a run
                    continue
                if root:
                    item.roots.add(root)
                if name not in named:
                    named.add(name)
                    item.mentions.append((when, name))
        usage = message.get("usage")
        if obj.get("type") == "assistant" and isinstance(usage, dict) and when is not None:
            ident = str(message.get("id") or obj.get("uuid") or f"line{item.offset}:{len(item.requests)}")
            earlier = item.requests.get(ident)
            if not earlier and item.attempt:
                item.request_attempts[ident] = item.attempt
            # The same request is written once per content block: keep its last usage, at its first time.
            item.requests[ident] = (earlier[0] if earlier else when, str(message.get("model") or "?"), claude_tokens(usage))
    item.offset += end + 1
    item.size, item.mtime = stat.st_size, stat.st_mtime
    return item


def _recent(pattern: str, since: float) -> list[Path]:
    found = []
    for path in _claude_home().glob(pattern):
        try:
            if path.stat().st_mtime >= since:
                found.append(path)
        except OSError:
            continue
    return found


def _role(path: Path) -> str:
    """A subagent's stage id (`T3`), or its agent type without `aw-` (`media`), or `other`."""
    try:
        meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    kind = str(meta.get("agentType") or "")
    stage = stage_of(kind) or stage_of(meta.get("description"))
    if stage:
        return stage
    if kind.startswith("aw-"):
        return kind[3:] or "other"
    return "other"


def _orchestrator_requests(item: Session, run: Path, since: float) -> list[tuple[float, str, dict[str, int]]]:
    """The requests of a main session that belong to this run: each one goes to the run the session
    named last before it. Turns before the first mention count when they are at most
    `PRE_START_SECONDS` before the run started (the skill loading, the ticket read before `start`)."""
    mentions = sorted(item.mentions)
    if not any(name == run.name for _, name in mentions):
        return []
    times = [when for when, _ in mentions]
    from bisect import bisect_right

    chosen = []
    for when, model, tokens in item.requests.values():
        index = bisect_right(times, when) - 1
        if index >= 0:
            if mentions[index][1] == run.name:
                chosen.append((when, model, tokens))
        elif mentions[0][1] == run.name and when >= since - PRE_START_SECONDS:
            chosen.append((when, model, tokens))
    return chosen


def _add(stages: dict[str, dict[str, Any]], stage: str, host: str, model: str, tokens: dict[str, int]) -> None:
    entry = stages.setdefault(stage, {"host": host, "requests": 0, "models": {},
                                      "processed_tokens": {kind: 0 for kind in TOKEN_KINDS}})
    entry["requests"] += 1
    entry["models"][model] = entry["models"].get(model, 0) + 1
    per_model = entry.setdefault("_by_model", {}).setdefault(model, {kind: 0 for kind in TOKEN_KINDS})
    for kind in TOKEN_KINDS:
        entry["processed_tokens"][kind] += tokens.get(kind, 0)
        per_model[kind] += tokens.get(kind, 0)


def price(by_model: dict[str, dict[str, int]], prices: dict[str, dict[str, float]]) -> float | None:
    """US$ of these tokens, or None when a model that used tokens has no price."""
    total = 0.0
    for model, tokens in by_model.items():
        if not any(tokens.values()):
            continue
        rate = prices.get(model)
        if not isinstance(rate, dict):
            return None
        total += sum(tokens.get(kind, 0) * float(rate.get(kind) or 0) for kind in TOKEN_KINDS) / 1e6
    return total


def run_cost(target: Path, run: Path, since: float, prices: dict[str, dict[str, float]] | None = None,
             budget: float = COST_BUDGET_SECONDS) -> dict[str, Any] | None:
    """What the run cost the host so far, per stage and for the orchestrator: tokens by kind, requests,
    model and US$. None when no transcript of the run was found (or `ANDROID_WORKFLOW_NO_USAGE`).
    The orchestrator is a session that loaded the android-workflow skill: another session that only
    names the run (a developer debugging it) is not the run's cost. Setup, which runs before the run
    folder exists, counts from `PRE_START_SECONDS` before the start. Past `budget` seconds the transcripts
    left are skipped and the result says `incomplete`."""
    if os.environ.get("ANDROID_WORKFLOW_NO_USAGE"):
        return None
    deadline = time.monotonic() + budget
    incomplete = False
    prices = DEFAULT_PRICES if prices is None else prices
    try:
        target = target.resolve()
    except OSError:
        pass
    stages: dict[str, dict[str, Any]] = {}
    attempts: dict[str, dict[str, Any]] = {}
    for path in _recent("projects/*/*/subagents/*.jsonl", since):
        if time.monotonic() > deadline:
            incomplete = True
            break
        prompt = _first_prompt(path)
        if prompt is None or not _names_run(prompt, target, run):
            continue  # another run's agent: never parsed past its first prompt
        item = _session(path)
        stage = _role(path)
        for when, model, tokens in item.requests.values():
            if when >= since:
                _add(stages, stage, "claude", model, tokens)
    for path in _recent("projects/*/*.jsonl", since - PRE_START_SECONDS):
        if time.monotonic() > deadline:
            incomplete = True
            break
        if _names(path, SETUP_STAGE) and _names(path, f"TARGET={target}"):
            prompt = _first_prompt(path)
            if prompt and DRIVER_AGENT in prompt and SETUP_STAGE in prompt and f"TARGET={target}\n" in prompt + "\n":
                item = _session(path)  # the driver's Setup: before the run folder exists, so no RUN= in it
                for when, model, tokens in item.requests.values():
                    if since - PRE_START_SECONDS <= when <= since + 60:  # this run's Setup, not a later run's
                        _add(stages, "T0", "claude", model, tokens)
                continue
        if not _names(path, f".ai/workflow/{run.name}"):
            continue  # a session that never names the run: searched, never parsed
        prompt = _first_prompt(path)
        if prompt and DRIVER_AGENT in prompt and _names_run(prompt, target, run):
            # The driver's headless agent (`claude -p --agent aw-…`): a session of its own, billed to its stage.
            stage, _ = _marker(prompt)
            item = _session(path)
            for request, (when, model, tokens) in item.requests.items():
                if when >= since:
                    _add(stages, stage or "other", "claude", model, tokens)
                    if attempt := item.request_attempts.get(request):
                        ident, head = attempt
                        _add(attempts, ident, "claude", model, tokens)
                        attempts[ident].update(stage=stage or "other", head=head)
            continue
        if prompt and DRIVER_STEP in prompt and _names_run(prompt, target, run):
            item = _session(path)  # one step of the driver's cheap model: the orchestrator's cost
            for when, model, tokens in item.requests.values():
                if when >= since:
                    _add(stages, ORCHESTRATOR, "claude", model, tokens)
            continue
        item = _session(path)
        if not item.workflow:
            continue  # it names the run but never ran the workflow: someone reading or debugging it
        if not item.mentions or not ({str(target), str(run.parent.parent.parent)} & item.roots):
            continue  # a session that never names this app's run folder (another app's run of the same name)
        for _, model, tokens in _orchestrator_requests(item, run, since):
            _add(stages, ORCHESTRATOR, "claude", model, tokens)
    from android_workflow import codex_usage

    try:
        codex = codex_usage.measure(target, run.resolve(), since, deadline)
    except (OSError, ValueError):
        codex = None
        incomplete = True
    if not stages and not codex:
        return None
    total_usd, unpriced, processed = 0.0, [], 0
    for name, entry in stages.items():
        by_model = entry.pop("_by_model", {})
        entry["model"] = max(entry["models"].items(), key=lambda pair: pair[1])[0]
        if len(entry["models"]) == 1:
            entry.pop("models")
        usd = None if entry["host"] != "claude" else price(by_model, prices)
        entry["cost_usd"] = round(usd, 4) if usd is not None else None
        if usd is None:
            unpriced.append(name)
        else:
            total_usd += usd
        processed += sum(entry["processed_tokens"].values())
    result: dict[str, Any] = {
        "measured_at": int(time.time()),
        "claude_stages_attributed": True,
        "stages": dict(sorted(stages.items())),
        "processed_tokens": processed + (sum(codex["tokens"].values()) if codex else 0),
        "cost_usd": round(total_usd, 4) if len(unpriced) < len(stages) else None,
    }
    if codex:
        result["codex"] = codex
    if attempts:
        result["attempts"] = {ident: {"stage": entry["stage"], "head": entry["head"],
                                     "tokens": entry["processed_tokens"], "requests": entry["requests"],
                                     "models": entry["_by_model"], "usd": price(entry["_by_model"], prices)}
                              for ident, entry in attempts.items()}
    if incomplete:
        result["incomplete"] = True  # the budget ran out: some transcripts were not read
    if unpriced:
        result["unpriced"] = sorted(unpriced)  # their tokens are counted, their US$ is not in `cost_usd`
    return result

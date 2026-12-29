"""Run-attributed Codex usage and Standard credit estimates from local rollout logs."""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path

from android_workflow.paths import RUN_ID_PATTERN, development_run_id, state_home


# Credits per million non-cached input, cached input and output tokens, respectively.
# https://help.openai.com/en/articles/12642688-chatgpt-rate-card-for-plus-pro-and-business
RATES = {
    "gpt-6.3-astra": (200, 10, 1000),
    "gpt-6.2-astra": (200, 10, 1000),
    "gpt-6.2-sol": (50, 2.5, 250),
    "gpt-6.2-sol-work": (50, 2.5, 250),
    "gpt-6.1-sol": (50, 2.5, 250),
    "gpt-6.1-terra": (25, 1.25, 125),
    "gpt-6-astra": (250, 25, 1250),
    "gpt-6-sol": (50, 5, 250),
    "gpt-6-luna": (2.5, 0.25, 12.5),
    "gpt-5.6-sol": (125, 12.5, 750),
    "gpt-5.6-terra": (50, 5, 300),
    "gpt-5.6-luna": (5, 0.5, 30),
    "gpt-5.3-codex": (43.75, 4.375, 350),
    "gpt-5.2": (43.75, 4.375, 350),
}
# Codex when signed in with ChatGPT, at Enterprise Standard USD list rates.
# https://help.openai.com/en/articles/20001415-chatgpt-rate-card-for-enterprise-usd-pricing
USD_RATES = {
    "gpt-6.3-astra": (8, 0.4, 40),
    "gpt-6.2-astra": (8, 0.4, 40),
    "gpt-6.2-sol": (2, 0.1, 10),
    "gpt-6.2-sol-work": (2, 0.1, 10),
    "gpt-6.1-sol": (2, 0.1, 10),
    "gpt-6.1-terra": (1, 0.05, 5),
    "gpt-6-astra": (10, 1, 50),
    "gpt-6-sol": (2, 0.2, 10),
    "gpt-6-luna": (0.1, 0.01, 0.5),
    "gpt-5.6-sol": (5, 0.5, 30),
    "gpt-5.6-terra": (2, 0.2, 12),
    "gpt-5.6-luna": (0.2, 0.02, 1.2),
    "gpt-5.3-codex": (1.75, 0.175, 14),
    "gpt-5.2": (1.75, 0.175, 14),
}
KINDS = ("input", "cache_read", "output")
TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens")
MODEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
INVOCATION = re.compile(r"(?<![\w/-])[/\$]android-(?:workflow|review|bug-triage)(?![\w-])", re.I)
DRIVER_RUN = re.compile(r"^RUN=(.+)$", re.M)
DRIVER_ID = re.compile(rf"^AW_RUN_ID=({RUN_ID_PATTERN})$", re.M)
RUN_ID = re.compile(RUN_ID_PATTERN)
DRIVER = re.compile(r"^AW_DRIVER=(?:1|step)$", re.M)
TOOL_COMMAND = re.compile(r"android-workflow\s+(?:review\s+(?:start|next|wait|post)|"
                          r"triage\s+(?:start|next)|pr\s+(?:wait|finish)|start|run|next|finish|deliver)\b")
MATCH_LINES = (b'"token_count"', b'"turn_context"', b'"user"', b'"function_call"',
               b'"custom_tool_call"', b'"agent_message"', b'.ai/workflow/')


@dataclass
class Rollout:
    ident: str
    parent: str | None
    explicit: set[Path] = field(default_factory=set)
    run_ids: set[str] = field(default_factory=set)
    bindings: set[str] = field(default_factory=set)
    mentions: set[Path] = field(default_factory=set)
    invoked: bool = False
    automated: bool = False
    stage: str | None = None
    entries: list[tuple[str, tuple[int, int, int], tuple[str, str | None] | None]] = field(default_factory=list)
    started_at: int = 0


def estimate(models: dict[str, dict[str, int]], rates: dict[str, tuple[float, float, float]]) -> float | None:
    if not models or set(models) - rates.keys():
        return None
    return round(sum(sum(tokens.get(kind, 0) * rate for kind, rate in zip(KINDS, rates[model]))
                     for model, tokens in models.items()) / 1_000_000, 4)


def _usage(data: dict) -> tuple[int, int, int]:
    return tuple(int(data.get(key) or 0) for key in TOKEN_KEYS)


def bind_thread(run: Path) -> None:
    """Remember the Codex thread that issued a workflow command for this run."""
    thread = os.environ.get("CODEX_THREAD_ID") or ""
    if os.environ.get("ANDROID_WORKFLOW_NO_USAGE") or not RUN_ID.fullmatch(thread):
        return
    if ident := development_run_id(run):
        folder = state_home() / "cost-threads" / thread
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / ident).touch()
        except OSError:
            pass


def _bindings(thread: str | None) -> set[str]:
    if not thread or not RUN_ID.fullmatch(thread):
        return set()
    folder = state_home() / "cost-threads" / thread
    try:
        return {p.name for p in folder.iterdir() if RUN_ID.fullmatch(p.name)}
    except OSError:
        return set()


def _read(path: Path, roots: set[Path], since: float, deadline: float, run_id: str | None = None) -> Rollout | None:
    from android_workflow.usage import ATTEMPT, _epoch, _marker, _text, run_mentions, stage_of

    with path.open("rb") as stream:
        first = json.loads(stream.readline())
        if not isinstance(first, dict):
            return None
        meta = first.get("payload") or {}
        if first.get("type") != "session_meta" or not isinstance(meta, dict) or not (meta.get("id") and meta.get("cwd")):
            return None
        ident = str(meta["id"])
        source = meta.get("source")
        subagent = (source.get("subagent") or {}) if isinstance(source, dict) else {}
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        if subagent and not isinstance(spawn, dict):
            return None
        parent = spawn.get("parent_thread_id") if spawn else None
        cwd = Path(meta["cwd"])
        bindings = _bindings(ident)
        if cwd not in roots and run_id not in bindings and (not run_id or run_id not in _bindings(parent)):
            return None
        item = Rollout(ident, parent, bindings=bindings)
        if spawn:
            item.stage = stage_of(spawn.get("agent_type") or spawn.get("agent_nickname"))
        first_own = meta.get("subagent_history_start_ordinal") or 0
        model = "unknown"
        previous = None
        attempt = None
        for raw in stream:
            if time.monotonic() > deadline:
                raise TimeoutError
            if not any(marker in raw for marker in MATCH_LINES):
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(line, dict) or not isinstance(line.get("payload"), dict):
                continue
            ordinal = line.get("ordinal")
            if isinstance(ordinal, int) and ordinal < first_own:
                continue
            payload = line.get("payload") or {}
            kind, event = line.get("type"), payload.get("type")
            if kind == "turn_context":
                value = payload.get("model")
                model = value if isinstance(value, str) and MODEL.fullmatch(value) else "unknown"
            elif kind == "event_msg" and event == "token_count":
                info = payload.get("info") or {}
                total, last = info.get("total_token_usage"), info.get("last_token_usage")
                if not isinstance(total, dict) or not isinstance(last, dict):
                    continue
                current = _usage(total)
                if current == previous:
                    continue
                delta = tuple(a - b for a, b in zip(current, previous)) if previous is not None else _usage(last)
                previous = current
                if any(x < 0 for x in delta):
                    delta = _usage(last)  # a resumed thread can start a new cumulative counter
                stamp = _epoch(line.get("timestamp"))
                if stamp is not None and stamp >= since and all(x >= 0 for x in delta) and any(delta):
                    input_tokens, cached, output = delta
                    cached = min(input_tokens, cached)
                    item.entries.append((model, (input_tokens - cached, cached, output), attempt))
                    if not item.started_at:
                        item.started_at = int(stamp)
            elif kind == "response_item":
                if event == "message" and payload.get("role") == "user":
                    text = _text(payload.get("content"))
                    if text.startswith(("# AGENTS.md", "<environment_context>", "<skill>")):
                        continue
                    driver = bool(DRIVER.search(text))
                    ident = DRIVER_ID.search(text)
                    found = DRIVER_RUN.search(text) if driver or ident else None
                    if found:
                        item.explicit.add(Path(found[1].strip()))
                        if ident:
                            item.run_ids.add(ident[1])
                        item.automated |= driver
                        item.stage = _marker(text)[0] or item.stage or (
                            "orchestrator" if "AW_DRIVER=step" in text else None)
                        marker = ATTEMPT.search(text)
                        attempt = (marker[1], marker[2]) if marker else None
                    if INVOCATION.search(text):
                        item.invoked = True
                elif event in ("function_call", "custom_tool_call"):
                    arguments = payload.get("arguments") or payload.get("input") or ""
                    if isinstance(arguments, str) and TOOL_COMMAND.search(arguments):
                        item.invoked = True
                elif event == "agent_message" and item.parent:
                    text = str(payload.get("message") or payload.get("text") or "")
                    if text.startswith("Message Type: NEW_TASK"):
                        found = DRIVER_RUN.search(text)
                        if found:
                            item.explicit.add(Path(found[1].strip()))
                            if ident := DRIVER_ID.search(text):
                                item.run_ids.add(ident[1])
                            item.stage = _marker(text)[0] or item.stage
                elif event != "message" or payload.get("role") != "assistant":
                    continue
                for base, name in run_mentions(raw.decode("utf-8", "replace")):
                    resolved = Path(base) if base else cwd
                    if resolved in roots and not name.startswith("_"):
                        item.mentions.add(resolved / ".ai" / "workflow" / name.rstrip("."))
    return item


def measure(target: Path, run: Path, since: float, deadline: float) -> dict | None:
    from android_workflow import hub
    from android_workflow.retro import STAGE_NAMES
    from android_workflow.usage import PRE_START_SECONDS, _codex_home
    from android_workflow.review_rules import main_checkout

    roots = {target, run.parent.parent.parent}
    if target.exists():
        roots.add(Path(main_checkout(target)))
    apps = hub._json(hub.hub_dir() / hub.INDEX_JSON).get("apps") or {}
    root_names = {str(path) for path in roots}
    projects = {a["project"] for a in apps.values() if a.get("path") in root_names and a.get("project")}
    roots.update(Path(a["path"]) for a in apps.values() if a.get("project") in projects and a.get("path"))
    run_id = development_run_id(run)
    earliest = since - PRE_START_SECONDS
    session_dir = _codex_home() / "sessions"
    paths = chain(session_dir.glob("????/??/??/rollout-*.jsonl"),
                  (_codex_home() / "archived_sessions").glob("rollout-*.jsonl"))
    found: dict[str, Rollout] = {}
    partial = False
    for path in paths:
        if time.monotonic() > deadline:
            partial = True
            break
        try:
            if path.stat().st_mtime < earliest:
                continue
            item = _read(path, roots, earliest, deadline, run_id)
        except TimeoutError:
            partial = True
            break
        except (OSError, ValueError, TypeError):
            continue
        if item and (item.ident not in found or len(item.entries) > len(found[item.ident].entries)):
            found[item.ident] = item

    def attribution(item: Rollout, seen: set[str]) -> tuple[bool, bool]:
        if item.ident in seen:
            return False, False
        if item.run_ids:
            return run_id in item.run_ids, len(item.run_ids) > 1
        if item.explicit:
            return run in item.explicit, len(item.explicit) > 1
        if item.bindings:
            return run_id in item.bindings, len(item.bindings) > 1
        if item.parent in found:
            return attribution(found[item.parent], seen | {item.ident})
        return item.invoked and run in item.mentions, len(item.mentions) > 1

    groups: dict[str, dict] = {}
    stages: dict[str, dict] = {}
    attempts: dict[str, dict] = {}
    coordination: dict[str, dict] = {}

    def add(group: dict, model: str, counts: tuple[int, int, int]) -> None:
        group.setdefault("models", defaultdict(Counter))[model].update(dict(zip(KINDS, counts)))
        group["requests"] = group.get("requests", 0) + 1

    def measured(group: dict) -> dict:
        models = group["models"]
        return {**group, "tokens": dict(sum(models.values(), Counter())), "credits": estimate(models, RATES)}

    interactive = False
    for item in found.values():
        belongs, shared = attribution(item, set())
        if not belongs or not item.entries:
            continue
        if shared:
            counts: dict = {}
            for model, tokens, _ in item.entries:
                add(counts, model, tokens)
            key = hashlib.sha256(item.ident.encode()).hexdigest()[:16]
            coordination[key] = {**measured(counts), "at": item.started_at}
            continue
        interactive |= not item.automated
        stage = STAGE_NAMES.get(item.stage, item.stage) or (
            "orchestrator" if item.invoked and not item.parent else "unattributed")
        for model, counts, attempt in item.entries:
            add(groups, model, counts)
            add(stages.setdefault(stage, {}), model, counts)
            if attempt:
                ident, head = attempt
                add(attempts.setdefault(ident, {"stage": stage, "head": head}), model, counts)
    if not groups and not coordination:
        return None
    collected = measured(groups) if groups else {"tokens": {}, "requests": 0, "models": {}, "credits": None}
    return {**collected, "stages": {key: measured(value) for key, value in stages.items()},
            **({"attempts": {key: measured(value) for key, value in attempts.items()}} if attempts else {}),
            **({"coordination": coordination} if coordination else {}),
            "partial": partial or interactive or bool(coordination)}

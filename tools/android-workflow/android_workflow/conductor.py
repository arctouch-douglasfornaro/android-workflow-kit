"""The conductor: a cheaper-model subagent that runs a run's mechanical loop for the developer's session.

`orchestrator.model` (`.ai/android-workflow.json`, or `ANDROID_WORKFLOW_ORCHESTRATOR_MODEL`) set to a model
makes `start`, `review start` and `triage start` answer `conductor`: the developer's session spawns one
subagent with that model, which loops on `next` and hands every question, approval and the end back to the
session (it cannot ask the developer itself). `inherit` (the default) keeps today's loop in the session.

One conductor per run: each recorded `next` from it carries `--conductor ID`, which claims the run
(`RUN/conductor.json`). While the claim is live, `next` from another conductor or from the session itself is
refused, so no stage is logged twice. The claim ends with the run (`done`, `watch`), with `CLI conductor
--release`, or after `CLAIM_SECONDS` without a call from it (a conductor that died).
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import run_dir

MODELS = frozenset({"inherit", "sonnet", "opus", "haiku"})
CLAIM_FILE = "conductor.json"
HANDBACK_FILE = "conductor-handback.json"  # the conductor waits on the developer: `alerts.needs_you` reads it
CLAIM_SECONDS = 3 * 3600  # longer than any agent round (a Device round with its budget) the conductor waits on
ENDING = frozenset({"done", "watch", "closed"})
GUIDE = "~/.ai/skills/android-workflow/conductor.md"


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def model(target: Path) -> str:
    """The orchestrator model this project asked for: the worktree's own config, else its main checkout's."""
    chosen = os.environ.get("ANDROID_WORKFLOW_ORCHESTRATOR_MODEL")
    if not chosen:
        from android_workflow.review_rules import main_checkout

        for root in (target, main_checkout(target)):
            value = (_read(Path(root) / ".ai" / "android-workflow.json").get("orchestrator") or {}).get("model")
            if value:
                chosen = str(value)
                break
    chosen = (chosen or "inherit").strip().lower()
    if chosen not in MODELS:
        raise ValueError(f"orchestrator.model {chosen!r}: use one of {', '.join(sorted(MODELS))}")
    return chosen


def offer(target: Path, skill: str) -> dict[str, Any] | None:
    """What `start` hands the session when the loop runs in a conductor (Claude Code; other hosts ignore it)."""
    chosen = model(target)
    if chosen == "inherit":
        return None
    run = run_dir(target)
    return {"model": chosen, "agent": "general-purpose", "id": f"{run.name}-{int(time.time())}", "skill": skill,
            "read": GUIDE, "how": f"spawn one `{chosen}` subagent with the prompt in {GUIDE} (*Spawning*), its `id` "
                                  "and TARGET; do not run `next` yourself while it drives the run; spawn the "
                                  "workflow agents its `SPAWN` hand-backs list, so each shows by its own name"}


def claim(target: Path, conductor: str | None, answer_next: str | None = None) -> None:
    """Check the claim before a recorded `next`, and take or refresh it for `conductor`."""
    try:
        path = run_dir(target) / CLAIM_FILE
    except FileNotFoundError:
        return  # no run yet: `next` answers `start`, and there is nothing to drive
    current = _read(path)
    now = time.time()
    live = bool(current.get("id")) and now - float(current.get("at") or 0) < CLAIM_SECONDS
    if live and current["id"] != conductor:
        who = f"conductor {current['id']}"
        raise ValueError(f"{who} drives this run: " + (
            "send it the developer's answer with SendMessage, or `CLI conductor --target TARGET --release` to take "
            "the run back" if conductor is None else "two conductors never drive one run"))
    if conductor:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"id": conductor, "at": round(now, 3)}) + "\n", encoding="utf-8")
        (path.parent / HANDBACK_FILE).unlink(missing_ok=True)  # it runs again: the developer answered


def settle(target: Path, conductor: str | None, answer: dict[str, Any]) -> None:
    """The run ended (or moved to the PR Watcher's long wait): the conductor's claim goes with it."""
    if conductor and answer.get("next") in ENDING:
        with contextlib.suppress(FileNotFoundError):
            release(target)


def hand_back(target: Path, word: str, why: str) -> dict[str, Any]:
    """The conductor stops for the developer (`ASK`, `SHOW`, `BLOCKED`): one macOS notification, and the
    office and `autopilot status` show the run waiting until the conductor's next recorded `next`. A
    conductor that only wrote its hand-back left a blocker unseen for two hours in a background tab."""
    from android_workflow.alerts import notify

    run = run_dir(target)
    line = " ".join((why or "").split())[:300] or {"ASK": "a question", "SHOW": "a draft to read",
                                                    "BLOCKED": "the run is blocked"}[word]
    (run / HANDBACK_FILE).write_text(json.dumps({"word": word, "why": line, "at": round(time.time(), 3)}) + "\n",
                                     encoding="utf-8")
    return {"status": "recorded", "word": word, "notified": notify(target, run.name, f"{word}: {line}")}


def release(target: Path) -> dict[str, Any]:
    path = run_dir(target) / CLAIM_FILE
    held = _read(path).get("id")
    path.unlink(missing_ok=True)
    return {"status": "released", "conductor": held} if held else {"status": "free"}


def status(target: Path) -> dict[str, Any]:
    current = _read(run_dir(target) / CLAIM_FILE)
    if not current.get("id"):
        return {"status": "free", "model": model(target)}
    age = time.time() - float(current.get("at") or 0)
    return {"status": "claimed" if age < CLAIM_SECONDS else "expired", "conductor": current["id"],
            "idle_seconds": round(age), "model": model(target)}

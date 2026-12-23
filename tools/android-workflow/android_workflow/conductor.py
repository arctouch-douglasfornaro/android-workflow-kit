"""The claim on a run: one driver at a time, whoever it is.

A driver (`driver.py`, `review_driver.py`) carries `--conductor ID` on each recorded `next`, which claims the
run (`RUN/conductor.json`). While the claim is live, `next` from another driver or from a session is refused,
so no stage is logged twice. The claim ends with the run (`done`, `watch`), with `CLI conductor --release`,
or after `CLAIM_SECONDS` without a call from it (a driver that died). `hand_back` marks the run as waiting on
the developer until the driver's next recorded `next`.
"""
from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import run_dir

CLAIM_FILE = "conductor.json"
HANDBACK_FILE = "conductor-handback.json"  # the driver waits on the developer: `alerts.needs_you` reads it
CLAIM_SECONDS = 3 * 3600  # longer than any agent round (a Device round with its budget) the driver waits on
ENDING = frozenset({"done", "watch", "closed"})


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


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
        raise ValueError(f"conductor {current['id']} drives this run: " + (
            "leave the run to it, or `CLI conductor --target TARGET --release` to take the run back"
            if conductor is None else "two conductors never drive one run"))
    if conductor:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"id": conductor, "at": round(now, 3)}) + "\n", encoding="utf-8")
        (path.parent / HANDBACK_FILE).unlink(missing_ok=True)  # it runs again: the developer answered


def settle(target: Path, conductor: str | None, answer: dict[str, Any]) -> None:
    """The run ended (or moved to the PR Watcher's long wait): the driver's claim goes with it."""
    if conductor and answer.get("next") in ENDING:
        with contextlib.suppress(FileNotFoundError):
            release(target)


def hand_back(target: Path, word: str, why: str) -> dict[str, Any]:
    """The driver stops for the developer (`ASK`, `SHOW`, `BLOCKED`): one macOS notification, and the
    office and `autopilot status` show the run waiting until the driver's next recorded `next`. A
    hand-back that was only written left a blocker unseen for two hours in a background tab."""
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
        return {"status": "free"}
    age = time.time() - float(current.get("at") or 0)
    return {"status": "claimed" if age < CLAIM_SECONDS else "expired", "conductor": current["id"],
            "idle_seconds": round(age)}

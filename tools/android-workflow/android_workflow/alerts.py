"""When a run waits for the developer, say so where they will see it.

`needs_you` reads the run's files: a Planner question (`pending_question`) or a last `next` that answered
`ask_user` (`decisions.jsonl`, `review-decisions.jsonl`, `triage-decisions.jsonl`). The office page shows
it (tab title, favicon, a raised hand, a sound once per transition) and `notify` posts one macOS
notification when the CLI hands out the question. `office.alerts` turns the sound or the notification off.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

DECISION_FILES = ("decisions.jsonl", "review-decisions.jsonl", "triage-decisions.jsonl")
DONE = {"completed", "watching", "failed", "cancelled"}


def settings(target: Path | None) -> dict[str, bool]:
    """`office.alerts` of the project (`sound`, `notify`), both on unless the config turns one off."""
    from android_workflow.cli import DEFAULT_CONFIG, deep_merge, durable_overrides

    config = deep_merge(DEFAULT_CONFIG, durable_overrides(target) if target else {})
    alerts = (config.get("office") or {}).get("alerts") or {}
    return {"sound": alerts.get("sound") is not False, "notify": alerts.get("notify") is not False}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _last_decision(run: Path) -> dict[str, Any] | None:
    last: dict[str, Any] | None = None
    for name in DECISION_FILES:
        try:
            lines = (run / name).read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("next") and (last is None or float(item.get("at") or 0) >= float(last.get("at") or 0)):
                last = item
    return last


def needs_you(run: Path, state: dict[str, Any]) -> dict[str, Any] | None:
    """`{"why", "since"}` while the run waits on the developer, else None. A finished run waits on no one;
    any later `next` (the developer answered and the run moved on) clears it."""
    status = str(state.get("status") or "")
    if status in DONE:
        return None
    handback = _read_json(run / "conductor-handback.json")
    if handback.get("why"):
        return {"why": f"{handback.get('word') or 'ASK'}: {handback['why']}", "since": handback.get("at")}
    question = state.get("pending_question") or {}
    if question.get("question"):
        return {"why": str(question["question"]), "since": state.get("updated_at")}
    last = _last_decision(run)
    if last and last.get("next") == "ask_user":
        return {"why": str(last.get("why") or "the run needs your answer"), "since": last.get("at")}
    return None


def _quiet() -> bool:
    """No notification from tests, evals or a host that is not a Mac."""
    return (sys.platform != "darwin" or bool(os.environ.get("ANDROID_WORKFLOW_NO_NOTIFY"))
            or "unittest" in sys.modules or not shutil.which("osascript"))


def _quoted(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:220] + '"'


def notify(target: Path | None, ticket: str, why: str) -> bool:
    """One macOS notification that the run `ticket` waits for the developer. Never raises, never blocks
    the CLI for more than a few seconds, and says nothing when `office.alerts.notify` is false."""
    if _quiet() or not settings(target)["notify"]:
        return False
    script = f"display notification {_quoted(why)} with title {_quoted(f'{ticket} needs you')} subtitle \"Android Workflow\""
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def on_decision(target: Path | None, run: Path, answer: dict[str, Any]) -> bool:
    """Call before a `next` answer is appended to the run's decisions: a new `ask_user` (the last answer
    was something else, or another question) notifies once; asking the same again stays quiet."""
    if answer.get("next") != "ask_user":
        return False
    last = _last_decision(run)
    if last and last.get("next") == "ask_user" and last.get("why") == answer.get("why"):
        return False
    question = answer.get("question")
    if isinstance(question, dict):  # the Planner's business question: `{id, question}`
        question = question.get("question")
    return notify(target, run.name, str(question or answer.get("why") or "the run needs your answer"))

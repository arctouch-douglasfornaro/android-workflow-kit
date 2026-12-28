"""What is different when a GitHub Copilot chat drives a ticket (docs/cli-decisions.md → GitHub Copilot).

Experimental. The chat follows `next` itself, and nothing may depend on a background notice or on resuming an
agent: `foreground` words each answer for that. No other host's answers change.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

HOST = "copilot"
WAIT_BLOCK = 90  # seconds of one foreground wait: under the shell limit of every Copilot editor


def active() -> bool:
    from android_workflow.cli import agent_host

    return agent_host() == HOST


def foreground(target: Path, answer: dict[str, Any]) -> dict[str, Any]:
    """`next`'s answer for a Copilot chat: long commands in a process of their own, waits in short blocks, one
    agent at a time, and a new agent in place of a resumed one. Unchanged on every other host."""
    from android_workflow.decide import GATE_RUNNING

    if not active():
        return answer
    wait = f"CLI next --target TARGET --wait --timeout {WAIT_BLOCK}"
    step = answer.get("next")
    if answer.get("command") == "CLI gate --target TARGET":
        answer["command"] += " --detach"
        answer["then"] = (f"spawn {answer['agent']}, wait for it, then CLI next --target TARGET --returned Reviewer"
                          if answer.get("agent") else wait)
    elif answer.get("why") == GATE_RUNNING or step in {"wait_prebuild", "wait_device"} and "--wait" in str(answer.get("command")):
        answer["command"] = wait
    elif step == "watch":
        answer["command"] = f"CLI pr wait --target TARGET --timeout {WAIT_BLOCK}"
        answer["then"] = ("do what it returns; with nothing to do, end the turn: the developer sends "
                          "/android-workflow <ID> --watch to read the PR again")
    if answer.pop("resume", None):
        answer["new_agent"] = "spawn a new agent with these fields: it reads the run's files"
    if answer.get("second") or answer.get("with_agent") or answer.get("slices") or answer.get("routes"):
        answer["one_at_a_time"] = "spawn these agents one after the other, each only when the one before it returned"
    if answer.get("also"):
        answer["also_optional"] = "skip an entry of `also` that would have to stay running in the background"
    return answer

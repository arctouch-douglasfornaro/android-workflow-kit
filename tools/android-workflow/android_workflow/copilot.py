"""What is different when a GitHub Copilot chat drives a ticket, a PR review or a bug triage (docs/cli-decisions.md → GitHub Copilot).

The chat follows `next` itself, and nothing may depend on a background notice, on resuming an
agent or on the chat staying open: `foreground` words each answer for that, and `release` hands a stage out
again when the session that was working on it is gone. No other host's answers or runs change.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Iterator, NamedTuple

from android_workflow import locks

HOST = "copilot"
WAIT_BLOCK = 90  # seconds of one foreground wait: under the shell limit of every Copilot editor
SESSION_ENV = "COPILOT_AGENT_SESSION_ID"
JOB_ENV = "ANDROID_WORKFLOW_COPILOT_JOB"  # set in a device job (`device_jobs`): the chat's process, as JSON
BUILD = "CLI device build --target TARGET"


class Flow(NamedTuple):
    """One workflow as its chat drives it: its name, the command that answers the next step and the one a
    reopened chat runs first."""
    name: str
    next: str
    start: str


TICKET = Flow("ticket", "CLI next --target TARGET", "CLI start --target TARGET --id <ID>")
TRIAGE = Flow("triage", "CLI triage next --target TARGET", "CLI triage start --target TARGET")


def review_flow(main: Any, number: Any) -> Flow:
    return Flow("review", "CLI review next --target TARGET", f"CLI review start --target {main} --pr {number}")


def active() -> bool:
    from android_workflow.cli import agent_host

    return agent_host() == HOST


# ---------------------------------------------------------------- the session at work


def _runtime_process() -> dict[str, Any] | None:
    """The Copilot process this command runs under (one per editor, shared by its chats), or None. Its shell
    or a helper such as `timeout` is never taken for it: those end with the command, not with the session."""
    if JOB_ENV in os.environ:
        return json.loads(os.environ[JOB_ENV])
    pid = os.getppid()
    for _ in range(locks.HOST_DEPTH):
        found = locks._process(pid) if pid > 1 else None
        if found is None:
            return None
        parent, name = found
        if name.lower().startswith(HOST) or _program(pid).lower().startswith(HOST):
            return {"pid": pid, "name": name}
        pid = parent
    return None


def _program(pid: int) -> str:
    """The file `pid` runs: Linux shows the Copilot CLI's thread name (`MainThread`) as its command."""
    try:
        out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, check=False, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return Path((out.stdout.split() or [""])[0]).name


def session() -> dict[str, Any] | None:
    """Who starts a stage, kept with it (`session`); None on every other host."""
    if not active():
        return None
    return {"id": os.environ.get(SESSION_ENV) or None, **(_runtime_process() or {})}


def stamp(entry: dict[str, Any], status: Any) -> None:
    """Keeps in `entry` which Copilot session it was handed to; nothing is kept on any other host."""
    if status != "started":
        return
    mark = session()
    if mark:
        entry["session"] = mark
    else:
        entry.pop("session", None)


def _over(mark: Any) -> bool:
    """True only when no agent of the session in `mark` can still be at work: it is this very chat (its
    agents run in the foreground, so a new command means none is running) or its Copilot process is gone."""
    if not isinstance(mark, dict):
        return False
    return bool(mark.get("id")) and mark["id"] == os.environ.get(SESSION_ENV) or locks._host_gone(mark)


def _handed_out(state: dict[str, Any], agent_dir: Path) -> Iterator[tuple[str, dict[str, Any], str]]:
    """(name, entry, its status key) of everything an agent is logged as working on, in a run's state or in
    the state a PR review keeps beside it."""
    from android_workflow.cli import STAGE_ROLES
    from android_workflow.panel import SECOND_FILE, detached
    from android_workflow.review import MEDIA_FILE
    from android_workflow.triage import repro_status

    for stage, entry in (state.get("stages") or {}).items():
        entry = entry if isinstance(entry, dict) else {}
        if stage == "T7" and state.get("mode") == "triage" and repro_status(agent_dir):
            continue  # a triage never logs the reproduction as completed: its report is the end of it
        for name, item in [(STAGE_ROLES.get(stage, stage), entry),
                           *((f"slice {key}", item) for key, item in (entry.get("slices") or {}).items())]:
            if isinstance(item, dict) and item.get("status") == "started":
                yield name, item, "status"
    if (state.get("render") or {}).get("agent") == "started":
        yield "Render analyst", state["render"], "agent"
    if (state.get("panel") or {}).get("second") == "started" and not (agent_dir / SECOND_FILE).is_file() \
            and not detached(agent_dir):  # a run in a process of its own outlives the chat
        yield "second Reviewer", state["panel"], "second"
    if state.get("media_agent") == "started" and not (agent_dir / MEDIA_FILE).is_file():
        yield "Media analyst", state, "media_agent"


def release(state: dict[str, Any], agent_dir: Path, take_over: bool = False) -> list[str]:
    """`start` in a Copilot chat: every stage whose session is over is marked `stopped`, so `next` hands it
    out again. One that may still have an agent at work stays as it is unless the developer said to take over."""
    released = []
    for name, entry, key in _handed_out(state, agent_dir):
        if take_over or _over(entry.get("session")):
            entry[key] = "stopped"
            released.append(name)
            if name == "Implementer":
                # The round it was handed did not end without a change: it never ended.
                state["round_restarted_at"] = round(time.time(), 3)
    return released


# ---------------------------------------------------------------- the answers


def _busy_elsewhere(target: Path) -> list[str]:
    from android_workflow.cli import load_state
    from android_workflow.paths import run_dir
    from android_workflow.review import STATE_FILE, _read

    agent_dir = run_dir(target)
    return [name for state in (load_state(target), _read(agent_dir / STATE_FILE))
            for name, entry, _ in _handed_out(state, agent_dir) if not _over(entry.get("session"))]


def _one_check(answer: dict[str, Any], flow: Flow) -> str:
    """What the chat does with a PR review's `checks`: its commands, then the one agent it names."""
    steps = ["run each of `commands`"] if answer.get("commands") else []
    then = flow.next
    for entry in answer.get("run") or []:
        if entry.pop("resume", None):
            entry["new_agent"] = "spawn a new agent with these fields: it reads the run's files"
        if entry.get("command"):
            steps.append("run the `command` in `run` (it answers at once)")
        else:
            steps.append(f"spawn {entry['agent']} and wait for it")
            if entry.get("stage"):
                then += f" --returned {entry['stage']}"
    return ", then ".join([*steps, then])


def foreground(target: Path, answer: dict[str, Any], flow: Flow = TICKET) -> dict[str, Any]:
    """The answer of `flow`'s `next` for a Copilot chat: long commands in a process of their own, waits in short blocks, one
    agent at a time, and a new agent in place of a resumed one. Unchanged on every other host."""
    from android_workflow.decide import GATE_RUNNING, watchable

    if not active():
        return answer
    wait = f"{flow.next} --wait --timeout {WAIT_BLOCK}"
    step = answer.get("next")
    if answer.get("command") == "CLI gate --target TARGET":
        answer["command"] += " --detach"
        second = answer.get("second") or {}
        answer["then"] = (("run `second.command`, then " if second.get("command") else "")
                          + f"spawn {answer['agent']}, wait for it, "
                          + ("spawn the `second` one, wait for it, " if second.get("agent") else "")
                          + "then CLI next --target TARGET --returned Reviewer" if answer.get("agent") else wait)
    elif str(answer.get("why") or "").startswith(GATE_RUNNING) or step in {"wait_prebuild", "wait_device"} and watchable(answer):
        answer["command"] = wait
    elif step == "checks" and ("run" in answer or "commands" in answer):
        answer["then"] = _one_check(answer, flow)
    elif step in {"prebuild", "wait_prebuild", "wait_device"} and "--wait" in str(answer.get("command")):
        # Nothing is at work yet that `next --wait` could follow: this command starts the build or takes the device.
        command = answer["command"]
        timeout = re.search(r" --timeout (\S+)", command)
        if timeout is None:
            answer["command"] += f" --timeout {WAIT_BLOCK}"
        elif float(timeout[1]) > WAIT_BLOCK:
            answer["command"] = f"{command[:timeout.start(1)]}{WAIT_BLOCK}{command[timeout.end(1):]}"
        answer["then"] = f"{flow.next}, also when it answers `running` or `busy`"
    elif step == "replay_before":
        answer["then"] = f"the same command again while it answers `running`, then {answer['then']}"
    elif step == "wait" and (answer.get("agent") or answer.get("agents") or answer.get("if_returned")):
        busy = _busy_elsewhere(target)
        if busy:
            return {**{key: answer[key] for key in ("returned", "drove") if key in answer}, "next": "ask_user",
                    "why": f"{answer['why']}, in another chat or tool that may still be open",
                    "question": f"The {', '.join(busy)} of this {flow.name} was started in another chat or tool, and that one may "
                                "still be working. Is it stopped?",
                    "options": {"stopped": f"{flow.start} --take-over, then {flow.next}",
                                "working": f"leave the {flow.name} to it and end this turn"}}
        answer["if_gone"] = f"no agent of yours is at work: {flow.start}, then {flow.next}"
    elif step == "watch":
        answer["command"] = f"CLI pr wait --target TARGET --timeout {WAIT_BLOCK}"
        answer["then"] = ("do what it returns; with nothing to do, end the turn: the developer sends "
                          "/android-workflow <ID> --watch to read the PR again")
    if answer.pop("resume", None):
        answer["new_agent"] = "spawn a new agent with these fields: it reads the run's files"
    if (answer.get("second") or {}).get("agent") or answer.get("with_agent") or answer.get("slices") or answer.get("routes"):
        answer["one_at_a_time"] = "spawn these agents one after the other, each only when the one before it returned"
    if answer.get("also"):
        answer["also"] = [f"{BUILD} --detach" if entry.startswith(BUILD) else entry for entry in answer["also"]]
        answer["also_optional"] = "skip an entry of `also` that would have to stay running in the background"
    return answer

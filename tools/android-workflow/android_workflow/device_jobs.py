"""Long device commands of a GitHub Copilot chat (docs/cli-decisions.md → GitHub Copilot).

A Copilot command has a time limit, so a build, an install, a replay, a login or a forced scenario runs in a
process of its own: the call answers its result, or `running` after `copilot.WAIT_BLOCK` seconds, and the same
command again follows the one at work. Every other host, and a run a driver conducts, runs them in the call.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from android_workflow import copilot, locks
from android_workflow.paths import run_dir

FOLDER = "device-jobs"
START_SECONDS = 30.0
POLL_SECONDS = 0.5
ON_DEVICE = frozenset({"install", "replay", "login"})


def run(args: argparse.Namespace, words: list[str]) -> tuple[dict[str, Any], int] | None:
    """The answer of a long device command of a Copilot chat, or None: the call runs the command itself."""
    if args.command not in {"device", "emulator"} or os.environ.get(copilot.JOB_ENV) is not None:
        return None
    target = args.target.resolve()
    detach = bool(getattr(args, "detach", False))
    if not detach and (not copilot.active() or _conducted(target)):
        return None
    if args.command == "emulator":
        return _short_wait(args)
    kind = _kind(args)
    try:
        folder = run_dir(target) / FOLDER
    except FileNotFoundError:
        return None
    return _follow(target, folder / f"{kind}.json", args, words, detach) if kind else None


def _conducted(target: Path) -> bool:
    from android_workflow import conductor

    try:
        return conductor.status(target)["status"] == "claimed"
    except FileNotFoundError:
        return False


def _kind(args: argparse.Namespace) -> str | None:
    """`build` runs beside a command on the device; two commands on the device run one after the other."""
    if args.action == "build":
        return "build"
    if args.action in ON_DEVICE or args.action == "scenario" and args.patch and not args.revert:
        return "device"
    return None


def _short_wait(args: argparse.Namespace) -> tuple[dict[str, Any], int] | None:
    """`emulator --wait` and `--wait-free` keep nothing but the time: one short block, to be run again."""
    if args.timeout is not None or not (args.wait or args.wait_free):
        return None
    from android_workflow.cli import _dispatch

    result, code = _dispatch(argparse.Namespace(**{**vars(args), "timeout": float(copilot.WAIT_BLOCK)}))
    if result.get("status") not in {"busy", "timed_out"}:
        return result, code
    return {**result, "status": "waiting", "then": "run this same command again while it answers `waiting`, for up to "
                                                   f"{30 if args.wait_free else 5} minutes in all"}, 0


# ---------------------------------------------------------------- the process of its own


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, record: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _alive(record: dict[str, Any]) -> bool:
    if "code" in record or not locks._pid_alive(record.get("pid")):
        return False
    found = locks._process(record["pid"])
    return found is None or found[1] == record.get("name")


def _follow(target: Path, path: Path, args: argparse.Namespace, words: list[str],
            detach: bool) -> tuple[dict[str, Any], int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    # `text`: the same command whatever the order of its options.
    text = json.dumps({key: str(value) for key, value in vars(args).items() if key != "detach"}, sort_keys=True)
    deadline = time.monotonic() + copilot.WAIT_BLOCK
    while True:
        with locks.exclusive(path.with_suffix(".lock"), poll=0.1):
            record = _read(path)
            if not _alive(record):
                again = False
                if record.get("text") == text and not record.get("delivered"):
                    now = _inputs(target, args)
                    changed = _changed(record.get("inputs"), now) if "code" in record else []
                    # Edits after the job ended start a fresh attempt. Changes during a job may come from the
                    # command itself: retry once, then report stale inputs if it happens again.
                    while_it_ran = record.get("ended") == now
                    if not changed or record.get("again") and while_it_ran:
                        _write(path, {**record, "delivered": True})
                        return _result(record, changed)
                    again = while_it_ran
                record = _start(path, text, args, words, again)
        if detach or time.monotonic() >= deadline:
            return _running(record, record["text"] == text, detach), 0
        time.sleep(POLL_SECONDS)


def _inputs(target: Path, args: argparse.Namespace) -> dict[str, str | None]:
    """The digest of each file a job reads: a result is the answer only for these."""
    from android_workflow.cli import fingerprint_paths
    from android_workflow.replay import _digest, flow_digest, flows

    files = {f"source:{name}": target / name for name in fingerprint_paths(target)}
    if args.action == "scenario":
        files[f"patch:{args.patch}"] = args.patch.expanduser()
    inputs = {name: _digest(path) if path.is_file() else None for name, path in files.items()}
    if args.action == "replay":
        inputs.update({f"flow:{flow.name}": flow_digest(flow) for flow in flows(target)})
    return inputs


def _changed(before: dict[str, str | None] | None, now: dict[str, str | None]) -> list[str]:
    before = before or {}
    return sorted(name for name in {*before, *now} if before.get(name, "") != now.get(name, ""))


def _start(path: Path, text: str, args: argparse.Namespace, words: list[str],
           again: bool = False) -> dict[str, Any]:
    record = {"text": text, "action": args.action, "phase": args.phase, "serial": args.serial,
              "inputs": _inputs(args.target.resolve(), args), "again": again, "started_at": time.time(),
              "out": str(path.with_suffix(".out")), "log": str(path.with_suffix(".log"))}
    _write(path, record)
    code = "import sys; sys.path.insert(0, sys.argv[1]); from android_workflow.device_jobs import work; work(sys.argv[2], sys.argv[3:])"
    env = {**os.environ, copilot.JOB_ENV: json.dumps(copilot._runtime_process() if copilot.active() else None)}
    with open(record["out"], "w", encoding="utf-8") as out, open(record["log"], "w", encoding="utf-8") as log:
        child = subprocess.Popen([sys.executable, "-c", code, str(Path(__file__).resolve().parents[1]), str(path),
                                  *(word for word in words if word != "--detach")],
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=log, env=env, start_new_session=True)
    deadline = time.monotonic() + START_SECONDS
    while not _read(path).get("pid"):
        if child.poll() is not None or time.monotonic() > deadline:
            raise ValueError(f"device {args.action} did not start: {_tail(record['log'])}")
        time.sleep(0.05)
    return _read(path)


def work(path_text: str, words: list[str]) -> None:
    """The process of its own: the command as the chat gave it, then its exit code in the record."""
    from android_workflow.cli import main, parse_args

    path = Path(path_text)
    record = {**_read(path), "pid": os.getpid(), "name": (locks._process(os.getpid()) or (0, None))[1]}
    _write(path, record)
    code = main(words)
    sys.stdout.flush()
    args = parse_args(words)
    _write(path, {**record, "code": code, "ended": _inputs(args.target.resolve(), args)})


def _tail(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace").strip()[-600:]
    except OSError:
        return ""


def _result(record: dict[str, Any], changed: list[str]) -> tuple[dict[str, Any], int]:
    if "code" not in record:
        raise ValueError(f"device {record['action']} stopped before it ended: {_tail(record['log'])}")
    answer = _read(Path(record["out"]))
    if not answer:
        raise ValueError(_tail(record["log"]).removeprefix("error: ") or f"device {record['action']} answered nothing")
    code = int(record["code"])
    if changed and (code == 0 or answer.get("status") == "stale_inputs"):
        return {"status": "stale_inputs", "action": record["action"], "changed_inputs": changed,
                "reason": "inputs changed during both attempts, so the result may be out of date",
                "log": answer.get("log") or record["log"],
                "next": "finish editing before running the command again. If the build writes these inputs, "
                        "move its writes to generated outputs before retrying"}, 1
    return answer, code


def _running(record: dict[str, Any], mine: bool, detach: bool) -> dict[str, Any]:
    answer = {"status": "running", "action": record["action"], "seconds": round(time.time() - record["started_at"]),
              "log": record["log"]}
    if detach:
        return {**answer, "then": "go on: it runs by itself"}
    if mine:
        return {**answer, "then": "run this same command again: it follows the one at work and answers its result"}
    return {**answer, "why": f"this run's `device {record['action']}` is still on the device",
            "then": "run this same command again: it starts when the other one ends"}


def replaying_before(agent_dir: Path) -> str | None:
    """The serial a replay of the `before` started from a Copilot chat is still running on."""
    record = _read(agent_dir / FOLDER / "device.json")
    if record.get("action") == "replay" and record.get("phase") == "before" and _alive(record):
        return str(record.get("serial"))
    return None

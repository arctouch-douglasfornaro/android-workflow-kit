"""Follow a PR we reviewed without an agent in the loop, until our review is an approval or the PR ends.

A review session follows its PR with `review wait`, but only while the model keeps calling it: a model
that ends its turn (after the post, after a question to the developer) ends that watch, and the PR's new
commits were never reviewed. `review post` therefore starts one detached follower per PR (plain Python,
no tokens) that:

- after a COMMENT or REQUEST_CHANGES: every `watch.poll` reads the PR; new commits on a head we have not
  reviewed, while no session is polling it, start a new review round (`review launch`), stopping first
  the idle Codex session launched for that PR if the developer never wrote in it;
- after an APPROVE: stops following, removes the review worktree and closes the launched session
  (`review finish --approved`): an approval ends our part, as the inbox never relaunches an approved PR;
- when the PR is merged or closed: the same cleanup, then exits.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from android_workflow.paths import cache_dir

FOLLOW_DIR = "review-follow"
DISABLE_ENVS = ("ANDROID_WORKFLOW_NO_REVIEW_FOLLOW", "ANDROID_WORKFLOW_NO_WATCH")
# A session counts as following the PR while its `review wait` polled this recently.
ACTIVE_SECONDS = 300
DEFAULT_INTERVAL = 60.0
# After an approval the session still prints its summary: the cleanup closes it this long after the post.
APPROVE_GRACE_SECONDS = 120


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _main(target: Path) -> Path:
    from android_workflow.cleanup import main_checkout

    return main_checkout(Path(target).resolve())


def state_path(main: Path, number: int) -> Path:
    return cache_dir(main) / FOLLOW_DIR / f"PR-{number}.json"


def _alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def running(main: Path, number: int) -> int | None:
    pid = _read(state_path(main, number)).get("pid")
    return pid if _alive(pid) and pid != os.getpid() else None


def disabled() -> bool:
    return any(os.environ.get(name) for name in DISABLE_ENVS)


def start(target: Path, number: int) -> dict[str, Any]:
    """Start the detached follower of PR `number` unless one already runs (idempotent)."""
    if disabled():
        return {"status": "off", "pr": number}
    main = _main(target)
    pid = running(main, number)
    if pid:
        return {"status": "running", "pr": number, "pid": pid}
    log = state_path(main, number).with_suffix(".log")
    log.parent.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).resolve().parents[3] / "bin" / "android-workflow"
    with log.open("a", encoding="utf-8") as out:
        process = subprocess.Popen([sys.executable, str(script), "review", "follow", "--target", str(main),
                                    "--pr", str(number)],
                                   stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=str(main),
                                   start_new_session=True, close_fds=True)
    state = _read(state_path(main, number))
    state.update({"pid": process.pid, "started_at": time.time(), "pr": number})
    _write(state_path(main, number), state)
    return {"status": "started", "pr": number, "pid": process.pid, "log": str(log)}


def stop(target: Path, number: int) -> dict[str, Any]:
    import signal

    main = _main(target)
    pid = running(main, number)
    if pid:
        os.kill(pid, signal.SIGTERM)
    return {"status": "stopped" if pid else "not_running", "pr": number}


def _review_state(main: Path, number: int) -> tuple[Path | None, dict[str, Any]]:
    from android_workflow.precision import review_run_dir

    folder = review_run_dir(main, number)
    return folder, (_read(folder / "review-state.json") if folder else {})


def session_polling(review_state: dict[str, Any], now: float) -> bool:
    """A session's `review wait` read the PR within ACTIVE_SECONDS: it will start the new round itself."""
    last = (review_state.get("watch") or {}).get("last_poll")
    return isinstance(last, (int, float)) and now - float(last) < ACTIVE_SECONDS


def _hand_over(main: Path, number: int) -> dict[str, Any]:
    """Stop the idle Codex session launched for this PR (never one the developer wrote in), then launch a
    new review session for the new round."""
    from android_workflow import follow, review_inbox

    pid = review_inbox.session_pid(main, number, "PR")
    stopped = False
    if pid is not None and follow.developer_wrote(pid) is False:
        review_inbox.stop_session(pid, 0)
        stopped = True
        time.sleep(2)
    launched = review_inbox.launch(main, str(number), force=True)
    return {"stopped_session": pid if stopped else None, "launch": launched.get("status"),
            "error": launched.get("error")}


def step(main: Path, number: int, now: float | None = None,
         fetch: Callable[[Path, int], dict[str, Any]] | None = None) -> dict[str, Any]:
    """One read of the PR. Returns `action`: wait | launched | finished | stop."""
    from android_workflow import review_inbox

    now = time.time() if now is None else now
    path = state_path(main, number)
    state = _read(path)
    _, review_state = _review_state(main, number)
    posted = [p for p in review_state.get("posted") or [] if isinstance(p, dict) and p.get("event")]
    last = posted[-1] if posted else {}
    pr = (fetch or _fetch)(main, number)
    if not pr:
        return {"action": "wait", "why": "GitHub did not answer"}
    if pr.get("state") in {"MERGED", "CLOSED"}:
        result = review_inbox.finish(main, number, "PR")
        return {"action": "finished", "why": f"the PR is {str(pr['state']).lower()}", "finish": result.get("status")}
    if last.get("event") == "APPROVE":
        # Our part is over, new commits after it included: the inbox never relaunches an approved PR.
        if now - float(last.get("at") or 0) < APPROVE_GRACE_SECONDS:
            return {"action": "wait", "why": "approved: the session is still finishing"}
        result = review_inbox.finish(main, number, "PR", approved=True)
        return {"action": "finished", "why": "approved", "finish": result.get("status")}
    if not last:
        return {"action": "wait", "why": "no review posted yet"}
    head = pr.get("headRefOid")
    if head == last.get("head") or head == state.get("launched_for"):
        return {"action": "wait", "why": "no new commits since our review"}
    if session_polling(review_state, now):
        return {"action": "wait", "why": "a session is following the PR"}
    handed = _hand_over(main, number)
    if handed.get("launch") in {"launched", "running"}:
        state.update({"launched_for": head, "launched_at": now})
        _write(path, state)
        return {"action": "launched", "head": head, **handed}
    return {"action": "wait", "why": "launch failed", **handed}


def _fetch(main: Path, number: int) -> dict[str, Any]:
    from android_workflow.review import fetch_pr
    from android_workflow.watch import _remote, github_env

    try:
        _, repo = _remote(main)
        return fetch_pr(github_env(main), repo, number)
    except Exception:  # noqa: BLE001 - offline, VPN, sleep: try again on the next pass
        return {}


def run(target: Path, number: int, interval: float = DEFAULT_INTERVAL,
        sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """The follower's loop: until finished, or `watch.max_hours` after it started."""
    from android_workflow.watch import over_max_hours, watch_config

    main = _main(target)
    path = state_path(main, number)
    state = _read(path)
    state.update({"pid": os.getpid(), "pr": number})
    state.setdefault("started_at", time.time())
    _write(path, state)
    config = watch_config(main)
    try:
        while True:
            result = step(main, number)
            print(json.dumps({"at": int(time.time()), **result}), flush=True)
            if result["action"] in {"finished", "stop"}:
                return result
            if over_max_hours(state["started_at"], config, time.time()):
                return {"action": "stop", "why": f"followed for {config['max_hours']} hours"}
            sleep(interval)
    finally:
        current = _read(path)
        if current.get("pid") == os.getpid():
            current.pop("pid", None)
            _write(path, current)

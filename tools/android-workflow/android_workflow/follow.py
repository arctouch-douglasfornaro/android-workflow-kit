"""Follow open PRs without an agent in the loop: the autopilot supervisor's watch.

Before this, every PR we reviewed and every PR of ours kept an agent session alive only to run `review wait`
or `pr wait` again and again: each poll was a model turn over the whole session, and a model that ended its
turn ended the watch. With the autopilot running (`autopilot.follow: supervisor`, the default) the supervisor
reads each followed PR once per pass, in plain Python, with the same code those waits use, and:

- does by itself what that code already decides without judgment: nothing while it waits, `CLI pr merge`
  when the PR is ready and `auto_merge` is on, `CLI pr sync` when it is only behind, `finish` (worktree
  removed) when it is merged or closed;
- opens a tab only for work that needs an agent: replies to our review or new commits on a PR we reviewed
  (`/android-review N`), review comments or a failing check on ours, or a sync conflict
  (`/android-workflow <ID> --watch --pr N`). That tab handles it and hands the PR back (`release`).

A PR is followed only while no session works on it: a live tab, a ticket session, or one the developer
started by hand (its run files changed after the supervisor's own last read). `autopilot.follow: tabs`
keeps the old behaviour: a watch tab per PR, looping in the agent.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import cache_dir

MARK_FILE = "autopilot-follow.json"   # in a run folder: when the supervisor (or a release) last touched it
STATE_FILE = "autopilot-follow.json"  # in the app's cache: what the supervisor did per PR
RUN_FILES = ("run-state.json", "stage-log.md", "review-state.json", "device-report.md", "log.md", "pr-watch.json")
RELAUNCH_SECONDS = 600  # a tab for the same PR is opened again at most every 10 min (a failed launch, a crash)
LAUNCHES_PER_PASS = 3   # tabs opened in one pass at most: the first pass after a long pause never floods the screen
SLACK_SECONDS = 2.0


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


# --- is the supervisor following? -------------------------------------------------------------------


def mode(main: Path) -> str:
    from android_workflow.autopilot import settings

    value = str(settings(main).get("follow") or "supervisor").lower()
    return value if value in {"supervisor", "tabs"} else "supervisor"


def active(target: Path) -> bool:
    """The autopilot runs for this app and follows PRs itself: a session hands its watch over."""
    from android_workflow.autopilot import _read as read_state, main_of, state_path, supervisor_pid

    try:
        main = main_of(target)
        # A supervisor started before follow.py existed never follows: its sessions keep their own watch.
        able = "follow" in (read_state(state_path(main)).get("capabilities") or [])
        return able and supervisor_pid(main) is not None and mode(main) == "supervisor"
    except Exception:  # noqa: BLE001 - no autopilot state: the session keeps its own watch
        return False


# --- who works on a PR ----------------------------------------------------------------------------


def _runs(checkout: Path) -> list[Path]:
    root = checkout / ".ai" / "workflow"
    if not root.is_dir():
        return []
    return [run for run in root.iterdir() if run.is_dir() and not run.name.startswith("_")]


def mark(run: Path) -> None:
    """Record that the supervisor (or a session handing over) touched this run last."""
    _write(run / MARK_FILE, {"at": round(time.time(), 3)})


def touched_since_mark(checkout: Path) -> bool:
    """A run file changed after the last mark: a session other than the supervisor works here."""
    for run in _runs(checkout):
        marked = float(_read(run / MARK_FILE).get("at") or 0)
        for name in RUN_FILES:
            path = run / name
            if path.is_file() and path.stat().st_mtime > marked + SLACK_SECONDS:
                return True
    return False


def busy(main: Path, checkout: Path, number: int, review: bool) -> str | None:
    """Why a session works on this PR (it is not the supervisor's to follow now), or None."""
    from android_workflow.cleanup import in_use

    reason = in_use(main, checkout, {"review": review, "number": number})
    if reason and reason.startswith("its run changed") and not touched_since_mark(checkout):
        return None  # only the supervisor's own reads (or a release) touched it
    return reason


# --- the state of each followed PR ----------------------------------------------------------------


def _state(main: Path) -> dict[str, Any]:
    return _read(cache_dir(main) / STATE_FILE)


def _entry(state: dict[str, Any], kind: str, number: int) -> dict[str, Any]:
    return state.setdefault("prs", {}).setdefault(f"{kind}-{number}", {})


def _may_launch(entry: dict[str, Any], now: float, budget: dict[str, int] | None = None) -> bool:
    """Open a tab for this PR now: not within RELAUNCH_SECONDS of the last one, and the pass has room."""
    if now - float(entry.get("launched_at") or 0) < RELAUNCH_SECONDS:
        return False
    if budget is not None:
        if budget["left"] <= 0:
            return False
        budget["left"] -= 1
    return True


def review_runs(main: Path) -> list[tuple[int, Path, Path]]:
    """(PR number, worktree, run) of every review run on this machine with a posted review."""
    shown = subprocess.run(["git", "-C", str(main), "worktree", "list", "--porcelain"], text=True,
                           capture_output=True, check=False).stdout
    paths = [Path(line[len("worktree "):]) for line in shown.splitlines() if line.startswith("worktree ")] or [main]
    found: dict[int, tuple[int, Path, Path]] = {}
    for path in paths:
        root = path / ".ai" / "workflow"
        if not root.is_dir():
            continue
        for run in sorted(root.glob("PR-*")):
            state = _read(run / "review-state.json")
            number = state.get("pr")
            if isinstance(number, int) and state.get("posted"):
                found[number] = (number, path, run)
    return [found[n] for n in sorted(found)]


# --- one pass -------------------------------------------------------------------------------------


def follow_review(main: Path, number: int, worktree: Path, run: Path, agent: str,
                  entry: dict[str, Any], now: float, budget: dict[str, int] | None = None) -> dict[str, Any]:
    """Read a PR we reviewed once and act: nothing, a tab for replies or new commits, or finish."""
    from android_workflow import review, review_inbox

    if entry.get("handed_over"):
        return {"action": "handed_over", "why": entry["handed_over"]}
    result = review.wait(worktree, timeout=0, stay=True)
    status = result.get("status")
    if status not in {"merged", "closed"}:
        mark(run)
    if status == "timed_out":
        return {"action": "wait", **({"offline": result["offline"]} if result.get("offline") else {})}
    if status in {"new_commits", "replies"}:
        if not _may_launch(entry, now, budget):
            return {"action": status, "launch": "later"}
        launched = review_inbox.launch(main, str(number), agent=agent)
        entry["launched_at"] = now
        return {"action": status, "launch": launched.get("status"), "error": launched.get("error")}
    if status in {"merged", "closed"}:
        finished = review_inbox.finish(main, number, "PR", hand_session=False)
        entry["finished"] = status
        return {"action": status, "finish": finished.get("status")}
    if status == "needs_user":
        entry["handed_over"] = result.get("reason") or "needs the developer"
        return {"action": "needs_user", "why": entry["handed_over"]}
    return {"action": str(status)}


def follow_own(main: Path, number: int, checkout: Path, agent: str, entry: dict[str, Any],
               now: float, budget: dict[str, int] | None = None) -> dict[str, Any]:
    """Read one of our PRs once and act: nothing, merge, sync, finish, or a tab for the PR Watcher."""
    from android_workflow import pr_inbox, review_inbox, watch
    from android_workflow.paths import run_dir

    def tab(action: str, **extra: Any) -> dict[str, Any]:
        if not _may_launch(entry, now, budget):
            return {"action": action, "launch": "later", **extra}
        launched = pr_inbox.launch(main, number, agent=agent)
        entry["launched_at"] = now
        return {"action": action, "launch": launched.get("status"), "error": launched.get("error"), **extra}

    if entry.get("handed_over"):
        return {"action": "handed_over", "why": entry["handed_over"]}
    try:
        run = run_dir(checkout)
    except FileNotFoundError:
        run = None
    if run is None or not (run / "run-state.json").is_file():
        return tab("no_run")  # a PR the workflow never ran here: its tab starts the run, then watches
    decision = watch.status(checkout, number)
    action = decision["action"]
    if action not in {"merged", "closed"}:
        mark(run)
    if action == "wait":
        return {"action": "wait"}
    if action == "merge":
        if not decision.get("auto_merge"):
            if not entry.get("ready_told"):
                entry["ready_told"] = now
                return {"action": "ready", "tell": f"PR #{number} is ready to merge (auto_merge is off)"}
            return {"action": "ready"}
        merged, _ = watch.merge(checkout, number)
        mark(run)
        return {"action": "merge", "result": merged.get("status")}
    if action == "sync" and decision.get("reason") == "behind":
        synced, _ = watch.sync(checkout)
        mark(run)
        if synced.get("status") == "conflict":
            return tab("conflict", files=synced.get("files"))
        return {"action": "sync", "result": synced.get("status")}
    if action in {"respond", "sync"}:
        return tab(action)
    if action in {"merged", "closed"}:
        from android_workflow.cli import log_stage

        try:
            log_stage(checkout, "PR Watcher", "completed", action, "cli")
        except Exception:  # noqa: BLE001 - bookkeeping: the finish still runs
            pass
        finished = review_inbox.finish(checkout, number, "WATCH", hand_session=False)
        entry["finished"] = action
        return {"action": action, "finish": finished.get("status")}
    if action == "needs_user":
        entry["handed_over"] = str(decision.get("reason") or "needs the developer")
        return {"action": "needs_user", "why": entry["handed_over"]}
    return {"action": action}


def pass_once(main: Path, agent: str, own: list[dict[str, Any]], building: set[int]) -> dict[str, Any]:
    """One supervisor pass over the PRs to follow. `own`: our open PRs (`number`, `checkout`);
    `building`: PRs whose ticket session still runs (it watches its own PR until it hands it over)."""
    from android_workflow.watch import GitHubUnreachable

    now = time.time()
    state = _state(main)
    report: dict[str, Any] = {"reviews": {}, "own": {}}
    budget = {"left": LAUNCHES_PER_PASS}
    for number, worktree, run in review_runs(main):
        entry = _entry(state, "PR", number)
        if entry.get("finished"):
            continue
        why = busy(main, worktree, number, review=True)
        if why:
            report["reviews"][number] = {"action": "session", "why": why}
            continue
        try:
            report["reviews"][number] = follow_review(main, number, worktree, run, agent, entry, now, budget)
        except GitHubUnreachable as error:
            report["reviews"][number] = {"action": "offline", "why": str(error)[:200]}
        except Exception as error:  # noqa: BLE001 - one PR never stops the others
            report["reviews"][number] = {"action": "error", "error": f"{type(error).__name__}: {str(error)[:300]}"}
    for item in own:
        number, checkout = int(item["number"]), item.get("checkout")
        entry = _entry(state, "WATCH", number)
        if number in building:
            report["own"][number] = {"action": "session", "why": "its ticket session runs"}
            continue
        if checkout is None:
            if _may_launch(entry, now, budget):
                from android_workflow import pr_inbox

                launched = pr_inbox.launch(main, number, agent=agent)
                entry["launched_at"] = now
                report["own"][number] = {"action": "no_checkout", "launch": launched.get("status")}
            continue
        checkout = Path(checkout)
        why = busy(main, checkout, number, review=False)
        if why:
            report["own"][number] = {"action": "session", "why": why}
            continue
        try:
            report["own"][number] = follow_own(main, number, checkout, agent, entry, now, budget)
        except GitHubUnreachable as error:
            report["own"][number] = {"action": "offline", "why": str(error)[:200]}
        except Exception as error:  # noqa: BLE001
            report["own"][number] = {"action": "error", "error": f"{type(error).__name__}: {str(error)[:300]}"}
    state["last_pass"] = now
    _write(cache_dir(main) / STATE_FILE, state)
    return report


# --- a session hands its PR over ------------------------------------------------------------------


def _launched_pid(homes: list[Path]) -> int | None:
    """The tab session running this command, when the autopilot or a listener launched it (its PID file)."""
    from android_workflow.review_inbox import _ancestors, launch_dir

    mine = _ancestors()
    for home in homes:
        folder = launch_dir(home)
        if not folder.is_dir():
            continue
        for path in folder.glob("*.pid"):
            try:
                pid = int(path.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                continue
            if pid in mine:
                return pid
    return None


def release(target: Path, number: int | None, kind: str) -> dict[str, Any]:
    """`CLI review release` / `CLI pr release`: this session stops following the PR and the supervisor
    takes it over. A tab the autopilot or a listener launched closes; a session the developer started
    stays open with the turn ended. Without the autopilot following PRs nothing changes."""
    from android_workflow.autopilot import main_of
    from android_workflow.review_inbox import inbox_config, stop_session

    target = target.resolve()
    if not active(target):
        return {"status": "kept", "why": "the autopilot is not following PRs on this machine",
                "next": "keep watching in this session (the same wait command again)"}
    main = main_of(target)
    for run in _runs(target):
        mark(run)
    label = f"PR #{number}" if number else "this PR"
    pid = _launched_pid([main, target])
    if pid is None:
        return {"status": "released", "session": {"stopped": False},
                "tell": f"The autopilot follows {label} from now on; this session stays open for you.",
                "next": "end the turn with the tell line; run nothing else"}
    delay = float(inbox_config(main)["close_delay"])
    stop_session(pid, delay)
    return {"status": "released", "session": {"stopped": True, "pid": pid, "in_seconds": delay},
            "tell": f"The autopilot follows {label} from now on; this tab closes in {int(delay)} s.",
            "next": "end with the tell line in one short message; run nothing else"}

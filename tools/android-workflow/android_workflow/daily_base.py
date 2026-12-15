"""One base commit per repository per day: every ticket of the day starts from it and shares its base APK.

Each worktree used to start from the base branch's tip of the moment it was made, so five tickets in
one day had five base commits, five cold base builds for their `before` captures, and Gradle caches
that matched nothing in the other checkouts. Now the first new branch of the day pins the tip of the
base branch (`state_home()/base/<repo>/daily.json`), and every later new branch of that day starts from
the pin: one base APK (`base.cached`) serves them all.

The pin moves forward, never back, when a ticket needs what was merged after it:

* at branch creation, when a commit merged after the pin names the ticket (its first part landed today);
* after the Planner (`catch_up`, once per run, before any code): when a file `plan.md` names changed on
  the base branch since the pin, the branch fast-forwards to the tip (no commit of the run exists yet),
  the pin moves to it and the base build of the new commit starts;
* on request, `CLI base refresh` (the Implementer: a symbol the code needs exists on the base branch
  but not in this checkout).

`execution.daily_base: false` (or `ANDROID_WORKFLOW_DAILY_BASE=0`) turns it off: branches start from the
tip as before.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

PIN_NAME = "daily.json"
ENV = "ANDROID_WORKFLOW_DAILY_BASE"
CHECK_FILE = "base-check.json"
SOURCE_PATH = re.compile(r"[\w.\-/]+\.(?:kt|kts|java|xml|gradle|json|toml|pro|aidl|proto)\b")


def _git(cwd: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", "-C", str(cwd), *args], text=True, capture_output=True, check=False,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "timed out")


def _rev(cwd: Path, ref: str) -> str | None:
    found = _git(cwd, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
    return found.stdout.strip() or None if found.returncode == 0 else None


def _ancestor(cwd: Path, older: str, newer: str) -> bool:
    return _git(cwd, "merge-base", "--is-ancestor", older, newer).returncode == 0


def enabled(target: Path) -> bool:
    value = os.environ.get(ENV, "").strip().lower()
    if value:
        return value not in {"0", "false", "no", "off"}
    try:
        from android_workflow.cli import durable_overrides

        configured = (durable_overrides(target).get("execution") or {}).get("daily_base", True)
    except Exception:  # noqa: BLE001 - no kit config readable: the default
        configured = True
    return str(configured).strip().lower() not in {"0", "false", "no", "off"}


def _pin_path(target: Path) -> Path | None:
    from android_workflow.base import home, repository

    repo = repository(target)
    return home(repo["id"]) / PIN_NAME if repo else None


def read_pin(target: Path) -> dict[str, Any]:
    path = _pin_path(target)
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_pin(target: Path, record: dict[str, Any]) -> None:
    path = _pin_path(target)
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _today() -> str:
    return datetime.date.today().isoformat()


def start_point(target: Path, ref: str, ticket: str | None = None, today: str | None = None) -> dict[str, Any]:
    """`{sha, ref, reason, moved}`: where a new branch of `ticket` starts, given the base branch `ref`
    (`origin/main`, already fetched). Today's pin when it is still on `ref` and nothing merged after it
    names the ticket; else the tip of `ref`, which becomes today's pin. Off: the tip, pin untouched."""
    from android_workflow.locks import exclusive

    tip = _rev(target, ref)
    if not tip:
        return {"sha": None, "ref": ref, "reason": f"{ref} does not resolve", "moved": False}
    if not enabled(target):
        return {"sha": tip, "ref": ref, "reason": "execution.daily_base is off: the tip", "moved": False}
    path = _pin_path(target)
    if not path:
        return {"sha": tip, "ref": ref, "reason": "not a git repository", "moved": False}
    day = today or _today()
    with exclusive(path.with_name("daily.lock"), poll=0.1):
        pin = read_pin(target)
        sha = pin.get("sha")
        if pin.get("date") == day and pin.get("ref") == ref and sha and _ancestor(target, sha, tip):
            named = _named_after(target, sha, tip, ticket)
            if not named:
                return {"sha": sha, "ref": ref, "reason": f"today's base ({str(sha)[:10]}, pinned {pin.get('reason')})",
                        "moved": False}
            reason = f"{named} merged after today's base names {ticket}"
        elif pin.get("date") == day and pin.get("ref") == ref and sha:
            reason = f"{ref} no longer contains today's base"
        else:
            reason = "first new branch of the day"
        _write_pin(target, {"date": day, "ref": ref, "sha": tip, "pinned_at": time.time(), "reason": reason,
                            "history": [*(pin.get("history") or [])[-9:], *([{"sha": sha, "date": pin.get("date")}]
                                                                           if sha and sha != tip else [])]})
    return {"sha": tip, "ref": ref, "reason": reason, "moved": bool(sha and sha != tip)}


def _named_after(target: Path, pin: str, tip: str, ticket: str | None) -> str | None:
    """The first commit between the pin and the tip whose message names `ticket`, as `<sha10> "<subject>"`."""
    if not ticket or pin == tip:
        return None
    found = _git(target, "log", "--format=%H%x09%s", "-i", f"--grep={re.escape(ticket)}", f"{pin}..{tip}")
    line = next((item for item in found.stdout.splitlines() if item.strip()), "") if found.returncode == 0 else ""
    if not line:
        return None
    commit, _, subject = line.partition("\t")
    return f'{commit[:10]} "{subject[:80]}"'


def move_to(target: Path, sha: str, reason: str) -> bool:
    """Today's pin moves forward to `sha` (never back, never to a commit off its branch)."""
    from android_workflow.locks import exclusive

    path = _pin_path(target)
    if not path or not enabled(target):
        return False
    with exclusive(path.with_name("daily.lock"), poll=0.1):
        pin = read_pin(target)
        old = pin.get("sha")
        if pin.get("date") != _today() or not old or old == sha or not _ancestor(target, old, sha):
            return False
        _write_pin(target, {**pin, "sha": sha, "pinned_at": time.time(), "reason": reason,
                            "history": [*(pin.get("history") or [])[-9:], {"sha": old, "date": pin.get("date")}]})
    return True


def _upstream(target: Path) -> str | None:
    """The base branch this checkout's change goes to: the PR's base, else origin's default branch."""
    from android_workflow.cli import pr_base_ref

    ref = pr_base_ref(target)
    if ref:
        return ref
    head = _git(target, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
    if head:
        return head
    return next((f"origin/{name}" for name in ("main", "master", "develop") if _rev(target, f"origin/{name}")), None)


def planned_paths(plan: str) -> list[str]:
    """Source paths a plan names (`features/x/src/.../Foo.kt`, `Foo.kt`), in order, once each."""
    return list(dict.fromkeys(match.group(0).strip("./") for match in SOURCE_PATH.finditer(plan)))


def _overlap(planned: list[str], changed: list[str]) -> list[str]:
    """Changed files a planned path names: the same path, or the same file under a longer path."""
    hits = []
    for path in changed:
        for named in planned:
            if path == named or path.endswith("/" + named) or ("/" in named and named.endswith("/" + path)):
                hits.append(path)
                break
    return hits


def refresh(target: Path, reason: str, fetch: bool = True) -> dict[str, Any]:
    """`CLI base refresh`: fast-forward this checkout to the tip of its base branch (only when the run has
    no commit of its own: the Implementer never commits, so normally it has none), move today's pin there
    and start the base build of the new commit. Uncommitted edits stay; git refuses when the tip changes
    a file they touch, and the answer names the files."""
    ref = _upstream(target)
    if not ref:
        return {"status": "skipped", "reason": "no base branch to follow"}
    if fetch:
        remote, _, branch = ref.partition("/")
        _git(target, "fetch", remote, branch, timeout=300)
    tip, head = _rev(target, ref), _rev(target, "HEAD")
    if not tip or not head:
        return {"status": "skipped", "reason": f"{ref} or HEAD does not resolve"}
    if _ancestor(target, tip, head):
        return {"status": "current", "ref": ref, "sha": head, "reason": f"this checkout already has {ref}"}
    if not _ancestor(target, head, tip):
        return {"status": "refused", "ref": ref,
                "reason": "the branch has commits of its own: merge the base branch with `CLI pr sync` instead"}
    moved = _git(target, "merge", "--ff-only", "--quiet", tip, timeout=300)
    if moved.returncode != 0:
        files = re.findall(r"^\s+(\S+)$", moved.stderr, flags=re.MULTILINE)
        return {"status": "refused", "ref": ref, "files": files,
                "reason": "git refused the fast-forward: " + (moved.stderr.strip().splitlines() or ["?"])[-1][:300]}
    pinned = move_to(target, tip, reason)
    result: dict[str, Any] = {"status": "moved", "ref": ref, "from": head, "sha": tip, "reason": reason,
                              "pin_moved": pinned}
    try:
        from android_workflow.cli import append_stage_log
        from android_workflow.paths import run_dir

        append_stage_log(run_dir(target), "T3", "base", "cli",
                         f"base moved {head[:10]} → {tip[:10]} ({ref}): {reason}")
        from android_workflow.prebuild import current_status, start_prebuild

        if current_status(target).get("status") != "running":
            result["prebuild"] = start_prebuild(target).get("status")
    except (OSError, ValueError):
        pass
    return result


def catch_up(target: Path, agent_dir: Path, record: bool = True) -> dict[str, Any] | None:
    """Once per run, after the Planner and before any code: when a file `plan.md` names changed on the
    base branch since this checkout's base, `refresh` (the plan would be written against stale code and
    the `before` would show a screen that is no longer on the base branch). Kept in RUN/base-check.json."""
    check = agent_dir / CHECK_FILE
    if not record or check.is_file() or not enabled(target):
        return None
    result: dict[str, Any] = {"at": time.time(), "status": "skipped"}
    try:
        plan = (agent_dir / "plan.md").read_text(encoding="utf-8")
    except OSError:
        plan = ""
    planned = planned_paths(plan)
    ref = _upstream(target) if planned else None
    if ref:
        remote, _, branch = ref.partition("/")
        _git(target, "fetch", remote, branch, timeout=300)
        head = _rev(target, "HEAD")
        changed = _git(target, "diff", "--name-only", f"HEAD...{ref}").stdout.split() if head else []
        hits = _overlap(planned, changed)
        result = {**result, "ref": ref, "planned": len(planned), "changed_since_base": len(changed), "overlap": hits[:20]}
        if hits:
            shown = ", ".join(hits[:3]) + (f" and {len(hits) - 3} more" if len(hits) > 3 else "")
            result.update(refresh(target, f"the plan touches {shown}, changed on {ref} since today's base", fetch=False))
    check.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result

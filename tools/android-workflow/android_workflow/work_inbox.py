"""Ticket launcher of the autopilot: one `/android-workflow <ID> "<title>" --worktree` session per ticket.

`CLI work launch --ticket ID --title "…"` opens a new terminal tab in the app's main checkout running the
ordinary workflow with `--worktree`, so the run makes its own worktree and the main checkout stays as it is.
The launcher is the one `review launch` uses (`review_inbox.write_script`): it records its PID in
`_cache/work-launch/WORK-<ID>.pid` and `exec`s the agent (Claude Code or Codex, `review_inbox.resolve_agent`).

A ticket is **in progress** while its launched session is alive and its run has no PR yet. Once the run opens
its PR (`pr-watch.json` names it) the ticket stops counting, even though the same session keeps watching the
PR: the autopilot's `max_in_progress` limits tickets being built, never PRs waiting for review. A session the
developer closed before the PR also stops counting; that ticket is never launched again by itself.

A ticket is launched once: never when it already has a run in any checkout of the app, a local branch named
after it, or an earlier launch (`_cache/work-inbox.json`). The developer starts it again by hand.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import cache_dir, workflow_root

STATE_FILE = "work-inbox.json"
KIND = "WORK"
KEY_RE = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")
DONE_STATUSES = frozenset({"completed", "moved", "cancelled"})
# A launched tab that has not started its run after this long is doing something else (the developer took
# it over, or it is stuck before `start`): it stops holding one of the autopilot's ticket slots.
STARTING_GRACE_SECONDS = 30 * 60


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def state_path(main: Path) -> Path:
    return cache_dir(main) / STATE_FILE


def valid_key(key: Any) -> str | None:
    text = str(key or "").strip().upper()
    return text if KEY_RE.match(text) else None


def clean_title(title: Any) -> str:
    """One line, no quotes that could close the prompt's own, at most 120 characters."""
    return " ".join(str(title or "").replace('"', "'").replace("`", "'").split())[:120]


def checkouts(main: Path) -> list[Path]:
    from android_workflow.cleanup import worktrees

    found = [main.resolve()]
    try:
        found += [Path(tree["path"]) for tree in worktrees(main) if tree.get("path")]
    except (OSError, subprocess.SubprocessError):
        pass
    return found


def ticket_runs(main: Path) -> dict[str, dict[str, Any]]:
    """Every workflow run in the app's checkouts: ticket → status, checkout, PR number (when it has one)."""
    runs: dict[str, dict[str, Any]] = {}
    for checkout in checkouts(main):
        root = workflow_root(checkout)
        if not root.is_dir():
            continue
        for folder in root.iterdir():
            state_file = folder / "run-state.json"
            if folder.name.startswith("_") or not state_file.is_file():
                continue
            state = _read(state_file)
            if state.get("status") == "moved":
                continue
            pr = (_read(folder / "pr-watch.json").get("pr") or {}).get("number")
            entry = {"status": state.get("status"), "checkout": str(checkout), "pr": pr,
                     "updated_at": state.get("updated_at")}
            known = runs.get(folder.name)
            if not known or (entry.get("updated_at") or 0) >= (known.get("updated_at") or 0):
                runs[folder.name] = entry
    return runs


def has_branch(main: Path, key: str) -> bool:
    """A local branch named after the ticket (`<user>/<KEY>-<slug>`, `<KEY>-…`, `<KEY>`)."""
    listed = subprocess.run(["git", "-C", str(main), "for-each-ref", "--format=%(refname:short)", "refs/heads"],
                            text=True, capture_output=True, check=False).stdout.split()
    pattern = re.compile(rf"(^|/){re.escape(key)}($|[-_/])", re.I)
    return any(pattern.search(name) for name in listed)


def session_alive(main: Path, key: str) -> bool:
    from android_workflow.review_inbox import session_alive as alive

    return alive(main, key, KIND)  # type: ignore[arg-type]


def in_progress(main: Path, runs: dict[str, dict[str, Any]] | None = None,
                now: float | None = None) -> list[dict[str, Any]]:
    """Launched tickets still being built: a live session, a run started (or launched in the last
    STARTING_GRACE_SECONDS) and no PR yet."""
    runs = ticket_runs(main) if runs is None else runs
    now = time.time() if now is None else now
    found = []
    for key, entry in sorted((_read(state_path(main)).get("tickets") or {}).items()):
        if not session_alive(main, key):
            continue
        run = runs.get(key) or {}
        if run.get("pr") or run.get("status") in DONE_STATUSES:
            continue
        if not run and now - float(entry.get("launched_at") or 0) > STARTING_GRACE_SECONDS:
            continue
        found.append({"ticket": key, "title": entry.get("title"), "status": run.get("status") or "starting",
                      "checkout": run.get("checkout"), "agent": entry.get("agent")})
    return found


def refusal(main: Path, key: str, runs: dict[str, dict[str, Any]] | None = None) -> str | None:
    """Why this ticket must not be launched by itself, or None."""
    if session_alive(main, key):
        return "its session is still running"
    runs = ticket_runs(main) if runs is None else runs
    if key in runs:
        return f"it already has a run ({runs[key].get('status') or 'unknown'}) in {runs[key].get('checkout')}"
    if (_read(state_path(main)).get("tickets") or {}).get(key, {}).get("launched_at"):
        return "it was launched before; start it again by hand"
    if has_branch(main, key):
        return "a local branch is named after it"
    return None


def launch(target: Path, ticket: str, title: str, agent: str | None = None, dry_run: bool = False,
           runs: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Open `/android-workflow <ID> "<title>" --worktree` in a new tab of the app's main checkout."""
    from android_workflow import review_inbox

    main = review_inbox.script_home(target.resolve())
    key = valid_key(ticket)
    if not key:
        raise ValueError(f"{ticket!r} is not a ticket key (ABC-123)")
    name = clean_title(title)
    if not name:
        raise ValueError("launch needs the ticket's --title")
    why = refusal(main, key, runs)
    if why:
        return {"status": "refused", "ticket": key, "why": why}
    config = review_inbox.inbox_config(main, agent)
    prompt = review_inbox.agent_prompt(config, "work", ticket=key, title=f'"{name}"')
    script = review_inbox.write_script(main, key, config, kind=KIND, name=f"workflow {key}", prompt=prompt)
    command = review_inbox.open_command(script, config)
    if dry_run:
        return {"status": "dry_run", "ticket": key, "agent": config["agent"], "script": str(script),
                "command": command, "prompt": prompt}
    opened = subprocess.run(command, text=True, capture_output=True, check=False, timeout=60)
    if opened.returncode != 0:
        return {"status": "failed", "ticket": key, "script": str(script),
                "error": (opened.stderr or opened.stdout).strip()[-400:]}
    path = state_path(main)
    state = _read(path)
    entry = state.setdefault("tickets", {}).setdefault(key, {})
    entry.update({"title": name, "agent": config["agent"], "launched_at": time.time(),
                  "launches": int(entry.get("launches") or 0) + 1})
    _write(path, state)
    return {"status": "launched", "ticket": key, "agent": config["agent"], "script": str(script),
            "tell": f"{key}: /android-workflow started in a new tab ({config['agent']}, session \"work {key}\")"}

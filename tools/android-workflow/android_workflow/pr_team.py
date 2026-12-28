"""The project's team on its PRs: reviewers and assignees added once a PR is ready for review.

`pr.reviewers` (GitHub logins or `org/team`), `pr.assignees` (default `@me` when reviewers are set) and
`pr.reviewers_count` (0: all of them; N: N picked at random, the same N for the same PR) live in the
project's `.ai/android-workflow.json`, or its main checkout's when a worktree has none. Never on a draft;
never the author; nobody added twice; a `gh` failure is a warning, never a failed delivery.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Callable

DEFAULT_PR = {"reviewers": [], "assignees": None, "reviewers_count": 0}


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _names(value: Any) -> list[str]:
    items = value if isinstance(value, list) else str(value or "").split(",")
    names: list[str] = []
    for item in items:
        name = str(item or "").strip().lstrip("@") if str(item or "").strip() != "@me" else "@me"
        if name and name.lower() not in {n.lower() for n in names}:
            names.append(name)
    return names


def team_config(target: Path) -> dict[str, Any]:
    """`pr` of TARGET's config, else of its main checkout's (a worktree created bare has none)."""
    path = target / ".ai" / "android-workflow.json"
    section = _read(path).get("pr") if path.is_file() else None
    if not isinstance(section, dict):
        from android_workflow.options import home

        section = _read(home(target) / ".ai" / "android-workflow.json").get("pr")
    section = section if isinstance(section, dict) else {}
    reviewers = _names(section.get("reviewers"))
    assignees = _names(section["assignees"]) if section.get("assignees") is not None else (["@me"] if reviewers else [])
    try:
        count = max(0, int(section.get("reviewers_count") or 0))
    except (TypeError, ValueError):
        count = 0
    return {"reviewers": reviewers, "assignees": assignees, "reviewers_count": count}


def configured(target: Path) -> bool:
    config = team_config(target)
    return bool(config["reviewers"] or config["assignees"])


def plan(config: dict[str, Any], pr: dict[str, Any], viewer: str) -> dict[str, list[str]]:
    """Who to add to PR (`gh pr view --json number,author,isDraft,assignees,reviewRequests,latestReviews`)."""
    if pr.get("isDraft"):
        return {"reviewers": [], "assignees": []}
    author = str((pr.get("author") or {}).get("login") or "").lower()
    me = viewer.lower()
    asked = {str(r.get("login") or r.get("slug") or r.get("name") or "").lower()
             for r in pr.get("reviewRequests") or [] if isinstance(r, dict)}
    asked |= {str((r.get("author") or {}).get("login") or "").lower() for r in pr.get("latestReviews") or []}
    has = {str(a.get("login") or "").lower() for a in pr.get("assignees") or [] if isinstance(a, dict)}

    def candidate(name: str) -> bool:
        login = me if name == "@me" else name.lower()
        return bool(login) and login != author and login.split("/")[-1] not in asked and login not in asked

    pool = [name for name in config["reviewers"] if candidate(name)]
    count = config["reviewers_count"]
    already = sum(1 for name in config["reviewers"] if name.lower() in asked or name.lower().split("/")[-1] in asked)
    if count:
        pool = random.Random(int(pr.get("number") or 0)).sample(pool, min(len(pool), max(0, count - already)))
    assignees = [name for name in config["assignees"] if (me if name == "@me" else name.lower()) not in has]
    return {"reviewers": pool, "assignees": assignees}


def apply(target: Path, ref: str | int, gh: Callable[[list[str]], Any] | None = None) -> dict[str, Any] | None:
    """Add the team to PR `ref` (number or branch) when it is ready. None when the project has no team."""
    config = team_config(target)
    if not (config["reviewers"] or config["assignees"]):
        return None
    if gh is None:
        from android_workflow import hosts
        from android_workflow.watch import _gh, _remote, github_env

        env = None
        try:
            env = hosts.host_env(_remote(target)[0])  # `gh api user` below never asks another host
            env = github_env(target)
        except ValueError:
            pass
        gh = lambda args: _gh(args, env=env, cwd=target)  # noqa: E731
    try:
        viewed = gh(["pr", "view", str(ref), "--json",
                     "number,author,isDraft,state,assignees,reviewRequests,latestReviews"])
        if viewed.returncode != 0:
            return {"status": "warning", "warning": "could not read the PR: " + (viewed.stderr or "")[-300:]}
        pr = json.loads(viewed.stdout or "{}")
        if pr.get("state") not in {None, "OPEN"}:
            return {"status": "skipped", "reason": "the PR is not open"}
        if pr.get("isDraft"):
            return {"status": "skipped", "reason": "draft: the team is added once it is ready"}
        who = gh(["api", "user", "--jq", ".login"])
        viewer = (who.stdout or "").strip() if who.returncode == 0 else ""
        todo = plan(config, pr, viewer)
        if not todo["reviewers"] and not todo["assignees"]:
            return {"status": "unchanged"}
        args = ["pr", "edit", str(pr.get("number") or ref)]
        if todo["reviewers"]:
            args += ["--add-reviewer", ",".join(todo["reviewers"])]
        if todo["assignees"]:
            args += ["--add-assignee", ",".join(todo["assignees"])]
        edited = gh(args)
    except (ValueError, OSError) as error:
        return {"status": "warning", "warning": str(error)[-300:]}
    if edited.returncode != 0:
        return {"status": "warning", **todo, "warning": "gh pr edit failed: " + (edited.stderr or edited.stdout or "")[-300:]}
    return {"status": "added", **todo}

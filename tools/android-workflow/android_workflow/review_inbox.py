"""Android Review inbox: listen for PRs that ask for the developer's review and start one review per PR.

`/android-review` with no PR runs a listener: `CLI review inbox --wait` polls GitHub for open PRs in
this app's repository that request a review from the developer (directly, and optionally through a
team) or are assigned to them. Each new PR gets its own agent session in a new terminal tab
(`CLI review launch --pr N`), running the ordinary `/android-review N`, so the review itself is the
unchanged workflow: a fully checked APPROVE or COMMENT posts by itself, anything else waits for the developer's OK.

State lives in `TARGET/.ai/workflow/_cache/review-inbox.json`; each launched session writes its PID to
`_cache/review-launch/PR-<n>.pid` (the launcher script `exec`s the agent), so the listener knows
whether a PR still has a live session and never starts a second one on the same worktree.
The PR Watcher of `/android-workflow` (`CLI pr launch`) uses the same launcher with `WATCH-<n>`.

`CLI review finish` / `CLI pr finish` end a PR whose story is over (merged or closed): they remove its
worktree (`CLI cleanup --pr N --force`) and stop the session the launcher started for it. The PID is
the agent's own process (the launcher `exec`s it), whichever agent `review.inbox.agent` names, so
nothing needs to know which agent runs. A session started by hand has no PID file: `finish` stops it only
when its working folder is the PR's checkout or the app's main checkout (`agent_session`).

Starting a review builds the PR's code on this machine, so only PRs from this repository (never a
fork) by authors with a trusted association (owner, member, collaborator) are launched; anything
else is reported once and left for the developer to start by hand.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import cache_dir

STATE_FILE = "review-inbox.json"
LAUNCH_DIR = "review-launch"

DEFAULT_INBOX = {
    "team_requests": False,          # also PRs that ask a team the developer is in
    "assigned": True,                # also PRs assigned to the developer
    "drafts": False,                 # draft PRs wait until they are ready for review
    "author_associations": ["OWNER", "MEMBER", "COLLABORATOR"],
    "skip_authors": ["dependabot", "renovate", "github-actions"],
    "max_parallel": 5,               # sessions still reviewing (a session that only watches does not count)
    "terminal": "auto",              # auto | terminal | iterm | app | command
    "command": None,                 # terminal "command": a shell command with {script}, e.g. "open -a MyTerm {script}"
    "board_tasks": True,              # false: use PR-free session names and tell agents to leave the board alone
    "agent": None,                   # claude | codex: the agent the tab runs; unset: the agent running this command
    "agent_command": None,           # overrides the agent's command, e.g. "claude -n {name} {prompt}"; a string
                                     # naming another known agent is ignored, a {"claude": …, "codex": …} map is per agent
    "close_delay": 30,               # finish: seconds a session that ends itself keeps for its last message
    "auto_post": True,               # a session this inbox launched may post a clean APPROVE/COMMENT by
                                     # itself (review.auto_post must allow it too); false: it always asks
    "post_mode": None,               # full | default | manual for the sessions this inbox launched;
                                     # unset: review.post_mode (manual when auto_post above is false)
}

# Each agent's command and how it is asked to run a skill. {name} and {prompt} are shell-quoted.
AGENTS: dict[str, dict[str, str]] = {
    "claude": {"command": "claude -n {name} {prompt}",
               "review": "/android-review {pr} --target {target}",
               "watch": "/android-workflow {ticket} --watch --pr {pr}",
               "watch_new": "/android-workflow {ticket} {title} --watch --pr {pr}"},
    "codex": {"command": "codex {prompt}",
              "review": "Use the android-review skill: /android-review {pr} --target {target}",
              "watch": "Use the android-workflow skill: /android-workflow {ticket} --watch --pr {pr}",
              "watch_new": "Use the android-workflow skill: /android-workflow {ticket} {title} --watch --pr {pr}"},
}
AGENTS["claude"]["work"] = "/android-workflow {ticket} {title} --worktree"
AGENTS["codex"]["work"] = "Use the android-workflow skill: /android-workflow {ticket} {title} --worktree"

# Variables an agent session sets for itself. A tab or a headless child started from one session must not
# inherit them: Codex started from Claude Code would read CLAUDECODE and take itself for Claude.
SESSION_VARS = ("CLAUDECODE", "CLAUDE_PID", "AI_AGENT")
SESSION_PREFIXES = ("CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION", "CLAUDE_CODE_CHILD", "CLAUDE_CODE_MESSAGING",
                    "CLAUDE_CODE_EXECPATH", "CLAUDE_CODE_STARTER", "CLAUDE_CODE_SSE_PORT")


def session_var(name: str) -> bool:
    if name in SESSION_VARS or name.startswith(SESSION_PREFIXES):
        return True
    return name.startswith("CODEX_") and name != "CODEX_HOME"


def child_env(agent: str, base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment of a session this CLI starts for `agent`: the caller's, minus the caller's own session
    markers, with ANDROID_WORKFLOW_HOST naming the agent so the child (and what it launches) knows its host."""
    env = {key: value for key, value in (os.environ if base is None else base).items() if not session_var(key)}
    env["ANDROID_WORKFLOW_HOST"] = agent
    return env


def forced_host() -> str | None:
    value = os.environ.get("ANDROID_WORKFLOW_HOST", "").strip().lower()
    return value if value in AGENTS else None


def detected_host() -> str | None:
    """The agent running this command (Claude Code, Codex), when it is one the launcher can start."""
    from android_workflow.cli import agent_host

    host = agent_host()
    return host if host in AGENTS else None


def resolve_agent(explicit: str | None, configured: Any) -> str:
    """Who a launched session runs: the explicit choice (`--agent`, the autopilot's host), else the host a
    launched tab was told it is (ANDROID_WORKFLOW_HOST), else `review.inbox.agent`, else the agent running
    this command, else Claude. A tab started from Codex therefore launches Codex sessions too."""
    for value in (explicit, forced_host(), configured, detected_host(), "claude"):
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return "claude"


def command_template(config: dict[str, Any]) -> str:
    """`agent_command` when it fits the chosen agent, else that agent's own command. A string that starts
    with another known agent (`claude -n …` while the agent is codex) is the other agent's command."""
    agent = config.get("agent") or "claude"
    custom = config.get("agent_command")
    if isinstance(custom, dict):
        custom = custom.get(agent)
    if isinstance(custom, str) and custom.strip():
        first = Path(shlex.split(custom)[0]).name if shlex.split(custom) else ""
        if first not in AGENTS or first == agent:
            return custom
    return AGENTS[agent]["command"] if agent in AGENTS else str(custom or "")

SEARCH_QUERY = """
query($q: String!, $me: String!) {
  search(query: $q, type: ISSUE, first: 50) {
    nodes { ... on PullRequest {
      number title url isDraft isCrossRepository authorAssociation headRefOid updatedAt
      author { __typename login }
      reviews(last: 30, author: $me) { nodes { state body submittedAt author { login } commit { oid } } }
      timelineItems(last: 20, itemTypes: [REVIEW_REQUESTED_EVENT]) { nodes { ... on ReviewRequestedEvent {
        createdAt requestedReviewer { __typename ... on User { login } }
      } } }
    } }
  }
}
"""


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


def _inbox_overrides(path: Path) -> dict[str, Any]:
    review = _read(path).get("review")
    overrides = review.get("inbox") if isinstance(review, dict) else None
    return overrides if isinstance(overrides, dict) else {}


def inbox_settings(target: Path) -> dict[str, Any]:
    """Read the checkout's inbox settings and honor the main checkout's board opt-out."""
    path = target / ".ai" / "android-workflow.json"
    main_path = script_home(target) / ".ai" / "android-workflow.json"
    if not path.is_file():
        path = main_path
    overrides = _inbox_overrides(path)
    config = {**DEFAULT_INBOX, **{key: value for key, value in overrides.items() if key in DEFAULT_INBOX}}
    if path != main_path and _inbox_overrides(main_path).get("board_tasks") is False:
        config["board_tasks"] = False
    return config


def inbox_config(target: Path, agent: str | None = None) -> dict[str, Any]:
    """Resolve the inbox settings, with an explicit `agent` taking precedence over other sources."""
    config = inbox_settings(target)
    try:
        config["max_parallel"] = max(1, int(config["max_parallel"]))
    except (TypeError, ValueError):
        config["max_parallel"] = DEFAULT_INBOX["max_parallel"]
    config["author_associations"] = [str(a).upper() for a in config.get("author_associations") or []]
    config["skip_authors"] = [str(a).lower() for a in config.get("skip_authors") or []]
    config["agent"] = resolve_agent(agent, config.get("agent"))
    if config["agent"] not in AGENTS and not isinstance(config.get("agent_command"), str):
        raise ValueError(f"review.inbox.agent {config['agent']!r} is not one of {', '.join(AGENTS)}: "
                         "set review.inbox.agent_command for another agent")
    try:
        config["close_delay"] = max(0.0, float(config["close_delay"]))
    except (TypeError, ValueError):
        config["close_delay"] = DEFAULT_INBOX["close_delay"]
    return config


def agent_prompt(config: dict[str, Any], kind: str, **values: Any) -> str:
    """The first prompt of a launched session: `review` or `watch`, in the words its agent understands."""
    return AGENTS.get(config.get("agent") or "claude", AGENTS["claude"])[kind].format(**values)


def queries(repo: str, config: dict[str, Any]) -> list[tuple[str, str]]:
    """(reason, search) pairs: who asked for this review."""
    scope = f"is:pr is:open archived:false repo:{repo} -author:@me"
    found = [("review_requested", f"{scope} user-review-requested:@me")]
    if config["team_requests"]:
        found.append(("team_review_requested", f"{scope} review-requested:@me"))
    if config["assigned"]:
        found.append(("assigned", f"{scope} assignee:@me"))
    # GitHub drops our review request once we post: a PR we asked changes on comes back here when it gets
    # new commits (`due`); one we approved is reported once and never relaunched.
    found.append(("reviewed", f"{scope} reviewed-by:@me"))
    return found


def search(env: dict[str, str], repo: str, config: dict[str, Any]) -> dict[int, dict[str, Any]]:
    from android_workflow.watch import _graphql

    prs: dict[int, dict[str, Any]] = {}
    viewer = viewer_login(env)
    for reason, query in queries(repo, config):
        data = _graphql(env, SEARCH_QUERY, q=query, me=viewer)
        for node in ((data.get("search") or {}).get("nodes")) or []:
            if not node or not node.get("number"):
                continue
            node = {**node}
            node.update(since_our_review(node, viewer))
            entry = prs.setdefault(int(node["number"]), {**node, "reasons": []})
            if reason not in entry["reasons"]:
                entry["reasons"].append(reason)
    return prs


_VIEWERS: dict[str, str] = {}


def viewer_login(env: dict[str, str]) -> str:
    """The login the inbox searches as (read once per account)."""
    from android_workflow.watch import _graphql

    key = json.dumps(env, sort_keys=True)
    if key not in _VIEWERS:
        _VIEWERS[key] = str((_graphql(env, "query { viewer { login } }").get("viewer") or {}).get("login") or "")
    return _VIEWERS[key]


def since_our_review(node: dict[str, Any], viewer: str) -> dict[str, Any]:
    """Our latest review round of this PR (`our_review`: state, commit, at; None when we never reviewed it)
    and when our review was last requested (`requested_at`), read from the search node. Both drive `due`.

    A round is an approval, a change request, a dismissal or a COMMENT review with a body: a reply in a
    thread is also a COMMENTED review, empty, and is not a round. `state` is APPROVED while our latest
    approval or change request is an approval (a later COMMENT round does not take it back)."""
    # `reviews` filtered by author, not `latestReviews`: GitHub leaves out of `latestReviews` a reviewer
    # whose review is requested again, the very case this reads.
    mine = [r for r in ((node.pop("reviews", None) or {}).get("nodes") or [])
            if r and (r.get("author") or {}).get("login") == viewer and r.get("state") != "PENDING"]
    rounds = [r for r in mine if r.get("state") != "COMMENTED" or str(r.get("body") or "").strip()]
    last = max(rounds, key=lambda r: str(r.get("submittedAt") or ""), default=None)
    verdicts = [r for r in rounds if r.get("state") in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}]
    verdict = max(verdicts, key=lambda r: str(r.get("submittedAt") or ""), default=None)
    asked = [str(e.get("createdAt")) for e in ((node.pop("timelineItems", None) or {}).get("nodes") or [])
             if e and e.get("createdAt") and (e.get("requestedReviewer") or {}).get("login") == viewer]
    state = "APPROVED" if verdict and verdict.get("state") == "APPROVED" else (last or {}).get("state")
    return {"our_review": {"state": state, "commit": (last.get("commit") or {}).get("oid"),
                           "at": last.get("submittedAt")} if last else None,
            "requested_at": max(asked, default=None)}


def due(pr: dict[str, Any]) -> tuple[str | None, str | None]:
    """Whether a PR we already reviewed needs a new round, from GitHub alone (the inbox need not have been
    polling when our review went out or when it was asked again): (why, key) or (None, None).
    `approved`: our latest review approves it, nothing to do. `new_commits`: the head moved past the commit
    we reviewed. `rerequested`: our review was asked again after we posted it. The key names the round, so
    one round launches once."""
    mine = pr.get("our_review")
    if not mine:
        return None, None
    head, asked = pr.get("headRefOid"), pr.get("requested_at")
    key = f"{head}|{asked or ''}"
    if mine.get("state") == "APPROVED":
        return "approved", key
    if head and mine.get("commit") and head != mine["commit"]:
        return "new_commits", key
    if asked and mine.get("at") and str(asked) > str(mine["at"]):
        return "rerequested", key
    return None, None


def skip_reason(pr: dict[str, Any], config: dict[str, Any]) -> str | None:
    """Why this PR is not started automatically, or None. The developer can still `/android-review N`."""
    author = pr.get("author") or {}
    login = str(author.get("login") or "")
    if pr.get("isDraft") and not config["drafts"]:
        return "draft"
    if author.get("__typename") == "Bot" or login.lower().removesuffix("[bot]") in config["skip_authors"]:
        return f"author {login or 'unknown'} is skipped"
    if pr.get("isCrossRepository"):
        return "opened from a fork: its code is not built automatically"
    association = str(pr.get("authorAssociation") or "NONE").upper()
    if association not in config["author_associations"]:
        return f"author association {association}: not trusted to build automatically"
    return None


# --- live sessions -------------------------------------------------------------------------------


def launch_dir(target: Path) -> Path:
    return cache_dir(target) / LAUNCH_DIR


def script_home(target: Path) -> Path:
    """The app's main checkout of `target` (a worktree's too), or `target` when git cannot say."""
    from android_workflow.cleanup import main_checkout

    try:
        return main_checkout(target)
    except (ValueError, OSError, subprocess.SubprocessError):
        return target


def pid_file(target: Path, number: int, kind: str = "PR") -> Path:
    return launch_dir(target) / f"{kind}-{number}.pid"


def _started_at(pid: int) -> float | None:
    """When this process started (epoch seconds), or None when it no longer runs."""
    shown = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], text=True, capture_output=True, check=False,
                           env={**os.environ, "LC_ALL": "C", "LANG": "C"}).stdout.strip()
    if not shown:
        return None
    try:
        return time.mktime(time.strptime(" ".join(shown.split()), "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return 0.0  # running, start time unreadable: alive, but never old enough to be stopped


def session_pid(target: Path, number: int, kind: str = "PR") -> int | None:
    """The PID of the session launched for this PR while it still runs, or None.

    The launcher writes its PID and then `exec`s the agent, so the process is older than its PID file.
    A process that started after the file was written reused a dead session's PID: not ours."""
    path = pid_file(target, number, kind)
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
        written = path.stat().st_mtime
    except (OSError, ValueError):
        return None
    if pid <= 1:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    started = _started_at(pid)
    if started is None or started > written + 2:  # lstart has 1 s resolution
        return None
    return pid


def session_alive(target: Path, number: int, kind: str = "PR") -> bool:
    """The session launched for this PR still runs (its PID is alive and is still that launcher)."""
    return session_pid(target, number, kind) is not None


def _session_polling(target: Path, number: int) -> bool:
    """The review session of this PR read it with `review wait` in the last few minutes."""
    try:
        from android_workflow import review_follow

        _, state = review_follow._review_state(script_home(target), number)
        return review_follow.session_polling(state, time.time())
    except Exception:  # noqa: BLE001 - unknown: leave the session alone
        return True


def _stale_session(target: Path, number: int) -> bool:
    """A new round is due for this PR and the live session of an earlier round no longer follows it."""
    entry = (_read(cache_dir(target) / STATE_FILE).get("prs") or {}).get(str(number)) or {}
    due_key = entry.get("due")
    return bool(due_key) and entry.get("launched_for") != due_key and not _session_polling(target, number)


def _stop_idle(target: Path, number: int) -> int | None:
    """Stop the idle session launched for this PR, only when it is Codex and the developer never wrote in it;
    any other stays open (a second tab is better than losing what they typed)."""
    from android_workflow import follow

    pid = session_pid(target, number)
    if pid is not None and follow.developer_wrote(pid) is False:
        stop_session(pid, 0)
        time.sleep(2)
        return pid
    return None


def session_watching(target: Path, number: int) -> bool:
    """The review of this PR was posted and the session only follows the PR now (frees a parallel slot)."""
    from android_workflow.review import STATE_FILE as REVIEW_STATE, _status_run_dir

    run = _status_run_dir(target, number)
    return bool(run and (_read(run / REVIEW_STATE).get("watch") or {}).get("started_at"))


# --- the inbox -----------------------------------------------------------------------------------


def scan(target: Path, prs: dict[int, dict[str, Any]], config: dict[str, Any],
         now: float | None = None) -> dict[str, Any]:
    """Compare what GitHub lists now with the inbox state; return what to launch, queue, skip, or leave.

    A PR is launched the first time it is listed. Once we reviewed it, a new round is launched (no session
    of it alive) when GitHub shows something new since our latest review: commits past the reviewed one,
    or our review requested again after it (`due`); never while our latest review approves it. Without
    that data (an older search), only a PR seen leaving the list and coming back is launched again."""
    now = time.time() if now is None else now
    path = cache_dir(target) / STATE_FILE
    state = _read(path)
    known: dict[str, dict[str, Any]] = state.setdefault("prs", {})
    want: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    running: list[int] = []
    reviewing = 0
    for number in sorted(prs):
        pr = prs[number]
        entry = known.setdefault(str(number), {"first_seen": now})
        was_present = entry.get("present")
        entry.update({"present": True, "title": pr.get("title"), "url": pr.get("url"),
                      "author": (pr.get("author") or {}).get("login"), "reasons": pr.get("reasons") or [],
                      "head": pr.get("headRefOid")})
        reason = skip_reason(pr, config)
        if reason:
            if entry.get("skipped") != reason:
                skipped.append({"pr": number, "title": pr.get("title"), "url": pr.get("url"), "why": reason})
            entry["skipped"] = reason
            continue
        entry.pop("skipped", None)
        if session_alive(target, number):
            why, key = due(pr)
            if why in {"new_commits", "rerequested"} and entry.get("launched_for") != key \
                    and not _session_polling(target, number):
                # The session of the last round stopped following the PR: a new round replaces it.
                entry["due"] = key
                want.append({"pr": number, "why": why, "title": pr.get("title"), "url": pr.get("url"),
                             "reasons": pr.get("reasons") or [], "replace": True})
                continue
            running.append(number)
            reviewing += 0 if session_watching(target, number) else 1
            continue
        why, key = due(pr)
        if why == "approved":
            if entry.get("approved_for") != key:  # reported once per head and request
                entry["approved_for"] = key
                mine = pr.get("our_review") or {}
                skipped.append({"pr": number, "title": pr.get("title"), "url": pr.get("url"),
                                "why": f"already approved by us on {str(mine.get('commit') or '?')[:7]}: no new "
                                       f"review (/android-review {number} starts one)"})
            continue
        if why:
            entry["due"] = key
            if entry.get("launched_for") != key:  # set by launch: a queued or failed launch is retried
                want.append({"pr": number, "why": why, "title": pr.get("title"), "url": pr.get("url"),
                             "reasons": pr.get("reasons") or []})
            continue
        if not entry.get("launched_at"):
            want.append({"pr": number, "why": "new", "title": pr.get("title"), "url": pr.get("url"),
                         "reasons": pr.get("reasons") or []})
        elif was_present is False or entry.get("relaunch"):
            entry["relaunch"] = True  # kept until a session starts, so a queued or failed launch is retried
            want.append({"pr": number, "why": "rerequested", "title": pr.get("title"), "url": pr.get("url"),
                         "reasons": pr.get("reasons") or []})
    for number, entry in known.items():
        if int(number) not in prs and entry.get("present"):
            entry["present"] = False
            entry["left_at"] = now
    slots = max(0, config["max_parallel"] - reviewing)
    launch, queued = want[:slots], want[slots:]
    state["last_poll"] = now
    _write(path, state)
    return {"launch": launch, "queued": queued, "skipped": skipped, "running": running}


def inbox(target: Path, wait: bool = False, timeout: float = 540, interval: float = 60) -> dict[str, Any]:
    """One look (or, with `wait`, poll until there is a PR to launch or a new one to report)."""
    from android_workflow.watch import _remote, github_env, poll

    target = target.resolve()
    _, repo = _remote(target)
    config = inbox_config(target)
    board_tasks = config["board_tasks"] is not False
    resolved: dict[str, dict[str, str]] = {}

    def step() -> tuple[bool, dict[str, Any], str]:
        if "env" not in resolved:
            resolved["env"] = github_env(target)  # retried by the poll while GitHub is unreachable
        found = scan(target, search(resolved["env"], repo, config), config)
        news = bool(found["launch"] or found["skipped"])
        return news, found, json.dumps([found["running"], [q["pr"] for q in found["queued"]]])

    if wait:
        result, timed_out = poll(step, timeout, interval)
    else:
        _, result, _ = step()
        timed_out = False
    if result.get("status") == "offline":
        return {"status": "offline", "repo": repo, "board_tasks": board_tasks,
                "error": (result.get("waiting_for") or [""])[0],
                "next": "GitHub is unreachable (network, not a login problem): CLI review inbox --wait again"}
    commands = [f"CLI review launch --target {target} --pr {item['pr']}" for item in result["launch"]]
    status = "new" if result["launch"] else "skipped" if result["skipped"] else "timed_out" if timed_out else "idle"
    if commands:
        nxt = "run each launch command, tell the developer one line per PR, then CLI review inbox --wait again"
    elif result["skipped"]:
        nxt = ("tell the developer which PRs were not started and why (/android-review N starts one by hand), "
               "then CLI review inbox --wait again")
    else:
        nxt = "CLI review inbox --wait again"
    return {"status": status, "repo": repo, "board_tasks": board_tasks, **result, "commands": commands, "next": nxt}


# --- launching one session -----------------------------------------------------------------------


def _shell() -> str:
    shell = os.environ.get("SHELL") or ""
    return shell if shell and Path(shell).is_file() else "/bin/zsh" if Path("/bin/zsh").is_file() else "/bin/bash"


def pr_session_name(kind: str, number: int | str, config: dict[str, Any]) -> str:
    return kind if config.get("board_tasks") is False else f"{kind} PR-{number}"


def agent_command(target: Path, number: int | str, config: dict[str, Any], name: str | None = None,
                  prompt: str | None = None, *, kind: str = "PR") -> str:
    template = command_template(config)
    name = name or pr_session_name("review", number, config)
    prompt = prompt or agent_prompt(config, "review", pr=number, target=target)
    if kind in {"PR", "WATCH"} and config.get("board_tasks") is False:
        prompt += " Use an ordinary session. Do not create or update task board entries for this project."
    if config.get("agent") == "codex" and "{name}" not in template:
        # Codex has no name flag and titles its session from the first words of the prompt: they carry the
        # name, so its tab reads "workflow ABC-1: …" as Claude's `-n` does.
        prompt = f"{name}: {prompt}"
    return template.format(
        name=shlex.quote(name),
        prompt=shlex.quote(prompt),
        pr=number, target=shlex.quote(str(target)),
    )


def _env_lines(target: Path) -> list[str]:
    """PATH and JAVA_HOME as this CLI resolved them: a login shell or a terminal app never reads `.zshrc`."""
    from android_workflow import toolenv

    env = {"PATH": os.environ.get("PATH", ""), **({"JAVA_HOME": os.environ["JAVA_HOME"]} if "JAVA_HOME" in os.environ else {})}
    toolenv.prepare(target, env)
    return [f"export {key}={shlex.quote(value)}" for key, value in env.items() if value]


def _host_lines(config: dict[str, Any]) -> list[str]:
    """The tab tells its agent which host it is and drops the launching session's markers (a terminal
    `command` such as `open` may pass the caller's environment on)."""
    stale = sorted(key for key in os.environ if session_var(key))
    agent = str(config.get("agent") or "claude")
    return ([f"unset {' '.join(stale)}"] if stale else []) + [f"export ANDROID_WORKFLOW_HOST={shlex.quote(agent)}"]


def write_script(target: Path, number: int | str, config: dict[str, Any], kind: str = "PR", name: str | None = None,
                 prompt: str | None = None) -> Path:
    """The launcher: records its PID (kept by `exec`) and replaces itself with the agent session.

    The script lives in the app's main checkout even when the session runs in a worktree: a terminal app may
    file the tab under the project of the script's folder, and a worktree would be another project."""
    script = launch_dir(script_home(target)) / f"{kind}-{number}.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    # A new worktree has no cache folder yet: without it `echo $$ >` fails and the session is never tracked.
    pid_file(target, number, kind).parent.mkdir(parents=True, exist_ok=True)
    script.write_text(
        "\n".join([
            f"#!{_shell()}",
            f"# android-workflow: {name or 'review'} session for {kind} {number} ({config.get('agent') or 'claude'})",
            f"cd {shlex.quote(str(target))} || exit 1",
            *_env_lines(target),
            *_host_lines(config),
            f"echo $$ > {shlex.quote(str(pid_file(target, number, kind)))}",
            f"exec {agent_command(target, number, config, name, prompt, kind=kind)}",
            "",
        ]),
        encoding="utf-8",
    )
    script.chmod(0o700)
    return script


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _bundle_path(shown: str) -> str:
    """The `.app` path in `lsappinfo info -only bundlepath`: `"LSBundlePath"="/x.app"` on older macOS, or a
    multi-line block with `bundle path="/x.app"` among other `key=value` lines on newer ones."""
    found = re.search(r'"([^"]+\.app)"', shown)
    return found.group(1) if found else ""


def host_app() -> str | None:
    """The bundle id of the macOS app this command runs in, when that app opens shell scripts as tabs (it
    declares a document type with role Shell), so a new session opens beside this one; else None."""
    bundle = os.environ.get("__CFBundleIdentifier") or ""
    if not bundle or bundle in {"com.apple.Terminal", "com.googlecode.iterm2"}:
        return None
    try:
        shown = subprocess.run(["lsappinfo", "info", "-only", "bundlepath", "-app", bundle], text=True,
                               capture_output=True, check=False, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    path = _bundle_path(shown)
    try:
        import plistlib
        with open(Path(path) / "Contents" / "Info.plist", "rb") as handle:
            types = plistlib.load(handle).get("CFBundleDocumentTypes") or []
    except (OSError, ValueError):
        return None
    shell = any(str(item.get("CFBundleTypeRole")) == "Shell" for item in types if isinstance(item, dict))
    return bundle if shell else None


def terminal_kind(config: dict[str, Any]) -> str:
    kind = str(config.get("terminal") or "auto").lower()
    if kind != "auto":
        return kind
    if config.get("command"):
        return "command"
    if sys.platform != "darwin":
        raise ValueError("no terminal to open on this OS: set review.inbox.command (a shell command with {script})")
    if os.environ.get("TERM_PROGRAM") == "iTerm.app":
        return "iterm"
    return "app" if host_app() else "terminal"


def open_command(script: Path, config: dict[str, Any]) -> list[str]:
    run = f"{_shell()} -l {shlex.quote(str(script))}"
    kind = terminal_kind(config)
    if kind == "terminal":
        return ["osascript", "-e", f'tell application "Terminal" to do script {_applescript_string(run)}']
    if kind == "iterm":
        command = _applescript_string(run)
        return ["osascript",
                "-e", 'tell application "iTerm"',
                "-e", "if (count of windows) = 0 then",
                "-e", f"create window with default profile command {command}",
                "-e", "else",
                "-e", f"tell current window to create tab with default profile command {command}",
                "-e", "end if",
                "-e", "end tell"]
    if kind == "app":
        return ["open", "-g", "-b", str(host_app()), str(script)]
    if kind == "command":
        template = str(config.get("command") or "")
        if "{script}" not in template:
            raise ValueError("review.inbox.command must contain {script}")
        return [_shell(), "-lc", template.format(script=shlex.quote(str(script)))]
    raise ValueError(f"unknown review.inbox.terminal: {kind!r} (auto, terminal, iterm, app or command)")


def launch(target: Path, pr_ref: str, dry_run: bool = False, agent: str | None = None,
           force: bool = False) -> dict[str, Any]:
    """Start `/android-review N` in its own session in a new terminal tab, unless one already runs
    (`force`: the one still open handed the PR over, follow.py)."""
    from android_workflow.review import parse_pr

    target = target.resolve()
    number = parse_pr(pr_ref)
    if session_alive(target, number) and not force:
        if not _stale_session(target, number):
            return {"status": "running", "pr": number, "next": "nothing: that session already reviews this PR"}
        _stop_idle(target, number)
        force = True
    config = inbox_config(target, agent)
    script = write_script(target, number, config)
    command = open_command(script, config)
    if dry_run:
        return {"status": "dry_run", "pr": number, "agent": config["agent"], "script": str(script), "command": command}
    opened = subprocess.run(command, text=True, capture_output=True, check=False, timeout=60)
    if opened.returncode != 0:
        return {"status": "failed", "pr": number, "script": str(script),
                "error": (opened.stderr or opened.stdout).strip()[-400:],
                "next": f"tell the developer; they can run {_shell()} -l {script} in a terminal"}
    path = cache_dir(target) / STATE_FILE
    state = _read(path)
    entry = state.setdefault("prs", {}).setdefault(str(number), {"first_seen": time.time()})
    entry.update({"launched_at": time.time(), "launched_head": entry.get("head"), "launched_for": entry.get("due"),
                  "launches": int(entry.get("launches") or 0) + 1, "present": True})
    entry.pop("relaunch", None)
    _write(path, state)
    return {"status": "launched", "pr": number, "agent": config["agent"], "terminal": terminal_kind(config),
            "script": str(script),
            "tell": f"PR #{number}: review started in a new tab (session \"{pr_session_name('review', number, config)}\"); "
                    "it stops at the draft for your OK"}


def launch_watch(target: Path, dry_run: bool = False, agent: str | None = None) -> dict[str, Any]:
    """Keep the PR Watcher of this run alive past the current session: a new terminal tab runs
    `/android-workflow <ID> --watch --pr N` in this checkout, unless one already watches it."""
    from android_workflow.paths import current_ticket_id, run_dir

    target = target.resolve()
    ticket = current_ticket_id(target)
    if not ticket:
        raise ValueError("no workflow run in this checkout: nothing to watch")
    watch = _read(run_dir(target) / "pr-watch.json")
    number = (watch.get("pr") or {}).get("number")
    if not number:
        raise ValueError("this run has no PR yet: `CLI pr status` first")
    if watch.get("ended"):
        return {"status": "ended", "pr": number, "next": f"nothing: the PR is {watch['ended']}"}
    return open_watch(target, int(number), ticket, dry_run=dry_run, agent=agent)


def open_watch(target: Path, number: int, ticket: str, title: str | None = None,
               dry_run: bool = False, agent: str | None = None) -> dict[str, Any]:
    """A new terminal tab running the PR Watcher of PR `number` in checkout `target`. `title` (a PR with no
    run in that checkout yet) goes into the prompt, so the session can `CLI start` it."""
    from android_workflow.paths import development_run_id, run_dir

    if session_alive(target, number, "WATCH"):
        return {"status": "running", "pr": number, "next": "nothing: a session already watches this PR"}
    config = inbox_config(target, agent)
    if title:
        clean = " ".join(str(title).replace('"', "'").split())[:120]
        prompt = agent_prompt(config, "watch_new", ticket=ticket, pr=number, title=f'"{clean}"')
    else:
        prompt = agent_prompt(config, "watch", ticket=ticket, pr=number)
    run = run_dir(target, ticket)
    if config.get("agent") == "codex" and (ident := development_run_id(run)):
        prompt += f"\nRUN={run}\nAW_RUN_ID={ident}\nAW_STAGE=PR Watcher"
    name = pr_session_name("watch", number, config)
    script = write_script(target, number, config, kind="WATCH", name=name, prompt=prompt)
    command = open_command(script, config)
    if dry_run:
        return {"status": "dry_run", "pr": number, "agent": config["agent"], "script": str(script), "command": command,
                "prompt": prompt}
    opened = subprocess.run(command, text=True, capture_output=True, check=False, timeout=60)
    if opened.returncode != 0:
        return {"status": "failed", "pr": number, "script": str(script),
                "error": (opened.stderr or opened.stdout).strip()[-400:],
                "next": f"tell the developer; they can run {_shell()} -l {script} in a terminal"}
    return {"status": "launched", "pr": number, "agent": config["agent"], "script": str(script),
            "tell": f"PR #{number}: the PR Watcher keeps running in its own tab (session \"{name}\")"}


def inbox_once(target: Path) -> dict[str, Any]:
    """One look with every PR it finds launched now. The listener keeps going afterwards: one pass never
    ends it, so a review requested later is still picked up."""
    found = inbox(target, wait=False)
    launched = []
    for item in found.get("launch") or []:
        result = launch(target, str(item["pr"]))
        launched.append({"pr": item["pr"], "status": result.get("status"), "tell": result.get("tell"),
                         **({"error": result["error"]} if result.get("error") else {})})
    skipped = [{"pr": item.get("pr"), "why": item.get("why")} for item in found.get("skipped") or []]
    lines = [entry["tell"] or f"PR #{entry['pr']}: {entry['status']}" for entry in launched]
    lines += [f"PR #{entry['pr']} not started: {entry['why']}" for entry in skipped]
    return {"status": found.get("status"), "launched": launched, "skipped": skipped,
            "queued": [item.get("pr") for item in found.get("queued") or []],
            "summary": lines or ["no PR asks for your review right now"],
            "next": f"tell the developer the `summary` lines, then keep listening: CLI review inbox --target {target} "
                    "--wait (background, --timeout 3300) and wait again after every result. Never end the listener "
                    "after one pass"}


# --- ending a PR that is over ---------------------------------------------------------------------

def _chain() -> list[int]:
    """This process and its parents, nearest first: the agent session that runs this command is one of them."""
    chain, pid = [], os.getpid()
    while pid > 1 and pid not in chain:
        chain.append(pid)
        shown = subprocess.run(["ps", "-p", str(pid), "-o", "ppid="], text=True, capture_output=True,
                               check=False).stdout.strip()
        pid = int(shown) if shown.isdigit() else 0
    return chain


def _ancestors() -> set[int]:
    return set(_chain())


AGENT_NAMES = frozenset({"claude", "codex"})


def _comm(pid: int) -> str:
    return subprocess.run(["ps", "-p", str(pid), "-o", "comm="], text=True, capture_output=True, check=False).stdout.strip()


def _cwd(pid: int) -> Path | None:
    shown = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], text=True, capture_output=True,
                           check=False).stdout
    for line in shown.splitlines():
        if line.startswith("n/"):
            return Path(line[1:])
    return None


def agent_session(homes: list[Path]) -> int | None:
    """The agent session (Claude Code, Codex) running this command, started by hand in one of `homes`
    (the PR's checkout or the app's main checkout), or None: a session elsewhere (another repo, a
    terminal cleaning up) is never stopped."""
    for pid in _chain()[1:]:
        if Path(_comm(pid)).name not in AGENT_NAMES:
            continue
        cwd = _cwd(pid)
        if cwd and any(cwd == home or home in cwd.parents for home in homes):
            return pid
        return None
    return None


def stop_session(pid: int, delay: float) -> None:
    """SIGTERM the session after `delay` seconds, from a process outside this one's group, so the
    command returns first and a session that ends itself still shows its last message."""
    subprocess.Popen(["/bin/sh", "-c", f"sleep {int(delay)}; kill -TERM {int(pid)} 2>/dev/null"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def pr_state(target: Path, number: int) -> str | None:
    """MERGED, CLOSED or OPEN, or None when GitHub cannot be asked."""
    from android_workflow.watch import _gh, github_env

    shown = _gh(["pr", "view", str(number), "--json", "state"], env=github_env(target), cwd=target)
    try:
        return json.loads(shown.stdout).get("state") if shown.returncode == 0 else None
    except ValueError:
        return None


def _measure(main: Path, target: Path, number: int, kind: str) -> dict[str, Any] | None:
    """Review precision of the finished PR, before the cleanup removes its run (`precision.py`)."""
    try:
        from android_workflow import precision
        from android_workflow.paths import run_dir

        if kind == "PR":
            return precision.measure_safe(main, precision.review_run_dir(main, number), "pr", number)
        return precision.measure_safe(target, run_dir(target), "workflow", number)
    except Exception:  # noqa: BLE001 - bookkeeping only
        return None


def finish(target: Path, number: int, kind: str = "PR", hand_session: bool = True,
           approved: bool = False) -> dict[str, Any]:
    """The PR is merged or closed (or, `approved`, our review of it is an approval): remove its worktree
    and stop the session launched for it.

    `kind` PR: a review session (`target` is the app's main checkout or the review worktree; its PID
    lives in the main checkout). `kind` WATCH: the PR Watcher of `/android-workflow` (`target` is the
    run's worktree, where its PID lives). An open PR keeps both; a session started by hand has no PID
    file and is found by its working folder (`hand_session`)."""
    from android_workflow.cleanup import cleanup, main_checkout, worktrees

    target = target.resolve()
    main = main_checkout(target)
    home = main if kind == "PR" else target
    state = "APPROVED" if approved and kind == "PR" else pr_state(main, number)
    if state not in {"MERGED", "CLOSED", "APPROVED"}:
        return {"status": "open" if state == "OPEN" else "unknown", "pr": number, "state": state,
                "next": "nothing removed: the PR is still open, keep following it" if state == "OPEN"
                else "GitHub did not answer: nothing removed, try again later"}
    pid = session_pid(home, number, kind)  # read before the cleanup deletes the PID file with the worktree
    launched = pid is not None
    if pid is None and hand_session:  # a session started by hand for this PR ends like a launched one
        pid = agent_session([target, main])
    config = inbox_config(main)
    measured = _measure(main, target, number, kind)
    if approved:  # the PR stays open: its follower ends with this cleanup
        from android_workflow import review_follow

        if review_follow.running(main, number):
            review_follow.stop(main, number)
    if kind == "WATCH":  # the run may live in the main checkout, which the cleanup keeps: record it here
        from android_workflow.retro import auto_capture

        auto_capture(target, outcome=state.lower(), workflow="development")
    # An approval leaves the PR open: its worktree goes too (its run is archived in the main checkout).
    checkout = next((item["path"] for item in worktrees(main) if target.is_relative_to(item["path"])), None) \
        if kind == "WATCH" else None
    removed = cleanup(main, scope="all", pr=number, force=True) if state == "APPROVED" else \
        cleanup(main, pr=number, force=True)
    if kind == "WATCH" and (removed["kept"] or removed["failed"] or (checkout and checkout.exists())):
        problem = next(iter(removed["kept"] or removed["failed"]), {})
        reason = problem.get("reason") or problem.get("error") or "the checkout still exists after cleanup"
        return {"status": "cleanup_pending", "pr": number, "state": state.lower(), "reason": reason,
                "kept": removed["kept"], "failed": removed["failed"],
                "next": "retry pr finish after the cleanup issue is resolved"}
    for name in (f"{kind}-{number}.sh", f"{kind}-{number}.pid"):
        (launch_dir(home) / name).unlink(missing_ok=True)
    (launch_dir(main) / f"{kind}-{number}.sh").unlink(missing_ok=True)  # write_script keeps it in the main checkout
    result: dict[str, Any] = {"status": "finished", "pr": number, "state": state.lower(),
                              **({"precision": measured} if measured else {}),
                              "removed": [item["path"] for item in removed["removed"]],
                              "kept": removed["kept"], "failed": removed["failed"]}
    summary = f"PR #{number} is {state.lower()}"
    if result["removed"]:
        summary += ": its worktree is removed"
    if pid is None:
        result["session"] = {"stopped": False, "why": "no launched session runs for this PR"}
        result["tell"] = summary
        return result
    itself = pid in _ancestors()
    delay = config["close_delay"] if itself else 0
    stop_session(pid, delay)
    result["session"] = {"stopped": True, "pid": pid, "itself": itself, "launched": launched, "in_seconds": delay}
    result["tell"] = (summary + ". "
                      + (f"this session closes in {int(delay)} s" if itself else "its session in the other tab is closed"))
    if itself:
        result["next"] = "end with the Done summary now, in one short message: this session stops in " \
                         f"{int(delay)} s; run no other command"
    return result

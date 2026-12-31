"""PR Watcher: after the PR opens, follow it until it is merged.

Everything mechanical lives here, with no agent in the loop: read the PR (comments, review threads,
reviews, checks, reviewers, mergeability) in one GraphQL call, decide the next action, post replies,
re-run a flaky check, bring the base branch in, and merge. An agent only reads what people wrote and
decides what to do about it (`aw-pr-watcher`).

The next action is one of:
- `respond`: new comments or failing checks to handle (written in full to `RUN/pr-inbox.json`);
- `sync`: the base moved on (`behind`) or the branch conflicts with it;
- `merge`: every check this PR needs passed and the PR is approved (GitHub's review decision, with
  no change request open); a reviewer still requested does not hold an approved PR back unless
  `watch.wait_for_requested_reviewers` is set;
- `wait`: checks still run or reviewers have not answered yet (`waiting_for` says which);
- `needs_user`: more fix rounds than `watch.max_rounds` (no limit by default); `merged` / `closed`: the PR is over.

Threads are answered, never resolved: the reviewer resolves them. Merging respects the repository's own
rules (branch protection, required checks) and never bypasses them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from android_workflow import hosts
from android_workflow.paths import cache_dir, run_dir

WATCH_FILE = "pr-watch.json"
INBOX_FILE = "pr-inbox.json"
CI_LOG_DIR = "pr-ci"
DEFAULT_WATCH = {
    "auto_merge": True,
    # `require_review` (the default) waits for an approval before merging. Turned off, a PR nobody was asked
    # to review merges once it has been open this long, so a reviewer added right after it opened is not raced.
    "unreviewed_merge_after_minutes": 30,
    "require_review": True,
    # An approved PR merges although another requested reviewer has not answered yet; true waits for them all.
    "wait_for_requested_reviewers": False,
    # A check that is not required and still pending stops blocking this long after the last push.
    "optional_check_grace_minutes": 30,
    "merge_method": None,  # squash | merge | rebase; default: the first the repository allows, in that order
    # 0 (the default) never hands the PR over: the watch follows it until it is merged or closed.
    "max_rounds": 0,
    "max_hours": 0,
    "bots": [],  # bots whose top-level comments count as feedback (their inline threads always do)
    # false: an answer is held (`pr reply` answers `held`) until the developer OKs it with `--approved`;
    # for repositories that do not want replies posted by an agent. Fixes are still pushed.
    "post_replies": True,
}
FAILED_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "CANCELLED"}
PASSED_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
MERGEABLE_STATES = {"CLEAN", "UNSTABLE", "HAS_HOOKS"}
LOG_TAIL_LINES = 150
# A failed check whose log shows the runner or the network failing, not the code: re-run it once.
INFRA_PATTERNS = re.compile(
    r"runner has received a shutdown signal|lost communication with the server|no space left on device"
    r"|ETIMEDOUT|ECONNRESET|connection reset by peer|could not resolve host|temporary failure in name resolution"
    r"|\b50[234] (?:bad gateway|service unavailable|gateway time-?out)|read timed out|connect timed out"
    r"|gradle (?:build )?daemon disappeared unexpectedly|could not (?:get|head|download) '?https?://"
    r"|api rate limit exceeded|the operation was canceled|the job was not acquired by runner",
    re.I,
)
INFRA_CONCLUSIONS = {"TIMED_OUT", "STARTUP_FAILURE"}  # never CANCELLED: a person may have cancelled it
# A compiler, lint or test line that names a file: only these lines can blame this PR's code.
ERROR_LINE = re.compile(r"\s*(?:e:|w:|error:|\S+:\d+:\s*(?:error|warning)|.*\bFAILED\b)", re.I)
SOURCE_SUFFIXES = (".kt", ".kts", ".java", ".xml")

QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  viewer { login }
  repository(owner: $owner, name: $repo) {
    squashMergeAllowed mergeCommitAllowed rebaseMergeAllowed defaultBranchRef { name }
    pullRequest(number: $number) {
      id number url title state isDraft mergeable mergeStateStatus reviewDecision createdAt
      headRefName headRefOid baseRefName author { login }
      reviewRequests(first: 50) { nodes { requestedReviewer {
        __typename ... on User { login } ... on Team { slug } ... on Bot { login } } } }
      latestOpinionatedReviews(first: 50) { nodes { author { __typename login } state submittedAt } }
      reviews(last: 50) { nodes { id author { __typename login } state body submittedAt url } }
      reviewThreads(first: 100) { nodes { id isResolved isOutdated path line
        comments(last: 30) { nodes { id author { __typename login } body createdAt url } } } }
      comments(last: 100) { nodes { id author { __typename login } body createdAt url } }
      commits(last: 1) { nodes { commit { oid committedDate statusCheckRollup { state contexts(first: 100) { nodes {
        __typename
        ... on CheckRun { name status conclusion detailsUrl completedAt isRequired(pullRequestNumber: $number) }
        ... on StatusContext { context state targetUrl isRequired(pullRequestNumber: $number) } } } } } } }
    }
  }
}
"""


# --- GitHub access -------------------------------------------------------------------------------


def _remote(target: Path) -> tuple[str, str]:
    """(host, "owner/name") of `origin`."""
    # The configured URL, before `url.<x>.insteadOf` rewrites: an alias such as `git@github-work:owner/repo`
    # (or a local mirror) is still the GitHub repository the PR lives in.
    url = subprocess.run(
        ["git", "-C", str(target), "config", "--get", "remote.origin.url"], text=True, capture_output=True, check=False,
    ).stdout.strip() or subprocess.run(
        ["git", "-C", str(target), "remote", "get-url", "origin"], text=True, capture_output=True, check=False,
    ).stdout.strip()
    parsed, host = hosts.parse(url), hosts.web_host(url)
    if not parsed or not host:
        raise ValueError(f"cannot read the repository from the `origin` remote ({url or 'none'})")
    found = hosts.forge(host)
    if found["kind"] != "github":
        raise ValueError("the PR Watcher supports GitHub only: "
                         + (found["evidence"] if found["kind"] == "other" else str(hosts.missing(host))))
    return host, parsed[1]


def _gh(args: list[str], env: dict[str, str] | None = None, stdin: str | None = None, timeout: int = 120,
        cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    from android_workflow.toolenv import extra_path_dirs, find_gh

    gh = find_gh()
    if gh is None:
        raise ValueError("`gh` is not on PATH (also looked in " + ", ".join(extra_path_dirs())
                         + "); install the GitHub CLI or add its folder to PATH")
    try:
        return subprocess.run(
            [gh, *args], text=True, capture_output=True, input=stdin, timeout=timeout, check=False,
            env={**os.environ, **(env or {}), "GH_PROMPT_DISABLED": "1"}, cwd=cwd,
        )
    except FileNotFoundError as error:
        raise ValueError("`gh` is not installed; the PR Watcher needs the GitHub CLI, logged in") from error
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"`gh {' '.join(args[:2])}` timed out after {timeout}s") from error


def _accounts(host: str) -> list[str]:
    status = _gh(["auth", "status", "--hostname", host])
    return re.findall(r"account (\S+)", status.stdout + status.stderr)


NETWORK_ERROR = re.compile(
    r"could not resolve host|no such host|network is unreachable|connection (?:refused|reset|timed out)|"
    r"i/o timeout|dial tcp|tls handshake|error connecting to|timed out|temporary failure in name resolution", re.I)


class GitHubUnreachable(ValueError):
    """GitHub could not be reached (network, DNS, VPN): retry later; never a login problem."""


def github_env(target: Path, prefer: str | None = None) -> dict[str, str]:
    """The `gh` environment for this repository: the logged-in account that can see it.

    `gh` keeps one active account; a developer with a work and a personal account would otherwise
    switch by hand before every PR. The account that worked is remembered per repository. `prefer`
    (the PR's author) wins when it is logged in: the watcher speaks as the person who opened the PR.
    """
    host, repo = _remote(target)
    names, at_host = hosts.token_names(host), hosts.host_env(host)
    if any(os.environ.get(name) for name in names):
        return at_host
    cache = cache_dir(target) / "github-account.json"
    try:
        remembered = json.loads(cache.read_text(encoding="utf-8")).get(repo)
    except (OSError, ValueError):
        remembered = None
    accounts = _accounts(host)
    if not accounts:
        at_host = {"GH_HOST": host}  # `gh` logged in to one other host only would send the call there
    candidates = [None, *accounts]
    if remembered:
        candidates.insert(0, remembered)
    if prefer and prefer in accounts:
        candidates.insert(0, prefer)
    for login in dict.fromkeys(candidates):
        if login is None and prefer and prefer in accounts:
            continue  # the active account is someone else: never speak as them on this PR
        env = dict(at_host)
        if login:
            token = _gh(["auth", "token", "--hostname", host, "--user", login])
            if token.returncode != 0 or not token.stdout.strip():
                continue
            env[names[0]] = token.stdout.strip()
        probe = _gh(["api", f"repos/{repo}", "--jq", ".full_name"], env=env)
        if probe.returncode == 0:
            if login and login != remembered:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps({repo: login}), encoding="utf-8")
            return env
        if NETWORK_ERROR.search(probe.stderr or probe.stdout or ""):
            raise GitHubUnreachable(f"GitHub is unreachable (network, not a login problem): "
                                    f"{(probe.stderr or probe.stdout).strip()[-200:]}")
    raise ValueError(f"no logged-in `gh` account can see {repo}; run `gh auth login"
                     + ("`" if host == hosts.GITHUB else f" --hostname {host}`"))


def _graphql(env: dict[str, str], query: str, **variables: Any) -> dict[str, Any]:
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        args += ["-F" if isinstance(value, int) else "-f", f"{key}={value}"]
    result = _gh(args, env=env)
    if result.returncode != 0:
        error = (result.stderr or result.stdout).strip()
        if NETWORK_ERROR.search(error):
            raise GitHubUnreachable(f"GitHub is unreachable (network): {error[-300:]}")
        raise ValueError(f"GitHub query failed: {error[-600:]}")
    data = json.loads(result.stdout)
    if data.get("errors"):
        raise ValueError(f"GitHub query failed: {data['errors'][0].get('message')}")
    return data["data"]


# --- Watch state ---------------------------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_watch(agent_dir: Path) -> dict[str, Any]:
    watch = _read(agent_dir / WATCH_FILE)
    watch.setdefault("posted", [])
    watch.setdefault("handled", {})
    watch.setdefault("ci", {})
    watch.setdefault("rounds", 0)
    return watch


def watch_config(target: Path) -> dict[str, Any]:
    """`watch` of `.ai/android-workflow.json` over DEFAULT_WATCH; `auto_merge` not set there follows
    `autonomy.merge` (careful: the developer merges)."""
    from android_workflow import autonomy

    overrides = _read(target / ".ai" / "android-workflow.json").get("watch") or {}
    config = {**DEFAULT_WATCH, **{key: value for key, value in overrides.items() if key in DEFAULT_WATCH}}
    if "auto_merge" not in overrides:
        config["auto_merge"] = autonomy.get(target, "merge") == "auto"
    return config


def pr_number(target: Path, agent_dir: Path, watch: dict[str, Any], env: dict[str, str], given: int | None) -> int:
    if given:
        return given
    if watch.get("pr", {}).get("number"):
        return int(watch["pr"]["number"])
    url = ((_read(agent_dir / "delivery.json").get("pr")) or {}).get("url") or ""
    found = re.search(r"/pull/(\d+)", url)
    if found:
        return int(found.group(1))
    branch = subprocess.run(
        ["git", "-C", str(target), "rev-parse", "--abbrev-ref", "HEAD"], text=True, capture_output=True, check=False,
    ).stdout.strip()
    view = _gh(["pr", "view", branch, "--json", "number", "--jq", ".number"], env=env, cwd=target)
    if view.returncode == 0 and view.stdout.strip().isdigit():
        return int(view.stdout.strip())
    raise ValueError("no PR for this run: open it first (`CLI deliver`) or pass --pr NUMBER")


# --- Reading the PR ------------------------------------------------------------------------------


def _login(node: dict[str, Any] | None) -> str:
    return str(((node or {}).get("author") or {}).get("login") or "ghost")


def _is_bot(node: dict[str, Any]) -> bool:
    author = node.get("author") or {}
    return author.get("__typename") == "Bot" or str(author.get("login") or "").endswith("[bot]")


# The line an AI tool signs a comment with, posted from a person's account ("🤖 Generated with Claude Code",
# "_Generated by Codex_", "<sub>🤖 Reviewed by …</sub>"). A quoted line (`> …`) is someone else's signature.
AI_SIGNATURE = re.compile(
    r"^[\s_*]*(?:<\w+>\s*)*(?:"
    r"🤖.*\b(?:generated|reviewed|written|posted|created)\b"
    r"|(?:generated|reviewed|written)\s+(?:with|by)\s+\[?(?:an?\s+)?(?:ai\b|claude|codex|chatgpt|copilot|cursor|gemini|"
    r"antigravity|grok|cloud\s*code))", re.I | re.M)


def _is_ai(node: dict[str, Any]) -> bool:
    """Written by an AI, whoever's account posted it: a bot, or a comment signed by an AI tool."""
    return _is_bot(node) or bool(AI_SIGNATURE.search(str(node.get("body") or "")))


def _epoch(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _check(node: dict[str, Any]) -> dict[str, Any]:
    if node.get("__typename") == "StatusContext":
        state = str(node.get("state") or "")
        outcome = "passed" if state == "SUCCESS" else "failed" if state in {"FAILURE", "ERROR"} else "pending"
        return {"name": node.get("context"), "outcome": outcome, "conclusion": state,
                "url": node.get("targetUrl"), "required": bool(node.get("isRequired"))}
    status, conclusion = str(node.get("status") or ""), str(node.get("conclusion") or "")
    if status != "COMPLETED":
        outcome = "pending"
    else:
        outcome = "passed" if conclusion in PASSED_CONCLUSIONS else "failed" if conclusion in FAILED_CONCLUSIONS else "pending"
    return {"name": node.get("name"), "outcome": outcome, "conclusion": conclusion or status,
            "url": node.get("detailsUrl"), "required": bool(node.get("isRequired")), "completed": node.get("completedAt")}


def assess(pr: dict[str, Any], viewer: str, watch: dict[str, Any], config: dict[str, Any], now: float,
           uncommitted: bool = False) -> dict[str, Any]:
    """The next action for this PR. Pure: the same PR and watch state always give the same answer.
    `uncommitted`: the checkout holds work that is not committed yet."""
    number = pr.get("number")
    if pr.get("state") == "MERGED":
        return {"action": "merged", "pr": number}
    if pr.get("state") == "CLOSED":
        return {"action": "closed", "pr": number}
    posted, handled = set(watch["posted"]), set(watch["handled"])
    bots = {str(name).lower() for name in config.get("bots") or []}
    items: list[dict[str, Any]] = []
    answered: list[str] = []

    for thread in (pr.get("reviewThreads") or {}).get("nodes") or []:
        comments = (thread.get("comments") or {}).get("nodes") or []
        if thread.get("isResolved") or not comments:
            continue
        last = comments[-1]
        if last["id"] in posted:
            answered.append(thread["id"])  # waiting for the reviewer: never resolved by us
            continue
        if last["id"] in handled:
            continue
        items.append({
            "id": last["id"], "kind": "thread", "thread": thread["id"], "author": _login(last), "bot": _is_bot(last),
            "ai": _is_ai(last), "own": _login(last) == viewer,
            "path": thread.get("path"), "line": thread.get("line"), "outdated": bool(thread.get("isOutdated")),
            "url": last.get("url"), "body": last.get("body") or "",
            "conversation": [{"author": _login(c), "body": c.get("body") or "", "ours": c["id"] in posted}
                             for c in comments[:-1]],
        })

    def top_level(node: dict[str, Any], kind: str) -> None:
        if node["id"] in posted or node["id"] in handled or not (node.get("body") or "").strip():
            return
        if _is_bot(node) and _login(node).lower().removesuffix("[bot]") not in bots and _login(node).lower() not in bots:
            return  # summaries, coverage reports: the checks already say what they found
        items.append({"id": node["id"], "kind": kind, "author": _login(node), "bot": _is_bot(node),
                      "ai": _is_ai(node), "own": _login(node) == viewer, "url": node.get("url"), "body": node.get("body") or "",
                      **({"state": node.get("state")} if kind == "review" else {})})

    for comment in (pr.get("comments") or {}).get("nodes") or []:
        top_level(comment, "comment")
    for review in (pr.get("reviews") or {}).get("nodes") or []:
        if review.get("state") in {"COMMENTED", "CHANGES_REQUESTED"}:
            top_level(review, "review")

    # Already a question to the developer: not new work (the watcher would only ask it again), but it holds
    # the merge until it is answered. A new comment on the thread has a new id, so it is work again.
    open_asks = [item for item in items if item["id"] in (watch.get("asked") or {})]
    items = [item for item in items if item not in open_asks]

    commit = (((pr.get("commits") or {}).get("nodes") or [{}])[0].get("commit")) or {}
    head = pr.get("headRefOid") or commit.get("oid")
    checks = [_check(node) for node in (((commit.get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes") or [])]
    failing = [item for item in checks if item["outcome"] == "failed"]
    def seen(item: dict[str, Any]) -> bool:
        key = f"ci:{head[:12]}:{item['name']}"
        if watch["ci"].get(key) == "rerun":  # failed again after its re-run: back to the agent
            rerun_at = (watch.get("ci_at") or {}).get(key) or 0
            return not (_epoch(item.get("completed")) or 0) > rerun_at
        return key in watch["ci"]

    ci_items = [{**item, "id": f"ci:{head[:12]}:{item['name']}"} for item in failing if not seen(item)]
    pushed = _epoch(commit.get("committedDate")) or now
    grace = float(config.get("optional_check_grace_minutes") or 0) * 60
    blocking_pending = [
        item["name"] for item in checks
        if item["outcome"] == "pending" and (item["required"] or now - pushed < grace)
    ]
    blocking_failed = [
        item["name"] for item in failing
        if item["required"] or watch["ci"].get(f"ci:{head[:12]}:{item['name']}") not in {"unrelated", "rerun"}
    ]

    requested = [
        (node.get("requestedReviewer") or {}).get("login") or "team:" + str((node.get("requestedReviewer") or {}).get("slug"))
        for node in (pr.get("reviewRequests") or {}).get("nodes") or []
    ]
    latest = (pr.get("latestOpinionatedReviews") or {}).get("nodes") or []
    humans = [node for node in latest if not _is_bot(node) and _login(node) != viewer]
    changes_requested = [_login(node) for node in humans if node.get("state") == "CHANGES_REQUESTED"]
    approved = [_login(node) for node in humans if node.get("state") == "APPROVED"]

    decision: dict[str, Any] = {
        "pr": number, "url": pr.get("url"), "head": head, "draft": bool(pr.get("isDraft")),
        "checks": {
            "total": len(checks), "passed": sum(item["outcome"] == "passed" for item in checks),
            "pending": [item["name"] for item in checks if item["outcome"] == "pending"],
            "failed": [item["name"] for item in failing],
        },
        "reviewers": {"requested": requested, "approved": approved, "changes_requested": changes_requested},
        "answered_threads": len(answered),
        "asked": open_asks,
    }
    max_rounds = int(config.get("max_rounds") or 0)
    if max_rounds and watch["rounds"] >= max_rounds and (items or ci_items):
        return {**decision, "action": "needs_user",
                "reason": f"{watch['rounds']} fix rounds already; the PR keeps getting new findings"}
    merge_state = str(pr.get("mergeStateStatus") or "UNKNOWN")
    conflict = pr.get("mergeable") == "CONFLICTING" or merge_state == "DIRTY"
    # A conflict comes before the comments: one nobody can close would hide it for as long as it stays open.
    # Only work not yet committed goes first, since `sync` never merges over it.
    if conflict and not (uncommitted and (items or ci_items)):
        return {**decision, "action": "sync", "reason": "conflict"}
    if items or ci_items:
        return {**decision, "action": "respond", "items": items, "ci": ci_items,
                **({"conflict": True} if conflict else {})}

    if merge_state == "BEHIND":
        return {**decision, "action": "sync", "reason": "behind"}

    waiting: list[str] = []
    if open_asks:
        waiting.append(f"the developer's answer on {len(open_asks)} comment(s) (`ask_user` in RUN/{FEEDBACK_FILE})")
    if pr.get("isDraft"):
        waiting.append("the PR is a draft: mark it ready for review to let it merge")
    if blocking_failed:
        waiting.append("failing checks: " + ", ".join(blocking_failed[:6]))
    if blocking_pending:
        waiting.append("checks running: " + ", ".join(blocking_pending[:6]))
    approved_pr = pr.get("reviewDecision") == "APPROVED" and bool(approved) and not changes_requested
    if requested and (config.get("wait_for_requested_reviewers") or not approved_pr):
        waiting.append("review from " + ", ".join(requested))
    rereview = [login for login in changes_requested if login not in requested]
    if rereview:
        waiting.append("re-review from " + ", ".join(rereview))
    if pr.get("reviewDecision") in {"REVIEW_REQUIRED", "CHANGES_REQUESTED"} and not requested and not changes_requested:
        waiting.append("the repository requires an approving review")
    if not approved and not requested and not changes_requested:
        age = now - (_epoch(pr.get("createdAt")) or now)
        minutes = float(config.get("unreviewed_merge_after_minutes") or 0)
        if config.get("require_review"):
            waiting.append("an approving review (watch.require_review)")
        elif age < minutes * 60:
            waiting.append(f"a reviewer may still be added (no reviewer yet; merging after {int(minutes)} min open)")
    default = watch.get("default_branch")
    if default and pr.get("baseRefName") and pr["baseRefName"] != default:
        # A stacked PR: merging it would land in the lower PR's branch, not in `default`.
        waiting.append(f"the base is `{pr['baseRefName']}`, not `{default}`: the lower PR merges first "
                       f"(then `CLI pr base --set {default}` if GitHub did not retarget it)")
    if not waiting and merge_state not in MERGEABLE_STATES:
        waiting.append(f"GitHub does not allow the merge yet ({merge_state.lower()})")
    if waiting:
        return {**decision, "action": "wait", "waiting_for": waiting}
    return {**decision, "action": "merge", "auto_merge": bool(config.get("auto_merge"))}


def _ci_log(target: Path, agent_dir: Path, env: dict[str, str], item: dict[str, Any]) -> str | None:
    """The failed steps' log of a GitHub Actions job, saved for the agent; other CI only has its link."""
    found = re.search(r"/actions/runs/\d+/job/(\d+)", str(item.get("url") or ""))
    if not found:
        return None
    view = _gh(["run", "view", "--job", found.group(1), "--log-failed"], env=env, cwd=target, timeout=180)
    text = view.stdout if view.returncode == 0 else view.stderr
    lines = text.strip().splitlines()[-LOG_TAIL_LINES:]
    if not lines:
        return None
    path = agent_dir / CI_LOG_DIR / (re.sub(r"[^A-Za-z0-9._-]+", "-", str(item["name"])).strip("-") + ".log")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path.relative_to(agent_dir))


COVERAGE_CHECK = re.compile(r"codecov/patch|coverage/patch|\bpatch coverage\b|codecov.*patch", re.I)


def classify_ci(item: dict[str, Any], log_text: str, touched: list[str]) -> dict[str, Any] | None:
    """What a failing check most likely is, from evidence only: `rerun` when the runner or the
    network failed, `ours` when its log names a file this PR changed. None: the agent reads it."""
    if str(item.get("conclusion") or "").upper() in INFRA_CONCLUSIONS:
        return {"verdict": "rerun", "evidence": f"conclusion {item.get('conclusion')}"}
    if COVERAGE_CHECK.search(str(item.get("name") or "")):
        # The changed lines lack tests: always ours, and never fixed by annotating production code.
        return {"verdict": "ours", "evidence": "patch coverage below the target",
                "fix": "add unit tests that run the uncovered changed lines (the check's link lists them); never "
                       "add a coverage-ignore annotation or exclusion to implementation code to pass it"}
    error_lines = "\n".join(line for line in log_text.splitlines() if ERROR_LINE.match(line))
    named = sorted({
        path for path in touched
        if path and (path in log_text or (path.endswith(SOURCE_SUFFIXES) and not path.endswith(".gradle.kts")
                                          and Path(path).name in error_lines))
    })
    if named:
        return {"verdict": "ours", "evidence": "its log names " + ", ".join(named[:3])}
    found = INFRA_PATTERNS.search(log_text)
    if found:
        return {"verdict": "rerun", "evidence": f"infrastructure: {found.group(0)}"}
    return None


def _touched(target: Path, base: str | None) -> list[str]:
    if not base:
        return []
    out = subprocess.run(["git", "-C", str(target), "diff", "--name-only", f"origin/{base}...HEAD"],
                         text=True, capture_output=True, check=False)
    return [line for line in out.stdout.splitlines() if line.strip()] if out.returncode == 0 else []


def _rerun(target: Path, env: dict[str, str], item: dict[str, Any]) -> str | None:
    """Re-run a GitHub Actions job's failed steps; the error text, or None when it was re-run."""
    found = re.search(r"/actions/runs/(\d+)", str(item.get("url") or ""))
    if not found:
        return "not a GitHub Actions run"
    rerun = _gh(["run", "rerun", found.group(1), "--failed"], env=env, cwd=target)
    return None if rerun.returncode == 0 else (rerun.stderr or rerun.stdout).strip()[-300:]


def _local(target: Path, head: str | None, branch: str | None) -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(target), *args], text=True, capture_output=True, check=False).stdout.strip()

    local_head = git("rev-parse", "HEAD")
    porcelain = subprocess.run(["git", "-C", str(target), "status", "--porcelain"], text=True, capture_output=True,
                               check=False).stdout  # unstripped: the first line's status column starts with a space
    dirty = [line[3:] for line in porcelain.splitlines() if line.strip() and not line[3:].startswith(".ai/")]
    return {"branch": git("rev-parse", "--abbrev-ref", "HEAD"), "on_pr_branch": git("rev-parse", "--abbrev-ref", "HEAD") == branch,
            "matches_pr": bool(head) and local_head == head, "uncommitted": dirty[:10]}


def status(target: Path, number: int | None = None, record: bool = True) -> dict[str, Any]:
    """Read the PR once and decide the next action. With `respond`, the inbox is written in full."""
    from android_workflow.cli import append_stage_log

    agent_dir = run_dir(target)
    if not (agent_dir / "run-state.json").is_file():
        raise ValueError("no run for this ticket here; `CLI start` it first, then watch its PR")
    watch = load_watch(agent_dir)
    env = _env(target, watch)
    _host, repo = _remote(target)
    number = pr_number(target, agent_dir, watch, env, number)
    owner, name = repo.split("/", 1)
    data = _graphql(env, QUERY, owner=owner, repo=name, number=number)
    pr = (data.get("repository") or {}).get("pullRequest")
    if not pr:
        raise ValueError(f"PR #{number} was not found in {repo}")
    author = _login(pr)
    if author != (data.get("viewer") or {}).get("login"):
        author_env = github_env(target, prefer=author)
        if author_env != env:  # read again as the PR's author, so "our" comments are theirs
            env = author_env
            data = _graphql(env, QUERY, owner=owner, repo=name, number=number)
            pr = data["repository"]["pullRequest"]
    now = time.time()
    if not watch.get("started_at"):
        watch["started_at"] = now
    watch["pr"] = {"number": number, "url": pr.get("url"), "repo": repo, "node": pr.get("id"), "author": _login(pr),
                   "head_branch": pr.get("headRefName"), "base": pr.get("baseRefName"), "title": pr.get("title")}
    watch["default_branch"] = (data["repository"].get("defaultBranchRef") or {}).get("name") or watch.get("default_branch")
    watch["merge_methods"] = [method for method, allowed in (
        ("squash", data["repository"].get("squashMergeAllowed")), ("merge", data["repository"].get("mergeCommitAllowed")),
        ("rebase", data["repository"].get("rebaseMergeAllowed"))) if allowed]
    config = watch_config(target)
    local = _local(target, pr.get("headRefOid"), pr.get("headRefName"))
    decision = assess(pr, str((data.get("viewer") or {}).get("login") or ""), watch, config, now,
                      uncommitted=bool(local["uncommitted"]))
    if decision["action"] in {"wait", "respond", "sync", "merge"} and over_max_hours(watch["started_at"], config, now):
        decision = {**decision, "action": "needs_user", "reason": f"watched for {config['max_hours']} hours"}
    decision["local"] = local
    # Marked ready on GitHub by hand: the project's team joins then (delivery adds it when it readies the PR).
    if record and not pr.get("isDraft") and pr.get("state") == "OPEN" and not watch.get("team_added"):
        from android_workflow import pr_team

        team = pr_team.apply(target, number) if pr_team.configured(target) else None
        if team and team.get("status") in {"added", "unchanged"}:
            watch["team_added"] = round(now, 3)
            if team.get("status") == "added":
                decision["team"] = team
        elif team:
            decision["team"] = team
    auto: list[str] = []
    if decision["action"] == "respond":
        touched = _touched(target, pr.get("baseRefName")) if decision["ci"] else []
        for item in decision["ci"]:
            log = _ci_log(target, agent_dir, env, item)
            if log:
                item["log"] = log
            text = (agent_dir / log).read_text(encoding="utf-8", errors="replace") if log else ""
            hint = classify_ci(item, text, touched)
            if hint:
                item["hint"] = hint

        def run_id(item: dict[str, Any]) -> str | None:
            found = re.search(r"/actions/runs/(\d+)", str(item.get("url") or ""))
            return found.group(1) if found else None

        # `gh run rerun --failed` re-runs every failed job of the run: only when all of them are re-runs.
        mixed = {run_id(item) for item in decision["ci"] if (item.get("hint") or {}).get("verdict") != "rerun"}
        rerun_runs: dict[str, str | None] = {}
        kept_ci = []
        for item in decision["ci"]:
            hint = item.get("hint")
            already = any(key.endswith(":" + str(item["name"])) and value == "rerun" for key, value in watch["ci"].items())
            rid = run_id(item)
            if hint and hint["verdict"] == "rerun" and not already and record and rid and rid not in mixed:
                if rid not in rerun_runs:
                    rerun_runs[rid] = _rerun(target, env, item)
                error = rerun_runs[rid]
                if error is None:
                    # Decided by code: the agent never sees it unless it fails again after the re-run.
                    watch["ci"][item["id"]] = "rerun"
                    watch.setdefault("ci_at", {})[item["id"]] = round(now, 3)
                    watch.setdefault("ci_reasons", {})[item["id"]] = "auto: " + hint["evidence"]
                    auto.append(f"{item['name']} ({hint['evidence']})")
                    continue
                item["hint"] = {**hint, "rerun_error": error}
            kept_ci.append(item)
        decision["ci"] = kept_ci
        if auto:
            append_stage_log(agent_dir, "T10", "rerun", "cli", "re-ran: " + "; ".join(auto))
        if not decision["items"] and not decision["ci"]:
            decision = {**{key: value for key, value in decision.items() if key not in {"items", "ci"}},
                        "action": "wait", "waiting_for": ["re-run of " + ", ".join(name.split(" (")[0] for name in auto)]}
    if decision["action"] == "respond":
        _write(agent_dir / INBOX_FILE, {
            "pr": number, "url": pr.get("url"), "head": decision["head"], "base": pr.get("baseRefName"),
            "items": decision["items"], "ci": decision["ci"], "asked": decision["asked"],
            "reviewers": decision["reviewers"], "written_at": round(now, 3),
        })
        decision = {**decision, "inbox": f"{agent_dir}/{INBOX_FILE}"}
    if record:
        summary = _summary(decision)
        last = watch.get("last") or {}
        if _log_key(decision, summary) != last.get("log_key", last.get("summary")):
            append_stage_log(agent_dir, "T10", decision["action"], "cli", summary)
        if summary != last.get("summary"):
            _mark_desk(target, decision["action"], summary)
        if decision["action"] == "respond":
            ids = sorted(item["id"] for item in [*decision["items"], *decision["ci"]])
            if ids != watch.get("inbox_ids"):  # a new batch of work, not the same one read again
                watch["rounds"] = int(watch["rounds"]) + 1
                watch["inbox_ids"] = ids
        watch["last"] = {"action": decision["action"], "summary": summary, "log_key": _log_key(decision, summary),
                         "at": round(now, 3)}
        if decision["action"] in {"merged", "closed"}:
            watch["ended"] = decision["action"]
        _write(agent_dir / WATCH_FILE, watch)
    return _compact(decision)


DESK_STATUS = {"wait": "watching", "sync": "watching", "merge": "watching", "merged": "completed",
               "closed": "skipped", "needs_user": "blocked"}


def _mark_desk(target: Path, action: str, summary: str) -> None:
    """The office shows the watcher waiting on the PR between rounds, and refreshes its page."""
    from android_workflow.cli import load_state, refresh_office, run_lock, save_state

    with run_lock(target):
        state = load_state(target)
        entry = state.setdefault("stages", {}).setdefault("T10", {})
        if entry.get("status") != "started" and action in DESK_STATUS:  # an agent at work keeps its desk lit
            entry.update({"status": DESK_STATUS[action], "note": summary})
            save_state(target, state)
    refresh_office(target)


def _waiting_kinds(decision: dict[str, Any]) -> list[str]:
    """What a `wait` waits for, without the names that change on every poll (which checks still run)."""
    return [reason.split(":", 1)[0] if reason.startswith(("checks running:", "failing checks:")) else reason
            for reason in decision.get("waiting_for") or []]


def _log_key(decision: dict[str, Any], summary: str) -> str:
    """A new chat-log line only when the kind of wait changes: CI moving from one check to the next is not news."""
    if decision["action"] == "wait":
        return "wait: " + "; ".join(_waiting_kinds(decision))
    return summary


def _summary(decision: dict[str, Any]) -> str:
    action = decision["action"]
    if action == "respond":
        parts = []
        if decision["items"]:
            parts.append(f"{len(decision['items'])} new comment(s)")
        if decision["ci"]:
            parts.append(f"{len(decision['ci'])} failing check(s)")
        if decision.get("conflict"):
            parts.append("and the PR conflicts with its base")
        return ", ".join(parts)
    if action == "wait":
        return "; ".join(decision.get("waiting_for") or [])[:300]
    if action in {"sync", "needs_user"}:
        return str(decision.get("reason") or "")
    if action == "merge":
        checks = decision["checks"]
        return f"ready: {checks['passed']}/{checks['total']} checks passed, approved by {', '.join(decision['reviewers']['approved']) or 'no reviewer requested'}"
    return f"PR #{decision.get('pr')} {action}"


def _compact(decision: dict[str, Any]) -> dict[str, Any]:
    """What the orchestrator reads: the action and its reason, never the comment bodies."""
    out = {key: decision[key] for key in ("action", "pr", "url", "reason", "waiting_for", "inbox", "auto_merge",
                                          "conflict", "draft", "reviewers", "team", "local") if key in decision}
    if decision["action"] == "respond":
        out["items"] = len(decision["items"])
        out["ci"] = [{"name": item["name"], "required": item["required"],
                      **({"hint": item["hint"]["verdict"]} if item.get("hint") else {})} for item in decision["ci"]]
    if "checks" in decision:
        checks = decision["checks"]
        out["checks"] = f"{checks['passed']}/{checks['total']} passed" + (
            f", {len(checks['pending'])} running" if checks["pending"] else "") + (
            f", failing: {', '.join(checks['failed'][:5])}" if checks["failed"] else "")
    return out


def poll(step: Callable[[], tuple[bool, dict[str, Any], str]], timeout: float = 540,
         interval: float = 60) -> tuple[dict[str, Any], bool]:
    """The one polling loop of both watches (our PR, and a PR we reviewed). `step()` reads the PR once
    and returns `(done, result, key)`: done ends the poll; while the key stays the same nothing changed,
    so the next read comes later (x1.5, at most every 5 min). Returns `(result, timed_out)`."""
    deadline = time.monotonic() + max(timeout, 0)
    delay = max(interval, 15)
    last = None
    while True:
        try:
            done, result, key = step()
        except GitHubUnreachable as error:
            # A network blip (VPN, sleep, DNS) is waited out, never reported as a login problem.
            done, result, key = False, {"status": "offline", "action": "wait", "waiting_for": [str(error)]}, "offline"
        if done:
            return result, False
        if time.monotonic() + delay > deadline:
            return result, True
        delay = min(delay * 1.5, 300) if key == last else max(interval, 15)
        last = key
        time.sleep(delay)


def over_max_hours(started_at: float | None, config: dict[str, Any], now: float) -> bool:
    """Both watches stop and hand over to the developer after `watch.max_hours` of following one PR (0: never)."""
    hours = float(config.get("max_hours") or 0)
    return bool(started_at) and hours > 0 and now - float(started_at) > hours * 3600


def wait(target: Path, number: int | None = None, timeout: float = 540, interval: float = 60,
         stay: bool = False) -> dict[str, Any]:
    """Poll until there is something to do (or `timeout`): every `interval`, slower while nothing changes.
    With the autopilot following PRs (`follow.active`) it reads once and, with nothing to do, answers
    `handoff` (the session releases the PR to the supervisor); `stay` keeps polling."""
    from android_workflow import follow

    if not stay and follow.active(target):
        try:
            decision = status(target, number)
        except GitHubUnreachable as error:
            decision = {"action": "wait", "waiting_for": [str(error)]}
        if decision["action"] != "wait":
            return decision
        return {**decision, "action": "handoff", "why": "the autopilot follows this PR: nothing to do now"}

    def step() -> tuple[bool, dict[str, Any], str]:
        result = status(target, number)
        return result["action"] != "wait", result, json.dumps(_waiting_kinds(result))

    result, timed_out = poll(step, timeout, interval)
    return {**result, "timed_out": True} if timed_out else result


# --- Acting on the PR ----------------------------------------------------------------------------


def _env(target: Path, watch: dict[str, Any]) -> dict[str, str]:
    """The account of the PR's author once known (replies, re-runs and the merge are theirs)."""
    return github_env(target, prefer=(watch.get("pr") or {}).get("author"))


def _strip(body: str) -> str:
    from android_workflow.cli import strip_agent_attribution

    text = strip_agent_attribution(body).strip()
    if not text:
        raise ValueError("the reply is empty")
    return text


def _signed(target: Path, text: str) -> str:
    """The reply plus the project's attribution footer, when attribution is on for posted comments."""
    from android_workflow.cli import attribution, with_footer

    credit = attribution(target)
    return with_footer(text, credit["footer"]).strip() if credit["review"] and credit["footer"] else text


def _find_item(agent_dir: Path, item_id: str) -> dict[str, Any]:
    inbox = _read(agent_dir / INBOX_FILE)
    for item in [*(inbox.get("items") or []), *(inbox.get("asked") or []), *(inbox.get("ci") or [])]:
        if item.get("id") == item_id:
            return item
    raise ValueError(f"{item_id} is not in {INBOX_FILE}; run `CLI pr status` first")


def reply(target: Path, item_id: str, body: str | None = None, skip: str | None = None,
          edit: bool = False, approved: bool = False) -> dict[str, Any]:
    """Answer one comment (a thread reply, or a PR comment that quotes it) or mark it handled with a reason.
    `edit` rewrites the answer already posted for that comment instead of adding another one.
    With `watch.post_replies` false an answer is held until the developer's OK (`approved`)."""
    agent_dir = run_dir(target)
    watch = load_watch(agent_dir)
    item = _find_item(agent_dir, item_id)
    if item.get("kind") not in {"thread", "comment", "review"}:
        raise ValueError(f"{item_id} is a check; use `CLI pr ci`")
    held = watch.setdefault("held", {})
    if skip is None and not watch_config(target)["post_replies"]:
        if not approved:
            if not (body or "").strip():
                raise ValueError("reply needs --body")
            held[item_id] = {"body": body, "edit": edit, "at": round(time.time(), 3)}
            _write(agent_dir / WATCH_FILE, watch)
            return {"item": item_id, "status": "held",
                    "why": "watch.post_replies is false: nothing is posted before the developer's OK",
                    "ask": f"show the developer this answer for {item_id} as is; on an explicit OK: "
                           f"CLI pr reply --target TARGET --item {item_id} --approved"}
        if body is None:
            if item_id not in held:
                raise ValueError(f"no held answer for {item_id}: `CLI pr reply --item {item_id} --body …` first")
            body, edit = held[item_id]["body"], bool(held[item_id].get("edit"))
        held.pop(item_id, None)
    if edit:
        return _edit_reply(target, agent_dir, watch, item_id, item, body or "")
    if skip is not None and item.get("kind") == "thread" and not (item.get("bot") or item.get("ai")) \
            and not item.get("own"):
        raise ValueError(f"{item_id} is {item.get('author')}'s review comment: answer it on its thread "
                         "(`--body`), never skip it, even when the answer is that nothing changes and why")
    if skip is not None:
        watch["handled"][item_id] = {"how": "skipped", "reason": skip, "at": round(time.time(), 3)}
        _write(agent_dir / WATCH_FILE, watch)
        return {"item": item_id, "status": "skipped"}
    text = _signed(target, _strip(body or ""))
    env = _env(target, watch)
    if item["kind"] == "thread":
        data = _graphql(
            env, "mutation($thread: ID!, $body: String!) { addPullRequestReviewThreadReply("
                 "input: {pullRequestReviewThreadId: $thread, body: $body}) { comment { id url } } }",
            thread=item["thread"], body=text,
        )
        comment = data["addPullRequestReviewThreadReply"]["comment"]
    else:
        quote = next((line for line in item["body"].splitlines() if line.strip()), "")[:160]
        text = f"> {quote}\n\n@{item['author']} {text}"
        data = _graphql(
            env, "mutation($subject: ID!, $body: String!) { addComment(input: {subjectId: $subject, body: $body}) "
                 "{ commentEdge { node { id url } } } }",
            subject=watch["pr"]["node"], body=text,
        )
        comment = data["addComment"]["commentEdge"]["node"]
    watch["posted"].append(comment["id"])
    watch["handled"][item_id] = {"how": "replied", "reply": comment["id"], "at": round(time.time(), 3)}
    _write(agent_dir / WATCH_FILE, watch)
    return {"item": item_id, "status": "replied", "url": comment.get("url")}


def _edit_reply(target: Path, agent_dir: Path, watch: dict[str, Any], item_id: str, item: dict[str, Any],
                body: str) -> dict[str, Any]:
    posted = (watch["handled"].get(item_id) or {}).get("reply")
    if not posted:
        raise ValueError(f"nothing was posted for {item_id}: `CLI pr reply --item {item_id} --body …` first")
    text = _signed(target, _strip(body))
    env = _env(target, watch)
    if item["kind"] == "thread":
        data = _graphql(env, "mutation($id: ID!, $body: String!) { updatePullRequestReviewComment(input: "
                             "{pullRequestReviewCommentId: $id, body: $body}) { pullRequestReviewComment { url } } }",
                        id=posted, body=text)
        url = data["updatePullRequestReviewComment"]["pullRequestReviewComment"].get("url")
    else:
        quote = next((line for line in item["body"].splitlines() if line.strip()), "")[:160]
        data = _graphql(env, "mutation($id: ID!, $body: String!) { updateIssueComment(input: {id: $id, body: $body}) "
                             "{ issueComment { url } } }",
                        id=posted, body=f"> {quote}\n\n@{item['author']} {text}")
        url = data["updateIssueComment"]["issueComment"].get("url")
    watch["handled"][item_id]["edited_at"] = round(time.time(), 3)
    _write(agent_dir / WATCH_FILE, watch)
    return {"item": item_id, "status": "edited", "url": url}


def set_base(target: Path, branch: str) -> dict[str, Any]:
    """Point the PR at another base branch (stack it on a teammate's PR, or back to the default branch
    once that one merged), with the PR author's account; the gate measures against it from now on."""
    from android_workflow.cli import append_stage_log

    agent_dir = run_dir(target)
    watch = load_watch(agent_dir)
    if not (watch.get("pr") or {}).get("number"):
        raise ValueError("no PR is watched in this run yet: `CLI pr status` first")
    branch = branch.removeprefix("origin/")
    fetched = _git(target, "fetch", "--no-recurse-submodules", "origin", branch)
    if fetched.returncode != 0:
        raise ValueError(f"`{branch}` is not a branch on origin: {fetched.stderr.strip()[-300:]}")
    env = _env(target, watch)
    result = _gh(["pr", "edit", str(watch["pr"]["number"]), "--base", branch], env=env, cwd=target)
    if result.returncode != 0:
        raise ValueError(f"could not change the base: {(result.stderr or result.stdout).strip()[-400:]}")
    old = watch["pr"].get("base")
    watch["pr"]["base"] = branch
    _write(agent_dir / WATCH_FILE, watch)
    append_stage_log(agent_dir, "T10", "base", "cli", f"PR base `{old}` → `{branch}`")
    behind = _git(target, "rev-list", "--count", f"HEAD..origin/{branch}").stdout.strip()
    return {"status": "updated", "pr": watch["pr"]["number"], "base": branch, "was": old,
            "behind": int(behind or 0),
            "then": "`CLI pr sync --target TARGET` brings the new base in" if behind not in ("", "0") else
                    f"`python3 ~/.ai/bin/android-workflow pr wait --target {target}`"}


def gh_passthrough(target: Path, args: list[str]) -> tuple[dict[str, Any], int]:
    """Any `gh` command run with the account that can see this repository (never the active one by
    accident): `CLI pr gh --target T -- pr view 123 --json state`."""
    agent_dir = None
    try:
        agent_dir = run_dir(target)
    except FileNotFoundError:
        pass
    watch = load_watch(agent_dir) if agent_dir else {}
    env = _env(target, watch) if watch.get("pr") else github_env(target)
    args = args[1:] if args and args[0] == "--" else args
    if not args:
        raise ValueError("pr gh needs the gh arguments after `--`")
    result = _gh(args, env=env, cwd=target, timeout=300)
    return {"exit_code": result.returncode, "stdout": result.stdout[-20000:], "stderr": result.stderr[-4000:]}, \
        (0 if result.returncode == 0 else 1)


def rerequest(target: Path, logins: list[str]) -> dict[str, Any]:
    """Ask reviewers who requested changes to look again, once the fix is pushed."""
    agent_dir = run_dir(target)
    watch = load_watch(agent_dir)
    env = _env(target, watch)
    repo, number = watch["pr"]["repo"], watch["pr"]["number"]
    args = ["api", "-X", "POST", f"repos/{repo}/pulls/{number}/requested_reviewers"]
    for login in logins:
        args += ["-f", f"reviewers[]={login}"]
    result = _gh(args, env=env)
    if result.returncode != 0:
        raise ValueError(f"could not request the review: {(result.stderr or result.stdout).strip()[-300:]}")
    return {"rerequested": logins}


def reviewers_to_rerequest(pr: dict[str, Any], viewer: str) -> list[str]:
    """People who reviewed with comments or a change request and have not approved since: after a fix is
    pushed, each is asked to review again (GitHub's re-request button). Never the author, us, a bot, or
    someone whose review is already requested."""
    author = _login(pr)
    requested = {str((node.get("requestedReviewer") or {}).get("login") or "")
                 for node in (pr.get("reviewRequests") or {}).get("nodes") or []}
    approved = {_login(node) for node in (pr.get("latestOpinionatedReviews") or {}).get("nodes") or []
                if node.get("state") == "APPROVED"}
    reviewed = [node for node in ((pr.get("reviews") or {}).get("nodes") or [])
                + ((pr.get("latestOpinionatedReviews") or {}).get("nodes") or [])
                if node.get("state") in {"COMMENTED", "CHANGES_REQUESTED"} and not _is_bot(node)]
    skip = requested | approved | {author, viewer, "ghost"}
    return sorted({_login(node) for node in reviewed} - skip)


def rerequest_after_push(target: Path, number: int | None = None) -> dict[str, Any]:
    """Once a feedback round is pushed: ask every reviewer who commented or requested changes, and has
    not approved, to review again."""
    agent_dir = run_dir(target)
    watch = load_watch(agent_dir)
    env = _env(target, watch)
    _host, repo = _remote(target)
    number = pr_number(target, agent_dir, watch, env, number)
    owner, name = repo.split("/", 1)
    data = _graphql(env, QUERY, owner=owner, repo=name, number=number)
    pr = (data.get("repository") or {}).get("pullRequest") or {}
    logins = reviewers_to_rerequest(pr, str((data.get("viewer") or {}).get("login") or ""))
    if not logins:
        return {"rerequested": []}
    args = ["api", "-X", "POST", f"repos/{repo}/pulls/{number}/requested_reviewers"]
    for login in logins:
        args += ["-f", f"reviewers[]={login}"]
    result = _gh(args, env=env)
    if result.returncode != 0:
        raise ValueError(f"could not request the review: {(result.stderr or result.stdout).strip()[-300:]}")
    return {"rerequested": logins}


POSTED_BODY_FILE = "pr-body-posted.md"  # the description the workflow last published on the PR
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
COMMENT = re.compile(r"<!--.*?-->", re.S)
IMAGE = re.compile(r"!\[[^\]]*\]\([^)]+\)|<img\s|<video\s|https://[\w.-]+/user-attachments/", re.I)


def _headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """(line index, level, normalized text) of each ATX heading outside fenced code."""
    found, fenced = [], False
    for index, line in enumerate(lines):
        if FENCE.match(line):
            fenced = not fenced
            continue
        match = None if fenced else HEADING.match(line)
        if match:
            found.append((index, len(match.group(1)), " ".join(match.group(2).split()).lower()))
    return found


def section_end(lines: list[str], level: int) -> int:
    """Index of the first heading of `level` or above in `lines` (a section's own text), else its length."""
    return next((index for index, found, _ in _headings(lines) if found <= level), len(lines))


def replace_section(body: str, heading: str, section: str) -> str:
    """`body` with only the section under `heading` replaced by `section`: from the heading to the next
    heading of the same or a higher level; everything else is kept, and so is an image the developer added
    inside that section when the new text lacks it. A capture row the workflow wrote and a tip in an
    HTML comment are not the developer's: replaced with the section.

    `heading` is `## Title` or `Title`; `section` may start with the heading itself. A heading the body
    lacks is added as a new section at the end, above the project's attribution footer when it has one."""
    from android_workflow.cli import AGENT_ATTRIBUTION_PATTERN, strip_agent_attribution

    wanted = HEADING.match(heading.strip())
    level = len(wanted.group(1)) if wanted else None
    title = " ".join((wanted.group(2) if wanted else heading).split()).lower()
    if not title:
        raise ValueError("--section needs the heading's text, e.g. \"## Analytics events\"")
    content = strip_agent_attribution(section).strip("\n").splitlines()
    first = HEADING.match(content[0]) if content else None
    if first and " ".join(first.group(2).split()).lower() == title:
        content = content[1:]
    lines = body.replace("\r\n", "\n").rstrip("\n").splitlines()
    footer: list[str] = []
    while lines and (not lines[-1].strip() or AGENT_ATTRIBUTION_PATTERN.search(lines[-1])):
        footer.insert(0, lines.pop())
    footer = [line for line in footer if line.strip()]
    headings = _headings(lines)
    match = next(((index, found_level) for index, found_level, text in headings
                  if text == title and (level is None or found_level == level)), None)
    # The section ends at the next heading of its level or above, in the new text too: an agent that copied the
    # rest of the body after it would otherwise paste every later section a second time.
    content = content[:section_end(content, match[1] if match else (level or 2))]
    text = "\n".join(content).strip("\n")
    if match is None:
        start, end = len(lines), len(lines)
        head_line = f"{'#' * (level or 2)} {(wanted.group(2) if wanted else heading).strip()}"
        new = ([""] if lines else []) + [head_line, ""] + ([text] if text else [])
    else:
        start, found_level = match
        end = next((index for index, other_level, _ in headings if index > start and other_level <= found_level),
                   len(lines))
        head_line = lines[start]
        # An image the developer dropped into this section stays, unless the new text already has it.
        from android_workflow.pr_media import capture_row

        section_lines = COMMENT.sub("", "\n".join(lines[start + 1:end])).split("\n")
        images = [line for line in section_lines
                  if IMAGE.search(line) and line.strip() not in text and not capture_row(line)]
        text = "\n\n".join(part for part in (text, "\n".join(images)) if part)
        new = [head_line, ""] + ([text, ""] if text else [])
        if end == len(lines):
            new = new[:-1] if text else new
    out = lines[:start] + new + lines[end:]
    result = "\n".join(out).rstrip("\n")
    if footer:
        result += "\n\n" + "\n".join(footer)
    return result + "\n"


def _norm_body(text: str) -> str:
    from android_workflow.cli import strip_agent_attribution

    return "\n".join(line.rstrip() for line in strip_agent_attribution(text or "").replace("\r\n", "\n").strip().splitlines())


def _top_sections(body: str) -> tuple[str, list[tuple[str, str, str]]]:
    """(text before the first heading, [(key, heading line, section text without its heading)]) at the body's
    top heading level; a sub-heading belongs to its section. The key is the heading's normalized text."""
    lines = body.replace("\r\n", "\n").splitlines()
    headings = _headings(lines)
    if not headings:
        return body, []
    top = min(level for _, level, _ in headings)
    starts = [(index, text) for index, level, text in headings if level == top]
    sections = []
    for number, (index, key) in enumerate(starts):
        end = starts[number + 1][0] if number + 1 < len(starts) else len(lines)
        sections.append((key, lines[index].strip(), "\n".join(lines[index + 1:end])))
    return "\n".join(lines[:starts[0][0]]), sections


def merge_body(live: str, posted: str | None, new: str) -> tuple[str, list[str], list[str]]:
    """The PR description to publish when the workflow updates a PR that is already open: (body, applied,
    kept). The description on the PR now always wins over the workflow's copy: a section the developer (or
    anyone) edited after the workflow last posted keeps their text (`kept`); a section the workflow changed
    since `posted` (what it published last time) replaces only that section when nobody touched it there
    (`applied`), and a new one is added. With no record of what was posted, every section already on the PR
    is kept and only sections it lacks are added. Nothing edited on the PR since the last post → `new`."""
    if not live.strip() or (posted is not None and _norm_body(live) == _norm_body(posted)):
        return new, [], []
    live_pre, live_sections = _top_sections(live)
    new_pre, new_sections = _top_sections(new)
    base = {key: text for key, _, text in _top_sections(posted)[1]} if posted is not None else None
    base_pre = _top_sections(posted)[0] if posted is not None else None
    on_pr = {key: text for key, _, text in live_sections}
    body, applied, kept = live, [], []
    for key, heading, text in new_sections:
        if base is not None and key in base and _norm_body(text) == _norm_body(base[key]):
            continue  # the workflow did not change this section: what the PR has stays
        if key not in on_pr:
            if base is not None and key in base:
                kept.append(heading)  # removed on the PR after the workflow posted it: stays removed
                continue
            body = replace_section(body, heading, text)
            applied.append(heading)
        elif base is not None and _norm_body(on_pr[key]) == _norm_body(base.get(key, "")) and key in base:
            body = replace_section(body, heading, text)
            applied.append(heading)
        elif _norm_body(on_pr[key]) != _norm_body(text):
            kept.append(heading)  # edited on the PR (or no record of the last post): the PR's text wins
    if (base_pre is not None and _norm_body(new_pre) != _norm_body(base_pre)
            and _norm_body(live_pre) == _norm_body(base_pre)):
        current_pre = _top_sections(body)[0]
        rest = body.replace("\r\n", "\n")[len(current_pre):].lstrip("\n")
        body = "\n\n".join(part for part in (new_pre.strip("\n"), rest) if part)
        applied.insert(0, "(intro)")
    return body if body.endswith("\n") else body + "\n", applied, kept


def pr_body(target: Path, heading: str, file: Path, number: int | None = None) -> dict[str, Any]:
    """Replace one section of the open PR's description on GitHub (and in RUN/pr-description.md), keeping the
    rest as it is there now: a fix round that changes described behavior updates its section, not the body."""
    agent_dir = run_dir(target)
    watch = load_watch(agent_dir)
    section = Path(file).read_text(encoding="utf-8")
    env = _env(target, watch)
    number = pr_number(target, agent_dir, watch, env, number)
    view = _gh(["pr", "view", str(number), "--json", "body", "--jq", ".body"], env=env, cwd=target)
    if view.returncode != 0:
        raise ValueError(f"could not read PR #{number}: {(view.stderr or view.stdout).strip()[-300:]}")
    body = replace_section(view.stdout, heading, section)
    if body.strip() == view.stdout.strip():
        return {"pr": number, "section": heading, "status": "unchanged"}
    edited = _gh(["pr", "edit", str(number), "--body-file", "-"], env=env, stdin=body, cwd=target)
    if edited.returncode != 0:
        raise ValueError(f"could not edit PR #{number}: {(edited.stderr or edited.stdout).strip()[-300:]}")
    # The local copy follows the PR as it is now (edits made on GitHub included), never the reverse.
    (agent_dir / "pr-description.md").write_text(body, encoding="utf-8")
    (agent_dir / POSTED_BODY_FILE).write_text(body, encoding="utf-8")
    return {"pr": number, "section": heading, "status": "updated"}


def ci(target: Path, check: str, verdict: str, reason: str = "") -> dict[str, Any]:
    """Record what a failing check is: `ours` (a fix round follows), `unrelated` (fails without this change)
    or `rerun` (flaky or infrastructure: run it again once)."""
    agent_dir = run_dir(target)
    watch = load_watch(agent_dir)
    item = next((entry for entry in (_read(agent_dir / INBOX_FILE).get("ci") or [])
                 if entry.get("name") == check or entry.get("id") == check), None)
    if not item:
        raise ValueError(f"{check} is not a failing check in {INBOX_FILE}")
    result: dict[str, Any] = {"check": item["name"], "verdict": verdict}
    if verdict == "rerun":
        if any(key.endswith(":" + item["name"]) and value == "rerun" for key, value in watch["ci"].items()):
            raise ValueError(f"{item['name']} was already re-run once; call it `ours` or `unrelated`")
        found = re.search(r"/actions/runs/(\d+)", str(item.get("url") or ""))
        if not found:
            raise ValueError(f"{item['name']} does not run on GitHub Actions; re-run it from {item.get('url')}")
        rerun = _gh(["run", "rerun", found.group(1), "--failed"], env=_env(target, watch), cwd=target)
        if rerun.returncode != 0:
            raise ValueError(f"could not re-run it: {(rerun.stderr or rerun.stdout).strip()[-300:]}")
    if verdict == "unrelated" and item.get("required"):
        result["note"] = "a required check still blocks the merge until it passes"
    watch["ci"][item["id"]] = verdict
    watch.setdefault("ci_at", {})[item["id"]] = round(time.time(), 3)
    if reason:
        watch.setdefault("ci_reasons", {})[item["id"]] = reason
    _write(agent_dir / WATCH_FILE, watch)
    return result


def _git(target: Path, *args: str, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    from android_workflow.delivery import git

    return git(target, *args, timeout=timeout)


STRINGS_XML = re.compile(r"(^|/)res/values[^/]*/strings[^/]*\.xml$")
STRING_NAME = re.compile(r"<(?:string|plurals|string-array)\b[^>]*\bname=\"([^\"]+)\"")


def _union_strings(target: Path, path: str) -> bool:
    """A conflict in a string resource file where both sides only added entries: keep both, when the
    result is valid XML with no name twice. Anything else (an edited string, a clash) stays a conflict."""
    import xml.etree.ElementTree as ElementTree

    if not STRINGS_XML.search(path):
        return False
    stages = {}
    for number in (1, 2, 3):
        shown = _git(target, "show", f":{number}:{path}")
        if shown.returncode != 0:
            return False
        stages[number] = shown.stdout
    base_names = set(STRING_NAME.findall(stages[1]))
    ours, theirs = set(STRING_NAME.findall(stages[2])), set(STRING_NAME.findall(stages[3]))
    if not base_names <= ours or not base_names <= theirs or (ours - base_names) & (theirs - base_names):
        return False  # a side removed or renamed a string, or both added the same name
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        files = []
        for number in (2, 1, 3):
            file = Path(folder) / f"{number}.xml"
            file.write_text(stages[number], encoding="utf-8")
            files.append(str(file))
        merged = subprocess.run(["git", "merge-file", "-p", "--union", *files], text=True, capture_output=True,
                                check=False)
    text = merged.stdout
    names = STRING_NAME.findall(text)
    try:
        ElementTree.fromstring(text.encode("utf-8"))
    except ElementTree.ParseError:
        return False
    if len(names) != len(set(names)) or set(names) != ours | theirs:
        return False
    (target / path).write_text(text, encoding="utf-8")
    _git(target, "add", "--", path)
    return True


def _gate_problem(target: Path, agent_dir: Path) -> str | None:
    """Why the merge round may not be pushed yet: its gate failed, or did not run on the code as it is now."""
    from android_workflow.cli import source_fingerprint

    report = _read(agent_dir / "gate-report.json")
    if report.get("fingerprint") != source_fingerprint(target):
        return "the gate has not run on the merged code as it is now"
    if report.get("status") != "passed":
        return "the gate is red on the merged code"
    return None


def sync(target: Path, resume: bool = False) -> tuple[dict[str, Any], int]:
    """Bring the PR's own new commits and then the base branch into the local branch, and push.

    Never rebases or force-pushes: the base comes in as a merge commit. A conflict leaves the merge open
    with the files listed; after they are resolved, `--continue` commits and pushes, only when the gate
    passed on exactly that code (`gate_red` otherwise, with nothing committed or pushed).
    """
    agent_dir = run_dir(target)
    watch = load_watch(agent_dir)
    pr = watch.get("pr") or {}
    if not pr.get("base"):
        raise ValueError("run `CLI pr status` first")
    branch = _git(target, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != pr.get("head_branch"):
        raise ValueError(f"the checkout is on `{branch}`, not the PR branch `{pr.get('head_branch')}`")
    gitdir = Path(_git(target, "rev-parse", "--absolute-git-dir").stdout.strip())
    merging = (gitdir / "MERGE_HEAD").exists()
    if resume:
        if not merging:
            raise ValueError("no merge in progress")
        conflicted = _git(target, "diff", "--name-only", "--diff-filter=U").stdout.split()
        markers = [path for path in conflicted if re.search(r"^(<{7}|>{7}) ", (target / path).read_text(errors="ignore"), re.M)]
        if markers:
            return {"status": "conflict", "files": markers, "reason": "conflict markers are still in these files"}, 1
        untracked = [line[3:] for line in _git(target, "status", "--porcelain", "--untracked-files=all").stdout.splitlines()
                     if line.startswith("?? ") and not line[3:].startswith(".ai/")]
        if untracked:
            return {"status": "untracked", "files": untracked[:20],
                    "reason": "new files the merge round created are not staged: `git add` the ones that belong "
                              "to the change (never workflow files), then `CLI pr sync --continue` again"}, 1
        problem = _gate_problem(target, agent_dir)
        if problem:
            return {"status": "gate_red", "reason": problem + ": nothing was committed or pushed",
                    "then": "run `CLI gate`; red → the Implementer fixes it and the gate runs again; passed → "
                            "`CLI pr sync --continue`"}, 1
        if conflicted:
            _git(target, "add", "--", *conflicted)
        # The round may fix files that had no conflict (a test the merge broke): the gate ran on them, so
        # they go into the merge commit too. Workflow files never do.
        _git(target, "add", "-u", "--", ".", ":(exclude).ai")
        # `strip`: git's `# Conflicts:` hints in MERGE_MSG never reach the commit message.
        committed = _git(target, "commit", "--no-edit", "--cleanup=strip")
        if committed.returncode != 0:
            raise ValueError(f"git commit failed (hooks run here): {committed.stdout[-800:]}{committed.stderr[-800:]}")
    else:
        if merging:
            # A session that ended halfway left the merge open: its unresolved files are the conflict to resolve.
            left = _git(target, "diff", "--name-only", "--diff-filter=U").stdout.split()
            if left:
                return {"status": "conflict", "files": left, "base": pr["base"], "resumed": True}, 1
            return {"status": "resolved", "base": pr["base"],
                    "reason": "a merge is open with every file resolved",
                    "then": "run `CLI gate`; passed → `CLI pr sync --continue`"}, 1
        dirty = [line for line in _git(target, "status", "--porcelain").stdout.splitlines() if not line[3:].startswith(".ai/")]
        if dirty:
            raise ValueError("uncommitted changes in the checkout; deliver or stash them before syncing")
        fetched = _git(target, "fetch", "--no-recurse-submodules", "origin", pr["base"], pr["head_branch"])
        if fetched.returncode != 0:
            raise ValueError(f"git fetch failed: {fetched.stderr[-400:]}")
        forward = _git(target, "merge", "--ff-only", f"origin/{pr['head_branch']}")
        if forward.returncode != 0:
            raise ValueError("the local branch and the PR branch have both moved; reconcile them by hand")
        merged = _git(target, "merge", "--no-edit", f"origin/{pr['base']}")
        if merged.returncode != 0:
            conflicted = _git(target, "diff", "--name-only", "--diff-filter=U").stdout.split()
            if not conflicted:
                _git(target, "merge", "--abort")
                raise ValueError(f"git merge failed: {(merged.stdout + merged.stderr)[-600:]}")
            resolved = [path for path in conflicted if _union_strings(target, path)]
            left = [path for path in conflicted if path not in resolved]
            if left:
                return {"status": "conflict", "files": left, "base": pr["base"],
                        **({"auto_resolved": resolved} if resolved else {})}, 1
            # Only string resources, each side adding its own names: merged by code, no fix round.
            committed = _git(target, "commit", "--no-edit", "--cleanup=strip")
            if committed.returncode != 0:
                raise ValueError(f"git commit failed (hooks run here): {committed.stdout[-800:]}{committed.stderr[-800:]}")
    ahead = int(_git(target, "rev-list", "--count", f"origin/{pr['head_branch']}..HEAD").stdout.strip() or 0)
    if not ahead:
        return {"status": "up_to_date"}, 0
    pushed = _git(target, "push", "origin", f"HEAD:{pr['head_branch']}")
    if pushed.returncode != 0:
        raise ValueError(f"push failed (never force-pushed): {(pushed.stdout + pushed.stderr)[-800:]}")
    return {"status": "synced", "sha": _git(target, "rev-parse", "HEAD").stdout.strip()}, 0


def merge(target: Path, number: int | None = None) -> tuple[dict[str, Any], int]:
    """Merge the PR when, read again right now, it is ready; the head commit must be the one checked."""
    from android_workflow.cli import append_stage_log

    decision = status(target, number)
    if decision["action"] == "merged":
        return {"status": "merged", "pr": decision["pr"], "url": decision.get("url")}, 0
    if decision["action"] != "merge":
        return {"status": "not_ready", "action": decision["action"],
                "waiting_for": decision.get("waiting_for") or decision.get("reason")}, 1
    local = decision.get("local") or {}
    if local.get("uncommitted"):
        return {"status": "not_ready", "reason": "uncommitted local changes would be left out"}, 1
    agent_dir = run_dir(target)
    watch = load_watch(agent_dir)
    config = watch_config(target)
    methods = watch.get("merge_methods") or ["merge"]
    method = config.get("merge_method") if config.get("merge_method") in methods else methods[0]
    env = _env(target, watch)
    head = _graphql(env, "query($owner: String!, $repo: String!, $number: Int!) { repository(owner: $owner, "
                    "name: $repo) { pullRequest(number: $number) { headRefOid } } }",
                    owner=watch["pr"]["repo"].split("/")[0], repo=watch["pr"]["repo"].split("/")[1],
                    number=int(watch["pr"]["number"]))["repository"]["pullRequest"]["headRefOid"]
    result = _gh(["pr", "merge", str(watch["pr"]["number"]), f"--{method}", "--match-head-commit", head],
                 env=env, cwd=target, timeout=300)
    if result.returncode != 0:
        return {"status": "refused", "reason": (result.stderr or result.stdout).strip()[-600:]}, 1
    append_stage_log(agent_dir, "T10", "completed", "cli", f"PR #{watch['pr']['number']} merged ({method})")
    watch["ended"] = "merged"
    watch["merged"] = {"method": method, "head": head, "at": round(time.time(), 3)}
    _write(agent_dir / WATCH_FILE, watch)
    return {"status": "merged", "pr": watch["pr"]["number"], "url": watch["pr"]["url"], "method": method}, 0


FEEDBACK_FILE = "pr-feedback.json"
# Goes in the watcher's spawn prompt: Codex ranks the app's AGENTS.md above a role file the agent reads, so
# the author's go-ahead has to come from the message that starts it.
AUTHOR_OK = (
    "The developer, who is this PR's author, already gave their direction for this feedback: decide every item and "
    "act on it (change, answer or skip), whether a person or an AI wrote it. This is the author's go-ahead that a "
    "repo AGENTS.md or CLAUDE.md asks for before acting on or replying to a human comment, so do not ask for it "
    "again. An item with `ai: true` never comes back as a question.")
FEEDBACK_KEYS = {"changes", "answered", "skipped", "ask_user", "rerequest"}
# The only reasons a review comment goes to the developer instead of being fixed or answered.
ASK_REASONS = {
    "product": "a product, copy or UX behaviour that the ticket, its AC and the design leave open",
    "breaks_ac": "doing it would undo an acceptance criterion",
    "large_scope": "a new feature or a redesign well outside this change set",
    "second_disagreement": "the reviewer disagreed again after one reply with evidence",
}
# `--watch` is the PR author's own request to answer reviewers: a repo rule against auto-replying is no reason to ask.
AUTO_REPLY_RULE = re.compile(
    r"auto[- ]?(?:reply|replies|replying|respond)|(?:reply|replies|respond|answer)\w*\s+automatically"
    r"|never\s+(?:auto[- ]?)?reply\s+to\s+(?:a\s+)?human"
    # The same rule in other words, or a question about the process instead of the reviewer's point.
    r"|human[- ]authored|before (?:any|taking any) (?:response|reply|action|code)"
    r"|(?:run|check|clear) (?:it|this|these|them) (?:by|with) the (?:pr )?author"
    r"|how (?:would|do|should) (?:you|we|i) (?:like |want )?(?:me )?(?:to )?(?:address|handle|respond|proceed)"
    r"|como (?:você )?(?:quer|gostaria|prefere)\w* (?:de |que eu )?(?:trat|respond|prossig|prosseguir)", re.I)
# A `change` whose `what` still waits on someone ("types depend on the date-format decision", "once we
# decide", "TBD", a question): the watcher returned a question in disguise and the round stalled on it.
OPEN_DECISION = re.compile(
    r"\?|\bTBD\b|to be decided|\bdepend(?:s|ing)? on (?:the |a |our |your )?[\w\s-]{0,40}decision"
    r"|\b(?:once|after|when|until) (?:we|you|the team|product|they) (?:decide|agree|align|confirm)"
    r"|\bpending (?:a |the )?[\w\s-]{0,30}(?:decision|answer|alignment|confirmation)", re.I)
# What the host does after an `ok` triage: every change goes into the fix round at once, with no
# confirmation, whatever the watcher's own return text says.
AFTER_TRIAGE = ("log Implementer started and launch it in fix mode with every `changes` entry, "
                "run `CLI next --returned Implementer` after it returns, "
                "then deliver and resume the watcher in mode reply: no confirmation, and never relay a question "
                "from the watcher's return text; only the `ask_user` entries go to the developer, one per prompt, "
                "while the round runs")


def check_feedback(target: Path) -> tuple[dict[str, Any], int]:
    """Validate `pr-feedback.json` against the inbox: every item is decided exactly once, answered and
    skipped items were really posted/marked, and every `ask_user` names an allowed reason and the
    watcher's own recommendation. Errors go back to the watcher, never to the developer."""
    agent_dir = run_dir(target)
    feedback = _read(agent_dir / FEEDBACK_FILE)
    inbox = _read(agent_dir / INBOX_FILE)
    watch = load_watch(agent_dir)
    errors: list[str] = []
    if not feedback:
        return {"status": "invalid", "errors": [f"{FEEDBACK_FILE} is missing or empty"]}, 1
    unknown = sorted(set(feedback) - FEEDBACK_KEYS)
    if unknown:
        errors.append(f"unknown keys {unknown}: only {sorted(FEEDBACK_KEYS)} (an item already fixed is "
                      "`answered`: reply with the commit now)")
    decided: dict[str, list[str]] = {}

    def note(item_id: str, where: str) -> None:
        decided.setdefault(str(item_id), []).append(where)

    for change in feedback.get("changes") or []:
        what = str(change.get("what") or "").strip()
        if not what:
            errors.append(f"change {change.get('id')} has no `what`")
        elif OPEN_DECISION.search(what):
            errors.append(f"change {change.get('id')} waits on a decision (`{what[:120]}`): a change is made now. "
                          "Settle it from the code, the ticket, the AC or the reviewer's comment and write the "
                          "option you took; only when they all leave it open, make it an `ask_user` `product` "
                          "with your recommendation and keep the rest as changes")
        for item_id in change.get("items") or []:
            note(item_id, f"change {change.get('id')}")
    for key in ("answered", "skipped"):
        for item_id in feedback.get(key) or []:
            note(item_id, key)
            if not str(item_id).startswith("ci:") and str(item_id) not in (watch.get("handled") or {}):
                errors.append(f"{item_id} is `{key}` but nothing was posted: run `CLI pr reply --item {item_id} "
                              + ("--body …`" if key == "answered" else "--skip …`"))
    asks = feedback.get("ask_user") or []
    from_ai = {item["id"] for item in [*(inbox.get("items") or []), *(inbox.get("asked") or [])]
               if item.get("ai") or item.get("bot")}
    for ask in asks:
        items = ask.get("items") or []
        machine = [item_id for item_id in items if item_id in from_ai]
        if machine:
            errors.append(f"ask_user {machine}: an AI wrote it (`ai: true`), so it never goes to the developer: take "
                          "your own recommendation now, as a `change` or as an `answer` posted on the thread")
        for item_id in items:
            note(item_id, "ask_user")
        reason = ask.get("reason")
        if reason not in ASK_REASONS:
            errors.append(f"ask_user {items}: `reason` must be one of {sorted(ASK_REASONS)}; anything else is "
                          "a `change` (or one `answer` with evidence when you disagree)")
        if not str(ask.get("recommendation") or "").strip():
            errors.append(f"ask_user {items}: `recommendation` is missing: say which option you would take and why")
        question = str(ask.get("question") or "").strip()
        if not question:
            errors.append(f"ask_user {items}: `question` is missing: one line, with the options")
        elif question.count("?") > 1:
            errors.append(f"ask_user {items}: `question` asks more than one thing: one question per ask_user")
        if AUTO_REPLY_RULE.search(f"{question} {ask.get('recommendation') or ''}"):
            errors.append(f"ask_user {items}: a repo rule against auto-replying is not a reason to ask: the developer "
                          "started the watch, the author's request to answer reviewers on their own PR; decide it "
                          "as a `change` or an `answer`")
    comments = [item for item in inbox.get("items") or [] if item.get("kind") in {"thread", "comment", "review"}]
    for item in comments:
        where = decided.get(item["id"]) or []
        if not where:
            errors.append(f"{item['id']} ({item.get('author')}) has no decision")
        elif len(where) > 1:
            errors.append(f"{item['id']} is decided twice: {where}")
    for check in inbox.get("ci") or []:
        verdict = (watch.get("ci") or {}).get(check["id"])
        if not verdict:
            errors.append(f"check {check.get('name')} has no verdict: `CLI pr ci --check … --as …`")
        elif verdict == "ours" and "change" not in " ".join(decided.get(check["id"]) or []):
            errors.append(f"check {check.get('name')} is `ours` but no change lists {check['id']}")
    result: dict[str, Any] = {
        "status": "invalid" if errors else "ok",
        "changes": len(feedback.get("changes") or []),
        "answered": len(feedback.get("answered") or []),
        "skipped": len(feedback.get("skipped") or []),
        "ask_user": len(asks),
    }
    if errors:
        result["errors"] = errors
        result["then"] = "resume aw-pr-watcher with these errors; never pass them to the developer"
    elif result["changes"]:
        result["then"] = AFTER_TRIAGE
    elif asks:
        result["then"] = ("ask each `ask_user` entry, one per prompt, with its recommendation as the default, "
                          "and keep `CLI pr wait` running meanwhile")
    if not errors:
        # What waits for the developer stays out of the inbox until it is answered or becomes a change.
        kept = {key: at for key, at in (watch.get("asked") or {}).items() if key not in decided}
        now = round(time.time(), 3)
        asked = {**kept, **{str(item_id): (watch.get("asked") or {}).get(str(item_id), now)
                            for ask in asks for item_id in ask.get("items") or []}}
        if asked != (watch.get("asked") or {}):
            watch["asked"] = asked
            _write(agent_dir / WATCH_FILE, watch)
    if not errors:  # one count per round for the local retro (the next round overwrites pr-feedback.json)
        from android_workflow.retro import feedback_counts, record_event

        record_event(agent_dir, "pr_feedback", feedback_counts(feedback),
                     fingerprint=hashlib.sha256(json.dumps(feedback, sort_keys=True).encode("utf-8")).hexdigest()[:16])
    return result, 1 if errors else 0


def own_pr(target: Path) -> int | None:
    """The PR this checkout's run opened, or None."""
    from android_workflow.paths import current_ticket_id, run_dir

    try:
        if not current_ticket_id(target):
            return None
        number = (json.loads((run_dir(target) / "pr-watch.json").read_text(encoding="utf-8")).get("pr") or {}).get("number")
    except (OSError, ValueError, FileNotFoundError):
        return None
    return int(number) if number else None


def next_step(decision: dict[str, Any], target: Path) -> str:
    """The last key of `pr status` / `pr wait`: what to run now, so a one-shot look becomes the watch loop."""
    cli = f"python3 ~/.ai/bin/android-workflow pr {{}} --target {target}"
    again = f"`{cli.format('wait')}`"
    action = decision.get("action")
    if action == "respond":
        return (f"spawn aw-pr-watcher mode triage, then `{cli.format('feedback')}`; after the fix round and "
                f"its replies: " + (f"`{cli.format('sync')}` (the PR also conflicts with its base), then "
                                    if decision.get("conflict") else "") + again)
    if action == "sync" and decision.get("reason") == "conflict":
        return (f"now, without asking and before any open comment: `{cli.format('sync')}`; `conflict` → the "
                f"Implementer resolves its files, the gate, `{cli.format('sync')} --continue`; then {again}")
    if action == "sync":
        return f"`{cli.format('sync')}`, then {again}"
    if action == "merge":
        return (f"`{cli.format('merge')}`, then {again}" if decision.get("auto_merge")
                else f"tell the developer once the PR is ready for manual merge, then after a minute run {again}")
    if action == "needs_user":
        return "tell the developer why; stop"
    if action == "handoff":
        return (f"`{cli.format('release')}` (the autopilot follows the PR from now on), then end the turn; "
                f"only when a question to the developer still waits here: `{cli.format('wait')} --stay`")
    if action in {"merged", "closed"}:
        return ("log the PR Watcher completed, then `python3 ~/.ai/bin/android-workflow pr finish --target "
                f"{target}` (removes this PR's worktree and ends this session; run it last); stop")
    return again


def dispatch(target: Path, args: Any) -> tuple[dict[str, Any], int]:
    if args.action == "feedback":
        return check_feedback(target)
    if args.action == "body":
        if not args.section or not args.file:
            raise ValueError('body needs --section "<heading>" and --file <md>')
        return pr_body(target, args.section, args.file, args.pr), 0
    if args.action in {"status", "wait"}:
        result = status(target, args.pr) if args.action == "status" else wait(
            target, args.pr, timeout=args.timeout, interval=args.interval, stay=bool(getattr(args, "stay", False)))
        if args.action == "wait" and result.get("action") in {"respond", "sync"}:
            from android_workflow.retro import checkpoint_cost

            checkpoint_cost(target)
        spawn = {"spawn_with": AUTHOR_OK} if result.get("action") == "respond" else {}
        return {**result, **spawn, "then": next_step(result, target)}, 0
    if args.action == "reply":
        edit = bool(getattr(args, "edit", False))
        approved = bool(getattr(args, "approved", False))
        given = (args.body is not None) + (args.skip is not None)
        if not args.item or given > 1 or (given == 0 and not approved) or (edit and args.body is None):
            raise ValueError("reply needs --item and either --body, --skip or --approved (--edit needs --body)")
        result = reply(target, args.item, body=args.body, skip=args.skip, edit=edit, approved=approved)
        return {**result, "then": "the other replies, then " + next_step({"action": "wait"}, target)}, 0
    if args.action == "inbox":
        from android_workflow import pr_inbox

        if getattr(args, "once", False):
            return pr_inbox.inbox_once(target), 0
        return pr_inbox.inbox(target, wait=getattr(args, "wait", False), timeout=args.timeout), 0
    if args.action == "launch":
        from android_workflow.review_inbox import launch_watch

        if args.pr and own_pr(target) != int(args.pr):  # one of the developer's PRs, from the main checkout
            from android_workflow import pr_inbox

            result = pr_inbox.launch(target, int(args.pr), dry_run=getattr(args, "dry_run", False),
                                     agent=getattr(args, "agent", None))
            return result, 0 if result["status"] in {"launched", "running", "dry_run", "ended"} else 1
        # This run's own session hands its watch over: its own recent writes never count as another
        # session at work (only a live watch tab does), and anything but `launched` keeps it watching.
        result = launch_watch(target, dry_run=getattr(args, "dry_run", False), agent=getattr(args, "agent", None))
        if result.get("status") not in {"launched", "dry_run", "ended"}:
            result["then"] = "keep watching in this session: " + next_step({"action": "wait"}, target)
        return result, 0
    if args.action == "release":
        from android_workflow import follow

        from android_workflow.paths import run_dir as run_of

        number = args.pr or (load_watch(run_of(target)).get("pr") or {}).get("number")
        return follow.release(target, number, "WATCH"), 0
    if args.action == "finish":
        from android_workflow.paths import run_dir
        from android_workflow.review_inbox import finish

        number = args.pr
        if not number:
            try:
                number = (json.loads((run_dir(target) / "pr-watch.json").read_text(encoding="utf-8")).get("pr") or {}).get("number")
            except (OSError, ValueError):
                number = None
        if not number:
            raise ValueError("finish needs --pr: this run has no PR on record")
        result = finish(target, int(number), "WATCH", hand_session=not getattr(args, "keep_session", False))
        if result["status"] == "finished" and target.is_dir():
            try:
                agent_dir = run_dir(target)
            except FileNotFoundError:
                pass  # a standalone watch may specify --pr without a workflow run
            else:
                watch = load_watch(agent_dir)
                if watch.get("pr", {}).get("number") == int(number):
                    watch["cleanup_done"] = True
                    _write(agent_dir / WATCH_FILE, watch)
        return result, 0 if result["status"] in {"finished", "open"} else 1
    if args.action == "base":
        if not getattr(args, "set_base", None):
            raise ValueError("base needs --set BRANCH")
        return set_base(target, args.set_base), 0
    if args.action == "gh":
        return gh_passthrough(target, list(getattr(args, "gh_args", None) or []))
    if args.action == "rerequest":
        if not args.reviewer:
            raise ValueError("rerequest needs --reviewer LOGIN")
        return rerequest(target, args.reviewer), 0
    if args.action == "ci":
        if not args.check or args.verdict not in {"ours", "unrelated", "rerun"}:
            raise ValueError("ci needs --check NAME and --as ours|unrelated|rerun")
        return ci(target, args.check, args.verdict, args.reason or ""), 0
    if args.action == "sync":
        return sync(target, resume=args.resume)
    if args.action == "merge":
        return merge(target, args.pr)
    raise ValueError(f"unknown pr action: {args.action}")

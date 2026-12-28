"""Commit, push and open the PR without an agent in the git loop.

`pr-description.md` comes from the run artifacts or the Delivery agent. Git and PR operations run here with real
timeouts: stage the change (never workflow files, secrets or build output), commit, push, and open
the PR/MR on the remote's host. It never force-pushes, never skips git hooks, and never works on
the base branch.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from android_workflow import hosts
from android_workflow.paths import run_dir

EXCLUDED_PREFIXES = (".ai/",)
EXCLUDED_NAMES = frozenset({"local.properties", ".DS_Store"})
EXCLUDED_SUFFIXES = (".jks", ".keystore", ".log", ".hprof", ".apk", ".aab", ".mp4", ".orig", ".rej")
UNTRACKED_SOURCE_SUFFIXES = frozenset({
    ".kt", ".java", ".xml", ".kts", ".gradle", ".toml", ".pro", ".json", ".png", ".webp", ".svg", ".jpg",
})
BASELINE_NAME_PATTERN = re.compile(r"(?i)baseline[^/]*\.xml$")


def git(target: Path, *args: str, timeout: int = 300, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true"}
    try:
        return subprocess.run(
            ["git", "-C", str(target), *args], text=True, capture_output=True, input=stdin,
            timeout=timeout, check=False, env=env,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"`git {' '.join(args[:2])}` timed out after {timeout}s") from error


def tail(text: str, lines: int = 25) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def base_branch(target: Path, override: str | None) -> str:
    if override:
        return override
    head = git(target, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
    if head.startswith("origin/"):
        return head[len("origin/"):]
    for name in ("main", "master", "develop"):
        if git(target, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{name}").returncode == 0:
            return name
    for name in ("main", "master", "develop"):  # no remote yet: the local default branch
        if git(target, "rev-parse", "--verify", "-q", f"refs/heads/{name}").returncode == 0:
            return name
    raise ValueError("cannot detect the base branch; pass --base")


def stage_plan(target: Path) -> tuple[list[str], list[str]]:
    """`(paths to stage, untracked paths left out)` from `git status`, minus what never ships."""
    from android_workflow.cli import git_status_paths, is_workflow_file

    include: list[str] = []
    left_out: list[str] = []
    # git gives paths from the repository's top; an app in a subfolder judges them from its own folder,
    # and a change outside it (another app, a script at the top) is never part of this run.
    prefix = git(target, "rev-parse", "--show-prefix").stdout.strip()
    tracked_changes = set(git(target, "diff", "--name-only", "HEAD").stdout.splitlines())
    tracked_here = {name[len(prefix):] for name in tracked_changes if name.startswith(prefix)}
    for name in git_status_paths(target):
        if not name.startswith(prefix):
            left_out.append(name)
            continue
        rel = name[len(prefix):]
        path = Path(rel)
        if (
            (rel.startswith(EXCLUDED_PREFIXES) and is_workflow_file(rel, tracked_here))
            or path.name in EXCLUDED_NAMES
            or rel.endswith(EXCLUDED_SUFFIXES)
            or BASELINE_NAME_PATTERN.search(rel)
            or ("build" in path.parts[:-1] and "src" not in path.parts)
        ):
            continue
        if name in tracked_changes or (target / rel).exists() is False:
            include.append(name)
        elif path.suffix in UNTRACKED_SOURCE_SUFFIXES or "src" in path.parts:
            include.append(name)
        else:
            left_out.append(name)
    return sorted(dict.fromkeys(include)), sorted(dict.fromkeys(left_out))


def out_of_scope(plan: str) -> list[str]:
    """The bullets of plan.md's `Out of scope` section, minus the stub's own line."""
    match = re.search(r"^#+\s*Out of scope\s*$(.*?)(?=^#|\Z)", plan, re.M | re.S | re.I)
    items: list[str] = []
    open_bullet = False
    for line in (match.group(1) if match else "").splitlines():
        text = line.strip()
        if text.startswith(("- ", "* ")):
            items.append(text[2:].strip())
            open_bullet = True
        elif text and open_bullet and line[:1].isspace():
            items[-1] += " " + text  # the bullet wrapped onto an indented line
        else:
            open_bullet = False
    items = [item.rstrip(".") for item in items]
    return [item for item in items if item and "outside `change-set-map.json`" not in item]


def pull_request_disclosures(gate: dict[str, Any], state: dict[str, Any], body: str, plan: str = "") -> list[str]:
    """Lines the PR must carry that its author may not have written: draft issues, waived lint, skipped
    device, what was assumed, and the plan's out-of-scope follow-ups."""
    lower = body.lower()
    lines = []
    draft = state.get("draft") or {}
    if draft.get("issues") and "not ready" not in lower:
        lines.append(f"**Not ready for review:** {draft.get('reason') or 'the workflow stopped before every check passed'}.")
        lines.extend(f"- {issue}" for issue in draft["issues"])
    waivers = gate.get("waivers") or []
    if waivers and "lint" not in lower:
        findings = sum(int(item.get("count") or 0) for item in waivers)
        files = sum(int(item.get("file_count") or 0) for item in waivers)
        lines.append(
            f"**Lint:** {findings} finding(s) in {files} file(s) this PR does not touch predate it and were left as is."
        )
    assumed = state.get("assumed") or []
    if assumed and "assumed" not in lower:
        lines.append("**Assumed (the workflow took the default instead of asking):**")
        lines.extend(f"- {item.get('question')} → {item.get('answer')}" for item in assumed)
    if state.get("device_partial") and "not verified" not in lower:
        lines.append(f"**Device:** partly verified; not verified on a device: {state['device_partial']}")
    follow_ups = out_of_scope(plan)
    if follow_ups and "out of scope" not in lower:
        lines.append("Follow-up / out of scope: " + "; ".join(follow_ups) + ".")
    rendered = state.get("render") or {}
    if rendered.get("verdict") in {"pass", "partial"} and "render" not in lower:
        if rendered.get("mode") == "render":
            lines.append("**Device:** not run: the visible AC were proved by JVM renders (Robolectric native "
                         "graphics); the `render-*` captures show them.")
        elif rendered.get("met"):
            met = ", ".join(f"AC{item}" if isinstance(item, int) else str(item) for item in rendered["met"])
            lines.append(f"**Render:** {met} shown by JVM renders (states the device does not reach).")
    device = (state.get("stages") or {}).get("T7") or {}
    if device.get("status") == "skipped" and device.get("reason") not in (None, "not_required"):
        if "device" not in lower:
            lines.append(f"**Device:** not verified. {device['reason']}")
    return lines


def remote_host(target: Path) -> tuple[str, str]:
    """The forge of `origin` and its URL: GitHub by evidence (hosts.py), GitLab by name."""
    url = git(target, "remote", "get-url", "origin").stdout.strip()
    host = hosts.web_host(url)
    if host and hosts.forge(host)["kind"] == "github":
        return "github", url
    if "gitlab" in url:
        return "gitlab", url
    return "other", url


def read_delivery(agent_dir: Path) -> dict[str, Any]:
    """What the last delivery of this run recorded; empty before the first."""
    try:
        value = json.loads((agent_dir / "delivery.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def compare_url(remote: str, branch: str, base: str) -> str | None:
    parsed = hosts.parse(remote)
    if not parsed:
        return None
    return f"https://{hosts.web_host(remote)}/{parsed[1]}/compare/{base}...{branch}?expand=1"


def ended_pull_request(target: Path, agent_dir: Path, branch: str) -> dict[str, Any] | None:
    """The PR this run already opened, when it was merged or closed since: pushing again would reopen the
    work as a new PR. None when the run never opened one, it is still open, or GitHub cannot be asked."""
    recorded: dict[str, Any] = {}
    for name in ("pr-watch.json", "delivery.json"):
        path = agent_dir / name
        if path.is_file():
            try:
                recorded = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if (recorded.get("pr") or {}).get("number") or recorded.get("url"):
                break
            recorded = {}
    if not recorded:
        return None
    try:
        host, _ = remote_host(target)
    except ValueError:
        return None
    if host != "github" or not shutil.which("gh"):
        return None
    from android_workflow.watch import github_env

    try:
        env = {**os.environ, **github_env(target)}
        found = subprocess.run(["gh", "pr", "view", branch, "--json", "state,url"], cwd=target, text=True,
                               capture_output=True, timeout=60, check=False, env=env)
        data = json.loads(found.stdout) if found.returncode == 0 else {}
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    state = str(data.get("state") or "").upper()
    return {"state": state, "url": data.get("url")} if state in {"MERGED", "CLOSED"} else None


def gh_can_attach() -> bool:
    """`gh` 2.99+ uploads images and videos into a PR body with `--attach`; an older one cannot."""
    global _GH_ATTACH
    if _GH_ATTACH is None:
        try:
            found = subprocess.run(["gh", "pr", "create", "--help"], text=True, capture_output=True, timeout=30,
                                   check=False)
            _GH_ATTACH = found.returncode == 0 and "--attach" in found.stdout
        except (OSError, subprocess.SubprocessError):
            _GH_ATTACH = False
    return _GH_ATTACH


_GH_ATTACH: bool | None = None


def upload_media_enabled(target: Path) -> bool:
    """`upload_media` in .ai/android-workflow.json (default on): `false` keeps captures off GitHub, and the
    developer drags them into the PR."""
    from android_workflow.cli import durable_overrides, main_worktree

    overrides = durable_overrides(target)
    main = None if "upload_media" in overrides else main_worktree(target)
    return (durable_overrides(main) if main else overrides).get("upload_media", True) is not False


def open_pull_request(
    target: Path, host: str, remote: str, branch: str, base: str, subject: str, body_file: Path,
    timeout: int, draft: bool = False, keep_body: bool = False, attach: bool = False,
    refresh_media: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Open the PR (or update the open one). `attach`: upload the captures the body references locally
    (`media/...`) with `gh --attach`; when that fails before anything went up, the references become file
    names to drag and the PR is opened without them. With uploads, the local body mirrors the PR after.
    `keep_body` keeps the open PR's description, except that `refresh_media` (the live body → the body with
    its screenshot section rebuilt) still uploads a capture that is new or changed since its last upload and
    takes out the rows of captures that no longer show what ships."""
    cli = {"github": "gh", "gitlab": "glab"}.get(host)
    server = hosts.web_host(remote)
    server = server if server != hosts.GITHUB and host != "gitlab" else None

    def by_hand(missing: str) -> dict[str, Any]:
        """No PR can be opened: the pushed branch stays, and `missing` tells the developer what it takes."""
        return {"status": "manual", "missing": missing, "reason": missing,
                "compare_url": compare_url(remote, branch, base) if host == "github" else None}

    lacks = hosts.missing(server) if server else None
    if lacks:
        return by_hand(lacks)
    if not cli or not shutil.which(cli):
        return {"status": "manual", "compare_url": compare_url(remote, branch, base),
                "reason": f"no {cli or 'CLI'} for this remote; open it from the compare URL"}
    env = dict(os.environ)
    if host == "github":
        from android_workflow.watch import github_env

        try:
            env.update(github_env(target))  # the logged-in account that can see this repository
        except ValueError as error:
            if server:
                return by_hand(str(error))
            # `gh` reports the real problem below

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run([cli, *args], cwd=target, text=True, capture_output=True, timeout=timeout, check=False,
                                  env=env)
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"`{cli}` timed out after {timeout}s") from error

    from android_workflow import pr_media

    agent_dir = body_file.parent
    uploads: dict[str, Any] = {}

    def attach_args(body: str) -> list[str]:
        files = pr_media.pending(agent_dir, body) if attach else []
        uploads["files"] = files
        return [arg for path in files for arg in ("--attach", path)]

    def live_body() -> str | None:
        viewed = run("pr", "view", branch, "--json", "body", "--jq", ".body")
        return viewed.stdout if viewed.returncode == 0 else None

    def without_uploads(failed: subprocess.CompletedProcess[str]) -> None:
        # Nothing went up: the local references become file names to drag, and the call is made again.
        uploads["warning"] = "captures were not uploaded (" + tail(failed.stderr or failed.stdout, 3) + \
            "); drag them into the PR"
        uploads["files"] = []
        body_file.write_text(pr_media.to_manual(body_file.read_text(encoding="utf-8")), encoding="utf-8")

    def with_uploads(result: dict[str, Any]) -> dict[str, Any]:
        if uploads.get("files"):
            result["attached"] = len(uploads["files"])
        if uploads.get("warning"):
            result["attach_warning"] = uploads["warning"]
        return result

    if host == "github":
        from android_workflow.watch import POSTED_BODY_FILE, merge_body

        posted_file = body_file.parent / POSTED_BODY_FILE
        existing = run("pr", "view", branch, "--json", "url,state,isDraft,body")
        try:
            found = json.loads(existing.stdout) if existing.returncode == 0 else {}
        except json.JSONDecodeError:
            found = {}
        if isinstance(found, dict) and found.get("state") == "OPEN":
            was_draft, url = bool(found.get("isDraft")), found.get("url")
            live = str(found.get("body") or "")
            result: dict[str, Any] = {"status": "updated", "url": url}

            def publish(final: str) -> str:
                body_file.write_text(final, encoding="utf-8")
                attached = attach_args(final)
                edited = run("pr", "edit", branch, "--body-file", str(body_file), *attached)
                if edited.returncode != 0 and attached:
                    now = live_body()
                    if now is not None and now.strip() != live.strip():
                        uploads["warning"] = "some captures were not uploaded: " + tail(edited.stderr, 3)
                        edited = subprocess.CompletedProcess(edited.args, 0, "", "")
                    else:
                        without_uploads(edited)
                        final = body_file.read_text(encoding="utf-8")
                        edited = run("pr", "edit", branch, "--body-file", str(body_file))
                if edited.returncode != 0:
                    result["warning"] = tail(edited.stderr, 5)
                    return live
                if uploads.get("files"):
                    return live_body() or final  # the asset URLs gh wrote in place of `media/...`
                return final

            if keep_body:
                result["body"] = "kept"
                final = live  # kept as it is on the PR, and mirrored locally below
                refreshed = refresh_media(live) if refresh_media and attach and live.strip() else live
                stale = pr_media.dropped(live, refreshed)
                if refreshed.strip() != live.strip() and (stale or pr_media.pending(agent_dir, refreshed)):
                    result["media_refreshed"] = True
                    if stale:
                        result["media_replaced"] = stale
                    final = publish(refreshed)
            else:
                # The description on the PR now wins: edits made there after the last post are kept, and only
                # the sections the workflow itself changed (and nobody touched on the PR) are replaced.
                posted = posted_file.read_text(encoding="utf-8") if posted_file.is_file() else None
                final, applied, kept = merge_body(live, posted, body_file.read_text(encoding="utf-8"))
                if kept:
                    result["kept_from_pr"] = kept
                if applied:
                    result["applied"] = applied
                if live.strip() and final.strip() == live.strip():
                    result["body"] = "unchanged"
                else:
                    final = publish(final)
            # RUN/pr-description.md mirrors the PR: the next update starts from what is there.
            if final.strip():
                body_file.write_text(final, encoding="utf-8")
                posted_file.write_text(final, encoding="utf-8")
            # A draft opened by an earlier delivery becomes ready once every check passed (never the reverse).
            if was_draft and not draft:
                readied = run("pr", "ready", branch)
                result["ready"] = readied.returncode == 0
                if readied.returncode != 0:
                    result["ready_warning"] = tail(readied.stderr or readied.stdout, 5)
            elif was_draft:
                result["draft"] = True
            return with_uploads(result)
        create = ["pr", "create", "--base", base, "--head", branch, "--title", subject, "--body-file",
                  str(body_file), *(["--draft"] if draft else [])]
        attached = attach_args(body_file.read_text(encoding="utf-8"))
        created = run(*create, *attached)
        if created.returncode != 0 and attached:
            if re.search(r"https?://\S+/pull/\d+", created.stdout):
                uploads["warning"] = "some captures were not uploaded: " + tail(created.stderr, 3)
                created = subprocess.CompletedProcess(created.args, 0, created.stdout, created.stderr)
            else:
                without_uploads(created)
                created = run(*create)
    else:
        created = run(
            "mr", "create", "--target-branch", base, "--source-branch", branch, "--title", subject,
            "--description", body_file.read_text(encoding="utf-8"), "--yes", *(["--draft"] if draft else []),
        )
    if created.returncode != 0:
        if server:
            return by_hand(f"{server} refused the PR: {tail(created.stderr or created.stdout, 8)}")
        raise ValueError(f"`{cli}` could not open the PR: {tail(created.stderr or created.stdout, 8)}")
    urls = re.findall(r"https?://\S+", created.stdout)
    from android_workflow.watch import POSTED_BODY_FILE

    if host == "github" and uploads.get("files"):
        now = live_body()  # the asset URLs gh wrote in place of `media/...`
        if now and now.strip():
            body_file.write_text(now if now.endswith("\n") else now + "\n", encoding="utf-8")
    (body_file.parent / POSTED_BODY_FILE).write_text(body_file.read_text(encoding="utf-8"), encoding="utf-8")
    return with_uploads({"status": "created", "url": urls[-1] if urls else None, "draft": draft})


def add_team(target: Path, host: str, pr: dict[str, Any], branch: str, warnings: list[str]) -> None:
    """The project's team (`pr.reviewers` / `pr.assignees`) joins once the PR is ready, never on a draft."""
    if host != "github" or pr.get("status") not in {"created", "updated"} or pr.get("draft") or pr.get("ready") is False:
        return
    from android_workflow import pr_team

    team = pr_team.apply(target, pr.get("url") or branch)
    if team:
        pr["team"] = team
        if team.get("warning"):
            warnings.append("team not added: " + team["warning"])


def rerequest_reviewers(target: Path, pr: dict[str, Any], warnings: list[str]) -> None:
    """A feedback round was pushed: whoever commented or requested changes without approving is asked to
    review again. Never fails delivery."""
    from android_workflow import watch

    found = re.search(r"/pull/(\d+)", str(pr.get("url") or ""))
    try:
        asked = watch.rerequest_after_push(target, int(found.group(1)) if found else None)["rerequested"]
    except Exception as error:  # noqa: BLE001 - a reviewer not re-requested never undoes the push
        warnings.append(f"reviewers not re-requested: {str(error)[-300:]}")
        return
    if asked:
        pr["rerequested"] = asked


def _videos_as_players(target: Path, agent_dir: Path, body_file: Path, branch: str) -> int:
    """Right after `gh --attach` put a clip on the PR as a link or a bare URL: one more edit shows it as a
    `<video>` player in its Before/After cell. Never fails delivery."""
    from android_workflow import pr_media
    from android_workflow.watch import POSTED_BODY_FILE, _gh, github_env

    try:
        current = body_file.read_text(encoding="utf-8")
        inline = pr_media.videos_inline(agent_dir, current)
        if inline == current:
            return 0
        body_file.write_text(inline, encoding="utf-8")
        edited = _gh(["pr", "edit", branch, "--body-file", str(body_file)], env=github_env(target), cwd=target)
        if edited.returncode != 0:
            body_file.write_text(current, encoding="utf-8")  # the PR still has the links: mirror it
            return 0
        (body_file.parent / POSTED_BODY_FILE).write_text(inline, encoding="utf-8")
        return inline.count("<video ") - current.count("<video ")
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


DESCRIPTION_CHECK = (
    "this round put new captures on the PR and kept its text: spawn aw-pr-watcher mode `describe`, which rewrites "
    "each section that still describes the old UI or its old evidence (`CLI pr body --section`)")
CHECKBOX = re.compile(r"^(\s*[-*]\s+\[)([ xX])(\]\s+)(.*)$")
COMMENT = re.compile(r"<!--(.*?)-->")
STRINGS_FILE = re.compile(r"(^|/)res/values[^/]*/strings[^/]*\.xml$")


def _item_key(text: str) -> str:
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", COMMENT.sub("", text))  # `[label](url)` reads as its label
    return re.sub(r"\s+", " ", text).strip().lower()


def _drop_condition(comment: str, visual: bool, changed: list[str]) -> bool | None:
    """A template line's `<!-- Delete if … -->`: True to delete it for this change, None when unknown."""
    text = comment.lower()
    if "delete" not in text:
        return None
    if "string" in text:
        return not any(STRINGS_FILE.search(path) for path in changed)
    if "ui" in re.findall(r"[a-z]+", text) or "visual" in text:
        return not visual
    return None


def link_ticket(body: str, key: str | None, url: str | None) -> tuple[str, int]:
    """Every bare mention of the ticket key (`ABC-12` or `[ABC-12]`) becomes `[ABC-12](url)`, outside HTML
    comments and links: a tracker without a GitHub autolink (Linear) still gets a clickable ticket."""
    if not key or not url:
        return body, 0
    escaped = re.escape(key)
    count = 0

    def one(segment: str) -> str:
        nonlocal count
        segment, first = re.subn(rf"\[{escaped}\](?!\()", f"[{key}]({url})", segment)
        segment, second = re.subn(rf"(?<![\w/\[#=-]){escaped}(?![\w\]-])", f"[{key}]({url})", segment)
        count += first + second
        return segment

    parts = re.split(r"(<!--.*?-->)", body, flags=re.S)
    return "".join(part if part.startswith("<!--") else one(part) for part in parts), count


# What the Reviewer may claim for a checklist item, and what makes `deliver` tick it.
CHECK_VERDICTS = ("done", "not_done", "human", "device", "performance")
OPTIONAL_SECTION = re.compile(r"(?i)\bonly (needed|required|necessary|relevant) (if|when)\b|^\s*#+.*\(optional\)")
OPTIONAL_LINE = re.compile(r"(?is)^\s*if\b.*\bdelete (it |this )?otherwise\b")
HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


SUMMARY_HEADINGS = {"summary", "description", "what changed", "what changed and why",
                    "what has changed in this pr and why", "changes"}
TEST_HEADINGS = {"how to test", "test plan", "testing", "verification", "validation", "tests"}
TRADEOFF_HEADINGS = {"trade offs", "tradeoffs", "what are trade offs or considered alternatives"}
TICKET_SLOT = re.compile(r"(?im)^(addresses(?:[ \t]+|:[ \t]*))(?:\[TICKET\]|\[\]\(\)|\[\])[ \t]*$")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
NO_TICKET = "No ticket number: the request came as text."
LOCAL_PREFIX = re.compile(r"(?i)^\[?local-[\w-]+\]?\s*:?\s*")


def commit_subject(ticket: dict[str, Any], subject: str | None = None) -> str:
    """The commit and PR title. A local id (`LOCAL-…`) means nothing to who reads them, so it never goes in."""
    from android_workflow.paths import is_local_ticket

    ticket_id, title = ticket.get("id"), str(ticket.get("title") or "")
    if not is_local_ticket(ticket_id):
        return subject or f"{ticket_id}: {title}"
    return LOCAL_PREFIX.sub("", subject or title) or title


def artifact_description(agent_dir: Path, spec: dict[str, Any], state: dict[str, Any], gate: dict[str, Any],
                         pr_format: str | None) -> tuple[str, str]:
    """Return a body and an empty reason, or the context that the Delivery agent must fill in."""
    from android_workflow.cli import device_report_status, is_stub_pr_body, markdown_section_value, read_json, text_if_exists
    from android_workflow.paths import is_local_ticket

    if "analytics" in (spec.get("surfaces") or []) or (spec.get("perf") or {}).get("level", 0):
        return "", "the PR needs an event recipe or a performance explanation"
    notes = text_if_exists(agent_dir / "implementation-notes.md")
    plan = text_if_exists(agent_dir / "plan.md")

    def blocks(document: str, *headings: str, limit: int = 2) -> list[str]:
        for heading in headings:
            section = HTML_COMMENT.sub("", markdown_section_value(document, heading))
            paragraphs: list[list[str]] = [[]]
            fenced = False
            for raw in section.splitlines():
                line = raw.strip()
                if line.startswith(("```", "~~~")):
                    fenced = not fenced
                    continue
                if fenced:
                    continue
                item = re.match(r"(?:[-*]|\d+[.)])\s+", line)
                separator = not line or line.startswith(("#", "|"))
                if (separator or item) and paragraphs[-1]:
                    paragraphs.append([])
                if not separator:
                    paragraphs[-1].append(line[item.end():] if item else line)
            content = [" ".join(paragraph) for paragraph in paragraphs if paragraph]
            if content:
                return content[:limit]
        return []

    summary = blocks(notes, "What changed", "Summary")
    if not summary and notes.strip() and "Host has not implemented yet." not in notes and not state.get("draft"):
        summary = blocks(plan, "Objective", limit=1)
    if not summary:
        return "", "the run artifacts do not describe the implemented change"

    review_path = agent_dir / "review.json"
    try:
        review = read_json(review_path) if review_path.is_file() else {}
    except ValueError:
        return "", "the review artifact needs interpretation"
    concern = next(("Review concern: " + " ".join(item["problem"].split()) for item in review.get("concerns") or []
                    if isinstance(item, dict) and isinstance(item.get("problem"), str) and item["problem"].strip()), "")
    tradeoffs = blocks(notes, "Trade-offs", "Tradeoffs", limit=1)
    tradeoff_text = "\n".join(tradeoffs + ([concern] if concern else []))
    checks = ["The local gate passed." if gate.get("status") == "passed" else "The local gate has no passing result."]
    device = text_if_exists(agent_dir / "device-report.md")
    recorded_device = (state.get("stages") or {}).get("T7") or {}
    device_status = device_report_status(device)
    if recorded_device.get("status") == "completed" and device_status:
        checks.append(f"Device verification: {device_status.upper()}.")
        if device_status == "partial":
            gaps = blocks(device, "Not verified")
            if gaps:
                checks.append("Not verified on a device: " + "; ".join(gaps))
    elif recorded_device.get("status") == "skipped" and recorded_device.get("reason") not in (None, "not_required"):
        checks.append(f"Device not verified: {recorded_device['reason']}")
    recipe = blocks(plan, "Verification", limit=3)
    recipe_text = "\n\nVerification steps:\n" + "\n".join(f"- {step}" for step in recipe) if recipe else ""
    ticket = str((spec.get("ticket") or {}).get("id") or "")
    if not pr_format:
        return "\n\n".join(filter(None, (" ".join(summary), " ".join(checks), tradeoff_text))), ""

    body_lines = pr_format.splitlines(keepends=True)
    # Keep the original PR format's lines, including HTML comments and screenshot placeholders. Headings in
    # comments are examples, so mask them before looking for sections without changing line positions.
    masked = HTML_COMMENT.sub(lambda match: re.sub(r"[^\r\n]", " ", match[0]), pr_format).splitlines(keepends=True)
    headings = [(index, heading[2]) for index, line in enumerate(masked) if (heading := HEADING.match(line))]
    optional = {_norm(item["text"]) for item in optional_blocks(pr_format) if item["kind"] == "section"}
    chunks = body_lines[:headings[0][0]] if headings else body_lines[:]
    filled_summary = filled_checks = filled_tradeoffs = False
    summary_boundary = 0
    for n, (start, title) in enumerate(headings):
        end = headings[n + 1][0] if n + 1 < len(headings) else len(body_lines)
        chunk = "".join(body_lines[start + 1:end])
        name = " ".join(re.findall(r"\w+", _norm(title)))
        empty = not HTML_COMMENT.sub("", chunk).strip()
        addition = ""
        if name in SUMMARY_HEADINGS and empty:
            addition = "\n".join(f"- {line}" for line in summary)
            filled_summary = True
        elif name in TEST_HEADINGS and empty:
            addition = " ".join(checks) + recipe_text
            filled_checks = True
        elif name in TRADEOFF_HEADINGS and empty:
            addition = tradeoff_text
            filled_tradeoffs = True
        elif name in {"out of scope", "follow up", "follow ups"} and empty:
            addition = "\n".join(f"- {item}" for item in out_of_scope(plan))
        elif name in {"traceability", "ticket", "related issue"} and is_local_ticket(ticket):
            chunk, replaced = TICKET_SLOT.subn(NO_TICKET, chunk)
            if not replaced and empty:
                addition = NO_TICKET
        elif name in {"traceability", "ticket", "related issue"} and re.fullmatch(r"[a-zA-Z0-9_-]+", ticket):
            chunk, replaced = TICKET_SLOT.subn(lambda match: f"{match[1]}{ticket}", chunk)
            if not replaced and empty:
                addition = f"Addresses {ticket}"
        elif empty and _norm(title) not in optional and not name.startswith(("screenshots", "checklist", "pre merge")):
            return "", f"the PR section '{title}' needs an authored answer"
        chunks.extend((body_lines[start], chunk))
        if addition:
            chunks.append("\n" + addition + "\n\n")
        if name in SUMMARY_HEADINGS and empty:
            summary_boundary = len(chunks)
    if not filled_summary:
        return "", "the PR format has no empty summary section the CLI can fill"
    # Put fallback information next to the summary so it stays out of unrelated sections.
    extra = [" ".join(checks)] if not filled_checks else []
    if concern and not filled_tradeoffs:
        extra.append(concern)
    if extra:
        chunks.insert(summary_boundary, "\n".join(extra) + "\n\n")
    body = "".join(chunks)
    return ("", "the PR format is still a placeholder") if is_stub_pr_body(body, spec, pr_format) else (body, "")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", COMMENT.sub("", text)).strip().lower()


def optional_blocks(template: str) -> list[dict[str, Any]]:
    """The template's blocks that apply only when someone wants them: a section whose text says it is
    `only needed if …` (or a heading marked `(optional)`), and a line under an `<!-- If …, delete otherwise -->`
    comment. `text` is the heading or the line, the name the Reviewer's `optional` rows use."""
    lines = template.splitlines()
    blocks: list[dict[str, Any]] = []
    for index, line in enumerate(lines):
        heading = HEADING.match(line)
        if heading:
            level = len(heading.group(1))
            own = next((j for j in range(index + 1, len(lines)) if HEADING.match(lines[j])), len(lines))
            if OPTIONAL_SECTION.search(line) or any(OPTIONAL_SECTION.search(item) for item in lines[index + 1:own]):
                blocks.append({"kind": "section", "text": heading.group(2).strip(), "level": level})
            continue
        comment = COMMENT.fullmatch(line.strip())
        if comment and OPTIONAL_LINE.search(comment.group(1)):
            following = next((item for item in lines[index + 1:] if item.strip()), "")
            if following and not HEADING.match(following) and not CHECKBOX.match(following):
                blocks.append({"kind": "line", "text": following.strip(), "comment": line.strip()})
    return blocks


def _wanted(block: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    key = _norm(block["text"])
    for row in rows:
        name = _norm(str(row.get("block") or row.get("text") or ""))
        if name and (name == key or key.startswith(name) or name.startswith(key)):
            return row
    return None


def drop_optional(body: str, template: str, rows: list[dict[str, Any]] | None) -> tuple[str, list[str]]:
    """Each optional block of the template leaves the body unless the Reviewer's row for it says `keep`
    (the ticket asks for it). A line the author filled in (it no longer reads as the template has it) stays."""
    notes: list[str] = []
    lines = body.splitlines()
    for block in optional_blocks(template):
        row = _wanted(block, rows or [])
        if row and row.get("keep") is True:
            continue
        if block["kind"] == "section":
            start = next((i for i, line in enumerate(lines)
                          if (h := HEADING.match(line)) and _norm(h.group(2)) == _norm(block["text"])), None)
            if start is None:
                continue
            level = len(HEADING.match(lines[start]).group(1))
            end = next((j for j in range(start + 1, len(lines))
                        if (h := HEADING.match(lines[j])) and len(h.group(1)) <= level), len(lines))
            del lines[start:end]
        else:
            target = _norm(block["text"])
            hits = [i for i, line in enumerate(lines) if _norm(line) == target]
            if not hits:
                continue  # filled in, or already gone
            index = hits[0]
            remove = {index}
            if index and _norm(COMMENT.sub("x", lines[index - 1])) == "x":
                remove.add(index - 1)  # its `<!-- If …, delete otherwise -->`
            lines = [line for i, line in enumerate(lines) if i not in remove]
        notes.append(f"removed optional: {_norm(block['text'])}" + (f" ({row.get('why')})" if row and row.get("why") else ""))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return text + ("\n" if body.endswith("\n") and not text.endswith("\n") else ""), notes


def _row_for(key: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    for row in rows:
        name = _item_key(str(row.get("item") or ""))
        if name and (name == key or key.startswith(name) or name.startswith(key)):
            return row
    return None


def checklist_evidence(agent_dir: Path, device_config: dict[str, Any] | None = None) -> dict[str, Any]:
    """What `deliver` needs to decide the checklist: the Reviewer's rows (`review.json` → `pr_checklist`),
    whether the device check passed and whether the performance measurement shows no regression."""
    from android_workflow.cli import device_report_status, read_json
    from android_workflow import perf

    review = read_json(agent_dir / "review.json") if (agent_dir / "review.json").is_file() else {}
    rows = review.get("pr_checklist") if isinstance(review.get("pr_checklist"), dict) else {}
    device = agent_dir / "device-report.md"
    status = device_report_status(device.read_text(encoding="utf-8")) if device.is_file() else ""
    try:
        perf_status = perf.report(agent_dir, device_config or {}).get("status")
    except (OSError, ValueError):
        perf_status = None
    return {
        "items": [row for row in rows.get("items") or [] if isinstance(row, dict)],
        "optional": [row for row in rows.get("optional") or [] if isinstance(row, dict)],
        "device_passed": status in {"pass", "passed"},
        "perf_ok": perf_status == "ok",
    }


def normalize_checklist(body: str, template: str, ticket_id: str | None, visual: bool, changed: list[str],
                        evidence: dict[str, Any] | None = None) -> tuple[str, list[str]]:
    """The template's checklist, decided by code instead of the author's guess.

    Each checklist item from the template goes back to the template's own state, then:
    - an item whose `<!-- Delete if … -->` condition holds for this change (no strings changed, not a UI
      change) is removed;
    - the ticket link is ticked when the body names the ticket;
    - an item the Reviewer validated is ticked (`evidence` from `checklist_evidence`): `done` with its
      evidence, `device` once the device check passed, `performance` once the measurement shows no
      regression. `human`, `not_done` and items with no row stay as the template has them;
    - an optional block (`optional_blocks`) is removed unless the Reviewer's row keeps it.
    Returns the body and one note per change made."""
    evidence = evidence or {}
    notes: list[str] = []
    if evidence or optional_blocks(template):
        body, notes = drop_optional(body, template, evidence.get("optional"))
    template_items = {}
    for line in template.splitlines():
        match = CHECKBOX.match(line)
        if match:
            template_items[_item_key(match.group(4))] = (match.group(2), " ".join(COMMENT.findall(match.group(4))))
    if not template_items:
        return body, notes
    out: list[str] = []
    others = "\n".join(line for line in body.splitlines() if not CHECKBOX.match(line))
    names_ticket = bool(ticket_id) and str(ticket_id) in others
    rows = evidence.get("items") or []
    for line in body.splitlines():
        match = CHECKBOX.match(line)
        key = _item_key(match.group(4)) if match else None
        if not match or key not in template_items:
            out.append(line)
            continue
        state, comment = template_items[key]  # the template's comment, even when the author dropped it
        if _drop_condition(comment, visual, changed):
            notes.append(f"removed: {key}")
            continue
        if re.match(r"link\b", key) and re.search(r"\b(jira|issue|ticket)\b", key) and names_ticket:
            state = "x"
        row = _row_for(key, rows)
        verdict = str((row or {}).get("verdict") or "").lower()
        proved = (verdict == "done" and str((row or {}).get("evidence") or "").strip()) \
            or (verdict == "device" and evidence.get("device_passed")) \
            or (verdict == "performance" and evidence.get("perf_ok"))
        if proved:
            state = "x"
        if state.lower() != match.group(2).lower():
            said = str(row.get("evidence") or "").strip()[:120] if proved and row else ""
            why = f" ({verdict}{': ' + said if said else ''})" if proved and row else ""
            notes.append(f"{'ticked' if state == 'x' else 'unticked'}: {key}{why}")
        out.append(f"{match.group(1)}{state}{match.group(3)}{match.group(4)}")
    return "\n".join(out) + ("\n" if body.endswith("\n") else ""), notes



def add_paths(target: Path, paths: list[str]) -> None:
    """Stage `paths` (relative to the repository's top, as git diff and status give them) from `target`,
    which may be an app in a subfolder of a larger repository."""
    # A deletion already staged (`git rm`) is gone from disk and from the index: naming it again
    # makes `git add` fail with "pathspec did not match", so only the rest is added.
    staged_deleted = set(git(target, "diff", "--cached", "--name-only", "--diff-filter=D").stdout.splitlines())
    to_add = [path for path in paths if path not in staged_deleted]
    # A tracked file under a path the developer's own excludes ignore (`.git/info/exclude`) makes a plain
    # `git add` fail; update mode stages tracked files without the ignore check.
    tracked = set(git(target, "diff", "--name-only", "HEAD").stdout.splitlines())
    for mode, group in (("-u", [p for p in to_add if p in tracked]), ("-A", [p for p in to_add if p not in tracked])):
        if not group:
            continue
        # The paths are relative to the repository's top (git diff/status), and git reads a pathspec
        # relative to its working directory: `:(top)` keeps them right for an app in a subfolder.
        added = git(target, "add", mode, "--pathspec-from-file=-", "--pathspec-file-nul",
                    stdin="\0".join(f":(top){path}" for path in group))
        if added.returncode != 0:
            raise ValueError(f"git add failed: {tail(added.stderr, 6)}")


def deliver(
    target: Path,
    subject: str | None = None,
    body: str | None = None,
    base: str | None = None,
    no_commit: bool = False,
    no_push: bool = False,
    no_pr: bool = False,
    keep_body: bool = False,
    from_artifacts: bool = False,
) -> dict[str, Any]:
    from android_workflow.cli import (
        attribution,
        is_stub_pr_body,
        load_state,
        read_json,
        source_fingerprint,
        strip_agent_attribution,
        with_footer,
        with_trailer,
        write_json,
    )

    from android_workflow.paths import is_local_ticket

    started = time.monotonic()
    agent_dir = run_dir(target)
    state = load_state(target)
    spec = read_json(agent_dir / "ticket-spec.json")
    gate = read_json(agent_dir / "gate-report.json") if (agent_dir / "gate-report.json").is_file() else {}
    if state.get("status") != "completed":
        raise ValueError("run `finish` first (or `finish --draft` when the run stopped after the code was written)")
    if from_artifacts and not (no_commit or no_push or no_pr):
        from android_workflow import autonomy

        if autonomy.get(target, "open_pr") == "ask" and not (state.get("approved") or {}).get("deliver"):
            raise ValueError("opening the PR awaits approval from `approve deliver`")
    finished = state.get("finished_fingerprint")
    if finished and finished != source_fingerprint(target):
        raise ValueError("source changed after `finish`; re-run the gate, review and `finish`")
    body_file = agent_dir / "pr-description.md"
    text = body_file.read_text(encoding="utf-8") if body_file.is_file() else ""
    template_path = spec.get("pr_template")
    template_text = (target / template_path).read_text(encoding="utf-8") \
        if template_path and (target / template_path).is_file() else None
    body_source = "existing"
    if from_artifacts and not (no_commit or no_push or no_pr) and remote_host(target)[0] == "gitlab":
        return {"status": "needs_agent", "reason": "automatic delivery is available for GitHub PRs"}
    if is_stub_pr_body(text, spec, template_text):
        if not from_artifacts:
            raise ValueError("pr-description.md is missing, still the stub or the PR format left unfilled; "
                             "Read it, then Write the PR body")
        text, reason = artifact_description(agent_dir, spec, state, gate, template_text)
        if reason:
            return {"status": "needs_agent", "reason": reason}
        body_source = "artifacts"

    earlier = read_delivery(agent_dir)
    if (earlier.get("pr") or {}).get("missing"):
        subject = subject or earlier.get("subject")  # the PR that could not be opened then keeps its title
    ticket = spec.get("ticket") or {}
    subject = strip_agent_attribution(commit_subject(ticket, subject)).strip()
    if not subject:
        raise ValueError("no commit subject; pass --subject")
    branch = git(target, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    base_name = base_branch(target, base)
    if branch in {base_name, "HEAD", ""}:
        raise ValueError(
            f"HEAD is `{branch or 'detached'}`, the base branch or no branch; create the ticket branch first "
            "(feature_workspace.py) so delivery never touches the base"
        )
    gitdir = Path(git(target, "rev-parse", "--absolute-git-dir").stdout.strip() or ".")
    operation = next(
        (name for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD") if (gitdir / name).exists()),
        None,
    )
    if operation:
        raise ValueError(f"a git operation is in progress ({operation}); finish or abort it first")

    result: dict[str, Any] = {"branch": branch, "base": base_name, "subject": subject}
    if from_artifacts:
        result["body_source"] = body_source
    warnings: list[str] = []
    if not no_push and not no_pr:
        ended = ended_pull_request(target, agent_dir, branch)
        if ended:
            raise ValueError(
                f"PR {ended['url'] or branch} is {ended['state']}: nothing was committed or pushed. A new round "
                f"needs a new branch from `{base_name}` (and a new PR); ask the developer before starting it"
            )

    from android_workflow import pr_media

    host, remote = remote_host(target)
    # Captures go up with `gh --attach` only when this delivery opens or edits the PR body on GitHub.
    # `--keep-body` keeps the prose, yet a capture that is new or changed since its upload still goes up.
    upload = (not no_commit and not no_push and not no_pr and host == "github" and shutil.which("gh") is not None
              and upload_media_enabled(target))
    by_hand = upload and hosts.is_server(hosts.web_host(remote) or hosts.GITHUB)
    upload = upload and not by_hand and gh_can_attach()
    text, media = pr_media.apply(agent_dir, strip_agent_attribution(text), spec, upload=upload)
    from android_workflow import perf

    # A Compose change or a performance ticket: its table (base → this change) goes in the PR as `### Performance`.
    perf_config = agent_dir.parent / "_cache" / "project-config.json"
    try:
        device = (json.loads(perf_config.read_text(encoding="utf-8")).get("device") or {}) if perf_config.is_file() else {}
    except ValueError:
        device = {}
    if perf.report(agent_dir, device).get("status") in {"ok", "regressions", "partial"}:
        text = perf.pr_section(text, agent_dir)
    if media:
        result["media"] = media
        if media["unpaired"]:
            warnings.append("captures without a pair (use the same --name in before and after): "
                            + ", ".join(media["unpaired"]))
    ticket_id = None if is_local_ticket(ticket.get("id")) else ticket.get("id")
    if ticket_id:
        from android_workflow.review import ticket_url, tickets_config

        text, linked = link_ticket(text, ticket_id, (spec.get("ticket") or {}).get("url")
                                   or ticket_url(str(ticket_id), tickets_config(target)))
        if linked:
            result["ticket_linked"] = linked
    if template_text is not None:
        from android_workflow.cli import source_changes
        from android_workflow.decide import visual

        text, checklist = normalize_checklist(
            text, template_text, ticket_id,
            visual(spec), source_changes(target), checklist_evidence(agent_dir, device))
        if checklist:
            result["checklist"] = checklist
    plan_path = agent_dir / "plan.md"
    disclosures = pull_request_disclosures(gate, state, text,
                                           plan_path.read_text(encoding="utf-8") if plan_path.is_file() else "")
    if disclosures:
        text = text.rstrip() + "\n\n" + "\n".join(disclosures) + "\n"
    credit = attribution(target)
    if credit["pull_request"] and credit["footer"]:
        text = with_footer(text, credit["footer"])
        result["attribution"] = credit["footer"]
    body_file.write_text(text, encoding="utf-8")
    result["disclosures_added"] = disclosures

    paths, left_out = stage_plan(target)
    if left_out:
        warnings.append(f"left out {len(left_out)} untracked non-source file(s): {', '.join(left_out[:8])}")
    if no_commit:
        result.update({"stage": paths, "committed": False, "warnings": warnings})
        return result

    if paths:
        add_paths(target, paths)
        staged = set(git(target, "diff", "--cached", "--name-only").stdout.splitlines())
        stray = sorted(staged - set(paths))
        if stray:
            git(target, "reset", "-q", "--", *stray)
            raise ValueError(f"unrelated files were already staged and were unstaged: {', '.join(stray[:8])}")
        message = agent_dir / "commit-message.txt"
        body_lines = [line for line in (body or "").strip().splitlines()[:3]]
        message.write_text(with_trailer(subject + ("\n\n" + "\n".join(body_lines) if body_lines else ""),
                                        credit["trailer"] if credit["pull_request"] else ""), encoding="utf-8")
        committed = git(target, "commit", "-F", str(message), timeout=900)
        if committed.returncode != 0:
            raise ValueError(f"git commit failed (hooks run here): {tail(committed.stdout + committed.stderr, 15)}")
        result["committed"] = True
    else:
        ahead = git(target, "rev-list", "--count", f"origin/{base_name}..HEAD").stdout.strip() or "0"
        if int(ahead) == 0:
            raise ValueError("nothing to commit and the branch has no commits beyond the base")
        result["committed"] = False
        warnings.append("nothing left to stage; delivering the commits already on the branch")
    message_text = git(target, "log", "-1", "--format=%B").stdout
    # Only the project's own trailer (when `attribution` is on) survives; anything else an agent or hook added goes.
    wanted = with_trailer(message_text, credit["trailer"] if credit["pull_request"] else "")
    if wanted.strip() != message_text.strip():
        cleaned = agent_dir / "commit-message.txt"
        cleaned.write_text(wanted, encoding="utf-8")
        git(target, "commit", "--amend", "-F", str(cleaned), "--no-edit")
        warnings.append("removed tool attribution from the commit message before pushing")
    result["sha"] = git(target, "rev-parse", "HEAD").stdout.strip()
    result["files"] = [line for line in git(target, "show", "--name-only", "--format=", "HEAD").stdout.splitlines() if line]

    if no_push:
        result.update({"pushed": False, "warnings": warnings, "duration_seconds": round(time.monotonic() - started, 1)})
        write_json(agent_dir / "delivery.json", result)
        return result
    pushed = git(target, "push", "-u", "origin", branch, timeout=900)
    if pushed.returncode != 0:
        raise ValueError(
            "push failed (a pre-push hook or a rejected update; never force-pushed): "
            f"{tail(pushed.stdout + pushed.stderr, 20)}"
        )
    result["pushed"] = True

    if no_pr:
        result.update({"pr": None, "warnings": warnings, "duration_seconds": round(time.monotonic() - started, 1)})
        write_json(agent_dir / "delivery.json", result)
        return result
    draft = bool((state.get("draft") or {}).get("issues"))
    pr = open_pull_request(
        target, host, remote, branch, base_name, subject, body_file, timeout=300, draft=draft, keep_body=keep_body,
        attach=upload,
        refresh_media=(lambda live: pr_media.apply(agent_dir, live, spec, upload=True)[0])
        if keep_body and upload and media else None,
    )
    open_already = (earlier.get("pr") or {}).get("url")
    if pr.get("missing") and open_already:  # the push updated it: its record stays, so the watch can go on
        raise ValueError(f"the commit is pushed to {open_already}, but its description was not updated: {pr['missing']}")
    result["pr"] = pr
    if keep_body and pr.get("media_refreshed"):
        # New captures mean the screen changed: the prose kept as it is may still describe the old one.
        result["description"] = {"check": True, "then": DESCRIPTION_CHECK}
    add_team(target, host, pr, branch, warnings)
    if keep_body and host == "github" and pr.get("status") == "updated" and not pr.get("draft"):
        rerequest_reviewers(target, pr, warnings)
    if media and pr.get("attached"):
        media["uploaded"] = len(pr_media.record(agent_dir, body_file.read_text(encoding="utf-8")))
    body_sent = pr.get("body") != "kept" or bool(pr.get("media_refreshed"))
    if media and host == "github" and pr.get("status") in {"created", "updated"} and body_sent:
        shown = _videos_as_players(target, agent_dir, body_file, branch)
        if shown:
            media["video_players"] = shown
    if pr.get("attach_warning"):
        warnings.append(pr["attach_warning"])
    if media and by_hand and pr.get("status") in {"created", "updated"}:
        media["shown"] = pr_media.fingerprint(agent_dir)
        if media["shown"] != (earlier.get("media") or {}).get("shown"):
            warnings.append("captures were not uploaded (`gh` cannot attach files on GitHub Enterprise Server); "
                            "drag them into the PR")
    uploaded_all = media and media.get("upload") and not pr.get("attach_warning")
    if media and not uploaded_all and pr.get("status") in {"created", "updated"} and body_sent:
        media["opened"] = pr_media.reveal(media["folder"])  # one drag away for the Before/After cells
    result["warnings"] = warnings
    result["duration_seconds"] = round(time.monotonic() - started, 1)
    write_json(agent_dir / "delivery.json", result)
    return result

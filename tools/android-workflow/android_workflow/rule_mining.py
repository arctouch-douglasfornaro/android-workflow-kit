"""Candidates for review rules, collected a little at a time and kept on this machine.

Two sources feed one store per repository (`~/.cache/android-workflow/review-rules/<repo id>/`,
`$AW_RULES_DIR` moves the parent):

- `review`: the findings of our Reviewer, from the `review.json` of every run of the app. `finish` and
  the cleanup of a worktree copy them in (no network), so they outlive the worktree.
- `team`: the human inline comments on the repository's pull requests, fetched with `gh api` from the
  cursor `collected_until` on: a collect three days after the last one reads three days. With no cursor
  the first collect goes back `rules.backfill_days` days (default 90). The cursor moves only after the
  rows are written; every row has the comment's id, so reading a window twice adds nothing.

`comments.jsonl` keeps the text (redacted, mentions replaced, at most 500 characters), the file and the
PR: never the author. Rows older than 180 days are dropped. `state.json` keeps the cursor and the developer's
decisions: `patterns` hides a term that was accepted or rejected until a new occurrence comes in after
the decision.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

STORE_ENV = "AW_RULES_DIR"
COMMENTS_FILE = "comments.jsonl"
STATE_FILE = "state.json"
RETENTION_DAYS = 180
BACKFILL_DAYS = 90
MAX_TEXT = 500
DECISIONS = ("accepted", "rejected")
# A GitHub mention (`@login`, `@org/team`): a lowercase or hyphenated handle. Kotlin annotations start upper
# case, except the use-site targets below.
MENTION = re.compile(r"(?<![\w`/.])@([a-z0-9][A-Za-z0-9-]*(?:/[A-Za-z0-9_.-]+)?|[A-Za-z0-9]+-[A-Za-z0-9-]+)")
ANNOTATION_TARGETS = frozenset({"get", "set", "param", "field", "file", "property", "receiver", "setparam",
                                "delegate", "all"})
NOISE = re.compile(r"^\W*(?:done|fixed|thanks?|thank you|ok(?:ay)?|lgtm|nice|good catch|updated|addressed|"
                   r"agreed|sounds good|will do|\+1|👍)\W*$", re.I)


# --- files -------------------------------------------------------------------------------------


def store_root() -> Path:
    configured = os.environ.get(STORE_ENV)
    if configured:
        return Path(configured).expanduser()
    from android_workflow.paths import state_home

    return state_home() / "review-rules"


def store_dir(target: Path) -> Path:
    from android_workflow.base import repository

    repo = repository(target)
    if not repo:
        raise ValueError(f"{target} is not a git repository")
    return store_root() / repo["id"]


def _rows(path: Path) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("id"):
            out.append(value)
    return out


def _write_rows(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows),
                    encoding="utf-8")
    temp.replace(path)


def _state(folder: Path) -> dict[str, Any]:
    try:
        value = json.loads((folder / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_state(folder: Path, state: dict[str, Any]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    temp = folder / (STATE_FILE + ".tmp")
    temp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(folder / STATE_FILE)


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(value: str | None) -> float | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _clean(text: str) -> str:
    from android_workflow.redaction import redact

    text = re.sub(r"```suggestion.*?```", "[suggested change]", str(text or ""), flags=re.S)
    text = " ".join(text.split())
    text = MENTION.sub(lambda m: m.group(0) if m.group(1) in ANNOTATION_TARGETS else "@someone", text)
    return redact(text)[0][:MAX_TEXT]


def backfill_days(target: Path) -> int:
    """`rules.backfill_days` of TARGET's config, else of its main checkout's; default 90."""
    from android_workflow.options import home

    for path in (target / ".ai" / "android-workflow.json", home(target) / ".ai" / "android-workflow.json"):
        try:
            section = json.loads(path.read_text(encoding="utf-8")).get("rules")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(section, dict) and section.get("backfill_days") is not None:
            try:
                return max(1, int(section["backfill_days"]))
            except (TypeError, ValueError):
                break
    return BACKFILL_DAYS


# --- sources -----------------------------------------------------------------------------------


def review_rows(target: Path) -> list[dict[str, Any]]:
    """Our Reviewer's findings of every run of the app still on disk."""
    from android_workflow.review_rules import findings_of, review_files

    rows = []
    for run, path in review_files(target):
        try:
            at = round(path.stat().st_mtime, 3)
        except OSError:
            continue
        for item in findings_of(run, path):
            rows.append({"id": f"review:{run}:{item['id']}", "source": "review", "run": run, "at": at,
                         "kind": item["kind"], "file": item.get("file"), "text": _clean(item["text"])})
    return rows


def _gh_comments(target: Path, since: str) -> list[dict[str, Any]]:
    """Inline review comments of the repository created or edited since `since` (one paginated call)."""
    from android_workflow.watch import _gh, _remote, github_env

    _, repo = _remote(target)
    env = github_env(target)
    jq = ('.[] | {id, reply: .in_reply_to_id, bot: (.user.type == "Bot" or (.user.login // "" | endswith("[bot]"))), '
          'path, line: (.line // .original_line), created_at, body, url: .html_url, pr: .pull_request_url}')
    done = _gh(["api", "--paginate", "-X", "GET", f"repos/{repo}/pulls/comments", "-f", "sort=created",
                "-f", "direction=asc", "-f", "per_page=100", "-f", f"since={since}", "--jq", jq],
               env=env, timeout=900, cwd=target)
    if done.returncode != 0:
        raise ValueError(f"gh api failed: {(done.stderr or done.stdout).strip()[-300:]}")
    out = []
    for line in done.stdout.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def team_rows(comments: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Human comments that can carry a rule: no bot, no reply, no one-word acknowledgement."""
    rows = []
    for item in comments:
        if item.get("bot") or item.get("reply") or not item.get("id"):
            continue
        text = _clean(item.get("body") or "")
        if len(text) < 15 or NOISE.match(text):
            continue
        pr = str(item.get("pr") or "").rstrip("/").rsplit("/", 1)[-1]
        at = _seconds(item.get("created_at")) or time.time()
        file = item.get("path")
        if file and item.get("line"):
            file = f"{file}:{item['line']}"
        rows.append({"id": f"team:{item['id']}", "source": "team", "run": f"pr#{pr}" if pr else "pr",
                     "at": round(at, 3), "file": file, "text": text, "url": item.get("url")})
    return rows


# --- collect -----------------------------------------------------------------------------------


def collect(target: Path, backfill: int | None = None, local_only: bool = False, now: float | None = None,
            fetch: Callable[[Path, str], list[dict[str, Any]]] | None = None) -> dict[str, Any]:
    """Add what is new since the last collect: the runs' findings, and (unless `local_only`) the team's
    comments from the cursor on. A failed fetch keeps the cursor and the rows already there."""
    from android_workflow.review_rules import main_checkout

    main = main_checkout(target)
    folder = store_dir(main)
    now = time.time() if now is None else now
    path = folder / COMMENTS_FILE
    rows = {row["id"]: row for row in _rows(path)}
    before = set(rows)
    added = {"review": 0, "team": 0}
    for row in review_rows(main):
        if row["id"] not in rows:
            rows[row["id"]] = row
            added["review"] += 1
    state = _state(folder)
    result: dict[str, Any] = {"store": str(folder)}
    if not local_only:
        since = state.get("collected_until") or _iso(now - (backfill or backfill_days(main)) * 86400)
        result["since"] = since
        try:
            fetched = (fetch or _gh_comments)(main, since)
        except Exception as error:  # noqa: BLE001 - the local rows are still kept
            result["team_error"] = str(error)[:300]
        else:
            for row in team_rows(fetched):
                if row["id"] not in rows:
                    rows[row["id"]] = row
                    added["team"] += 1
            result["team_comments_read"] = len(fetched)
    cutoff = now - RETENTION_DAYS * 86400
    kept = sorted((row for row in rows.values() if float(row.get("at") or now) >= cutoff),
                  key=lambda row: (float(row.get("at") or 0), row["id"]))
    if set(row["id"] for row in kept) != before or not path.exists():
        _write_rows(path, kept)
    if not local_only and "team_error" not in result:
        state["collected_until"] = _iso(now)  # only once the rows are on disk
        _save_state(folder, state)
    result.update({"added": added, "rows": len(kept), "dropped_old": len(rows) - len(kept),
                   "collected_until": state.get("collected_until")})
    return result


def auto_collect(target: Path) -> dict[str, Any] | None:
    """The local part of `collect`, from a command's end: never raises, never touches the network."""
    try:
        return collect(target, local_only=True)
    except Exception as error:  # noqa: BLE001
        return {"status": "error", "why": type(error).__name__}


def stored_rows(target: Path) -> list[dict[str, Any]]:
    try:
        return _rows(store_dir(target) / COMMENTS_FILE)
    except ValueError:
        return []


# --- decisions ---------------------------------------------------------------------------------


def decisions(target: Path) -> dict[str, dict[str, Any]]:
    try:
        found = _state(store_dir(target)).get("decisions")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def decide(target: Path, term: str, decision: str, rule: str | None = None, now: float | None = None) -> dict[str, Any]:
    """The developer's call on a candidate, by its term: `patterns` stops proposing it until a new
    occurrence comes in after `at`."""
    if decision not in DECISIONS:
        raise ValueError(f"--decision must be one of {', '.join(DECISIONS)}")
    term = str(term or "").strip()
    if not term:
        raise ValueError("rules decide needs --term")
    if decision == "accepted" and not rule:
        raise ValueError("an accepted candidate names the rule that covers it: --rule ID")
    folder = store_dir(target)
    state = _state(folder)
    entry = {"decision": decision, "at": round(time.time() if now is None else now, 3)}
    if rule:
        entry["rule"] = rule
    state.setdefault("decisions", {})[term] = entry
    _save_state(folder, state)
    return {"term": term, **entry, "store": str(folder)}

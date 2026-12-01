"""Review precision: which human review comments our Reviewer had already raised, and which it missed.

Each review round leaves its findings in the run's `review-findings.jsonl` (the ledger): android-review
when it posts (`mode: pr`, pinned to the reviewed head), android-workflow when the Reviewer's stage is
logged (`mode: workflow`, a working tree before any PR commit, so no head). Once the PR is merged or
closed (`CLI review finish`, the end of `CLI review wait`, `CLI pr finish`), `measure` reads every
inline comment on the PR and keeps the human ones: no bot, no reply, not the PR's author, not part of a
review we posted (matched by review id, never by signature). Each is matched to a finding of a round
that came before it, by path and line (±3 on both sides):

- `caught`: a finding on the same head the human commented on;
- `caught_other_head`: a finding on another head (or a workflow round, which has none);
- `missed`: nothing of ours near it, on a head we reviewed (any head for a workflow round);
- `unreviewed_head`: nothing near it, on a commit android-review never reviewed (code pushed after);
- `before_review`: written before our first round.

Recall is caught (both kinds) over caught plus missed; the last two are counted apart and stay out of it.

Results go to the machine-wide store (`~/.cache/android-workflow/review-precision/`), so they outlive
the run's worktree: `comments.jsonl` (one line per comment URL; a URL already there is never written
again) and `runs.jsonl` (one line per measured PR: findings by severity, comments the developer dropped,
event overrides, tokens). No comment text, author or file path is stored. `CLI review stats` sums them
by repository and mode.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

LEDGER_FILE = "review-findings.jsonl"
STORE_NAME = "review-precision"
COMMENTS_FILE = "comments.jsonl"
RUNS_FILE = "runs.jsonl"
WINDOW = 3  # lines around a finding and a comment that still count as the same place
VERDICTS = ("caught", "caught_other_head", "missed", "unreviewed_head", "before_review")
SEVERITIES = ("blocking", "concern", "nit")


# --- files -------------------------------------------------------------------------------------


def _lines(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            out.append(value)
    return out


def _append(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    rows = list(rows)
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def store_dir(store: Path | None = None) -> Path:
    if store is not None:
        return store
    from android_workflow.paths import state_home

    return state_home() / STORE_NAME


# --- the ledger of our findings ----------------------------------------------------------------


def _entry(item: dict[str, Any], inline: set[str]) -> dict[str, Any]:
    return {"id": item["id"], "severity": item.get("severity"), "source": item.get("source"),
            "path": item.get("path"), "line": item.get("line"), "inline": item["id"] in inline}


def record_round(agent_dir: Path, mode: str, head: str | None, inline: Iterable[str] = (),
                 at: float | None = None) -> int:
    """This round's findings into the run's ledger. Never fails the command that calls it."""
    try:
        from android_workflow.review import _findings

        findings = _findings(agent_dir)
    except Exception:  # noqa: BLE001 - bookkeeping only
        return 0
    kept = {str(x) for x in inline}
    row = {"at": round(at if at is not None else time.time(), 3), "mode": mode, "head": head,
           "findings": [_entry(item, kept) for item in findings]}
    try:
        _append(agent_dir / LEDGER_FILE, [row])
    except OSError:
        return 0
    return len(row["findings"])


def rounds(agent_dir: Path, mode: str) -> list[dict[str, Any]]:
    """The ledger; a run from before the ledger existed gets one round rebuilt from what it kept."""
    found = [row for row in _lines(agent_dir / LEDGER_FILE) if isinstance(row.get("findings"), list)]
    if found:
        return found
    try:
        from android_workflow.review import _findings

        findings = _findings(agent_dir)
    except Exception:  # noqa: BLE001
        return []
    if not findings:
        return []
    if mode == "pr":
        state = _lines_json(agent_dir / "review-state.json")
        posted = [p for p in state.get("posted") or [] if isinstance(p, dict) and p.get("at")]
        if not posted:
            return []
        draft = _lines_json(agent_dir / "review-draft.json")
        inline = {str(c.get("finding")) for c in draft.get("comments") or [] if isinstance(c, dict)}
        return [{"at": float(posted[0]["at"]), "mode": mode, "head": posted[-1].get("head"), "rebuilt": True,
                 "findings": [_entry(item, inline) for item in findings]}]
    return [{"at": 0.0, "mode": mode, "head": None, "rebuilt": True,
             "findings": [_entry(item, set()) for item in findings]}]


def _lines_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# --- matching ----------------------------------------------------------------------------------


def _is_bot(comment: dict[str, Any]) -> bool:
    user = comment.get("user") or {}
    return user.get("type") == "Bot" or str(user.get("login") or "").endswith("[bot]")


def human_comments(comments: list[dict[str, Any]], pr_author: str | None,
                   our_reviews: Iterable[Any]) -> list[dict[str, Any]]:
    """Inline comments (REST shape) a person wrote on their own: no bot, reply, PR author or review of ours."""
    ours = {str(x) for x in our_reviews if x is not None}
    kept = []
    for comment in comments:
        login = str((comment.get("user") or {}).get("login") or "")
        if (_is_bot(comment) or comment.get("in_reply_to_id") or (pr_author and login == pr_author)
                or str(comment.get("pull_request_review_id")) in ours or not comment.get("html_url")):
            continue
        kept.append(comment)
    return kept


def _span(comment: dict[str, Any]) -> tuple[int, int] | None:
    end = comment.get("original_line") or comment.get("line")
    if not isinstance(end, int):
        return None
    start = comment.get("original_start_line") or comment.get("start_line") or end
    return (min(start, end), max(start, end)) if isinstance(start, int) else (end, end)


def _near(finding: dict[str, Any], span: tuple[int, int] | None) -> bool:
    line = finding.get("line")
    if span is None or not isinstance(line, int):
        return span is None and not isinstance(line, int)  # file-level only with file-level
    return span[0] - WINDOW <= line <= span[1] + WINDOW


def classify(comment: dict[str, Any], ledger: list[dict[str, Any]]) -> dict[str, Any]:
    """`caught` / `caught_other_head` / `missed` for one human comment, against rounds that came before it."""
    from android_workflow.watch import _epoch

    when = _epoch(comment.get("created_at")) or float("inf")
    head = comment.get("original_commit_id") or comment.get("commit_id")
    span = _span(comment)
    best: tuple[str, dict[str, Any], dict[str, Any]] | None = None
    for row in ledger:
        if float(row.get("at") or 0) > when:
            continue  # a finding raised after the human said it is not a catch
        for finding in row.get("findings") or []:
            if finding.get("path") != comment.get("path") or not _near(finding, span):
                continue
            verdict = "caught" if row.get("head") and row.get("head") == head else "caught_other_head"
            if best is None or (verdict == "caught" and best[0] != "caught"):
                best = (verdict, finding, row)
    if best is None:
        starts = [float(row.get("at") or 0) for row in ledger]
        if not starts or when < min(starts):
            return {"verdict": "before_review"}
        heads = {row.get("head") for row in ledger}
        if None not in heads and head not in heads:
            return {"verdict": "unreviewed_head"}
        return {"verdict": "missed"}
    verdict, finding, _ = best
    return {"verdict": verdict, "finding": finding.get("id"), "severity": finding.get("severity"),
            "source": finding.get("source"), "inline": bool(finding.get("inline"))}


# --- measuring a PR ----------------------------------------------------------------------------


def _decode_pages(text: str) -> list[Any]:
    """`gh api --paginate` prints one JSON array per page, back to back."""
    decoder = json.JSONDecoder()
    out: list[Any] = []
    index = 0
    text = text.strip()
    while index < len(text):
        value, end = decoder.raw_decode(text, index)
        out.extend(value if isinstance(value, list) else [value])
        index = end
        while index < len(text) and text[index].isspace():
            index += 1
    return out


def _edits(agent_dir: Path) -> dict[str, int]:
    dropped = changed = 0
    for row in _lines(agent_dir / "review-decisions.jsonl"):
        edit = row.get("edit")
        if isinstance(edit, dict):
            dropped += len(edit.get("dropped") or [])
            changed += 1 if edit.get("event") else 0
    return {"dropped": dropped, "event_changed": changed}


def _tokens(agent_dir: Path) -> int:
    stages = (_lines_json(agent_dir / "stage-metrics.json").get("stages")) or {}
    return sum(int(item.get("tokens") or 0) for item in stages.values() if isinstance(item, dict))


def run_summary(agent_dir: Path, ledger: list[dict[str, Any]]) -> dict[str, Any]:
    """Our findings (each distinct id and head once), the developer's edits and the tokens."""
    seen: dict[tuple[Any, Any], dict[str, Any]] = {}
    for row in ledger:
        for finding in row.get("findings") or []:
            seen[(row.get("head"), finding.get("id"))] = finding
    severity = Counter(str(f.get("severity")) for f in seen.values())
    return {"rounds": len(ledger), "findings": {s: severity.get(s, 0) for s in SEVERITIES},
            "inline": sum(1 for f in seen.values() if f.get("inline")), **_edits(agent_dir),
            "tokens": _tokens(agent_dir)}


def measure_pr(agent_dir: Path, mode: str, repo: str, pr: dict[str, Any], comments: list[dict[str, Any]],
               our_reviews: Iterable[Any], store: Path | None = None, viewer: str | None = None) -> dict[str, Any]:
    """Classify a closed PR's human comments and record them. Idempotent by comment URL. Pure but for the store."""
    folder = store_dir(store)
    ledger = rounds(agent_dir, mode)
    known = {row.get("url") for row in _lines(folder / COMMENTS_FILE)}
    author = str((pr.get("user") or {}).get("login") or "") or None
    humans = human_comments(comments, author, our_reviews)
    now = int(time.time())
    new_rows = []
    counts: Counter[str] = Counter()
    for comment in humans:
        result = classify(comment, ledger)
        counts[result["verdict"]] += 1
        if comment["html_url"] in known:
            continue
        known.add(comment["html_url"])
        login = str((comment.get("user") or {}).get("login") or "")
        new_rows.append({"url": comment["html_url"], "repo": repo, "pr": pr.get("number"), "mode": mode,
                         "at": now, "by_viewer": bool(viewer and login == viewer), **result})
    _append(folder / COMMENTS_FILE, new_rows)
    runs = [row for row in _lines(folder / RUNS_FILE)
            if (row.get("repo"), row.get("pr"), row.get("mode")) == (repo, pr.get("number"), mode)]
    summary = {"repo": repo, "pr": pr.get("number"), "mode": mode, "state": "merged" if pr.get("merged_at") else "closed",
               "at": now, **run_summary(agent_dir, ledger),
               "human": {v: counts.get(v, 0) for v in VERDICTS}}
    if not runs and ledger:  # a run that never reviewed anything measures nothing
        _append(folder / RUNS_FILE, [summary])
    return {"status": "measured", "repo": repo, "pr": pr.get("number"), "mode": mode, "rounds": len(ledger),
            "human_comments": len(humans), "new": len(new_rows), **{v: counts.get(v, 0) for v in VERDICTS},
            "already_measured": bool(runs) or None}


def measure(target: Path, agent_dir: Path, mode: str, number: int, store: Path | None = None) -> dict[str, Any]:
    """Read the PR from GitHub and measure it. Only a merged or closed PR: the story is over."""
    from android_workflow.watch import _gh, _remote, github_env

    _, repo = _remote(target)
    env = github_env(target)
    result = _gh(["api", f"repos/{repo}/pulls/{number}"], env=env)
    if result.returncode != 0:
        return {"status": "failed", "reason": (result.stderr or result.stdout).strip()[-400:]}
    pr = json.loads(result.stdout or "{}")
    if pr.get("state") == "open":
        return {"status": "open", "pr": number, "next": "measured once the PR is merged or closed"}
    listed = _gh(["api", "--paginate", f"repos/{repo}/pulls/{number}/comments?per_page=100"], env=env)
    if listed.returncode != 0:
        return {"status": "failed", "reason": (listed.stderr or listed.stdout).strip()[-400:]}
    comments = [c for c in _decode_pages(listed.stdout or "") if isinstance(c, dict)]
    state = _lines_json(agent_dir / "review-state.json")
    ours = [p.get("id") for p in state.get("posted") or [] if isinstance(p, dict)]
    viewer = _gh(["api", "user", "--jq", ".login"], env=env).stdout.strip() or None
    return measure_pr(agent_dir, mode, repo, pr, comments, ours, store, viewer)


def measure_safe(target: Path, agent_dir: Path | None, mode: str, number: int | None) -> dict[str, Any] | None:
    """`measure` from a command that ends a PR: never raises, never blocks the cleanup."""
    if agent_dir is None or not number or not agent_dir.is_dir():
        return None
    try:
        return measure(target, agent_dir, mode, int(number))
    except Exception as error:  # noqa: BLE001 - bookkeeping only
        return {"status": "failed", "reason": str(error)[:300]}


def review_run_dir(main: Path, number: int) -> Path | None:
    """The android-review run of PR N: in a review worktree, the main checkout, or the archive."""
    from android_workflow.paths import WORKFLOW_ROOT
    from android_workflow.review import run_id

    slug = run_id(number)
    places = [main]
    try:
        from android_workflow.cleanup import worktrees

        places += [item["path"] for item in worktrees(main)]
    except Exception:  # noqa: BLE001
        pass
    for place in places:
        folder = Path(place) / WORKFLOW_ROOT / slug
        if (folder / "review-state.json").is_file():
            return folder
    try:
        from android_workflow.cleanup import ARCHIVE_NAME

        archived = main / WORKFLOW_ROOT / ARCHIVE_NAME / slug
        return archived if archived.is_dir() else None
    except ImportError:
        return None


# --- stats -------------------------------------------------------------------------------------


def stats(store: Path | None = None, repo: str | None = None, mode: str | None = None,
          since_days: float | None = None) -> dict[str, Any]:
    folder = store_dir(store)
    since = time.time() - since_days * 86400 if since_days else 0

    def keep(row: dict[str, Any]) -> bool:
        return ((not repo or row.get("repo") == repo) and (not mode or row.get("mode") == mode)
                and float(row.get("at") or 0) >= since)

    runs = [row for row in _lines(folder / RUNS_FILE) if keep(row)]
    comments = [row for row in _lines(folder / COMMENTS_FILE) if keep(row)]
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in runs:
        group = groups.setdefault((str(row.get("repo")), str(row.get("mode"))), {
            "runs": 0, "findings": Counter(), "inline": 0, "dropped": 0, "event_changed": 0, "tokens": 0,
            "human": Counter(), "caught_by_severity": Counter()})
        group["runs"] += 1
        group["findings"].update({k: int(v or 0) for k, v in (row.get("findings") or {}).items()})
        for key in ("inline", "dropped", "event_changed", "tokens"):
            group[key] += int(row.get(key) or 0)
    for row in comments:
        group = groups.get((str(row.get("repo")), str(row.get("mode"))))
        if group is None:
            continue
        group["human"][row.get("verdict")] += 1
        if row.get("verdict") != "missed":
            group["caught_by_severity"][str(row.get("severity"))] += 1
    out = []
    for (name, kind), group in sorted(groups.items()):
        human = {v: group["human"].get(v, 0) for v in VERDICTS}
        caught = human["caught"] + human["caught_other_head"]
        drafted = group["inline"] + group["dropped"]
        out.append({
            "repo": name, "mode": kind, "runs": group["runs"],
            "findings": {s: group["findings"].get(s, 0) for s in SEVERITIES},
            "dropped": group["dropped"], "dismiss_rate": round(group["dropped"] / drafted, 3) if drafted else None,
            "event_changed": group["event_changed"],
            "human_comments": human, "recall": round(caught / (caught + human["missed"]), 3)
            if caught + human["missed"] else None,
            "caught_by_severity": {s: group["caught_by_severity"].get(s, 0) for s in SEVERITIES},
            "tokens_per_run": int(group["tokens"] / group["runs"]) if group["runs"] else 0,
        })
    return {"status": "ok", "store": str(folder), "groups": out,
            **({"note": "nothing measured yet: a PR is measured once it is merged or closed"} if not out else {})}

"""The device and render captures that prove a problem, shown in the review Android Review posts.

GitHub's API takes no file with a review, only `gh pr comment --attach` does. So `upload` puts the files in
one PR comment, reads their URLs back, and `block` writes the media with those URLs under the inline comment
(or in the review body) it proves. `RUN/media-uploads.json` keeps each URL by content hash, so a retry never
uploads a file twice. Only our own captures (`RUN/media/{before,after}`) go up, never the PR author's media.
"""

from __future__ import annotations

import html
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from android_workflow import hosts, pr_media

MAX_PER_PROBLEM = 3  # captures (each with its before) one problem shows
MAX_ITEMS = 6  # problems of one review that show media
CAPTURE_REF = re.compile(r"\b(?:before|after)/([\w .-]+?)\.(?:png|jpe?g|webp|mp4|webm)\b", re.I)
ASSET = re.compile(r"https://[\w.-]+/user-attachments/assets/[\w-]+")
COMMENT_ID = re.compile(r"#issuecomment-(\d+)")
BODY_FILE = "review-evidence.md"
READ_TRIES, READ_WAIT = 5, 1.5  # GitHub may not serve a comment yet right after it was posted
WIDTH = 320  # a phone screenshot at full size fills the whole comment


def ac_ids(value: Any) -> list[str]:
    """A finding's `ac` field (an id or a list of ids), upper case."""
    return [str(item).strip().upper() for item in (value if isinstance(value, list) else [value]) if str(item or "").strip()]


def frame_names(value: Any) -> list[str]:
    """The capture names of render frames, however the analyst wrote them (`empty`, `render-empty.png`, a path)."""
    names = [re.sub(r"\.(png|jpe?g|webp)$", "", str(item).strip().rsplit("/", 1)[-1], flags=re.I)
             for item in (value if isinstance(value, list) else [value]) if str(item or "").strip()]
    return [name if name.startswith("render-") else f"render-{name}" for name in names]


def _flow_names(target: Path, ac: str) -> list[str]:
    """The captures of the flows that name `ac` in `# aw-ac:`; a failed flow's clip counts."""
    from android_workflow.replay import declared_names, flows
    from android_workflow.video import flow_acs

    names: list[str] = []
    for flow in flows(target):
        source = flow if flow.suffix != ".sh" else next(
            (flow.with_suffix(ext) for ext in (".yaml", ".yml") if flow.with_suffix(ext).is_file()), flow)
        if ac in flow_acs(source):
            names += declared_names(flow)
    return names


def _report_names(report: str, ac: str) -> list[str]:
    """The captures the report's own line about `ac` names."""
    return [name for line in report.splitlines() if re.search(rf"\b{re.escape(ac)}\b", line, re.I)
            for name in CAPTURE_REF.findall(line)]


def _pick(rows: list[dict[str, Any]], names: list[str], kind: str | None) -> list[dict[str, Any]]:
    """The rows called `names` that show the new build: only `kind` when it has one."""
    wanted = list(dict.fromkeys(names))
    found = [row for name in wanted for row in rows if row["name"] == name and row["after"]]
    have = {row["name"] for row in found}
    found += [row for name in wanted if name not in have
              for row in rows if row["name"] == f"failure-{name}" and row["after"]]
    return ([row for row in found if row["kind"] == kind] or found)[:MAX_PER_PROBLEM]


def collect(target: Path, agent_dir: Path, findings: list[dict[str, Any]], failed: dict[str, str], report: str,
            kinds: dict[str, str], rendered: dict[str, list[str]]) -> list[dict[str, Any]]:
    """What the review shows: one item per problem a capture proves. `failed` is each AC the device or the
    renders saw fail (id → text), `kinds` the capture each AC asks for (video | still), `rendered` the
    render frames of an AC. An AC an inline or listed finding already carries is not repeated in the body."""
    rows = pr_media.captures(agent_dir)
    media = agent_dir / "media"
    rows = [{**row, "before": row["before"] if _ours(media, row["before"]) else None} for row in rows
            if _ours(media, row["after"])]
    if not rows:
        return []
    want = {"video": "video", "still": "image"}

    def of_ac(ac: str) -> list[dict[str, Any]]:
        names = _report_names(report, ac) + _flow_names(target, ac) + (rendered.get(ac) or [])
        return _pick(rows, names, want.get(kinds.get(ac) or ""))

    items: list[dict[str, Any]] = []
    covered: set[str] = set()

    def add(key: str, title: str, picked: list[dict[str, Any]], finding: str | None) -> bool:
        if not picked or len(items) >= MAX_ITEMS:
            return False
        items.append({"id": f"E{len(items) + 1}", "for": key, "title": title, "finding": finding, "captures": picked,
                      "sha256": {row[phase]: pr_media._sha(media / row[phase]) for row in picked
                                 for phase in ("before", "after") if row[phase]}})
        return True

    for item in findings:
        if item["severity"] == "nit":
            continue
        broken = [ac for ac in item.get("ac") or [] if ac in failed]
        picked = _pick(rows, item.get("captures") or [], None)
        for ac in broken:
            picked += [row for row in of_ac(ac) if row not in picked]
        if add(item["id"], ", ".join(broken) or item["id"], picked[:MAX_PER_PROBLEM], item["id"]):
            covered.update(broken)
    for ac, text in failed.items():
        if ac not in covered:
            add(ac, f"{ac}: {text}" if text and text != ac else ac, of_ac(ac), None)
    return items


def _ours(media: Path, name: str | None) -> bool:
    """A capture of this run: a real file inside `media/before` or `media/after`, no link that leaves it."""
    if not name or re.search(r"[\s()<>\[\]]", name):  # a name that breaks the Markdown link `gh` rewrites
        return False
    path = (media / name).resolve()
    return path.is_file() and path.parent in {(media / "before").resolve(), (media / "after").resolve()}


def placed(value: dict[str, Any]) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """The draft's items by the inline comment they sit under (its id), and those the body shows."""
    comment_of = {c.get("finding"): c["id"] for c in value.get("comments") or [] if c.get("finding")}
    inline: dict[str, list[dict[str, Any]]] = {}
    body = []
    for item in value.get("evidence") or []:
        where = comment_of.get(item.get("finding"))
        if where:
            inline.setdefault(where, []).append(item)
        else:
            body.append(item)
    return inline, body


def listed(item: dict[str, Any]) -> str:
    """The item as the draft lists it for the developer: which files go up."""
    return ", ".join(f"`media/{row[phase]}`" for row in item["captures"] for phase in ("before", "after") if row[phase])


def files(items: list[dict[str, Any]]) -> dict[str, str]:
    """Capture path → its hash, over `items`, in the order they are shown."""
    return {path: sha for item in items for path, sha in item["sha256"].items()}


def stale(agent_dir: Path, items: list[dict[str, Any]]) -> bool:
    """A capture was taken again (or is gone) since the draft listed it."""
    media = agent_dir / "media"
    return any(not _ours(media, path) or pr_media._sha(media / path) != sha for path, sha in files(items).items())


def _cell(path: str | None, kind: str, urls: dict[str, str]) -> str:
    url = urls.get(path or "")
    if not url:
        return "—"
    if kind == "video":
        return pr_media.video_tag(url)
    return f'<img src="{url}" width="{WIDTH}" alt="{html.escape(Path(str(path)).stem, quote=True)}">'


def block(item: dict[str, Any], urls: dict[str, str]) -> str:
    """The media of one problem as Markdown: a Before/After table when the base has it, else the media alone.
    Empty when nothing of the new build went up."""
    rows = [row for row in item["captures"] if urls.get(row["after"])]
    if not rows:
        return ""
    if not any(urls.get(row["before"] or "") for row in rows):
        return "\n\n".join(_cell(row["after"], row["kind"], urls) for row in rows)
    return "\n".join(["Before (base) | After (this PR)", "---|---",
                      *(f"{_cell(row['before'], row['kind'], urls)} | {_cell(row['after'], row['kind'], urls)}"
                        for row in rows)])


def section(items: list[dict[str, Any]], urls: dict[str, str]) -> str:
    """Several problems, each with its title over its media."""
    parts = []
    for item in items:
        media = block(item, urls)
        if media:
            parts.append(f"{item['title']}\n\n{media}")
    return "\n\n".join(parts)


def upload(agent_dir: Path, items: list[dict[str, Any]], env: dict[str, str], repo: str, number: int,
           head: str) -> dict[str, Any]:
    """Uploads what the ledger does not have yet through one PR comment. Returns `{urls, uploaded, comment?,
    failed?}`; it never raises, since a review without its media still says what is wrong."""
    from android_workflow.delivery import gh_can_attach
    from android_workflow.watch import _gh

    media, wanted = agent_dir / "media", files(items)
    known = pr_media.ledger(agent_dir)
    urls = {path: known[path]["url"] for path, sha in wanted.items() if (known.get(path) or {}).get("sha256") == sha}
    todo = [path for path in wanted if path not in urls]
    result: dict[str, Any] = {"urls": urls, "uploaded": 0}
    if not todo:
        return result
    host = env.get("GH_HOST") or hosts.GITHUB
    try:
        if hosts.is_server(host):
            return {**result, "failed": "`gh` cannot attach files on GitHub Enterprise Server"}
        if not gh_can_attach():
            return {**result, "failed": "this `gh` has no --attach (2.99 or later has it)"}
        # One line per file, so each URL is read back from its own line whatever form `gh` gives the link.
        lines = [f"{index}. ![{index}](media/{path})" if Path(path).suffix.lower() in pr_media.IMAGE_SUFFIXES
                 else f"{index}. [{index}](media/{path})" for index, path in enumerate(todo, start=1)]
        body_file = agent_dir / BODY_FILE
        body_file.write_text("\n".join(["**Evidence**", "", *lines]) + "\n", encoding="utf-8")
        attach = [arg for path in todo for arg in ("--attach", str((media / path).resolve()))]
        sent = _gh(["pr", "comment", str(number), "-R", repo, "--body-file", str(body_file), *attach], env=env,
                   timeout=600)
        said = (sent.stderr or sent.stdout or "").strip()[-300:]
        comment = COMMENT_ID.search(sent.stdout or "")
        if not comment:
            return {**result, "failed": said or "gh posted no comment"}
        # `gh` posts the comment even when one of its files failed: what is there is what went up.
        api = f"repos/{repo}/issues/comments/{comment.group(1)}"
        result["comment"] = f"https://{host}/{repo}/pull/{number}#issuecomment-{comment.group(1)}"
        found: dict[str, str] = {}
        for attempt in range(READ_TRIES):
            if attempt:
                time.sleep(READ_WAIT)
            read = _gh(["api", api, "--jq", ".body"], env=env)
            for line in (read.stdout or "").splitlines() if read.returncode == 0 else []:
                row = re.match(r"(\d+)\. ", line)
                url = ASSET.search(line)
                if row and url and 0 < int(row.group(1)) <= len(todo):
                    found[todo[int(row.group(1)) - 1]] = url.group(0)
            if len(found) == len(todo) or (sent.returncode and read.returncode == 0):
                break  # all of them, or `gh` said some failed and this is what went up
        urls.update(found)
        known.update({path: {"sha256": wanted[path], "url": url} for path, url in found.items()})
        result["uploaded"] = len(found)
        if not result["uploaded"]:
            _gh(["api", "--method", "DELETE", api], env=env)  # ours, just posted, and it shows nothing
            result.pop("comment")
            return {**result, "failed": said if sent.returncode else "the uploaded files' URLs could not be read"
                    + (f" ({read.stderr.strip()[-200:]})" if read.returncode and read.stderr else "")}
        (agent_dir / pr_media.LEDGER).write_text(json.dumps(known, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        shown = section(items, urls)
        if shown:
            text = f"**Evidence** for the review of {head[:7]}\n\n{shown}"
            _gh(["api", "--method", "PATCH", api, "--input", "-"], env=env, stdin=json.dumps({"body": text}))
        missing = [path for path in todo if path not in urls]
        if missing:
            result["failed"] = "not uploaded: " + ", ".join(missing) + (f" ({said})" if sent.returncode and said else "")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        result["failed"] = str(error)[:300]
    return result

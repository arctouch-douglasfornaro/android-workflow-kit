"""Fill the PR template's screenshot section from this run's captures, by code.

With uploads on (GitHub and a `gh` that has `--attach`), each Before/After cell references the file
under `RUN/media/` (`![name before](media/before/x.png)`; a video is a link) and `gh --attach` uploads
it and swaps the path for the asset URL. `RUN/media-uploads.json` remembers each upload by content
hash, so the next `deliver` reuses the URL and uploads only a capture that changed. Without uploads
each cell names the file and the developer drags it into the PR. The section is rebuilt on every
`deliver`, so it always matches the captures on disk. Rows a person filled (an image URL or tag the
workflow did not upload) are kept as they are; a row the workflow wrote in an earlier round leaves the PR
once its captures are no longer the current ones, even when the upload ledger was lost with its worktree.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from android_workflow.paths import MANIFEST_NAME

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
VIDEO_SUFFIXES = (".mp4", ".webm")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
MEDIA_TITLE = re.compile(r"(?i)screen\s*shot|screenshot|screen\s*recording|visual|video|evidence|before.*after")
SEPARATOR = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
FILLED = re.compile(r"(?i)https?://|<img|<video|!\[")
NONE_LINE = "_No screenshots:"
NO_OPEN_ENV = "ANDROID_WORKFLOW_NO_OPEN"
LEDGER = "media-uploads.json"  # {"before/a.png": {"sha256", "url"}}: what `gh --attach` uploaded
# A markdown image or link with its target: our local `media/...` path, or a URL we uploaded.
REF = re.compile(r"!?\[((?:\\.|[^\]\\])*)\]\(([^)\s]+)\)")
# An uploaded clip shown as a player: `<video src="<asset url>" controls></video>`.
VIDEO_TAG = re.compile(r'<video\s+src="([^"]+)"[^>]*>\s*</video>')
ASSET_URL = re.compile(r"https://[^\s)\"'<>|]+")
UPLOADED = "https://github.com/user-attachments/assets/"
CAPTURE_NAME = re.compile(r"^[A-Za-z0-9._]+(?:-[A-Za-z0-9._]+)+$")  # how the workflow names one: `home-empty-list`


def captures(agent_dir: Path) -> list[dict[str, Any]]:
    """One row per capture name and kind: `{name, kind, before, after}` with paths relative to `media/`."""
    media = agent_dir / "media"
    superseded = _superseded(media)
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for phase in ("before", "after"):
        folder = media / phase
        if not folder.is_dir():
            continue
        for path in sorted(folder.iterdir()):
            suffix = path.suffix.lower()
            if not path.is_file() or suffix not in IMAGE_SUFFIXES + VIDEO_SUFFIXES:
                continue
            kind = "video" if suffix in VIDEO_SUFFIXES else "image"
            row = found.setdefault((path.stem, kind), {"name": path.stem, "kind": kind, "before": None, "after": None})
            row[phase] = f"{phase}/{path.name}"
    return [found[key] for key in sorted(found, key=lambda key: (key[0], key[1] != "image"))
            if found[key]["after"] or key[0] not in superseded]


def _superseded(media: Path) -> set[str]:
    """Names whose `after` an earlier round took and a later one archived: with no new `after`, the `before`
    left on disk pairs with a UI that no longer ships."""
    try:
        history = json.loads((media / MANIFEST_NAME).read_text(encoding="utf-8")).get("history") or []
    except (OSError, ValueError, AttributeError):
        return set()
    return {str(item.get("name")) for entry in history if isinstance(entry, dict)
            for item in entry.get("items") or [] if isinstance(item, dict)}


def _cells(line: str) -> list[str]:
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def _join(cells: list[str], piped: bool) -> str:
    inner = " | ".join(cells)
    return f"| {inner} |" if piped else inner


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ledger(agent_dir: Path) -> dict[str, dict[str, str]]:
    try:
        data = json.loads((agent_dir / LEDGER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {key: value for key, value in data.items() if isinstance(value, dict) and value.get("url")} \
        if isinstance(data, dict) else {}


def _alt(name: str, phase: str, kind: str) -> str:
    text = re.sub(r"[\[\]|\\]", "", f"{name} {phase}")
    return f"{text} (video)" if kind == "video" else text


def _cell(row: dict[str, Any], phase: str, attach: dict[str, Any] | None = None) -> str:
    """A Before/After cell: the file name to drag (no uploads), the uploaded asset when the capture is
    unchanged since it was uploaded, or a `media/...` reference for `gh --attach` to upload."""
    path, kind = row[phase], row["kind"]
    if not path:
        return "—"
    if attach is None:
        return f"`{path}`" + (" (video)" if kind == "video" else "")
    alt = _alt(row["name"], phase, kind)
    known = attach["ledger"].get(path)
    target = known["url"] if known and known.get("sha256") == attach["hashes"].get(path) else f"media/{path}"
    if kind == "video" and target.startswith("https://"):
        return video_tag(target)  # uploaded: a player in the cell
    return f"[{alt}]({target})" if kind == "video" else f"![{alt}]({target})"


def video_tag(url: str) -> str:
    return f'<video src="{url}" controls></video>'



def _ours(line: str, urls: set[str]) -> str:
    """`line` without the references the workflow wrote (local `media/` paths and URLs it uploaded)."""
    line = VIDEO_TAG.sub(lambda m: "" if m.group(1) in urls else m.group(0), line)
    return REF.sub(lambda m: "" if m.group(2).startswith("media/") or m.group(2) in urls else m.group(0), line)


def capture_row(line: str) -> bool:
    """A table row the workflow itself wrote, told by its shape when the ledger does not know its URLs: a
    capture name, then only cells holding `—`, that capture's own reference or an uploaded clip's player."""
    cells = _cells(line)
    if len(cells) < 3 or not CAPTURE_NAME.match(cells[0]):
        return False
    alts = {_alt(cells[0], phase, kind) for phase in ("before", "after") for kind in ("image", "video")}

    def ours(cell: str) -> bool:
        ref, clip = REF.fullmatch(cell), VIDEO_TAG.fullmatch(cell)
        if ref:
            return ref.group(1) in alts and ref.group(2).startswith((UPLOADED, "media/"))
        return bool(clip) and clip.group(1).startswith(UPLOADED) and cell == video_tag(clip.group(1))

    filled = [cell for cell in cells[1:] if cell not in {"", "—"}]
    return bool(filled) and all(ours(cell) for cell in filled)


def dropped(before: str, after: str) -> list[str]:
    """Names of the workflow's capture rows in `before` that `after` no longer has as they were."""
    left = {line.strip() for line in after.split("\n")}
    return sorted({_cells(line)[0] for line in before.replace("\r\n", "\n").split("\n")
                   if capture_row(line) and line.strip() not in left})


def _section(lines: list[str]) -> tuple[int, int] | None:
    """`(heading index, end index)` of the first media heading, ending at the next heading of its level or above."""
    for index, line in enumerate(lines):
        match = HEADING.match(line)
        if match and MEDIA_TITLE.search(match.group(2)):
            level = len(match.group(1))
            for end in range(index + 1, len(lines)):
                other = HEADING.match(lines[end])
                if other and len(other.group(1)) <= level:
                    return index, end
            return index, len(lines)
    return None


def _table(lines: list[str], start: int, end: int) -> tuple[int, int, list[str]] | None:
    """`(header index, end index, header cells)` of the first Before/After table in `lines[start:end]`."""
    for index in range(start, end - 1):
        if "|" not in lines[index] or not SEPARATOR.match(lines[index + 1]):
            continue
        header = _cells(lines[index])
        lowered = [cell.lower() for cell in header]
        if any("before" in cell for cell in lowered) and any("after" in cell for cell in lowered):
            stop = index + 2
            while stop < end and "|" in lines[stop] and lines[stop].strip():
                stop += 1
            return index, stop, header
    return None


def _rows(header: list[str], rows: list[dict[str, Any]], piped: bool,
          attach: dict[str, Any] | None = None) -> list[str]:
    lowered = [cell.lower() for cell in header]
    before = next(i for i, cell in enumerate(lowered) if "before" in cell)
    after = next(i for i, cell in enumerate(lowered) if "after" in cell)
    label = next((i for i in range(len(header)) if i not in (before, after)), None)
    built = []
    for row in rows:
        cells = [""] * len(header)
        if label is not None:
            cells[label] = row["name"]
        cells[before] = _cell(row, "before", attach)
        cells[after] = _cell(row, "after", attach)
        built.append(_join(cells, piped))
    return built


def fill(body: str, rows: list[dict[str, Any]], ui: bool, attach: dict[str, Any] | None = None) -> str:
    """The body with its screenshot section rebuilt from `rows`; anything outside that section is untouched.
    `attach` (`{ledger, hashes}`) writes references for `gh --attach` instead of file names to drag."""
    lines = body.rstrip("\n").split("\n")
    section = _section(lines)
    if section is None:
        if not rows:
            return body
        table = ["Screen | Before | After", "---|---|---", *_rows(["Screen", "Before", "After"], rows, False, attach)]
        return body.rstrip("\n") + "\n\n### Screenshots\n\n" + "\n".join(table) + "\n"
    start, end = section
    kept = [line for line in lines[start + 1:end] if not line.strip().startswith(NONE_LINE)]
    lines = lines[:start + 1] + kept + lines[end:]
    end = start + 1 + len(kept)
    table = _table(lines, start + 1, end)
    if not rows:
        reason = "no device capture in this run" if ui else "not a UI change"
        replacement = [f"{NONE_LINE} {reason}._"]
        if table:
            lines[table[0]:table[1]] = replacement
        else:
            lines[start + 1:start + 1] = ["", *replacement]
        return "\n".join(lines) + "\n"
    if table:
        header_index, stop, header = table
        # A row is a person's when it still holds an image after the workflow's own references are taken out.
        urls = {entry["url"] for entry in (attach or {}).get("ledger", {}).values()}
        filled = [line for line in lines[header_index + 2:stop] if FILLED.search(_ours(line, urls))
                  and not (attach and capture_row(line))]
        piped = lines[header_index].strip().startswith("|")
        listed = [line for line in lines[header_index + 2:stop]]
        posted = (attach or {}).get("ledger", {})
        hashes = (attach or {}).get("hashes", {})

        def removed(row: dict[str, Any]) -> bool:
            # Every capture of the row already went up to this PR unchanged, yet the row is gone from the
            # table: someone deleted it there, and it stays deleted until a new capture arrives.
            shots = [row[phase] for phase in ("before", "after") if row[phase]]
            return (bool(shots) and not any(row["name"] in _cells(line) for line in listed)
                    and all(path in posted and posted[path].get("sha256") == hashes.get(path) for path in shots))

        missing = [row for row in rows if not any(row["name"] in _cells(line) for line in filled) and not removed(row)]
        # Capture rows left below the table by an earlier edit are the workflow's too, never a second table.
        rest = [line for line in lines[stop:end] if not (attach and capture_row(line))]
        lines[header_index + 2:end] = filled + _rows(header, missing, piped, attach) + rest
    else:
        built = ["Screen | Before | After", "---|---|---", *_rows(["Screen", "Before", "After"], rows, False, attach)]
        lines[start + 1:start + 1] = ["", *built]
    return "\n".join(lines) + "\n"


def files(agent_dir: Path, rows: list[dict[str, Any]]) -> list[str]:
    """Absolute paths in table order (before, then after, row by row): the order to drag them into the PR."""
    media = agent_dir / "media"
    return [str(media / row[phase]) for row in rows for phase in ("before", "after") if row[phase]]


def fingerprint(agent_dir: Path) -> dict[str, str]:
    """`{capture: sha256}` of what the run shows now, to tell a round with new captures from one without."""
    media = agent_dir / "media"
    return {row[phase]: _sha(media / row[phase]) for row in captures(agent_dir) for phase in ("before", "after") if row[phase]}


def unpaired(rows: list[dict[str, Any]]) -> list[str]:
    # A JVM render has no before by design (`render-*`): it is never reported as missing its pair.
    return [f"{row['name']} ({'before' if row['before'] else 'after'} only)"
            for row in rows if bool(row["before"]) != bool(row["after"]) and not row["name"].startswith("render-")]


def apply(agent_dir: Path, body: str, spec: dict[str, Any],
          upload: bool = False) -> tuple[str, dict[str, Any] | None]:
    """`(body with the screenshot section filled, what deliver reports)`; nothing to report without captures.
    `upload`: reference the captures for `gh --attach` (`pending` lists what still has to go up)."""
    rows = captures(agent_dir)
    attach = None
    if upload:
        attach = {"ledger": ledger(agent_dir), "hashes": fingerprint(agent_dir)}
    text = fill(body, rows, "ui" in (spec.get("surfaces") or []), attach)
    if not rows:
        return text, None
    return text, {"rows": len(rows), "folder": str(agent_dir / "media"), "files": files(agent_dir, rows),
                  "unpaired": unpaired(rows), "upload": upload}


def pending(agent_dir: Path, body: str) -> list[str]:
    """Absolute paths of the captures `body` still references locally (`media/...`): what `gh --attach`
    uploads. Only a referenced file is attached, since `gh` appends an unreferenced one to the body."""
    media = (agent_dir / "media").resolve()
    found: list[str] = []
    for match in REF.finditer(body):
        target = match.group(2)
        if not target.startswith("media/"):
            continue
        path = (agent_dir / target).resolve()
        if path.is_file() and media in path.parents and str(path) not in found:
            found.append(str(path))
    return found


def record(agent_dir: Path, body: str) -> dict[str, str]:
    """Remember what `gh --attach` uploaded: each workflow reference in `body` (the PR as it is now) whose
    alt text names a capture and whose target is an asset URL. Returns `{capture: url}` added."""
    by_alt = {}
    for row in captures(agent_dir):
        for phase in ("before", "after"):
            if row[phase]:
                by_alt[_alt(row["name"], phase, row["kind"])] = row[phase]
    known = ledger(agent_dir)
    added: dict[str, str] = {}
    found: dict[str, str] = {}
    for match in REF.finditer(body):
        alt, url = match.group(1), match.group(2)
        path = by_alt.get(alt)
        if path and url.startswith("https://"):
            found[path] = url
    # `gh` may write an uploaded clip as a bare URL (no alt text): read it from its row's Before/After cell.
    for row, phase, cell in _table_cells(body, captures(agent_dir)):
        path = row[phase]
        if path and path not in found and row["kind"] == "video":
            url = ASSET_URL.search(cell)
            if url:
                found[path] = url.group(0)
    for path, url in found.items():
        sha = _sha(agent_dir / "media" / path)
        if known.get(path) != {"sha256": sha, "url": url}:
            known[path] = {"sha256": sha, "url": url}
            added[path] = url
    if added:
        (agent_dir / LEDGER).write_text(json.dumps(known, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return added


def _table_cells(body: str, rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str, str]]:
    """(row, phase, cell text) for each capture row of the screenshot table in `body`."""
    lines = body.split("\n")
    section = _section(lines)
    table = _table(lines, section[0] + 1, section[1]) if section else None
    if not table:
        return []
    header_index, stop, header = table
    lowered = [cell.lower() for cell in header]
    columns = {"before": next((i for i, c in enumerate(lowered) if "before" in c), None),
               "after": next((i for i, c in enumerate(lowered) if "after" in c), None)}
    out = []
    for line in lines[header_index + 2:stop]:
        cells = _cells(line)
        row = next((r for r in rows if r["name"] in cells and r["kind"] == "video"), None)
        if row is None:
            continue
        for phase, index in columns.items():
            if index is not None and index < len(cells):
                out.append((row, phase, cells[index]))
    return out


def videos_inline(agent_dir: Path, body: str) -> str:
    """`body` with each uploaded clip of the screenshot table shown as `<video>` (the URL the ledger
    knows), wherever `gh` wrote it as a link or a bare URL."""
    known = ledger(agent_dir)
    rows = captures(agent_dir)
    lines = body.split("\n")
    section = _section(lines)
    table = _table(lines, section[0] + 1, section[1]) if section else None
    if not table:
        return body
    header_index, stop, header = table
    piped = lines[header_index].strip().startswith("|")
    lowered = [cell.lower() for cell in header]
    columns = {"before": next((i for i, c in enumerate(lowered) if "before" in c), None),
               "after": next((i for i, c in enumerate(lowered) if "after" in c), None)}
    for index in range(header_index + 2, stop):
        cells = _cells(lines[index])
        row = next((r for r in rows if r["name"] in cells and r["kind"] == "video"), None)
        if row is None:
            continue
        changed = False
        for phase, column in columns.items():
            entry = known.get(row[phase] or "")
            if column is None or column >= len(cells) or not entry or VIDEO_TAG.search(cells[column]):
                continue
            if entry["url"] in cells[column]:
                cells[column] = video_tag(entry["url"])
                changed = True
        if changed:
            lines[index] = _join(cells, piped)
    return "\n".join(lines)


def to_manual(body: str) -> str:
    """`body` with every local `media/...` reference turned back into the file name to drag (uploads off
    or failed): a path GitHub cannot resolve would render as a broken image."""
    def swap(match: re.Match[str]) -> str:
        target = match.group(2)
        if not target.startswith("media/"):
            return match.group(0)
        return f"`{target[len('media/'):]}`" + (" (video)" if match.group(1).endswith("(video)") else "")
    return REF.sub(swap, body)


def reveal(folder: str) -> bool:
    """Open the media folder in Finder so the files are one drag away; macOS only, never fails delivery."""
    if os.environ.get(NO_OPEN_ENV) or sys.platform != "darwin" or not shutil.which("open"):
        return False
    try:
        return subprocess.run(["open", folder], capture_output=True, timeout=10, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False

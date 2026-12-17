"""Capture stills and video into <repo>/.ai/workflow/<ticket>/media/."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from android_workflow.paths import (
    COMPARE_NAME,
    MANIFEST_NAME,
    media_dir,
    run_dir,
    ticket_slug,
)

PHASES = ("before", "after")
KINDS = ("screenshot", "video")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def evidence_name(raw: str | None) -> str:
    slug = ticket_slug(raw or "screen")
    if not NAME_RE.match(slug):
        raise ValueError(f"invalid evidence name: {raw!r}")
    return slug


def manifest_path(target: Path) -> Path:
    return media_dir(target) / MANIFEST_NAME


def load_manifest(target: Path) -> dict[str, Any]:
    path = manifest_path(target)
    if not path.exists():
        return {"schema_version": 1, "items": []}
    return json.loads(path.read_text(encoding="utf-8"))


def save_manifest(target: Path, manifest: dict[str, Any]) -> None:
    path = manifest_path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def record_item(target: Path, item: dict[str, Any]) -> None:
    manifest = load_manifest(target)
    items = [
        existing
        for existing in manifest.get("items") or []
        if not (existing.get("name") == item["name"] and existing.get("phase") == item["phase"])
    ]
    items.append(item)
    manifest["items"] = items
    save_manifest(target, manifest)


def adb_parts(config: dict[str, Any] | None) -> list[str]:
    raw = "adb"
    if config:
        raw = str((config.get("tools") or {}).get("adb") or "adb")
    return shlex.split(raw)


def adb_serial(adb: list[str]) -> str | None:
    result = subprocess.run([*adb, "devices"], text=True, capture_output=True, check=False, timeout=15)
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            return parts[0]
    return None


def adb_cmd(config: dict[str, Any] | None) -> list[str]:
    parts = adb_parts(config)
    serial = adb_serial(parts)
    if serial:
        return [*parts, "-s", serial]
    return parts


def dest_path(target: Path, phase: str, name: str, kind: str) -> Path:
    if phase not in PHASES:
        raise ValueError("phase must be before or after")
    if kind not in KINDS:
        raise ValueError("kind must be screenshot or video")
    suffix = ".png" if kind == "screenshot" else ".mp4"
    path = media_dir(target) / phase / f"{evidence_name(name)}{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def relative_to_run(target: Path, path: Path) -> str:
    return str(path.relative_to(run_dir(target)))


def try_android_capture(destination: Path) -> bool:
    from android_workflow import android_cli

    if not android_cli.has("screen", "capture"):
        return False
    result = subprocess.run(
        [android_cli.info()["path"], "screen", "capture", f"--output={destination}"],
        capture_output=True,
        check=False,
        timeout=30,
    )
    return result.returncode == 0 and destination.is_file() and destination.stat().st_size > 32


def capture_still(target: Path, config: dict[str, Any] | None, phase: str, name: str) -> dict[str, Any]:
    from android_workflow.video import DeviceLook

    destination = dest_path(target, phase, name, "screenshot")
    serial = _serial(adb_cmd(config))
    with DeviceLook(serial, (config or {}).get("device") or {}) if serial else _Nothing():
        return _capture_still(target, config, phase, name, destination)


class _Nothing:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_: Any) -> None:
        return None


def _capture_still(target: Path, config: dict[str, Any] | None, phase: str, name: str, destination: Path) -> dict[str, Any]:
    tool = "android-cli"
    ok = try_android_capture(destination)
    if not ok:
        tool = "adb-screencap"
        cmd = [*adb_cmd(config), "exec-out", "screencap", "-p"]
        result = subprocess.run(cmd, capture_output=True, check=False, timeout=30)
        if result.returncode != 0 or not result.stdout.startswith(b"\x89PNG"):
            raise ValueError("screenshot failed; is a device connected?")
        destination.write_bytes(result.stdout)
        ok = True
    item = {
        "name": evidence_name(name),
        "phase": phase,
        "kind": "screenshot",
        "path": relative_to_run(target, destination),
        "tool": tool,
        "bytes": destination.stat().st_size,
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": True,
    }
    record_item(target, item)
    return {**item, "abs_path": str(destination)}


def _serial(adb: list[str]) -> str | None:
    return adb[adb.index("-s") + 1] if "-s" in adb[:-1] else None


def capture_video(target: Path, config: dict[str, Any] | None, phase: str, name: str, seconds: int = 8) -> dict[str, Any]:
    """`seconds` of the screen as it is now. An emulator records through its console (no device encoder,
    no 180 s limit); a phone through `screenrecord` (at most 180 s). Demo mode and touches as in a replay."""
    from android_workflow import video

    destination = dest_path(target, phase, name, "video")
    adb = adb_cmd(config)
    serial = _serial(adb)
    device_config = (config or {}).get("device") or {}
    if serial and video.host_recording(serial, device_config):
        duration = max(2, min(int(seconds), 1800))
        work = destination.parent / f".rec-{evidence_name(name)}"
        with video.DeviceLook(serial, device_config):
            recorder = video.HostRecorder(serial, work)
            if recorder.start():
                started = time.time()
                time.sleep(duration)
                recorder.stop()
                made = video.cut(recorder.segments, started + video.LEAD_SECONDS, started + duration - video.TAIL_SECONDS,
                                 destination)
                shutil.rmtree(work, ignore_errors=True)
                if made:
                    return _video_item(target, phase, name, destination, "emulator-console", duration)
            shutil.rmtree(work, ignore_errors=True)
    duration = max(2, min(int(seconds), 180))
    remote = f"/sdcard/aw-{evidence_name(name)}.mp4"
    look = video.DeviceLook(serial, device_config) if serial else None
    if look is not None:
        look.apply()
    try:
        record = subprocess.run(
            [*adb, "shell", "screenrecord", "--time-limit", str(duration), remote],
            capture_output=True,
            check=False,
            timeout=duration + 20,
        )
    finally:
        if look is not None:
            look.restore()
    if record.returncode != 0:
        raise ValueError((record.stderr or record.stdout or b"screenrecord failed").decode("utf-8", "replace").strip())
    pull = subprocess.run([*adb, "pull", remote, str(destination)], capture_output=True, check=False, timeout=30)
    subprocess.run([*adb, "shell", "rm", "-f", remote], capture_output=True, check=False, timeout=15)
    if pull.returncode != 0 or not destination.is_file() or destination.stat().st_size < 64:
        raise ValueError("video capture failed; emulator may not support screenrecord")
    return _video_item(target, phase, name, destination, "adb-screenrecord", duration)


def _video_item(target: Path, phase: str, name: str, destination: Path, tool: str, duration: int) -> dict[str, Any]:
    item = {
        "name": evidence_name(name),
        "phase": phase,
        "kind": "video",
        "path": relative_to_run(target, destination),
        "tool": tool,
        "bytes": destination.stat().st_size,
        "seconds": duration,
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": True,
    }
    record_item(target, item)
    return {**item, "abs_path": str(destination)}


def ingest(target: Path, phase: str, name: str, source: Path) -> dict[str, Any]:
    src = source.expanduser().resolve()
    if not src.is_file():
        raise ValueError(f"file not found: {src}")
    suffix = src.suffix.lower()
    if suffix == ".png":
        kind = "screenshot"
    elif suffix in {".mp4", ".webm"}:
        kind = "video"
    else:
        raise ValueError("ingest accepts .png, .mp4, or .webm")
    destination = media_dir(target) / phase / f"{evidence_name(name)}{suffix}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, destination)
    item = {
        "name": evidence_name(name),
        "phase": phase,
        "kind": kind,
        "path": relative_to_run(target, destination),
        "tool": "ingest",
        "source": str(src),
        "bytes": destination.stat().st_size,
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ok": True,
    }
    record_item(target, item)
    return {**item, "abs_path": str(destination)}


ROUND_MARKER = ".fingerprint"
HISTORY = "history"


def archive_stale_after(target: Path, fingerprint: str, before: float | None = None) -> str | None:
    """When a Device `after` round on new source ends: move the earlier round's captures (files older
    than `before`, the round's start) out of `media/after/` to `media/history/<their fingerprint>/after/`,
    so the PR table only ever shows the code that ships. A round on the same source keeps them, and a
    round that never ran (`finish --keep-device`) moves nothing. Returns the archive path, if any."""
    after = media_dir(target) / "after"
    marker = after / ROUND_MARKER
    previous = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
    files = [path for path in after.iterdir() if path.is_file() and path.name != ROUND_MARKER
             and (before is None or path.stat().st_mtime < before - 1)] if after.is_dir() else []
    archived = None
    if files and previous != fingerprint:
        label = previous or datetime.now(timezone.utc).strftime("round-%Y%m%dT%H%M%SZ")
        destination = media_dir(target) / HISTORY / label / "after"
        destination.mkdir(parents=True, exist_ok=True)
        for path in files:
            shutil.move(str(path), str(destination / path.name))
        moved = {path.stem for path in files}
        manifest = load_manifest(target)
        items = manifest.get("items") or []
        old = [item for item in items if item.get("phase") == "after" and item.get("name") in moved]
        manifest["items"] = [item for item in items if item not in old]
        manifest.setdefault("history", []).append({"fingerprint": previous or None, "path": str(destination), "items": old})
        save_manifest(target, manifest)
        archived = str(destination)
    after.mkdir(parents=True, exist_ok=True)
    marker.write_text(fingerprint + "\n", encoding="utf-8")
    return archived


def compare(target: Path) -> dict[str, Any]:
    """Pair this ticket's before and after captures by name in `media/compare.md`."""
    run = run_dir(target)
    media = media_dir(target)
    names = sorted(
        {
            path.stem
            for phase in PHASES
            for path in (media / phase).glob("*")
            if path.suffix.lower() in {".png", ".mp4", ".webm"}
        }
    )
    rows: list[dict[str, Any]] = []
    lines = ["# Visual compare", "", f"- Run: `{run.name}`", "", "| name | before | after |", "|---|---|---|"]
    for name in names:
        before = next((media / "before").glob(f"{name}.*"), None)
        after = next((media / "after").glob(f"{name}.*"), None)
        rows.append(
            {
                "name": name,
                "before": str(before.relative_to(run)) if before else None,
                "after": str(after.relative_to(run)) if after else None,
            }
        )
        lines.append(f"| `{name}` | {rows[-1]['before'] or '—'} | {rows[-1]['after'] or '—'} |")
    if not names:
        lines.append("| *(none)* | — | — |")
    unpaired = [row["name"] for row in rows if bool(row["before"]) != bool(row["after"])]
    if unpaired:
        lines.extend(["", "Without a pair (the PR table needs the same name in before and after): "
                      + ", ".join(f"`{name}`" for name in unpaired)])
    lines.extend(["", "Open the files on disk. Do not paste PNG/MP4 bytes into chat.", ""])
    path = media / COMPARE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"path": str(path), "pairs": rows, "unpaired": unpaired}


def evidence_summary(agent_dir: Path) -> str | None:
    media = agent_dir / "media"
    compare_file = media / COMPARE_NAME
    if compare_file.exists():
        return f"See `{compare_file.relative_to(agent_dir)}` and `{media.name}/`."
    shots = list(media.rglob("*.png")) + list(media.rglob("*.mp4")) if media.is_dir() else []
    if not shots:
        return None
    bullets = "\n".join(f"- `{path.relative_to(agent_dir)}`" for path in sorted(shots)[:12])
    return bullets


def frames(target: Path, phase: str, name: str) -> dict[str, Any]:
    """One image of a clip's frames in a grid (`<name>-frames.png` next to it): judge the clip by opening
    this, never the video. Both phases when both exist, so before and after read side by side."""
    from android_workflow.video import contact_sheet

    out: dict[str, Any] = {"name": evidence_name(name), "sheets": {}}
    for each in ([phase] if phase else []) + [p for p in PHASES if p != phase]:
        clip = next((media_dir(target) / each / f"{evidence_name(name)}{suffix}" for suffix in (".mp4", ".webm")
                     if (media_dir(target) / each / f"{evidence_name(name)}{suffix}").is_file()), None)
        if clip is None:
            continue
        sheet = media_dir(target) / "frames" / each / f"{evidence_name(name)}-frames.png"
        made = contact_sheet(clip, sheet)
        if made:
            out["sheets"][each] = {"path": str(sheet), **made}
    if not out["sheets"]:
        raise ValueError(f"no clip named {evidence_name(name)} under media/before or media/after (or no ffmpeg)")
    return out


def dispatch_evidence(target: Path, args: Any, config: dict[str, Any] | None) -> dict[str, Any]:
    action = args.action
    if action == "list":
        return load_manifest(target)
    if action == "ingest":
        if not args.file:
            raise ValueError("ingest requires --file")
        return ingest(target, args.phase, args.name, args.file)
    if action == "compare":
        return compare(target)
    if action == "frames":
        return frames(target, args.phase, args.name)
    if action == "capture":
        if args.kind == "video":
            return capture_video(target, config, args.phase, args.name, args.seconds)
        return capture_still(target, config, args.phase, args.name)
    raise ValueError(f"unknown evidence action: {action}")

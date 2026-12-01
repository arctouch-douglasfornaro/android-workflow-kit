"""Video evidence: recorded by the emulator itself, cut by Maestro's own step times, with a clean look.

A flow names its clip as before (`startRecording: <name>` … `stopRecording`). On an emulator the CLI does
not let Maestro record: Maestro's recording uses the device's encoder (`screenrecord`), which many
emulator images lack (`Encoder failed (err=-38)`), and a flow that fails before `stopRecording` leaves an
unreadable file. Instead the replay runs a prepared copy of the flow (`_aw-rec-<flow>.yaml`, next to it so
`runFlow` paths still resolve) whose recording steps are markers (`evalScript: ${'aw-rec start <name>'}`),
while the emulator console records the screen (`adb emu screenrecord`, host side, no device encoder).
Maestro writes each step's start time in `commands.json` on the same clock, so the clip is cut from the
start marker to the stop marker and turned into an H.264 MP4 (`ffmpeg`). The console records at most
180 s at a time, so the recorder starts a new segment before that and the cut joins segments: a clip has
no length limit. A flow that fails after its start marker still gives a clip, up to its last step: on
the base build that is the before; on the new build it is the failure video (`failure-<name>.mp4`).

A physical device keeps Maestro's own recording (its encoder works), and so does an emulator when
`ffmpeg` is missing, the console cannot record, or `device.host_recording` is false.

The look (`DeviceLook`): while a replay or a hand capture runs, the status bar is in SystemUI demo mode
(fixed 12:00, full battery and signal, no notification icons) and touches are drawn
(`show_touches`), so clips show where each tap lands. What was set before is restored at the end, also
on failure. `device.demo_mode: false` / `device.show_touches: false` turn either off.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

PREPARED_PREFIX = "_aw-rec-"
SEGMENT_SECONDS = 170  # the emulator console stops a recording at 180 s
LEAD_SECONDS = 0.3  # kept before the start marker: the first frame of the action
TAIL_SECONDS = 0.8  # kept after the stop marker: the result settles on screen
START_RE = re.compile(r"^(\s*-\s*)startRecording\s*:\s*['\"]?([^'\"\n#]+?)['\"]?\s*(#.*)?$")
START_MAP_RE = re.compile(r"^(\s*-\s*)startRecording\s*:\s*(#.*)?$")
PATH_RE = re.compile(r"^\s+path\s*:\s*['\"]?([^'\"\n#]+?)['\"]?\s*(#.*)?$")
STOP_RE = re.compile(r"^(\s*-\s*)stopRecording\s*(:.*)?$")
MARK_RE = re.compile(r"aw-rec (start|stop)(?: ([\w.-]+))?")
DEMO_COMMANDS = (
    ("enter",),
    ("clock", "-e", "hhmm", "1200"),
    ("battery", "-e", "level", "100", "-e", "plugged", "false"),
    ("network", "-e", "wifi", "show", "-e", "level", "4"),
    ("network", "-e", "mobile", "show", "-e", "datatype", "none", "-e", "level", "4"),
    ("notifications", "-e", "visible", "false"),
)


def _adb() -> str:
    from android_workflow.replay import _adb as adb

    return adb()


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg") or next((p for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg")
                                          if os.access(p, os.X_OK)), None)


# --- the look of the device ----------------------------------------------------------------------


class DeviceLook:
    """Demo mode and visible touches for the time of a capture; `restore` puts back what was there."""

    def __init__(self, serial: str, device_config: dict[str, Any] | None = None) -> None:
        config = device_config or {}
        self.serial = serial
        self.demo = config.get("demo_mode", True) is not False and os.environ.get("AW_DEMO_MODE", "1") != "0"
        self.touches = config.get("show_touches", True) is not False and os.environ.get("AW_SHOW_TOUCHES", "1") != "0"
        self.saved: dict[str, str] = {}
        self.applied = False

    def _shell(self, *args: str) -> str:
        try:
            return subprocess.run([_adb(), "-s", self.serial, "shell", *args], capture_output=True, text=True,
                                  timeout=20, check=False).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    def apply(self) -> "DeviceLook":
        if not (self.demo or self.touches):
            return self
        if self.touches:
            self.saved["show_touches"] = self._shell("settings", "get", "system", "show_touches")
            self._shell("settings", "put", "system", "show_touches", "1")
        if self.demo:
            self.saved["sysui_demo_allowed"] = self._shell("settings", "get", "global", "sysui_demo_allowed")
            self._shell("settings", "put", "global", "sysui_demo_allowed", "1")
            for command in DEMO_COMMANDS:
                self._shell("am", "broadcast", "-a", "com.android.systemui.demo", "-e", "command", *command)
            time.sleep(0.5)  # the status bar redraws before the first capture
        self.applied = True
        return self

    def restore(self) -> None:
        if not self.applied:
            return
        if self.demo:
            self._shell("am", "broadcast", "-a", "com.android.systemui.demo", "-e", "command", "exit")
            self._put("global", "sysui_demo_allowed", self.saved.get("sysui_demo_allowed"))
        if self.touches:
            self._put("system", "show_touches", self.saved.get("show_touches"))
        self.applied = False

    def _put(self, namespace: str, key: str, value: str | None) -> None:
        if value in (None, "", "null"):
            self._shell("settings", "delete", namespace, key)  # it did not exist before
        else:
            self._shell("settings", "put", namespace, key, str(value))

    def __enter__(self) -> "DeviceLook":
        return self.apply()

    def __exit__(self, *_: Any) -> None:
        self.restore()


# --- recording on the host -----------------------------------------------------------------------


def host_recording(serial: str, device_config: dict[str, Any] | None = None) -> bool:
    """The emulator console can record this device and `ffmpeg` can cut it."""
    config = device_config or {}
    return (serial.startswith("emulator-") and config.get("host_recording", True) is not False
            and os.environ.get("AW_HOST_RECORDING", "1") != "0" and ffmpeg_path() is not None)


class HostRecorder:
    """`adb emu screenrecord` in segments shorter than the console's 180 s limit, each with its start time."""

    def __init__(self, serial: str, folder: Path, segment_seconds: float = SEGMENT_SECONDS) -> None:
        self.serial = serial
        self.folder = folder
        self.segment_seconds = segment_seconds
        self.segments: list[tuple[float, Path]] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.error: str | None = None

    def _emu(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([_adb(), "-s", self.serial, "emu", "screenrecord", *args], capture_output=True,
                              text=True, timeout=30, check=False)

    def _start_segment(self) -> bool:
        path = self.folder / f"segment-{len(self.segments) + 1:03d}.webm"
        try:
            result = self._emu("start", "--time-limit", "180", str(path))
        except (OSError, subprocess.SubprocessError) as error:
            self.error = str(error)
            return False
        if result.returncode != 0 or "KO" in (result.stdout or ""):
            self.error = (result.stdout or result.stderr or "the emulator console refused to record").strip()[:200]
            return False
        self.segments.append((time.time(), path))
        return True

    def _stop_segment(self) -> None:
        try:
            self._emu("stop")
        except (OSError, subprocess.SubprocessError):
            pass

    def start(self) -> bool:
        self.folder.mkdir(parents=True, exist_ok=True)
        self._stop_segment()  # a recording another command left running would refuse ours
        if not self._start_segment():
            return False

        def rotate() -> None:
            while not self._stop.wait(self.segment_seconds):
                self._stop_segment()
                if not self._start_segment():
                    return

        self._thread = threading.Thread(target=rotate, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=35)
        self._stop_segment()
        for _, path in self.segments:  # the console finishes writing a moment after `stop`
            _settle(path)

    def __enter__(self) -> "HostRecorder":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.stop()


def _settle(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    last = -1
    while time.monotonic() < deadline:
        size = path.stat().st_size if path.is_file() else -1
        if size > 0 and size == last:
            return
        last = size
        time.sleep(0.5)


# --- the flow's recording steps become markers -----------------------------------------------------


def prepare(flow: Path) -> Path | None:
    """A copy of `flow` next to it whose `startRecording`/`stopRecording` steps are markers; None when it
    records nothing (or records inside a helper, which keeps Maestro's own recording)."""
    try:
        lines = flow.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    out: list[str] = []
    changed = False
    index = 0
    while index < len(lines):
        line = lines[index]
        start = START_RE.match(line)
        mapped = START_MAP_RE.match(line)
        stop = STOP_RE.match(line)
        if start and not mapped:
            name = Path(start.group(2).strip()).name
            out.append(f"{start.group(1)}evalScript: ${{'aw-rec start {re.sub(r'.(mp4|webm)$', '', name)}'}}")
            changed = True
        elif mapped:
            name = None
            following = index + 1
            while following < len(lines) and lines[following].startswith(" " * (len(mapped.group(1)) + 1)):
                found = PATH_RE.match(lines[following])
                if found:
                    name = Path(found.group(1).strip()).name
                following += 1
            if not name:
                return None
            out.append(f"{mapped.group(1)}evalScript: ${{'aw-rec start {re.sub(r'.(mp4|webm)$', '', name)}'}}")
            index = following
            changed = True
            continue
        elif stop:
            out.append(f"{stop.group(1)}evalScript: ${{'aw-rec stop'}}")
            changed = True
        else:
            out.append(line)
        index += 1
    if not changed:
        return None
    prepared = flow.with_name(PREPARED_PREFIX + flow.name)
    prepared.write_text("\n".join(out) + "\n", encoding="utf-8")
    return prepared


def original_name(path: Path | str) -> str:
    name = Path(str(path)).name
    return name[len(PREPARED_PREFIX):] if name.startswith(PREPARED_PREFIX) else name


def clean_prepared(folder: Path) -> None:
    for path in folder.glob(PREPARED_PREFIX + "*"):
        path.unlink(missing_ok=True)


# --- cutting the clips ---------------------------------------------------------------------------


def marks(folder: Path) -> list[dict[str, Any]]:
    """The clips a flow's markers name: `{name, start, stop}` in epoch seconds (`stop` None when the flow
    ended first), with `end`, the last step's end, for that case."""
    files = sorted(folder.rglob("commands*.json"))
    clips: list[dict[str, Any]] = []
    for path in files:
        try:
            commands = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        end = 0.0
        open_clip: dict[str, Any] | None = None
        for item in commands if isinstance(commands, list) else []:
            meta = item.get("metadata") or {}
            stamp = meta.get("timestamp")
            if not isinstance(stamp, (int, float)):
                continue
            end = max(end, (stamp + (meta.get("duration") or 0)) / 1000.0)
            body = json.dumps(item.get("command") or {})
            found = MARK_RE.search(body)
            if not found or "evalScriptCommand" not in body:
                continue
            if found.group(1) == "start" and found.group(2):
                open_clip = {"name": found.group(2), "start": stamp / 1000.0, "stop": None}
                clips.append(open_clip)
            elif found.group(1) == "stop" and open_clip is not None:
                open_clip["stop"] = stamp / 1000.0
                open_clip = None
        for clip in clips:
            clip.setdefault("end", end)
            clip["end"] = max(clip["end"], end)
    return clips


TAP_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})\.(\d{3}) .*maestro\.Maestro\.\S+: Tapping at \((\d+), (\d+)\)", re.M)
TAP_SHOWN = (0.05, 0.45)  # a touch is drawn from just before Maestro's tap to a moment after
TOUCH_RADIUS = 42


def touches(folder: Path) -> list[tuple[float, int, int]]:
    """Where and when Maestro tapped (`Tapping at (x, y)` in its log), as (epoch seconds, x, y). An
    emulator does not draw an injected touch (it has no size), so the cut draws it."""
    from datetime import datetime, timedelta

    found: list[tuple[float, int, int]] = []
    for log in folder.rglob("maestro.log"):
        try:
            text = log.read_text(encoding="utf-8", errors="replace")
            written = datetime.fromtimestamp(log.stat().st_mtime)
        except OSError:
            continue
        for match in TAP_RE.finditer(text):
            h, m, sec, ms, x, y = (int(part) for part in match.groups())
            when = written.replace(hour=h, minute=m, second=sec, microsecond=ms * 1000)
            if when > written + timedelta(minutes=1):
                when -= timedelta(days=1)  # the log was written after midnight
            found.append((when.timestamp(), x, y))
    return sorted(found)


def _touch_image(folder: Path) -> Path:
    """A translucent white disc with a grey ring (PNG, written once)."""
    import struct
    import zlib

    path = folder / "touch.png"
    if path.is_file():
        return path
    size, radius = TOUCH_RADIUS * 2, TOUCH_RADIUS
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            d = ((x - radius + 0.5) ** 2 + (y - radius + 0.5) ** 2) ** 0.5
            if d <= radius - 4:
                rows += bytes((255, 255, 255, 150))
            elif d <= radius:
                rows += bytes((60, 60, 60, 200))
            else:
                rows += bytes((0, 0, 0, 0))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(rows), 9)) + chunk(b"IEND", b""))
    folder.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    return path


def cut(segments: list[tuple[float, Path]], start: float, stop: float, destination: Path,
        taps: list[tuple[float, int, int]] | None = None) -> bool:
    """`[start, stop]` (epoch seconds) of the recording as an H.264 MP4 at `destination`, with each tap
    in `taps` drawn where and when it happened."""
    ffmpeg = ffmpeg_path()
    usable = [(t0, path) for t0, path in segments if path.is_file() and path.stat().st_size > 0]
    if not ffmpeg or not usable or stop <= start:
        return False
    start, stop = start - LEAD_SECONDS, stop + TAIL_SECONDS
    pieces: list[Path] = []
    work = destination.parent / f".cut-{destination.stem}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        for index, (t0, path) in enumerate(usable):
            t1 = usable[index + 1][0] if index + 1 < len(usable) else float("inf")
            a, b = max(start, t0), min(stop, t1)
            if b <= a:
                continue
            piece = work / f"{index:03d}.mp4"
            shown = [(when - a, x, y) for when, x, y in taps or [] if a - TAP_SHOWN[1] <= when <= b]
            inputs = ["-ss", f"{a - t0:.3f}", "-i", str(path)]
            if shown:
                inputs += ["-loop", "1", "-i", str(_touch_image(work))]
                graph, last = [], "0:v"
                for number, (at, x, y) in enumerate(shown):
                    graph.append(f"[{last}][1:v]overlay=x={x - TOUCH_RADIUS}:y={y - TOUCH_RADIUS}:shortest=1:"
                                 f"enable='between(t,{max(at - TAP_SHOWN[0], 0):.3f},{at + TAP_SHOWN[1]:.3f})'[t{number}]")
                    last = f"t{number}"
                graph.append(f"[{last}]scale=-2:'min(1280,ih)'[out]")
                filters = ["-filter_complex", ";".join(graph), "-map", "[out]"]
            else:
                filters = ["-vf", "scale=-2:'min(1280,ih)'"]
            run = subprocess.run([ffmpeg, "-v", "error", "-y", *inputs, "-t", f"{b - a:.3f}", *filters, "-an",
                                  "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
                                  "-movflags", "+faststart", str(piece)], capture_output=True, timeout=600, check=False)
            if run.returncode == 0 and piece.is_file() and piece.stat().st_size > 0:
                pieces.append(piece)
        if not pieces:
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        if len(pieces) == 1:
            shutil.move(str(pieces[0]), str(destination))
            return True
        listing = work / "list.txt"
        listing.write_text("".join(f"file '{piece}'\n" for piece in pieces), encoding="utf-8")
        run = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
                              "-c", "copy", "-movflags", "+faststart", str(destination)],
                             capture_output=True, timeout=600, check=False)
        return run.returncode == 0 and destination.is_file()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def clips_for(folder: Path, segments: list[tuple[float, Path]], passed: bool) -> dict[str, list[str]]:
    """Cut every clip a flow's markers name into `folder/<name>.mp4`; a clip whose flow failed before its
    stop marker goes to `folder/failure-<name>.mp4` (kept for the report) as well as `<name>.mp4` (the
    base build's before, when that phase files it). Returns `{"clips": [...], "failures": [...]}`."""
    made: dict[str, list[str]] = {"clips": [], "failures": []}
    taps = touches(folder)
    for clip in marks(folder):
        stop = clip["stop"] if clip["stop"] is not None else clip["end"]
        destination = folder / f"{clip['name']}.mp4"
        if not cut(segments, clip["start"], stop, destination, taps):
            continue
        if clip["stop"] is None or not passed:
            failure = folder / f"failure-{clip['name']}.mp4"
            shutil.copyfile(destination, failure)
            made["failures"].append(str(failure))
        made["clips"].append(str(destination))
    return made


# --- what proves each AC on the device -----------------------------------------------------------

EVIDENCE = ("video", "still", "events", "none")
# Nothing to see: an analytics event, a log line, a sound.
EVENT_TERMS = re.compile(
    r"\b(analytics|event\w*|evento\w*|logs?|logged|logcat|log line|tracked|tracking|rastread\w*|audio|áudio|"
    r"sound|som|beep|haptic\w*|vibrat\w*)\b", re.I)
VISIBLE_TERMS = re.compile(
    r"\b(shows?|shown|display\w*|appears?|visible|see[sn]?|screen|tela|mostra\w*|exib\w*|aparec\w*|vê|banner|"
    r"toast|snackbar|dialog\w*|diálogo|sheet|button|botão|text|texto|label|icon\w*|ícone)\b", re.I)


# A state that comes and goes with something else: a clip shows the change.
OVER_TIME = re.compile(r"(?i)\b(while|enquanto|until|até que|as soon as|assim que|as you)\b")
# Words that reach a state without being a behavior worth a clip ("Opening note 1 shows …").
WEAK_BEHAVIOR = re.compile(r"(?i)opens?|opening|abre|abrir|after|depois|then")


def behavior_words(text: str) -> list[str]:
    """What in an AC happens over time: input, navigation, timing, a state that comes and goes."""
    from android_workflow.render import BEHAVIOR_TERMS

    found = [m.group(0) for m in BEHAVIOR_TERMS.finditer(text) if not WEAK_BEHAVIOR.fullmatch(m.group(0))]
    return found + OVER_TIME.findall(text)


def infer_evidence(criterion: str, proof: str | None = None) -> str:
    """What a device capture of this AC should be when the Planner did not say. `video` for anything that
    happens over time (input, navigation, transitions, loading, errors and retries, the system), and on
    doubt; `still` only for the look of one state; `events` for what cannot be seen; `none` for an AC a
    unit test or a JVM render proves."""
    from android_workflow.render import STATIC_TERMS

    if proof in {"unit", "render"}:
        return "none"
    text = str(criterion or "")
    if EVENT_TERMS.search(text) and not VISIBLE_TERMS.search(text):
        return "events"
    strong = behavior_words(text)
    if not strong and (STATIC_TERMS.search(text) or VISIBLE_TERMS.search(text)):
        return "still"  # the look of one state, or what a screen shows once open ("Opening X shows Y")
    return "video"


def evidence_plan(spec: dict[str, Any]) -> dict[str, Any]:
    """Each AC's capture: the Planner's `--evidence`, else inferred. `warnings` name a behavior AC the
    Planner marked `still` (a clip shows it better)."""
    from android_workflow.render import proofs

    criteria = [str(item) for item in spec.get("acceptance_criteria") or []]
    ids = [str(item) for item in spec.get("ac_ids") or []] or [f"AC{index}" for index in range(1, len(criteria) + 1)]
    marks = [str(item) for item in spec.get("evidence") or []]
    given = len(marks) == len(criteria) and bool(marks)
    proof = proofs(spec)
    if not given:
        marks = [infer_evidence(text, proof[i] if i < len(proof) else None) for i, text in enumerate(criteria)]
    by_ac = {ids[i]: marks[i] for i in range(min(len(ids), len(marks)))}
    # The same reading as the inference: "Opening X shows Y" is one state, never warned about.
    warnings = [f"{ids[i]} reads as behavior but is marked still: a clip shows it better"
                for i, text in enumerate(criteria[:len(ids)])
                if given and marks[i] == "still" and behavior_words(text) and not EVENT_TERMS.search(text)]
    return {"by_ac": by_ac, "inferred": not given,
            "video_ac": [ac for ac, kind in by_ac.items() if kind == "video"],
            "still_ac": [ac for ac, kind in by_ac.items() if kind == "still"],
            "events_ac": [ac for ac, kind in by_ac.items() if kind == "events"],
            **({"warnings": warnings} if warnings else {})}


AC_RE = re.compile(r"^\s*#\s*aw-ac\s*:\s*(.+?)\s*$", re.M)


def flow_acs(flow: Path) -> list[str]:
    """The AC a flow proves, from its `# aw-ac: AC1, AC3` line."""
    try:
        text = flow.read_text(encoding="utf-8")
    except OSError:
        return []
    found = AC_RE.search(text)
    if not found or "TODO" in found.group(1):
        return []  # the scaffold's placeholder: no AC named yet
    return [item.upper() for item in re.findall(r"\b[A-Za-z]{1,4}\d+\b", found.group(1))]


def missing_videos(plan: dict[str, Any], saved: list[Path], declared: dict[str, list[str]], after: Path,
                   before: Path | None = None) -> dict[str, Any]:
    """Video AC with no clip on the new build: `missing` (a flow names the AC but filed no `.mp4`, or
    records nothing) and `unmapped` (no flow names it in `# aw-ac:`)."""
    wanted = set(plan.get("video_ac") or [])
    if not wanted:
        return {}
    missing: list[dict[str, str]] = []
    mapped: set[str] = set()
    for flow in saved:
        source = flow if flow.suffix != ".sh" else next(
            (flow.with_suffix(ext) for ext in (".yaml", ".yml") if flow.with_suffix(ext).is_file()), flow)
        acs = [ac for ac in flow_acs(source) if ac in wanted]
        if not acs:
            continue
        mapped.update(acs)
        names = declared.get(flow.name) or []
        clips = [name for name in names if (after / f"{name}.mp4").is_file() or (after / f"{name}.webm").is_file()]
        records = bool(re.search(r"^\s*-?\s*startRecording\s*:", source.read_text(encoding="utf-8"), re.M)) \
            if source.is_file() else False
        if not clips:
            missing.append({"flow": flow.name, "ac": ", ".join(acs),
                            "why": "the flow records nothing: wrap the behavior in startRecording / stopRecording"
                            if not records else "the flow's clip was not filed (the flow failed or did not reach it)"})
    unmapped = sorted(wanted - mapped)
    return {**({"video_missing": missing} if missing else {}), **({"video_unmapped": unmapped} if unmapped else {})}


def contact_sheet(clip: Path, destination: Path, columns: int = 4, most: int = 16) -> dict[str, Any] | None:
    """`most` frames of `clip`, evenly spaced, in one grid image (`columns` wide, each 270 px wide).
    Returns `{frames, seconds, every}` or None without ffmpeg."""
    ffmpeg = ffmpeg_path()
    if not ffmpeg or not clip.is_file():
        return None
    probe = shutil.which("ffprobe") or str(Path(ffmpeg).with_name("ffprobe"))
    try:
        seconds = float(subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                        str(clip)], capture_output=True, text=True, timeout=30).stdout.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        seconds = 0.0
    count = max(1, min(most, int(seconds * 2) or 1))
    every = max(seconds / count, 0.1) if seconds else 1.0
    rows = (count + columns - 1) // columns
    destination.parent.mkdir(parents=True, exist_ok=True)
    run = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(clip), "-vf",
                          f"fps=1/{every:.3f},scale=270:-2,tile={columns}x{rows}:padding=4:color=white",
                          "-frames:v", "1", str(destination)], capture_output=True, timeout=120, check=False)
    if run.returncode != 0 or not destination.is_file():
        return None
    return {"frames": count, "seconds": round(seconds, 1), "every_seconds": round(every, 2),
            "order": "left to right, top to bottom"}

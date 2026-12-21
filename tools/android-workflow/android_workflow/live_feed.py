"""What a driven run is doing right now, for the developer's eyes only: no model reads it, so it costs no tokens.

The driver and `prestart` append events to `~/.cache/android-workflow/live/<key>.jsonl` (`feed_key`) (a stage starts or
ends, an agent runs a command or edits a file, a question, the end) and keep `<key>.json` as the latest
status. (`live.py` is another thing: the office page's watcher.) Two readers:

- `CLI watch` draws the run in a terminal: finished steps stay as lines, the current one spins at the bottom;
- `bin/aw-statusline` prints one line for the Claude Code status bar.

The agents' actions come from their own output stream (`claude -p --output-format stream-json`, `codex exec
--json`), read by the driver while they work. This file imports nothing heavy: the status bar runs it often.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, TextIO

FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
MAX_TEXT = 110
ENDED_SHOWN_SECONDS = 15 * 60  # the status bar keeps an ended run this long, then forgets it
SECRET = re.compile(r"(?i)\b([A-Z0-9_]*(?:token|secret|password|passwd|api[_-]?key|auth)[A-Z0-9_]*)(=|:\s*)(\S+)")
CD_PREFIX = re.compile(r"^cd\s+(?:\"[^\"]*\"|'[^']*'|\S+)\s*(?:&&|;)\s*")
KEEP_DAYS = 7  # a feed older than this is deleted when a new run starts
SHELL_WRAPPER = re.compile(r"^(?:/bin/|/usr/bin/)?(?:ba|z)?sh\s+-l?c\s+")
FILE_TOOLS = {"Read": "reads", "Edit": "edits", "MultiEdit": "edits", "Write": "writes", "NotebookEdit": "edits"}


def live_dir() -> Path:
    """`ANDROID_WORKFLOW_LIVE_DIR`, else `live/` in the machine's state folder (`paths.state_home`, which
    `ANDROID_WORKFLOW_STATE_HOME` moves for tests)."""
    if os.environ.get("ANDROID_WORKFLOW_LIVE_DIR"):
        return Path(os.environ["ANDROID_WORKFLOW_LIVE_DIR"]).expanduser()
    home = os.environ.get("ANDROID_WORKFLOW_STATE_HOME")
    return (Path(home).expanduser() if home else Path.home() / ".cache" / "android-workflow") / "live"


def _short(text: str, limit: int = MAX_TEXT) -> str:
    text = SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}***", " ".join(str(text).split()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _name(path: Any) -> str:
    return Path(str(path)).name or str(path)


# ---------------------------------------------------------------- the feed


def feed_key(ticket: str, main: Path | None) -> str:
    """The ticket plus a short hash of its main checkout: the same ticket run in two clones (evals run
    three at once) gets two feeds."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", ticket)[:70] or "run"
    if main is None:
        return slug
    return f"{slug}-{hashlib.sha1(str(Path(main).resolve()).encode()).hexdigest()[:6]}"


_KEEP = object()  # Feed(owner=...) left out: the status keeps the owner it has


class Feed:
    """One run's events and status. Every write is best effort: the feed never stops a run.

    `owner` is the pid of the developer's agent session that started the run (`driver.session_owner`), None
    for a run tied to no session. Claude Code's aw-live mod shows a run with an owner only in that session,
    so several runs started from one checkout each stay in their own tab."""

    def __init__(self, ticket: str, target: Path | None = None, pid: int | None = None,
                 main: Path | None = None, key: str | None = None, owner: Any = _KEEP) -> None:
        self.owner = owner
        self.ticket = ticket
        self.key = key or feed_key(ticket, main)
        self.target = target
        self.main = main
        self.pid = pid or os.getpid()

    @property
    def events_path(self) -> Path:
        return live_dir() / f"{self.key}.jsonl"

    @property
    def status_path(self) -> Path:
        return live_dir() / f"{self.key}.json"

    def status(self) -> dict[str, Any]:
        return read_status(self.status_path)

    def emit(self, kind: str, text: str = "", role: str | None = None, **status: Any) -> None:
        now = round(time.time(), 3)
        event = {"at": now, "kind": kind, "role": role, "text": _short(text, 400)}
        try:
            live_dir().mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False) + "\n")
            current = self.status()
            current.update({"ticket": self.ticket, "key": self.key, "pid": self.pid, "at": now, **status})
            if self.target is not None:
                current["target"] = str(self.target)
            if self.main is not None:
                current["main"] = str(self.main)
            if self.owner is not _KEEP:
                current["owner"] = self.owner
            if kind == "start" and role:
                current.update({"stage": role, "stage_at": now, "action": "", "state": "running"})
            elif kind == "action":
                current["action"] = event["text"]
            elif kind == "end" and role == current.get("stage"):
                current.update({"action": "", "last": f"{role}: {event['text']}"})
            elif kind == "question":
                current["state"] = "question"
            elif kind == "answer":
                current["state"] = "running"
            elif kind == "finish":
                current.update({"state": "ended", "ended": event["text"], "action": ""})
            tmp = self.status_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.status_path)
        except OSError:
            pass

    def reset(self) -> None:
        """A new run of this ticket starts its feed over, and feeds of runs long gone are deleted."""
        cutoff = time.time() - KEEP_DAYS * 86400
        try:
            for old in live_dir().glob("*.json*"):
                if old.stat().st_mtime < cutoff:
                    old.unlink()
        except OSError:
            pass
        for path in (self.events_path, self.status_path):
            try:
                path.unlink()
            except OSError:
                pass


def read_status(path: Path) -> dict[str, Any]:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


# ---------------------------------------------------------------- an agent's stream


def describe(event: dict[str, Any]) -> list[str]:
    """What one line of an agent's output stream did, in a few words (none for chatter and results).
    Reads both `claude -p --output-format stream-json --verbose` and `codex exec --json`."""
    kind = event.get("type")
    if kind == "assistant":  # Claude
        found = []
        for block in (event.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                text = _claude_tool(str(block.get("name") or ""), block.get("input") or {})
                if text:
                    found.append(text)
        return found
    if kind in {"item.started", "item.completed"}:  # Codex
        item = event.get("item") or {}
        what = item.get("type")
        if what == "command_execution" and kind == "item.started":
            return [f"runs `{_short(CD_PREFIX.sub('', _unwrap(str(item.get('command') or ''))), 90)}`"]
        if what == "file_change" and kind == "item.completed":
            paths = [_name(change.get("path")) for change in item.get("changes") or [] if isinstance(change, dict)]
            return [f"edits {', '.join(paths[:4])}{' …' if len(paths) > 4 else ''}"] if paths else []
        if what == "mcp_tool_call" and kind == "item.started":
            return [f"calls {item.get('server')}.{item.get('tool')}"]
        if what == "web_search" and kind == "item.started":
            return [f"searches the web: {_short(str(item.get('query') or ''), 80)}"]
    return []


def _claude_tool(name: str, data: dict[str, Any]) -> str:
    if name == "Bash":
        command = CD_PREFIX.sub("", str(data.get("command") or "").strip())
        return f"runs `{_short(command, 90)}`" if command else ""
    if name in FILE_TOOLS:
        path = data.get("file_path") or data.get("notebook_path") or ""
        return f"{FILE_TOOLS[name]} {_name(path)}" if path else ""
    if name in {"Grep", "Glob"}:
        return f"searches {_short(str(data.get('pattern') or ''), 60)}"
    if name in {"Task", "Agent"}:
        return f"asks a helper agent: {_short(str(data.get('description') or ''), 60)}"
    if name in {"WebFetch", "WebSearch"}:
        return f"reads the web: {_short(str(data.get('url') or data.get('query') or ''), 70)}"
    if name.startswith("mcp__"):
        parts = name.split("__")
        return f"calls {parts[1]}.{parts[-1]}" if len(parts) >= 3 else f"calls {name}"
    if name in {"TodoWrite", "ToolSearch"}:
        return ""
    return f"uses {name}" if name else ""


def _unwrap(command: str) -> str:
    """`/bin/zsh -lc "gradle test"` → `gradle test`."""
    command = command.strip()
    if not SHELL_WRAPPER.match(command):
        return command
    rest = SHELL_WRAPPER.sub("", command, count=1)
    try:
        parts = shlex.split(rest)
        return parts[0] if len(parts) == 1 else rest
    except ValueError:
        return rest


class Tail:
    """New complete JSON lines of a growing file, one read at a time."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.offset = 0
        self.partial = b""

    def read(self) -> list[dict[str, Any]]:
        try:
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                chunk = stream.read()
        except OSError:
            return []
        self.offset += len(chunk)
        lines = (self.partial + chunk).split(b"\n")
        self.partial = lines.pop()
        found = []
        for line in lines:
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                found.append(value)
        return found


def follow(path: Path, emit: Callable[[str], None], tail: Tail | None = None) -> Tail:
    """Emit what an agent did since the last call, from its output file; returns the tail to call again with."""
    tail = tail or Tail(path)
    last = ""
    for event in tail.read():
        for text in describe(event):
            if text != last:
                emit(text)
                last = text
    return tail


# ---------------------------------------------------------------- readers


def runs(within: Path | None = None, session: int | None = None) -> list[dict[str, Any]]:
    """The live runs, newest first: running ones, and ended ones for a while. With `within`, only the runs
    whose target is that folder, inside it, or its main checkout's worktree. With `session` (the pid of the
    agent session asking), a run started from an agent session shows only in that one, wherever its folder:
    runs started from one checkout by several tabs (the autopilot's) each stay in their own tab."""
    found = []
    folder = live_dir()
    try:
        paths = list(folder.glob("*.json"))
    except OSError:
        return []
    now = time.time()
    for path in paths:
        status = read_status(path)
        if not status:
            continue
        alive = _alive(status.get("pid"))
        if status.get("state") != "ended" and not alive:
            status = {**status, "state": "ended", "ended": status.get("ended") or "stopped"}
        if status.get("state") == "ended" and now - float(status.get("at") or 0) > ENDED_SHOWN_SECONDS:
            continue
        owner = status.get("owner")
        if session is not None and isinstance(owner, int) and owner != session:
            continue
        mine = session is not None and owner == session
        if within is not None and not mine and not _belongs(status, within):
            continue
        found.append(status)
    return sorted(found, key=lambda status: float(status.get("at") or 0), reverse=True)


def _belongs(status: dict[str, Any], folder: Path) -> bool:
    folder = Path(folder).resolve()
    for key in ("target", "main"):
        value = status.get(key)
        if not value:
            continue
        path = Path(value).resolve()
        if path == folder or folder in path.parents or path in folder.parents:
            return True
    return False


def _alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def _elapsed(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds // 60 % 60:02d}m"


def status_line(statuses: Iterable[dict[str, Any]], now: float | None = None) -> str:
    """One line for a status bar: `⠹ ABC-1 Implementer · runs `gradle test` · 3m12s`."""
    now = time.time() if now is None else now
    frame = FRAMES[int(now * 10) % len(FRAMES)]
    parts = []
    for status in statuses:
        ticket = status.get("ticket") or status.get("key") or "run"
        if status.get("state") == "ended":
            parts.append(f"✓ {ticket} {status.get('ended') or 'ended'}")
            continue
        stage = status.get("stage") or "starting"
        mark = "?" if status.get("state") == "question" else frame
        line = f"{mark} {ticket} {stage}"
        if status.get("state") == "question":
            line += " · waiting for your answer"
        elif status.get("action"):
            line += f" · {_short(status['action'], 60)}"
        if status.get("stage_at"):
            line += f" · {_elapsed(now - float(status['stage_at']))}"
        parts.append(line)
    return "  |  ".join(parts)


def _session_pid() -> int | None:
    """The Claude Code session that runs the status line command (`CLAUDE_PID`)."""
    try:
        return int(os.environ["CLAUDE_PID"])
    except (KeyError, ValueError):
        return None


def statusline_main(stdin: TextIO = sys.stdin, out: TextIO = sys.stdout) -> int:
    """Claude Code's `statusLine` command: it sends the session as JSON on stdin (its `cwd`)."""
    try:
        session = json.loads(stdin.read() or "{}")
    except ValueError:
        session = {}
    folder = (session.get("workspace") or {}).get("current_dir") or session.get("cwd") or os.getcwd()
    found = runs(Path(folder), session=_session_pid())[:3]
    if found:
        out.write(status_line(found) + "\n")
    return 0


# ---------------------------------------------------------------- `CLI watch`


GLYPHS = {"start": "●", "question": "?", "answer": "↳", "finish": "■"}


def render(event: dict[str, Any], started: dict[str, float]) -> str | None:
    """A finished line of the history, or None for an event the history does not show."""
    kind, role, text = event.get("kind"), event.get("role") or "", event.get("text") or ""
    stamp = time.strftime("%H:%M:%S", time.localtime(float(event.get("at") or 0)))
    if kind == "start":
        started[role] = float(event.get("at") or 0)
        return f"{stamp} ● {role}{(' · ' + text) if text else ''}"
    if kind == "end":
        took = started.pop(role, None)
        took_text = f" ({_elapsed(float(event.get('at') or 0) - took)})" if took else ""
        return f"{stamp} ✓ {role}{took_text} · {text}"
    if kind == "action":
        return f"{stamp}     · {text}"
    if kind == "log":
        return f"{stamp}   {text}"
    if kind in GLYPHS:
        return f"{stamp} {GLYPHS[kind]} {text}"
    return None


def pick(ticket: str | None, within: Path | None) -> Feed | None:
    """The newest live run of `ticket` (or any, without one) under `within`, else on the machine."""
    found = runs(within) or runs(None)
    if ticket:
        found = [status for status in found if ticket in {status.get("ticket"), status.get("key")}]
    if not found:
        return None
    return Feed(str(found[0].get("ticket")), key=str(found[0].get("key") or found[0].get("ticket")))


def watch(key: str | None = None, within: Path | None = None, once: bool = False, out: TextIO = sys.stdout,
          sleep: Callable[[float], None] = time.sleep, limit: float | None = None) -> int:
    """Draw a run until it ends (or Ctrl-C). `once` prints the history and returns, as does a non-terminal."""
    feed = pick(key, within)
    while feed is None:
        if once:
            out.write("no workflow run is live here\n")
            return 1
        out.write("\rwaiting for a workflow run to start…")
        out.flush()
        sleep(1.0)
        feed = pick(key, within)
    tty = out.isatty() and not once
    tail = Tail(feed.events_path)
    started: dict[str, float] = {}
    began = time.monotonic()
    tick = 0
    width = 0
    try:
        while True:
            lines = []
            for event in tail.read():
                line = render(event, started)
                if line:
                    lines.append(line)
            if tty and width:
                out.write("\r" + " " * width + "\r")
            for line in lines:
                out.write(line + "\n")
            status = feed.status()
            done = status.get("state") == "ended" or (status and not _alive(status.get("pid")))
            if done or not tty:
                if status and not done and not tty:
                    out.write(status_line([status]) + "\n")
                out.flush()
                return 0
            current = status_line([status]) if status else f"{FRAMES[tick % len(FRAMES)]} waiting for the run…"
            current = _short(current, max(20, _columns() - 1))
            out.write(current)
            out.flush()
            width = len(current)
            if limit is not None and time.monotonic() - began >= limit:
                out.write("\n")
                return 0
            tick += 1
            sleep(0.1)
    except KeyboardInterrupt:
        out.write("\n")
        return 0


def _columns() -> int:
    try:
        columns = os.get_terminal_size().columns
    except OSError:
        return 120
    return columns if columns > 0 else 120  # a terminal that reports no size

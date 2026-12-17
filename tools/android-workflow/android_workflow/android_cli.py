"""What the official Android CLI (`android`) on this machine can do, read once per binary and cached.

The stages that use the CLI (`evidence capture`, `skills`, and the backends measured against it:
`preview render`, `profiler`) ask `has("preview", "render")` instead of `shutil.which("android")`, so an
older CLI without a subcommand is never called for it. The answer comes from the CLI's own help: the
top-level commands and, for each, its subcommands (`android <command> --help`; on 1.1 a second-level
`--help` prints the top-level help, so the probe stops at two levels). The cache,
`STATE_HOME/android-cli.json`, is keyed on the binary's path, size and mtime: an update probes again.
No login state is read and nothing is installed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from android_workflow.paths import state_home

CACHE_FILE = "android-cli.json"
SCHEMA = 1
TIMEOUT = 20
# `  name   Description…` under `Commands:`; continuation lines are indented further and skipped.
COMMAND_LINE = re.compile(r"^  ([a-z][a-z0-9-]*)\s{2,}\S")


def _run(binary: str, *args: str) -> str:
    try:
        result = subprocess.run([binary, *args], capture_output=True, text=True, check=False, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def parse_commands(help_text: str) -> list[str]:
    """The command names listed under `Commands:` in one `--help` output."""
    names: list[str] = []
    inside = False
    for line in help_text.splitlines():
        if line.strip() == "Commands:":
            inside = True
            continue
        if inside:
            if line and not line.startswith(" "):
                break
            match = COMMAND_LINE.match(line)
            if match:
                names.append(match.group(1))
    return names


def _key(binary: str) -> dict[str, Any]:
    path = Path(binary).resolve()
    stat = path.stat()
    return {"path": str(path), "size": stat.st_size, "mtime": int(stat.st_mtime)}


def probe(binary: str) -> dict[str, Any]:
    root = _run(binary, "--help")
    commands: dict[str, list[str]] = {}
    top = parse_commands(root)
    for name in top:
        if name in {"help", "completion"}:
            continue
        sub = parse_commands(_run(binary, name, "--help"))
        # A command without subcommands prints its own options; one that falls back to the root help
        # lists the root commands again, which are not its subcommands.
        commands[name] = [] if sub == top else sub
    version = _run(binary, "--version").strip().splitlines()
    return {"version": version[-1].strip() if version else None, "commands": commands}


def info(refresh: bool = False) -> dict[str, Any]:
    """`{"installed": bool, "path", "version", "commands": {name: [sub, …]}, "cached": bool}`."""
    binary = shutil.which("android")
    if not binary:
        return {"installed": False, "path": None, "version": None, "commands": {}, "cached": False}
    try:
        key = _key(binary)
    except OSError:
        return {"installed": False, "path": None, "version": None, "commands": {}, "cached": False}
    cache = state_home() / CACHE_FILE
    if not refresh and cache.is_file():
        try:
            stored = json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stored = {}
        if stored.get("schema") == SCHEMA and stored.get("key") == key:
            return {"installed": True, "path": key["path"], "version": stored.get("version"),
                    "commands": stored.get("commands") or {}, "cached": True}
    found = probe(binary)
    if found["commands"]:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"schema": SCHEMA, "key": key, **found}, indent=2) + "\n", encoding="utf-8")
        tmp.replace(cache)
    return {"installed": True, "path": key["path"], **found, "cached": False}


def has(command: str, sub: str | None = None) -> bool:
    """Whether the installed CLI offers `android <command> [<sub>]`."""
    commands = info()["commands"]
    if command not in commands:
        return False
    return sub is None or sub in commands[command]

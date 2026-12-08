"""How long the host Mac slept inside a time window (lid closed, idle sleep).

A run's wall-clock times include the sleep, but nothing ran then: the emulator stopped and Python's
`time.monotonic` (on macOS) did not advance, so a timeout could not fire. The retro records the sleep so a
stage that "took" 60 min while the lid was closed is not read as a slow stage."""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import time
from datetime import datetime
from typing import Iterable

# `2026-12-08 08:20:59 -0300 Sleep               \tEntering Sleep state due to 'Clamshell Sleep'...`
LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [-+]\d{4}) (Sleep|Wake|DarkWake)\s*\t")
MIN_SECONDS = 60  # a shorter gap is noise next to a stage's own times
_CACHE: dict[str, tuple[float, list[tuple[float, float]]]] = {}
CACHE_SECONDS = 60  # `pmset -g log` takes ~2 s: one read serves every record captured in the next minute


def sleeps(lines: Iterable[str]) -> list[tuple[float, float]]:
    """(went to sleep, woke) pairs, epoch seconds, from `pmset -g log` lines; a sleep not yet woken from is left out."""
    found: list[tuple[float, float]] = []
    asleep: float | None = None
    for line in lines:
        match = LINE.match(line)
        if not match:
            continue
        try:
            at = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S %z").timestamp()
        except ValueError:
            continue
        if match.group(2) == "Sleep":
            asleep = at if asleep is None else asleep
        elif asleep is not None:
            found.append((asleep, at))
            asleep = None
    return found


def overlap(periods: Iterable[tuple[float, float]], start: float, end: float) -> float:
    return sum(max(0.0, min(end, woke) - max(start, slept)) for slept, woke in periods)


def slept_seconds(start: float | None, end: float | None = None) -> int | None:
    """Seconds the Mac slept between `start` and `end` (default now); None off macOS, with AW_HOST_SLEEP=0,
    or when the log is unreadable."""
    if not start or os.environ.get("AW_HOST_SLEEP", "1") == "0":
        return None
    periods = _periods()
    return None if periods is None else round(overlap(periods, float(start), float(end or time.time())))


def _periods() -> list[tuple[float, float]] | None:
    cached = _CACHE.get("pmset")
    if cached is not None and time.monotonic() - cached[0] < CACHE_SECONDS:
        return cached[1]
    if platform.system() != "Darwin" or shutil.which("pmset") is None:
        return None
    try:
        log = subprocess.run(["pmset", "-g", "log"], text=True, capture_output=True, errors="replace",
                             stdin=subprocess.DEVNULL, timeout=30, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if not log:
        return None
    periods = sleeps(log.splitlines())
    _CACHE["pmset"] = (time.monotonic(), periods)
    return periods

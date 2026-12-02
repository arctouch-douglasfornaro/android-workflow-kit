"""A second device for a long replay: half the Maestro flows run on it, at the same time.

A replay with `device.shard_min_flows` (6) or more flows to run in its single `maestro test` call splits
them between the run's device and one more emulator of the same AVD, so `before` and `after` captures
keep one screen size and density. That second emulator is one the workflow started, booted, and leased
to nobody: the replay leases it for its own process only (`locks.acquire` with its pid), installs the
same APK, sets the same demo look and runs its half while the run's device runs the other.

When none is free, `warm` starts a second copy of the run's AVD in the background (while there is room
under `device.max_emulators`) as the replay begins, so it boots during the build. The emulator allows
that copy only when the first one runs `-read-only`, as every emulator the workflow starts does. A copy not
booted by the time the flows start is left for the next replay: this one never waits for it.
`device.shard: false` turns it all off. A fix round and a performance ticket never shard (the first
stops at the first failure, the second times each flow alone on one device).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

SHARD_MIN_FLOWS = 6


def enabled(device_config: dict[str, Any]) -> bool:
    from android_workflow.emulator import NO_DEVICE_CHECK_ENV

    return device_config.get("shard", True) is not False and not os.environ.get(NO_DEVICE_CHECK_ENV)


def min_flows(device_config: dict[str, Any]) -> int:
    try:
        return max(int(device_config.get("shard_min_flows") or SHARD_MIN_FLOWS), 2)
    except (TypeError, ValueError):
        return SHARD_MIN_FLOWS


def _same_avd(target: Path, serial: str) -> tuple[str | None, str | None, list[str], dict[str, Any]]:
    """(adb, the run's AVD, the other workflow emulators of that AVD that are ready, the pool)."""
    from android_workflow.emulator import _read_pool, adb_path, devices

    adb = adb_path(target)
    pool = {str(item.get("serial")): item for item in _read_pool()}
    avd = (pool.get(serial) or {}).get("avd")
    if not adb or not avd:
        return adb, None, [], pool  # not a workflow emulator (a phone, one the developer opened): no twin
    ready = {item["serial"] for item in devices(adb) if item["state"] == "device"}
    twins = [name for name, item in pool.items() if name != serial and item.get("avd") == avd and name in ready]
    return adb, str(avd), sorted(twins), pool


def take(target: Path, serial: str, run: Path) -> str | None:
    """A booted emulator of `serial`'s AVD that no other run leases, leased to this process; else None."""
    from android_workflow.emulator import _booted, _pool_lock
    from android_workflow.locks import acquire, free_serials

    with _pool_lock():
        adb, avd, twins, _ = _same_avd(target, serial)
        if not adb or not avd:
            return None
        for twin in free_serials(twins, run):
            if _booted(adb, twin) and acquire(twin, run, mode="command", pid=os.getpid()) is not None:
                return twin
    return None


def give_back(run: Path, twin: str) -> None:
    from android_workflow.locks import release

    release(run, serial=twin, pid=os.getpid())


def warm(target: Path, serial: str, run: Path, flows_to_run: int, device_config: dict[str, Any]) -> dict[str, Any] | None:
    """Start a `-read-only` copy of the run's AVD for a later `take`, when this replay is long enough to
    shard, no twin is up and the pool has room. Returns the started record, or None."""
    if not enabled(device_config) or flows_to_run < min_flows(device_config):
        return None
    from android_workflow.emulator import READ_ONLY, _launch, _max_emulators, _pool_lock

    with _pool_lock():
        adb, avd, twins, pool = _same_avd(target, serial)
        if not adb or not avd or twins or any(item.get("avd") == avd and name != serial for name, item in pool.items()):
            return None  # a twin is up or still booting
        if READ_ONLY not in ((pool.get(serial) or {}).get("command") or []):
            return None  # started writable (before the pool ran -read-only): the emulator refuses a copy
        if len(pool) >= _max_emulators(target):
            return None
        started = _launch(target, run, avd=avd)
    return started if started.get("status") == "booting" else None


def split(flows: list[Path], last_seconds: dict[str, float]) -> tuple[list[Path], list[Path]]:
    """Two halves of about the same length: the longest flow first into the lighter half. A flow with no
    time yet counts as the mean of the known ones. Each half keeps the name order."""
    known = [value for value in last_seconds.values() if value > 0]
    default = sum(known) / len(known) if known else 1.0
    weight = {flow.name: last_seconds.get(flow.name) or default for flow in flows}
    halves: tuple[list[Path], list[Path]] = ([], [])
    totals = [0.0, 0.0]
    for flow in sorted(flows, key=lambda item: (-weight[item.name], item.name)):
        side = 0 if totals[0] <= totals[1] else 1
        halves[side].append(flow)
        totals[side] += weight[flow.name]
    return sorted(halves[0], key=lambda item: item.name), sorted(halves[1], key=lambda item: item.name)

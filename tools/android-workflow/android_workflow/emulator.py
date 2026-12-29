"""Give each run its own device: reuse one that is open and free, else start one more emulator.

A run leases one device (`locks`) for each device step and gives it back as soon as `next` answers
something else (`decide.settle_device`), so two runs never install their builds on one device at once
and no run holds an idle emulator through its code, review or delivery. The next device step asks for
the same device first (`prefer`). `claim` is the one entry point:

* the run already holds a device → that one (a leased emulator that died is dropped and replaced);
* a ready device nobody leases (an emulator the developer or another run opened, a phone) → leased;
* else, below `device.max_emulators` (default: one per 12 GB of memory, 2 to 4) emulators the workflow started → one more, started
  for this run and leased to it while it boots (the first AVD in `rank_avds` order that is not running
  and did not fail to boot lately: `device.avd` names, then phones, tablets, TV/Wear; else a second
  copy of the first, once its first copy has booted: two copies of one AVD never boot at once). Every
  emulator the workflow starts runs `-read-only` (the AVD's disk is read, a run's changes are dropped at
  exit), because the emulator allows a second copy only when every copy is: an AVD running writable
  (opened in Android Studio) never gets one;
* a leased emulator that is gone, or still not booted `device.boot_stall_seconds` (360) after it
  started, is `failed`: closed (when the workflow started it), its lease released, its AVD avoided for
  a while;
* else `busy`, naming who holds each device; `unavailable` with the reason when there is no SDK or AVD.

`device.dedicated` (default true; `false` or `ANDROID_WORKFLOW_DEDICATED_DEVICE=0` turns it off): a run
only ever uses an emulator the workflow started. An emulator the developer opened and a connected phone are never leased, waited
for or touched; a workflow emulator another run gave back is still reused (the lease keeps it to one run).

`--stop` gives the run's device back and closes the emulators the workflow started that this run
held (outside a run: that no lease holds) and no other live run is waiting for; an emulator another
run holds, or a device the developer connected or opened, is never closed. The CLI never creates an AVD
nor downloads anything: on a performance ticket with no AVD that renders on the GPU, it says which one to
create, and `next` asks the developer (default no: measure without frame numbers). The pool record lives in `~/.cache/android-workflow/` because the emulators
serve the whole machine.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import cache_dir, state_home

POOL_NAME = "emulators.json"
LEGACY_NAMES = ("emulator.json", "emulators-extra.json")
DEFAULT_BOOT_TIMEOUT = 300.0
DEFAULT_FREE_TIMEOUT = 1800.0
DEFAULT_MAX_EMULATORS = 2
READ_ONLY = "-read-only"
MAX_AUTO_EMULATORS = 4
DEFAULT_BOOT_STALL = 360.0  # an emulator not booted this long after it started is stuck: given up
FAILED_AVD_SECONDS = 1800.0  # an AVD that failed to boot is not the first choice for this long
FAILURES_NAME = "emulator-failures.json"
DEDICATED_ENV = "ANDROID_WORKFLOW_DEDICATED_DEVICE"
PORTS = range(5554, 5586, 2)
NO_DEVICE_CHECK_ENV = "ANDROID_WORKFLOW_NO_DEVICE_CHECK"  # the test suites: never touch a real device


def _record_path(_target: Path | None = None) -> Path:
    return state_home() / POOL_NAME


def _read_pool() -> list[dict[str, Any]]:
    """The emulators the workflow started that still run (records of older kits are merged in)."""
    items: list[dict[str, Any]] = []
    for name in (POOL_NAME, *LEGACY_NAMES):
        try:
            value = json.loads((state_home() / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items += [value] if isinstance(value, dict) and value else [item for item in value if isinstance(item, dict)] \
            if isinstance(value, list) else []
    unique: dict[str, dict[str, Any]] = {}
    for item in items:
        if item.get("serial") and _pid_alive(item.get("pid")):
            unique.setdefault(str(item["serial"]), item)
    return list(unique.values())


def _write_pool(items: list[dict[str, Any]]) -> None:
    path = _record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not items:
        for name in (POOL_NAME, *LEGACY_NAMES):
            try:
                (state_home() / name).unlink()
            except OSError:
                pass
        return
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(items, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    for name in LEGACY_NAMES:
        try:
            (state_home() / name).unlink()
        except OSError:
            pass


def _pool_lock():
    from android_workflow.locks import exclusive

    return exclusive(state_home() / "locks" / "emulators.lock", poll=0.1)


def _overrides(target: Path) -> dict[str, Any]:
    """`device` settings from the project config Setup recorded, then the developer's overrides."""
    merged: dict[str, Any] = {}
    for path in (cache_dir(target) / "project-config.json", target / ".ai" / "android-workflow.json"):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and isinstance(value.get("device"), dict):
            merged.update({key: item for key, item in value["device"].items() if item is not None})
        if isinstance(value, dict) and isinstance((value.get("tools") or {}).get("adb"), str):
            merged["_adb"] = value["tools"]["adb"]
    return merged


def sdk_roots(target: Path) -> list[Path]:
    """Where the Android SDK may be: environment, the app's local.properties, then the usual installs."""
    found: list[Path] = []
    for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(name):
            found.append(Path(os.environ[name]).expanduser())
    try:
        for line in (target / "local.properties").read_text(encoding="utf-8").splitlines():
            match = re.match(r"\s*sdk\.dir\s*=\s*(.+?)\s*$", line)
            if match:
                found.append(Path(match.group(1).replace("\\:", ":").replace("\\\\", "\\")).expanduser())
    except OSError:
        pass
    home = Path.home()
    found += [home / "Library" / "Android" / "sdk", home / "Android" / "Sdk"]
    unique: list[Path] = []
    for path in found:
        if path.is_dir() and path not in unique:
            unique.append(path)
    return unique


def _tool(target: Path, folder: str, name: str) -> str | None:
    for root in sdk_roots(target):
        candidate = root / folder / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def adb_path(target: Path) -> str | None:
    configured = _overrides(target).get("_adb")
    if configured and configured != "adb":
        return configured if (Path(configured).is_file() or shutil.which(configured)) else None
    return _tool(target, "platform-tools", "adb")


def emulator_path(target: Path) -> str | None:
    return _tool(target, "emulator", "emulator")


def _run(command: list[str], timeout: float = 15) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(command, text=True, capture_output=True, check=False, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None


def devices(adb: str) -> list[dict[str, str]]:
    """`adb devices`: every serial with its state (`device` is ready to use; `offline` is still booting)."""
    result = _run([adb, "devices"])
    if result is None or result.returncode != 0:
        return []
    found = []
    for line in result.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            found.append({"serial": parts[0], "state": parts[1]})
    return found


def list_avds(emulator: str) -> list[str]:
    result = _run([emulator, "-list-avds"], timeout=30)
    if result is None or result.returncode != 0:
        return []
    # Newer emulators print INFO/WARNING lines before the names; an AVD name has no spaces.
    return [line.strip() for line in result.stdout.splitlines()
            if line.strip() and not re.search(r"\s|\|", line.strip()) and not line.startswith(("INFO", "WARNING", "ERROR"))]


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:  # started by this very process (`emulator --wait`): reap it, or an exited one looks alive
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except (ChildProcessError, OSError):
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _booted(adb: str, serial: str) -> bool:
    result = _run([adb, "-s", serial, "shell", "getprop", "sys.boot_completed"], timeout=10)
    return bool(result and result.returncode == 0 and result.stdout.strip() == "1")


def _run_of(target: Path) -> Path | None:
    from android_workflow.paths import run_dir

    try:
        return run_dir(target)
    except (OSError, ValueError):
        return None


GB_PER_EMULATOR = 12  # an emulator plus its share of the Gradle builds that feed it


def _memory_gb() -> float | None:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
    except (ValueError, OSError, AttributeError):
        pass
    done = _run(["sysctl", "-n", "hw.memsize"], timeout=5)
    try:
        return int(done.stdout.strip()) / 2**30 if done and done.returncode == 0 else None
    except ValueError:
        return None


def auto_max_emulators() -> int:
    """How many emulators this machine runs at once when the project does not say: one per 12 GB of
    memory, between 2 and 4 (48 GB → 4)."""
    memory = _memory_gb()
    if not memory:
        return DEFAULT_MAX_EMULATORS
    return min(max(int(memory // GB_PER_EMULATOR), DEFAULT_MAX_EMULATORS), MAX_AUTO_EMULATORS)


def _max_emulators(target: Path) -> int:
    configured = _overrides(target).get("max_emulators")
    if configured in (None, "", "auto"):
        return auto_max_emulators()
    try:
        return max(int(configured), 1)
    except (TypeError, ValueError):
        return auto_max_emulators()


def dedicated(target: Path) -> bool:
    """Only emulators the workflow started: never the developer's own emulator or phone. On by default;
    the environment variable wins over `device.dedicated` in `.ai/android-workflow.json`."""
    value = os.environ.get(DEDICATED_ENV, "").strip().lower()
    if value:
        return value not in {"0", "false", "no", "off"}
    configured = _overrides(target).get("dedicated", True)
    return str(configured).strip().lower() not in {"0", "false", "no", "off"}


def _order(serials: list[str]) -> list[str]:
    """Emulators first (a phone may be in the developer's hand), then the rest, in adb's order."""
    return sorted(serials, key=lambda serial: not serial.startswith("emulator-"))


def _stall_limit(target: Path) -> float:
    try:
        return max(float(_overrides(target).get("boot_stall_seconds") or DEFAULT_BOOT_STALL), 1.0)
    except (TypeError, ValueError):
        return DEFAULT_BOOT_STALL


UNAUTHORIZED_GRACE_SECONDS = 60.0  # an emulator the workflow started that adb still calls unauthorized


def _adb_state(listed: list[dict[str, Any]], serial: str) -> str | None:
    return next((str(item["state"]) for item in listed if item["serial"] == serial), None)


def _stalled(target: Path, record: dict[str, Any] | None, lease: dict[str, Any] | None,
             state: str | None = None) -> str | None:
    """Why a held device that has not booted is given up, or None while it may still boot: the
    emulator the workflow started has been booting past `device.boot_stall_seconds` (from its start;
    a device it did not start: from the lease), or adb still calls it `unauthorized` a minute after it
    started: nobody accepts that prompt on an emulator, so it never boots for adb (a Play Store image
    whose guest does not trust this machine's adb key)."""
    began = (record or {}).get("started_at") or (lease or {}).get("since")
    if not isinstance(began, (int, float)):
        return None
    waited = time.time() - float(began)
    if record and state == "unauthorized" and waited >= UNAUTHORIZED_GRACE_SECONDS:
        return (f"the emulator {record.get('serial')} ({record.get('avd')}) is still unauthorized for adb after "
                f"{int(waited)}s: its image does not trust this machine's adb key")
    if waited < _stall_limit(target):
        return None
    what = f"the emulator {record.get('serial')} ({record.get('avd')})" if record else "the device"
    return f"{what} has not finished booting in {int(waited // 60)} min"


def _failures() -> dict[str, float]:
    try:
        value = json.loads((state_home() / FAILURES_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    now = time.time()
    return {str(name): float(when) for name, when in (value.items() if isinstance(value, dict) else [])
            if isinstance(when, (int, float)) and now - float(when) < FAILED_AVD_SECONDS}


def _note_failure(avd: Any) -> None:
    """An AVD that did not boot: `_pick_avd` prefers another one for `FAILED_AVD_SECONDS`."""
    if not avd:
        return
    path = state_home() / FAILURES_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps({**_failures(), str(avd): time.time()}, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _give_up(target: Path, adb: str, run: Path, serial: str, record: dict[str, Any] | None, reason: str) -> dict[str, Any]:
    """A held device that will not boot: close it (only one the workflow started), drop it from the
    pool, release the lease and remember its AVD failed. Called under `_pool_lock`."""
    from android_workflow.locks import release

    if record:
        _kill(adb, record, grace=5)
        _write_pool([item for item in _read_pool() if str(item.get("serial")) != serial])
        _note_failure(record.get("avd"))
    release(run, serial=serial)
    return {**(record or {}), "status": "failed", "serial": serial, "avd": (record or {}).get("avd"),
            "started_by_workflow": bool(record), "leased": False,
            "reason": reason + ": closed and its lease released; the next claim leases or starts another"}


def status(target: Path) -> dict[str, Any]:
    """What this run has or could use, without starting or leasing anything."""
    from android_workflow.locks import held_by, leases

    adb = adb_path(target)
    if not adb:
        return {"status": "unavailable", "reason": "adb not found: install the Android SDK platform-tools or set ANDROID_HOME"}
    pool = {str(item["serial"]): item for item in _read_pool()}
    listed = devices(adb)
    ready = [item["serial"] for item in listed if item["state"] == "device"]
    run = _run_of(target)
    held = leases() if run else {}
    for serial in held_by(run) if run else []:
        record = pool.get(serial)
        if serial in ready and _booted(adb, serial):
            return {**(record or {}), "status": "ready" if record else "connected", "serial": serial,
                    "devices": ready, "started_by_workflow": bool(record), "leased": True}
        if record or any(item["serial"] == serial for item in listed):
            stuck = _stalled(target, record, held.get(serial), _adb_state(listed, serial))
            if stuck:
                return {**(record or {}), "status": "failed", "serial": serial, "devices": ready,
                        "started_by_workflow": bool(record), "leased": True, "reason": stuck}
            return {**(record or {}), "status": "booting", "serial": serial, "devices": ready,
                    "started_by_workflow": bool(record), "leased": True}
    if dedicated(target):  # the developer's own devices are not this run's to see
        listed = [item for item in listed if item["serial"] in pool]
        ready = [serial for serial in ready if serial in pool]
    if ready:
        serial = _order(ready)[0]
        record = pool.get(serial)
        state = ("ready" if _booted(adb, serial) else "booting") if record else "connected"
        return {**(record or {}), "status": state, "serial": serial, "devices": ready, "started_by_workflow": bool(record)}
    if pool:
        record = next(iter(pool.values()))
        return {**record, "status": "booting", "started_by_workflow": True, "devices": ready}
    if listed and all(item["state"] == "unauthorized" for item in listed):
        return {"status": "unauthorized", "devices": [item["serial"] for item in listed], "started_by_workflow": False,
                "reason": "a phone is connected but USB debugging is not authorized: accept the prompt on the phone"}
    if listed:
        # A device is there but not usable yet (an emulator still starting, a phone waiting for the
        # USB-debugging prompt): never start a second one next to it.
        return {"status": "booting", "devices": [f"{item['serial']} ({item['state']})" for item in listed],
                "started_by_workflow": False,
                "reason": "a device is connected but not ready; an unauthorized phone needs its USB-debugging prompt accepted"}
    return {"status": "no_device", "reason": "no device connected"}


def _avd_home() -> Path:
    if os.environ.get("ANDROID_AVD_HOME"):
        return Path(os.environ["ANDROID_AVD_HOME"]).expanduser()
    if os.environ.get("ANDROID_USER_HOME"):
        return Path(os.environ["ANDROID_USER_HOME"]).expanduser() / "avd"
    return Path.home() / ".android" / "avd"


def _avd_config(name: str) -> dict[str, str]:
    """The AVD's `config.ini` as key → value; empty when it cannot be read."""
    home = _avd_home()
    folder = home / f"{name}.avd"
    try:
        for line in (home / f"{name}.ini").read_text(encoding="utf-8").splitlines():
            if line.startswith("path="):
                folder = Path(line.split("=", 1)[1].strip())
                break
    except OSError:
        pass
    try:
        lines = (folder / "config.ini").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    return {key.strip(): value.strip() for key, _, value in (line.partition("=") for line in lines) if _}


def avd_play_store(name: str) -> bool:
    """A Play Store image: adb must be authorized inside the guest, which a headless emulator can fail."""
    config = _avd_config(name)
    return config.get("PlayStore.enabled", "").lower() in {"true", "yes"} or "playstore" in config.get("tag.id", "")


def avd_kind(name: str) -> str:
    """`phone`, `tablet` or `other` (TV, Wear, Automotive) from the AVD's config; `phone` when unknown.
    A tablet is a smallest width of 600 dp or more."""
    config = _avd_config(name)
    tag = config.get("tag.id", "").lower()
    if any(word in tag for word in ("tv", "wear", "automotive")):
        return "other"
    try:
        width, height = int(config["hw.lcd.width"]), int(config["hw.lcd.height"])
        density = int(config.get("hw.lcd.density") or 160)
        return "tablet" if min(width, height) * 160 / max(density, 1) >= 600 else "phone"
    except (KeyError, ValueError):
        return "tablet" if "tablet" in config.get("hw.device.name", "").lower() else "phone"


def avd_api(name: str) -> int | None:
    """The AVD's API level from its config.ini (`image.sysdir.1=system-images/android-37.0/...`, else
    `target=android-29`); None when it cannot say."""
    config = _avd_config(name)
    for value in (config.get("image.sysdir.1", ""), config.get("target", "")):
        found = re.search(r"android-(\d+)", value)
        if found:
            return int(found.group(1))
    return None


def avd_renderer(name: str) -> str:
    """`gpu`, `software` or `unknown` (hw.gpu.mode auto: the host decides at boot) from the AVD's config.ini."""
    from android_workflow.perf import renderer_from

    return str(renderer_from({}, "", _avd_config(name))["renderer"])


# --- the device a measurement needs ------------------------------------------------------------------
# A performance ticket measures frames, and frame times only mean something on a GPU (software rendering
# moves them run to run) and on an API the measured code runs on (a benchmark module's minSdk). The need is
# `{"perf": true, "min_api": N}`: `CLI emulator --wait-free --for perf --min-api N` gives it, a run keeps it
# in RUN/device-need.json, and every device step of a performance ticket asks for `{"perf": true}` at least.
# A device that fits comes first; an AVD that fits starts when the pool may grow; with none, the run takes
# what is free (its frames then count for nothing) and the answer says which AVD to create: nothing is
# ever created or downloaded, and an emulator someone else opened is never restarted with other flags.
NEED_FILE = "device-need.json"
FIT_FILE = "device-fit.json"
DEFAULT_PERF_API = 34  # the AVD to suggest when no API is asked for: a recent image draws on the host GPU


def run_need(run: Path | None) -> dict[str, Any] | None:
    """The need this run's device steps ask for: RUN/device-need.json, else `{"perf": true}` on a
    performance ticket, else None (a replay that measures nothing takes any device, as before); plus
    the screen kind the Planner asked for (`device_kind` in ticket-spec.json or review-spec.json:
    `{"kind": "tablet"}`) when device-need.json names none."""
    if run is None:
        return None
    need: dict[str, Any] | None = None
    try:
        saved = json.loads((run / NEED_FILE).read_text(encoding="utf-8"))
        if isinstance(saved, dict) and saved:
            need = saved
    except (OSError, ValueError):
        pass
    if need is None:
        from android_workflow.flows import _perf_ticket

        need = {"perf": True} if _perf_ticket(run) else None
    kind = planned_kind(run)
    if kind and not (need or {}).get("kind"):
        need = {**(need or {}), "kind": kind}
    return need


def planned_kind(run: Path) -> str | None:
    """`tablet` when the Planner said a device AC needs a tablet screen (`device_kind` in the spec)."""
    for name in ("ticket-spec.json", "review-spec.json"):
        try:
            value = json.loads((run / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        kind = value.get("device_kind") if isinstance(value, dict) else None
        if kind in KINDS and kind != "phone":
            return str(kind)
    return None


def save_need(run: Path | None, need: dict[str, Any] | None) -> None:
    if run is not None and need and run.is_dir():
        (run / NEED_FILE).write_text(json.dumps(need, indent=2) + "\n", encoding="utf-8")


def decline_new_avd(run: Path | None, answer: str = "declined") -> None:
    """The developer's answer to `next`'s offer to create an AVD that fits (`declined` also when they did
    not answer): kept in RUN/device-need.json so the run asks once and measures without frame numbers."""
    if run is None or not run.is_dir():
        return
    save_need(run, {**(run_need(run) or {"perf": True}), "new_avd": answer})


def fit_note(run: Path | None) -> str | None:
    """Why this run measures on a device that does not fit its need (RUN/device-fit.json), for the PR."""
    if run is None:
        return None
    try:
        value = json.loads((run / FIT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return str(value.get("reason")) if isinstance(value, dict) and value.get("reason") else None


KINDS = ("phone", "tablet")
TABLET_DP = 600  # the smallest width from which Android lays a screen out as a tablet (sw600dp)


def screen_kind(adb: str, serial: str) -> str:
    """`tablet` when the device's smallest width is at least 600 dp (`wm size` / `wm density`), else
    `phone` (also when the device does not say)."""
    def shell(*args: str) -> str:
        result = _run([adb, "-s", serial, "shell", *args], timeout=15)
        return result.stdout if result and result.returncode == 0 else ""

    sizes = re.findall(r"(\d+)x(\d+)", shell("wm", "size"))
    densities = re.findall(r"(\d+)", shell("wm", "density"))
    if not sizes or not densities:
        return "phone"
    width, height = (int(value) for value in sizes[-1])  # an `Override size` comes after the physical one
    density = int(densities[-1])
    return "tablet" if min(width, height) * 160 / max(density, 1) >= TABLET_DP else "phone"


def need_text(need: dict[str, Any]) -> str:
    """What `need` asks for, in words: `GPU rendering, API >= 34, a tablet screen (smallest width >= 600 dp)`."""
    parts = (["GPU rendering"] if need.get("perf") else []) \
        + ([f"API >= {need['min_api']}"] if need.get("min_api") else []) \
        + ([f"a {need['kind']} screen" + (f" (smallest width >= {TABLET_DP} dp)" if need["kind"] == "tablet" else "")]
           if need.get("kind") else [])
    return ", ".join(parts) or "any device"


def _fits(found: dict[str, Any], need: dict[str, Any]) -> str | None:
    """Why a device (`{"renderer", "api", "kind"}`) does not fit `need`; None when it fits."""
    if need.get("kind") and found.get("kind") and found["kind"] != need["kind"]:
        return f"a {found['kind']} screen, not a {need['kind']}"
    if need.get("perf") and found.get("renderer") == "software":
        return "software rendering"
    minimum = need.get("min_api")
    if isinstance(minimum, int) and minimum and not (isinstance(found.get("api"), int) and found["api"] >= minimum):
        return f"API {found.get('api') or '?'} < {minimum}"
    return None


def device_fit(adb: str, serial: str, need: dict[str, Any], avd: str | None = None) -> dict[str, Any]:
    """`{"serial", "renderer", "api", "kind", "why", "misfit"}`: what `serial` renders with (read from the
    device, only when `need` asks for GPU or an API) and its screen kind (from its AVD when the workflow
    started it, else from the device)."""
    found: dict[str, Any] = {}
    if need.get("perf") or need.get("min_api"):
        from android_workflow.perf import device_renderer

        found.update(device_renderer(serial, adb))
    if need.get("kind"):
        found["kind"] = avd_kind(avd) if avd else screen_kind(adb, serial)
    return {"serial": serial, **found, "misfit": _fits(found, need)}


def _fit_of(adb: str, serial: str, need: dict[str, Any], pool: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """`device_fit`, reading the screen kind of an emulator the workflow started from its AVD."""
    avd = (pool.get(serial) or {}).get("avd") if need.get("kind") else None
    return device_fit(adb, serial, need, avd) if avd else device_fit(adb, serial, need)


def _avd_found(name: str) -> dict[str, Any]:
    return {"renderer": avd_renderer(name), "api": avd_api(name), "kind": avd_kind(name)}


def fitting_avds(avds: list[str], preferred: list[str], need: dict[str, Any]) -> list[str]:
    """The AVDs whose config.ini fits `need`, in `rank_avds` order, an explicit GPU before `auto`."""
    fit = [name for name in rank_avds(avds, preferred)
           if not _fits(_avd_found(name), need)]
    return sorted(fit, key=lambda name: avd_renderer(name) != "gpu")


def avd_to_create(need: dict[str, Any], avds: list[str]) -> dict[str, Any]:
    """Which AVD to create when none fits `need` (system image and flags). Creates nothing."""
    import platform

    api = int(need.get("min_api") or DEFAULT_PERF_API)
    abi = "arm64-v8a" if platform.machine().lower() in {"arm64", "aarch64"} else "x86_64"
    image = f"system-images;android-{api};google_apis;{abi}"
    tablet = need.get("kind") == "tablet"
    name = f"{'Tablet' if tablet else 'Perf'}_API_{api}"
    gpu = bool(need.get("perf"))
    commands = [f'sdkmanager "{image}"',
                f'avdmanager create avd -n {name} -k "{image}" -d {"pixel_tablet" if tablet else "pixel_6"}']
    if gpu:
        commands.append(f"set hw.gpu.enabled=yes and hw.gpu.mode=host in {name}.avd/config.ini")
    return {"system_image": image, "name": name, "kind": "tablet" if tablet else "phone",
            "config": {"hw.gpu.enabled": "yes", "hw.gpu.mode": "host"} if gpu else {},
            "commands": commands,
            "why": f"none of the {len(avds)} AVD(s) on this machine fits ({need_text(need)})",
            "note": "created only after the developer says yes (`next` asks: it downloads several GB); "
                    + ("without a yes the run measures without frame numbers" if gpu and not tablet
                       else "without a yes the AC that need it stay unverified on the device")}


def _preferred_avds(target: Path) -> list[str]:
    """`device.avd` as a list: one name or a list of names, in the developer's order."""
    value = _overrides(target).get("avd")
    names = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return [str(name).strip() for name in names if str(name).strip()]


def rank_avds(avds: list[str], preferred: list[str]) -> list[str]:
    """The developer's `device.avd` names first, in their order; then every other AVD the SDK lists,
    phones before tablets before TV/Wear, and in each kind the images without the Play Store first
    (theirs never wait on an adb authorization), else in the SDK's order. A new AVD joins its group
    with no config."""
    order = {"phone": 0, "tablet": 1, "other": 2}
    first = [name for name in preferred if name in avds]
    rest = [name for name in avds if name not in first]
    return first + sorted(rest, key=lambda name: (order[avd_kind(name)], avd_play_store(name)))


def _pick_avd(target: Path, adb: str, emulator: str, avd: str | None) -> tuple[str | None, bool, list[str]]:
    """(AVD, read_only, warnings): the first free AVD in `rank_avds` order (`device.avd` names, then
    phones, tablets, the rest), skipping the ones running or that failed to boot lately; when every
    AVD runs, a `-read-only` copy of the first, but only once every copy of it has booted: two copies
    of one AVD booting at once kill the second. `(None, False, [why])` while it must wait for that boot."""
    avds = list_avds(emulator)
    if not avds:
        return None, False, []
    pool = _read_pool()
    listed = [item["serial"] for item in devices(adb)]
    ours = {str(item.get("serial")) for item in pool}
    # The emulator refuses a second copy of an AVD unless every copy runs -read-only: one the developer
    # opened, or a pool emulator from before the pool started them -read-only, is writable.
    writable = _running_avds(adb, [serial for serial in listed if serial not in ours]) \
        | {str(item.get("avd")) for item in pool if READ_ONLY not in (item.get("command") or [])}
    running = writable | {str(item.get("avd")) for item in pool}
    booting = {str(item.get("avd")) for item in pool if not _booted(adb, str(item["serial"]))}
    failed = _failures()
    warnings = []
    if avd and avd in avds:
        # Asked for by name (`--avd`): that AVD or nothing, never another one in its place.
        if avd not in running:
            return avd, False, warnings
        if avd in writable:
            return None, False, [f"{avd} runs writable (opened outside the workflow, or before its emulators ran "
                                 "-read-only): no second copy of it can start"]
        if avd in booting:
            return None, False, [f"{avd} is still booting: a second copy starts -read-only once it has booted"]
        return avd, True, [*warnings, f"{avd} is already running: starting a -read-only copy of it"]
    preferred = _preferred_avds(target)
    missing = [name for name in preferred if name not in avds]
    if missing:
        warnings.append(f"device.avd {missing} not found; the SDK lists {avds}")
    ranked = rank_avds(avds, preferred)
    first = next((name for name in preferred if name in avds), None)
    idle = [name for name in ranked if name not in running]
    fresh = [name for name in idle if name not in failed]
    if fresh or idle:
        chosen = (fresh or idle)[0]
        if first and chosen != first:
            why = "failed to boot lately" if first in failed else "is already running"
            warnings.append(f"device.avd {first!r} {why}: using {chosen!r} instead")
        return chosen, False, warnings
    copyable = [name for name in ranked if name not in writable]
    again = [name for name in copyable if name not in booting]
    if not again:
        if not copyable:
            return None, False, ["every AVD runs writable (opened outside the workflow, or before its emulators "
                                 "ran -read-only): no second copy can start"]
        names = sorted(booting & set(avds))
        return None, False, [f"{', '.join(names)} is still booting: a second copy starts -read-only once it has booted"]
    chosen = next((name for name in again if name not in failed), again[0])
    if first and chosen != first:
        warnings.append(f"device.avd {first!r} is busy: using {chosen!r} -read-only instead")
    return chosen, True, warnings


def _launch(target: Path, run: Path | None, avd: str | None = None, headless: bool | None = None) -> dict[str, Any]:
    """Start one more emulator in the background and add it to the pool. Returns at once."""
    adb = adb_path(target)
    emulator = emulator_path(target)
    if not adb:
        return {"status": "unavailable", "reason": "adb not found: install the Android SDK platform-tools or set ANDROID_HOME"}
    if not emulator:
        return {"status": "unavailable", "reason": "no device connected and the Android emulator was not found (set ANDROID_HOME)"}
    chosen, read_only, warnings = _pick_avd(target, adb, emulator, avd)
    if not chosen and warnings:
        return {"status": "wait_boot", "reason": warnings[0]}
    if not chosen:
        return {"status": "unavailable", "reason": "no device connected and no Android Virtual Device exists; "
                "create one in Android Studio (Device Manager) or connect a phone"}
    pool = _read_pool()
    taken = {item["serial"] for item in devices(adb)} | {str(item.get("serial")) for item in pool}
    port = next((number for number in PORTS if f"emulator-{number}" not in taken), None)
    if port is None:
        return {"status": "unavailable", "reason": "every emulator port is taken"}
    if headless is None:
        headless = bool(_overrides(target).get("emulator_headless"))
    log = state_home() / f"emulator-{port}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    # Always -read-only: the AVD's disk (an account logged in before) is read, nothing a run changes is
    # kept, and a second copy of the AVD can run beside it (a replay's twin, `shard.py`).
    command = [emulator, "-avd", chosen, "-port", str(port), "-no-snapshot-save", "-no-boot-anim", READ_ONLY]
    if headless:
        command.append("-no-window")
    with log.open("w", encoding="utf-8") as handle:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT,
                                       start_new_session=True)
        except OSError as error:
            return {"status": "unavailable", "reason": f"could not start the emulator: {error}"}
    record = {"avd": chosen, "serial": f"emulator-{port}", "pid": process.pid, "started_at": time.time(),
              "headless": headless, "log": str(log), "command": command,
              **({"started_for": str(run)} if run else {})}
    _write_pool([*pool, record])
    return {**record, "status": "booting", "started_by_workflow": True, **({"warnings": warnings} if warnings else {})}


def claim(target: Path, record: bool = True, avd: str | None = None, headless: bool | None = None,
          prefer: dict[str, Any] | None = None, need: dict[str, Any] | None = None) -> dict[str, Any]:
    """The device this run uses: `ready`/`connected` (leased, booted), `booting` (leased, starting),
    `busy` (every device is another run's and no more emulators may start), or `unavailable` /
    `unauthorized` / `no_device` with the reason. With `record=False` nothing is started or leased.
    `prefer` (`{"serial", "avd"}`, the device the run used last) orders the free ones: that serial, then
    one of the same AVD, then the rest; it never makes the run wait. `need` (`{"perf": true, "min_api": N}`,
    default `run_need`: a performance ticket asks for a GPU) puts the devices that fit it first, starts an
    AVD that fits, and says which AVD to create when none does (`_unmet`, `_fit_record`)."""
    from android_workflow.locks import acquire, free_serials, held_by, leases, release, run_label, want

    run = _run_of(target)
    if os.environ.get(NO_DEVICE_CHECK_ENV):
        return _claim_reported(target, run, record, prefer)
    adb = adb_path(target)
    if not adb:
        return {"status": "unavailable", "reason": "adb not found: install the Android SDK platform-tools or set ANDROID_HOME"}
    if run is None:
        return start(target, avd=avd, headless=headless)
    need = need if need is not None else run_need(run)
    with _pool_lock():
        if record:
            want(run)
        pool = {str(item["serial"]): item for item in _read_pool()}
        listed = devices(adb)
        ready = [item["serial"] for item in listed if item["state"] == "device"]
        only_ours = dedicated(target)
        held = leases()
        for serial in held_by(run):
            if serial in ready and _booted(adb, serial):
                fit = _fit_of(adb, serial, need, pool) if need else None
                if fit and fit["misfit"] and record and not _measured_on(run, serial):
                    release(run, serial=serial)  # nothing measured on it yet: look for one that fits below
                    continue
                return {**pool.get(serial, {}), "status": "ready" if serial in pool else "connected", "serial": serial,
                        "devices": ready, "started_by_workflow": serial in pool, "leased": True,
                        **({"fit": fit} if fit else {})}
            if serial in pool or any(item["serial"] == serial for item in listed):
                stuck = _stalled(target, pool.get(serial), held.get(serial), _adb_state(listed, serial))
                if stuck and record:
                    return _give_up(target, adb, run, serial, pool.get(serial), stuck)
                if stuck:
                    return {**pool.get(serial, {}), "status": "failed", "serial": serial, "reason": stuck,
                            "started_by_workflow": serial in pool, "leased": True}
                return {**pool.get(serial, {}), "status": "booting", "serial": serial, "devices": ready,
                        "started_by_workflow": serial in pool, "leased": True}
            if record:
                release(run, serial=serial)  # its emulator is gone: lease another one below
        free = [serial for serial in _order(free_serials(ready, run))
                if (serial in pool or not only_ours) and _booted(adb, serial)]
        if prefer:
            free.sort(key=lambda serial: (serial != prefer.get("serial"),
                                          (pool.get(serial) or {}).get("avd") != prefer.get("avd")))
        fits: dict[str, dict[str, Any]] = {}
        if need and free:
            fits = {serial: _fit_of(adb, serial, need, pool) for serial in free}
            good = [serial for serial in free if not fits[serial]["misfit"]]
            if good:
                free = good + [serial for serial in free if serial not in good]
            else:
                other = _unmet(target, adb, run, need, record, pool, listed, avd, headless)
                if other:
                    return other
                # the closest one: a GPU before software, then the highest API
                free.sort(key=lambda serial: (fits[serial].get("renderer") == "software", -(fits[serial].get("api") or 0)))
        if free:
            serial = free[0]
            fit = _fit_record(target, run, need, fits.get(serial), record) if need else None
            if record:
                acquire(serial, run)
            return {**pool.get(serial, {}), "status": "ready" if serial in pool else "connected", "serial": serial,
                    "devices": ready, "started_by_workflow": serial in pool, "leased": record,
                    **({"fit": fit} if fit else {})}
        held = leases()
        idle_booting = [serial for serial in pool if serial not in held  # every booted free one was taken above
                        and not _stalled(target, pool[serial], None, _adb_state(listed, serial))]
        if idle_booting:
            if record:
                acquire(idle_booting[0], run)
            return {**pool[idle_booting[0]], "status": "booting", "started_by_workflow": True, "leased": record}
        unready = [item for item in listed if item["state"] != "device" and item["serial"] not in pool]
        if unready and not held and not only_ours and all(item["state"] != "unauthorized" for item in unready):
            return {"status": "booting", "devices": [f"{item['serial']} ({item['state']})" for item in unready],
                    "started_by_workflow": False, "reason": "a device is connected but not ready yet"}
        maximum = _max_emulators(target)
        holders = {serial: run_label((held.get(serial) or {}).get("run") or "?")
                   for serial in [*(serial for serial in ready if serial in pool or not only_ours), *pool] if serial in held}
        if len(pool) < maximum:
            if not record:
                return {"status": "would_start", "reason": "no free device: one more emulator starts for this run",
                        "holders": holders}
            wanted = avd or (_avd_that_fits(target, adb, need, pool, listed) if need else None)
            started = _launch(target, run, avd=wanted, headless=headless)
            if started.get("status") == "booting":
                acquire(str(started["serial"]), run)
                return {**started, "leased": True, "holders": holders}
            if started.get("status") == "wait_boot":  # `--wait-free` claims again until it may start
                return {"status": "busy", "holders": holders, "reason": started["reason"]}
            if not holders:
                return started
            return {"status": "busy", "holders": holders, "reason": f"could not start one more emulator: {started.get('reason')}"}
        if not holders and listed and not only_ours and all(item["state"] == "unauthorized" for item in listed):
            return {"status": "unauthorized", "devices": [item["serial"] for item in listed], "started_by_workflow": False,
                    "reason": "a phone is connected but USB debugging is not authorized: accept the prompt on the phone"}
        return {"status": "busy", "holders": holders, **({"dedicated": True} if only_ours else {}),
                "reason": f"every device is in use and {len(pool)} of device.max_emulators={maximum} emulators already run"
                          + ("; device.dedicated: devices the developer opened or connected are never used" if only_ours else "")
                          + (f"; this run needs {need_text(need)}" if need and need.get("kind") else "")}


def _measured_on(run: Path, serial: str) -> bool:
    """A replay of this run already measured performance on `serial`: base and change stay on it."""
    for name in ("replay-before.json", "replay.json"):
        try:
            value = json.loads((run / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(value, dict) and (value.get("perf_device") or {}).get("serial") == serial:
            return True
    return False


def _avd_that_fits(target: Path, adb: str, need: dict[str, Any], pool: dict[str, dict[str, Any]],
                   listed: list[dict[str, str]]) -> str | None:
    """The first AVD whose config.ini fits `need` and that nothing runs (never a copy: one the developer
    opened writable cannot have one)."""
    emulator = emulator_path(target)
    if not emulator:
        return None
    running = {str(item.get("avd")) for item in pool.values()} | _running_avds(
        adb, [item["serial"] for item in listed if item["serial"] not in pool])
    return next((name for name in fitting_avds(list_avds(emulator), _preferred_avds(target), need)
                 if name not in running), None)


def _unmet(target: Path, adb: str, run: Path, need: dict[str, Any], record: bool, pool: dict[str, dict[str, Any]],
           listed: list[dict[str, str]], avd: str | None, headless: bool | None) -> dict[str, Any] | None:
    """No free device fits `need`: start an AVD that fits when the pool may grow (for a screen kind, also
    by closing an emulator of the pool nobody leases that does not fit); with a minimum API or a screen
    kind asked for, wait (`busy`) for a running emulator of an AVD that fits; else None (the caller takes
    a free device that does not fit and says so)."""
    from android_workflow.locks import acquire, leases, run_label

    name = avd or _avd_that_fits(target, adb, need, pool, listed)
    if name and len(pool) >= _max_emulators(target) and need.get("kind") and record:
        held = leases()
        idle = [item for serial, item in pool.items()
                if serial not in held and _fits(_avd_found(str(item.get("avd"))), need)]
        if idle:  # the pool is full of phones nobody uses right now: one makes room for the tablet
            _kill(adb, idle[0], grace=10)
            _write_pool([item for item in _read_pool() if str(item.get("serial")) != str(idle[0].get("serial"))])
            pool = {serial: item for serial, item in pool.items() if serial != str(idle[0].get("serial"))}
    if name and len(pool) < _max_emulators(target):
        if not record:
            return {"status": "would_start", "avd": name, "reason": f"no free device fits: {name} starts for this run"}
        started = _launch(target, run, avd=name, headless=headless)
        if started.get("status") == "booting":
            acquire(str(started["serial"]), run)
            return {**started, "leased": True, "fit": {"avd": name, "renderer": avd_renderer(name),
                                                        "api": avd_api(name), "misfit": None}}
    if need.get("min_api") or need.get("kind"):
        held = leases()
        busy = {serial: run_label((held.get(serial) or {}).get("run") or "?") for serial, item in pool.items()
                if serial in held and not _fits(_avd_found(str(item.get("avd"))), need)}
        if busy:
            return {"status": "busy", "holders": busy,
                    "reason": f"the emulators that fit ({need_text(need)}) are in use: "
                              + ", ".join(f"{serial} ({label})" for serial, label in busy.items())}
    return None


def _fit_record(target: Path, run: Path, need: dict[str, Any], fit: dict[str, Any] | None,
                record: bool) -> dict[str, Any] | None:
    """`fit` of the device the run takes. A misfit also says which AVD to create when none on the machine
    fits (`create_avd`: never created here; `next` asks the developer first) and is kept in
    RUN/device-fit.json, so the performance report and the PR say why there are no frame numbers."""
    if not fit:
        return None
    path = run / FIT_FILE
    if not fit.get("misfit"):
        if record:
            path.unlink(missing_ok=True)
        return fit
    emulator = emulator_path(target)
    avds = list_avds(emulator) if emulator else []
    fitting = fitting_avds(avds, _preferred_avds(target), need)
    wanted = need_text(need)
    what = "a performance measurement" if need.get("perf") and not need.get("kind") else "this run"
    fit = {**fit, "reason": f"no device that fits {what} ({wanted}) is free or can start: "
                            f"{fit['serial']} has {fit['misfit']}"
                            + (f"; {', '.join(fitting)} fit(s) but cannot start now" if fitting
                               else "; no AVD on this machine fits")}
    if not fitting:
        fit["create_avd"] = avd_to_create(need, avds)
    if record and run.is_dir():
        path.write_text(json.dumps(fit, indent=2) + "\n", encoding="utf-8")
    return fit


def _claim_reported(target: Path, run: Path | None, record: bool,
                    prefer: dict[str, Any] | None = None) -> dict[str, Any]:
    """`claim` with device checks off (`ANDROID_WORKFLOW_NO_DEVICE_CHECK`, the test suites): the devices
    are what `status` reports, leases work as usual, and no emulator is ever started."""
    from android_workflow.locks import acquire, free_serials, lease_of, run_label

    current = status(target)
    if current.get("status") not in {"connected", "ready"}:
        return current
    serials = [str(current["serial"])] if current.get("serial") else []
    serials += [str(serial) for serial in current.get("devices") or [] if str(serial) not in serials]
    free = free_serials(serials, run) if run else serials
    if prefer:
        free.sort(key=lambda serial: serial != prefer.get("serial"))
    if free:
        if record and run:
            acquire(free[0], run)
        return {**current, "serial": free[0], "leased": bool(record and run)}
    return {"status": "busy", "holders": {serial: run_label((lease_of(serial) or {}).get("run") or "?") for serial in serials},
            "reason": "every device is in use (device checks are off: no emulator starts)"}


def start(target: Path, avd: str | None = None, headless: bool | None = None) -> dict[str, Any]:
    """`CLI emulator`: the run's device (see `claim`). Outside a run: a connected device, else one
    emulator the workflow started, else a new one."""
    if _run_of(target) is not None:
        return claim(target, avd=avd, headless=headless)
    current = status(target)
    if current["status"] != "no_device":
        return current
    with _pool_lock():
        return _launch(target, None, avd=avd, headless=headless)


def wait(target: Path, timeout: float | None = None, poll: float = 2.0) -> dict[str, Any]:
    """Block until the run's device (or, outside a run, any device) has booted."""
    adb = adb_path(target)
    if not adb:
        return status(target)
    limit = timeout if timeout is not None else float(_overrides(target).get("boot_timeout_seconds") or DEFAULT_BOOT_TIMEOUT)
    deadline = time.monotonic() + limit
    watched: dict[str, Any] = {}
    while True:
        current = status(target)
        serial = current.get("serial")
        if current.get("started_by_workflow") and serial:
            watched = {**current}
        elif watched and not _pid_alive(watched.get("pid")):
            tail = ""
            try:
                tail = " ".join(Path(str(watched.get("log", ""))).read_text(encoding="utf-8", errors="replace").splitlines()[-3:])
            except OSError:
                pass
            _note_failure(watched.get("avd"))
            return {"status": "failed", "avd": watched.get("avd"), "serial": watched.get("serial"),
                    "reason": "the emulator exited while booting" + (f": {tail}" if tail else "")}
        if current["status"] in {"ready", "unavailable", "no_device", "unauthorized", "failed"}:
            if current["status"] == "no_device" and watched:
                pass  # the emulator it started vanished from adb: the pid check above reports it
            else:
                return current
        if current["status"] == "connected":
            serials = current.get("devices") or []
            if len(serials) == 1 and not _booted(adb, serials[0]):
                pass  # a device that is still starting up: keep waiting
            else:
                return current
        if time.monotonic() >= deadline:
            return {**current, "status": "timed_out", "reason": f"the device did not finish booting in {int(limit)}s"}
        time.sleep(poll)


def _kill(adb: str | None, record: dict[str, Any], grace: float) -> None:
    pid = int(record["pid"])
    if adb and record.get("serial"):
        _run([adb, "-s", str(record["serial"]), "emu", "kill"], timeout=15)
    deadline = time.monotonic() + grace
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.5)
    if _pid_alive(pid):
        try:
            os.killpg(pid, signal.SIGTERM)  # the group the workflow created when it started the emulator
        except OSError:
            pass
        time.sleep(1)


def stop(target: Path, grace: float = 20.0) -> dict[str, Any]:
    """Give the run's device back; close the emulators the workflow started that this run held (outside
    a run: that no lease holds), unless another live run still has a Device stage ahead (it reuses one).
    An emulator another run holds is refused by name; a device the developer opened or connected is
    never closed."""
    from android_workflow.locks import held_by, leases, release, run_label, unwant, wanting

    run = _run_of(target)
    mine = set(held_by(run)) if run else set()
    released = release(run) if run else []
    if run:
        unwant(run)
    adb = adb_path(target)
    with _pool_lock():
        pool = _read_pool()
        held = leases()
        holders = {str(lease.get("run")) for lease in held.values()}
        waiting = [item for item in wanting(exclude=run) if item not in holders]  # still needs a device of its own
        kept, stopped, reasons, refused = [], [], {}, {}
        for record in pool:
            serial = str(record["serial"])
            if serial in held:
                kept.append(record)
                reasons[serial] = f"leased to {run_label(held[serial].get('run') or '?')}"
                if run and serial not in mine:
                    refused[serial] = (f"held by {run_label(held[serial].get('run') or '?')}: only the run "
                                       "that holds it stops it")
                continue
            if run and serial not in mine and str(record.get("started_for") or "") != str(run):
                kept.append(record)
                reasons[serial] = "not this run's device"
                continue
            if waiting:
                kept.append(record)
                reasons[serial] = "kept for " + ", ".join(run_label(item) for item in waiting)
                continue
            _kill(adb, record, grace)
            stopped.append(serial)
        _write_pool(kept)
    result: dict[str, Any] = {"released": released} if released else {}
    if refused:
        result["refused"] = refused
    if stopped:
        return {**result, "status": "stopped", "stopped": stopped, "serial": stopped[0],
                **({"left_running": reasons} if reasons else {})}
    if kept:
        return {**result, "status": "left_running", "reason": "; ".join(f"{serial}: {why}" for serial, why in reasons.items()),
                "left_running": reasons}
    current = status(target)
    if current["status"] in {"connected", "ready"}:
        return {**result, "status": "left_running", "reason": "the workflow did not start this device"}
    return {**result, "status": "not_running"}


def _running_avds(adb: str, serials: list[str]) -> set[str]:
    names = set()
    for serial in serials:
        if serial.startswith("emulator-"):
            result = _run([adb, "-s", serial, "emu", "avd", "name"], timeout=10)
            if result and result.returncode == 0 and result.stdout.strip():
                names.add(result.stdout.strip().splitlines()[0].strip())
    return names


def wait_free(target: Path, timeout: float | None = None, poll: float = 5.0,
              need: dict[str, Any] | None = None) -> dict[str, Any]:
    """Block until this run has a booted device of its own (`claim` until it is `ready`/`connected`):
    another run gives one back, or one more emulator starts and boots. Returns the serial to use. `need`
    (`--for perf`, `--min-api N`) picks the device (`claim`) and is kept for the run's later device steps."""
    limit = timeout if timeout is not None else DEFAULT_FREE_TIMEOUT
    deadline = time.monotonic() + limit
    if need:
        run = _run_of(target)
        need = {**(run_need(run) or {}), **need}  # a tablet asked for keeps the run's GPU need, and back
        save_need(run, need)
    current = claim(target, need=need)
    while True:
        if current.get("status") in {"ready", "connected"}:
            return {**current, "status": "free"}
        if current.get("status") in {"unavailable", "unauthorized", "no_device"}:
            return current
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll, remaining))
        if time.monotonic() >= deadline:
            break
        current = claim(target, need=need)
    return {**current, "status": "busy", "serial": None,
            "reason": f"no device was free for this run in {int(limit)}s: {current.get('reason') or current.get('status')}"}


def dispatch_emulator(target: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.stop:
        return stop(target), 0
    if args.status:
        return status(target), 0
    if getattr(args, "new_avd", None):
        run = _run_of(target)
        if run is None:
            return {"status": "unavailable", "reason": "--new-avd answers a run's question: no run here"}, 1
        decline_new_avd(run, "declined" if args.new_avd == "no" else "approved")
        return {"status": "recorded", "new_avd": args.new_avd,
                "next": "CLI next --target TARGET" + ("" if args.new_avd == "no" else
                                                      " once the AVD exists (the CLI never creates it)")}, 0
    need = {key: value for key, value in (("perf", getattr(args, "need", None) == "perf" or None),
                                          ("kind", "tablet" if getattr(args, "need", None) == "tablet" else None),
                                          ("min_api", getattr(args, "min_api", None))) if value} or None
    if getattr(args, "wait_free", False):
        result = wait_free(target, timeout=args.timeout, need=need)
        return result, 0 if result.get("status") == "free" else 1
    result = start(target, avd=args.avd, headless=True if args.headless else None)
    if args.wait and result.get("status") in {"booting", "connected"}:
        result = wait(target, timeout=args.timeout)
    usable = {"connected", "ready", "booting"} if not args.wait else {"connected", "ready"}
    return result, 0 if result.get("status") in usable else 1

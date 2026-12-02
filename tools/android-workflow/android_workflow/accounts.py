"""Test accounts: which kinds of account an app has, the developer's credentials for each, and the login.

Everything here is local to the developer's machine, like the rest of `.ai/`:

- The kinds (`device.accounts` in `.ai/android-workflow.json`) are names the project chooses (`free`,
  `plus`, `teacher`; `admin` and `viewer` in another app), each with a description the Planner reads to
  pick the account an AC needs. `default` is the one a flow without a choice uses; `required: true` says
  the app opens on its login screen when logged out, so every flow needs an account.
- The credentials live outside the repository, in `~/.config/android-workflow/<repo>/accounts.env`
  (`device.accounts.file` moves it), mode 600, as `AW_ACCOUNT_<KIND>_USER` / `_PASSWORD`. A value is the
  text or a 1Password reference (`op://vault/item/field`), read with `op read` only at login. `init` writes
  the keys with empty values; the developer fills them in. No agent reads or prints a value: `check`
  says only which kinds are ready.
- How to log in is the app's: a Maestro subflow `.ai/flows/_login.yaml` (`_login-<kind>.yaml` when one kind
  differs) typing `${MAESTRO_AW_USER}` and `${MAESTRO_AW_PASSWORD}` and ending on an assert of the first
  screen after login, or `device.login.command`, a shell command of the app (a debug deep link, a
  broadcast) that gets `AW_USER`, `AW_PASSWORD`, `AW_ACCOUNT`, `ANDROID_SERIAL` and `AW_PACKAGE`.

A flow says which account it needs with `# aw-account: <kind>` (`none`: logged out, for the login screen
itself). `ensure` logs that account in before the flow runs, and skips it when this device's install
already has it since its last boot. The values reach Maestro through its environment, never its
arguments; its output is kept only with the values masked, its folder (which may hold a screenshot of
the typed email) is deleted, and the copy Maestro logs under `~/.maestro/tests/` is masked. Nothing is
recorded while it runs.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import state_home

ACCOUNTS_HOME_ENV = "ANDROID_WORKFLOW_ACCOUNTS_HOME"
FILE_NAME = "accounts.env"
STATE_FILE = "accounts-state.json"
FLOWS_DIR = Path(".ai") / "flows"
USER_VAR, PASSWORD_VAR = "MAESTRO_AW_USER", "MAESTRO_AW_PASSWORD"
NONE = "none"
ACCOUNT_HEADER = re.compile(r"^\s*#\s*aw-account:\s*([A-Za-z0-9_-]+)\s*$", re.M)
CLEARS_STATE = re.compile(r"\bclearState\s*:\s*true\b|^\s*-\s*clearState\b", re.M)
LOGIN_TIMEOUT_SECONDS = 180
OP_TIMEOUT_SECONDS = 30
KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def settings(device_config: dict[str, Any]) -> dict[str, Any]:
    """`{types: {kind: description}, default, required, file}` from `device.accounts` (a list of kinds is
    fine: they get no description)."""
    raw = device_config.get("accounts") or {}
    if isinstance(raw, list):
        raw = {"types": raw}
    kinds = raw.get("types") or {}
    if isinstance(kinds, list):
        kinds = {str(kind): "" for kind in kinds}
    types = {str(kind).strip().lower(): str(about or "") for kind, about in kinds.items() if str(kind).strip()}
    default = str(raw.get("default") or (next(iter(types)) if len(types) == 1 else "")).strip().lower() or None
    return {"types": types, "default": default, "required": raw.get("required") is True,
            "file": raw.get("file")}


def overlay(target: Path, device_config: dict[str, Any]) -> dict[str, Any]:
    """`device_config` with `accounts` and `login` as `.ai/android-workflow.json` says now: the main
    checkout's (where Setup and the Planner add a kind), then this worktree's."""
    from android_workflow.cli import durable_overrides

    merged = dict(device_config)
    for root in dict.fromkeys([_home(target), target.resolve()]):
        device = durable_overrides(root).get("device") or {}
        merged.update({name: device[name] for name in ("accounts", "login") if name in device})
    return merged


def key(kind: str, field: str) -> str:
    return f"AW_ACCOUNT_{re.sub(r'[^A-Z0-9]', '_', kind.upper())}_{field}"


def _home(target: Path) -> Path:
    from android_workflow.cli import feature_map_home

    return feature_map_home(target)


def env_file(target: Path, device_config: dict[str, Any]) -> Path:
    configured = settings(device_config)["file"]
    if configured:
        path = Path(str(configured)).expanduser()
        return path if path.is_absolute() else _home(target) / path
    base = os.environ.get(ACCOUNTS_HOME_ENV)
    root = Path(base).expanduser() if base else Path.home() / ".config" / "android-workflow"
    return root / _home(target).name / FILE_NAME


def _parse(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[name] = value
    return values


def _private(path: Path) -> bool:
    try:
        return stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    except OSError:
        return False


def init(target: Path, device_config: dict[str, Any]) -> dict[str, Any]:
    """Create (or extend) the credentials file with an empty key pair per kind; never touch a value."""
    conf = settings(device_config)
    if not conf["types"]:
        return {"status": "no_accounts", "next": "add the app's account kinds to device.accounts in "
                                                  ".ai/android-workflow.json first (aw-setup does it)"}
    path = env_file(target, device_config)
    existing = _parse(path)
    created = not path.exists()
    lines: list[str] = []
    if created:
        lines += ["# Test accounts for the android-workflow, on this machine only. Fill in each value:",
                  "# the text, or a 1Password reference (op://vault/item/field). Never a real user's account.", ""]
    added: list[str] = []
    for kind, about in conf["types"].items():
        wanted = [key(kind, "USER"), key(kind, "PASSWORD")]
        missing = [name for name in wanted if name not in existing]
        if not missing:
            continue
        lines.append(f"# {kind}" + (f": {about}" if about else ""))
        lines += [f"{name}=" for name in missing]
        lines.append("")
        added += missing
    path.parent.mkdir(parents=True, exist_ok=True)
    if lines:
        with path.open("a", encoding="utf-8") as handle:
            if not created and path.stat().st_size:
                handle.write("\n")
            handle.write("\n".join(lines))
    os.chmod(path, 0o600)
    report = check(target, device_config)
    return {"status": "created" if created else ("extended" if added else "kept"), "file": str(path),
            "added": added, **{name: report[name] for name in ("ready", "missing", "login")},
            "next": report["next"]}


def login_flow(target: Path, kind: str) -> Path | None:
    folder = _home(target) / FLOWS_DIR
    for name in (f"_login-{kind}.yaml", "_login.yaml"):
        if (folder / name).is_file():
            return folder / name
    return None


def _command(device_config: dict[str, Any]) -> str | None:
    login = device_config.get("login") or {}
    command = login.get("command") if isinstance(login, dict) else None
    return str(command).strip() or None if command else None


def check(target: Path, device_config: dict[str, Any]) -> dict[str, Any]:
    """Which kinds have both values filled in (never what they are), and how the app logs in."""
    conf = settings(device_config)
    path = env_file(target, device_config)
    values = _parse(path)
    ready, missing = [], []
    for kind in conf["types"]:
        filled = all(values.get(key(kind, field)) for field in ("USER", "PASSWORD"))
        (ready if filled else missing).append(kind)
    command = _command(device_config)
    flows = {kind: str(found) for kind in conf["types"] if (found := login_flow(target, kind))}
    login = {"command": True} if command else {"flows": flows}
    report: dict[str, Any] = {
        "status": "ready" if conf["types"] and not missing and (command or len(flows) == len(conf["types"]))
        else "no_accounts" if not conf["types"] else "incomplete",
        "file": str(path), "exists": path.is_file(), "types": conf["types"], "default": conf["default"],
        "required": conf["required"], "ready": ready, "missing": missing, "login": login,
    }
    if path.is_file() and not _private(path):
        report["warning"] = f"{path} can be read by other users: chmod 600 it"
    if not conf["types"]:
        report["next"] = "no account kinds in device.accounts: the app needs no login, or aw-setup has not set it up"
    elif not path.is_file():
        report["next"] = "`CLI accounts init --target TARGET` creates the file; the developer fills in the values"
    elif missing:
        report["next"] = (f"the developer fills in {', '.join(key(kind, 'USER') + '/_PASSWORD' for kind in missing)} "
                          f"in {path} (text or op://vault/item/field)")
    elif not command and len(flows) < len(conf["types"]):
        report["next"] = f"write {_home(target) / FLOWS_DIR / '_login.yaml'} (aw-setup): it types ${{{USER_VAR}}} " \
                         f"and ${{{PASSWORD_VAR}}} and asserts the first screen after login"
    else:
        report["next"] = "ready: a flow with `# aw-account: <kind>` is logged in before it runs"
    return report


def account_of(flow: Path, device_config: dict[str, Any]) -> str | None:
    """The account a flow needs: its `# aw-account:` line, else the default when the app requires one."""
    try:
        found = ACCOUNT_HEADER.search(flow.read_text(encoding="utf-8"))
    except OSError:
        found = None
    if found:
        kind = found.group(1).lower()
        return None if kind == NONE else kind
    conf = settings(device_config)
    return conf["default"] if conf["required"] and conf["default"] else None


def clears_state(flow: Path) -> bool:
    """A flow that clears the app's data logs its account out before it gets anywhere."""
    from android_workflow.replay import helpers

    for path in [flow, *helpers(flow)]:
        try:
            if CLEARS_STATE.search(path.read_text(encoding="utf-8")):
                return True
        except OSError:
            continue
    return False


class Missing(Exception):
    pass


def _resolve(value: str) -> str:
    if not value.startswith("op://"):
        return value
    op = shutil.which("op")
    if not op:
        raise Missing("the value is a 1Password reference and the `op` CLI is not installed")
    try:
        result = subprocess.run([op, "read", value], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                timeout=OP_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise Missing(f"`op read` failed: {type(error).__name__}") from None
    if result.returncode != 0 or not result.stdout.strip():
        raise Missing("`op read` failed (signed in to 1Password? `op signin`)")
    return result.stdout.strip()


def credentials(target: Path, device_config: dict[str, Any], kind: str) -> tuple[str, str]:
    conf = settings(device_config)
    path = env_file(target, device_config)
    if kind not in conf["types"]:
        raise Missing(f"no account kind `{kind}` in device.accounts ({', '.join(conf['types']) or 'none declared'})")
    values = _parse(path)
    user, password = values.get(key(kind, "USER")), values.get(key(kind, "PASSWORD"))
    if not user or not password:
        raise Missing(f"{key(kind, 'USER')} and {key(kind, 'PASSWORD')} are not both filled in {path}"
                      + ("" if path.is_file() else " (`CLI accounts init --target TARGET` creates it)"))
    return _resolve(user), _resolve(password)


def _mask(text: str, secrets: list[str]) -> str:
    for secret, label in sorted(((value, f"<{name}>") for value, name in zip(secrets, ("user", "password")) if value),
                                key=lambda item: -len(item[0])):
        text = text.replace(secret, label)
    return text


IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".mp4", ".gif"})


def scrub_maestro_logs(since: float, secrets: list[str]) -> int:
    """Maestro also logs every run under `~/.maestro/tests/<time>/`, whatever `--test-output-dir` says, with
    the typed values in it. Each folder written since `since` that holds a value gets it masked, and its
    images (which may show the typed email) deleted; another run's folder holds none and stays as it is.
    Returns how many files changed."""
    from android_workflow.replay import MAESTRO_LOGS

    values = [value for value in secrets if value]
    changed = 0
    try:
        folders = [item for item in MAESTRO_LOGS.iterdir() if item.is_dir() and item.stat().st_mtime >= since - 2]
    except OSError:
        return 0
    for folder in folders:
        files = [item for item in folder.rglob("*") if item.is_file()]
        texts = {}
        for item in files:
            if item.suffix.lower() in IMAGE_SUFFIXES:
                continue
            try:
                texts[item] = item.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        if not any(value in text for text in texts.values() for value in values):
            continue
        for item, text in texts.items():
            if any(value in text for value in values):
                item.write_text(_mask(text, secrets), encoding="utf-8")
                changed += 1
        for item in files:
            if item.suffix.lower() in IMAGE_SUFFIXES:
                item.unlink(missing_ok=True)
                changed += 1
    return changed


def _shell(adb: str, serial: str, *args: str) -> str:
    try:
        return subprocess.run([adb, "-s", serial, "shell", *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=20, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _install_mark(adb: str, serial: str, package: str | None) -> dict[str, str]:
    """What changes when the login cannot have survived: a reboot (a `-read-only` emulator forgets it) or
    a fresh install of the app."""
    boot = _shell(adb, serial, "cat", "/proc/sys/kernel/random/boot_id").strip()
    installed = ""
    if package:
        found = re.search(r"firstInstallTime=([^\n]+)", _shell(adb, serial, "dumpsys", "package", package))
        installed = found.group(1).strip() if found else ""
    return {"boot": boot, "installed": installed, "package": package or ""}


def _state_path() -> Path:
    return state_home() / STATE_FILE


def _read_state() -> dict[str, Any]:
    try:
        return json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def forget(serial: str) -> None:
    state = _read_state()
    if state.pop(serial, None) is not None:
        _write_state(state)


def logged_in(adb: str, serial: str, package: str | None, kind: str) -> bool:
    last = _read_state().get(serial) or {}
    if last.get("account") != kind or not last.get("boot"):
        return False
    mark = _install_mark(adb, serial, package)
    return all(last.get(name) == mark[name] for name in ("boot", "installed", "package"))


def ensure(target: Path, serial: str, kind: str, device_config: dict[str, Any], maestro: str | None, adb: str,
           force: bool = False) -> dict[str, Any]:
    """Log `kind` in on `serial` unless this install already has it since the device booted.

    Returns `{status: kept|logged_in|missing|no_login|failed, account, seconds, reason?, log_tail?, next?}`.
    The caller holds the device's lease."""
    package = str(device_config.get("application_id") or "") or None
    started = time.monotonic()
    if not force and logged_in(adb, serial, package, kind):
        return {"status": "kept", "account": kind, "seconds": 0.0}
    try:
        user, password = credentials(target, device_config, kind)
    except Missing as why:
        return {"status": "missing", "account": kind, "reason": str(why),
                "next": "BLOCKED on the account, never another kind or invented credentials: tell the developer "
                        f"to fill it in ({check(target, device_config)['file']}), then replay again"}
    command = _command(device_config)
    flow = None if command else login_flow(target, kind)
    if not command and flow is None:
        return {"status": "no_login", "account": kind,
                "reason": f"no {_home(target) / FLOWS_DIR / '_login.yaml'} and no device.login.command",
                "next": f"write the login subflow (types ${{{USER_VAR}}} and ${{{PASSWORD_VAR}}}, asserts the first "
                        "screen after login) and replay again; never type credentials into a flow"}
    forget(serial)  # whatever was logged in is gone once a login starts
    secrets = [user, password]
    env = {**os.environ, USER_VAR: user, PASSWORD_VAR: password}
    work = Path(tempfile.mkdtemp(prefix="aw-login-"))
    wall = time.time()
    try:
        if command:
            env.update({"AW_USER": user, "AW_PASSWORD": password, "AW_ACCOUNT": kind, "ANDROID_SERIAL": serial,
                        "AW_PACKAGE": package or ""})
            argv: list[str] | str = command
        else:
            if not maestro:
                return {"status": "failed", "account": kind, "reason": "Maestro is not installed"}
            argv = [maestro, "--device", serial, "test", "--test-output-dir", str(work / "out"), str(flow)]
        try:
            result = subprocess.run(argv, shell=isinstance(argv, str), cwd=str(_home(target)), env=env,
                                    capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                    timeout=LOGIN_TIMEOUT_SECONDS, check=False)
            code, output = result.returncode, (result.stdout or "") + (result.stderr or "")
        except subprocess.TimeoutExpired as error:
            code = 124
            output = (error.stdout or b"").decode("utf-8", "replace") if isinstance(error.stdout, bytes) \
                else str(error.stdout or "")
            output += f"\nthe login took over {LOGIN_TIMEOUT_SECONDS}s"
        except OSError as error:
            code, output = 127, f"could not run the login: {error}"
    finally:
        shutil.rmtree(work, ignore_errors=True)  # its screenshots may show the typed email
        if not command:
            scrub_maestro_logs(wall, secrets)
    seconds = round(time.monotonic() - started, 1)
    tail = "\n".join(_mask(output, secrets).strip().splitlines()[-15:])
    if code != 0:
        return {"status": "failed", "account": kind, "seconds": seconds, "exit_code": code, "log_tail": tail,
                "how": "command" if command else str(flow),
                "next": "the login did not reach the first screen: repair the login "
                        + ("command (device.login.command)" if command else f"subflow {flow}")
                        + " against the app as it is now, then replay again; if the app refused the account, "
                          "tell the developer (the values may be wrong or expired)"}
    state = _read_state()
    state[serial] = {"account": kind, "at": int(time.time()), **_install_mark(adb, serial, package)}
    _write_state(state)
    return {"status": "logged_in", "account": kind, "seconds": seconds, "how": "command" if command else str(flow)}


def login(target: Path, serial: str, kind: str | None, force: bool = False, lease_timeout: float = 600.0) -> dict[str, Any]:
    """`CLI device login`: the account (`kind`, else the default) on `serial`, holding its lease."""
    from android_workflow.cli import read_json
    from android_workflow.locks import device_lease
    from android_workflow.paths import cache_dir, run_dir
    from android_workflow.replay import _adb, maestro_path

    config_path = cache_dir(target) / "project-config.json"
    device_config = overlay(target, (read_json(config_path) if config_path.is_file() else {}).get("device") or {})
    kind = (kind or settings(device_config)["default"] or "").lower()
    if not kind:
        return {"status": "missing", "reason": "no --account and no device.accounts.default",
                "kinds": list(settings(device_config)["types"])}
    with device_lease(serial, run_dir(target), timeout=lease_timeout) as held:
        if not held:
            return {"status": "device_busy", "serial": serial}
        return ensure(target, serial, kind, device_config, maestro_path(), _adb(target), force=force)

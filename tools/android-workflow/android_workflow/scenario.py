"""Forced scenarios: a temporary patch that only the device build carries.

Some acceptance criteria need a state no test account, navigation or debug menu reaches (a value the
server decides, a rare data shape). The Device writes the smallest patch that forces it
(`RUN/scenarios/<name>.patch`), and `CLI device scenario --name N --patch FILE` applies it to the run's
checkout, builds the APK, copies it to `RUN/scenarios/<name>.apk` and reverts the patch in the same
call, checking the checkout is byte for byte as before. `device replay --scenario N --flow F` then runs
those flows on that APK. The patch never reaches a commit: while `RUN/scenario-applied.json` exists
(a call that died between apply and revert), or the code still has the patch without it, `next`, `gate`,
`delta`, `device build`, `finish`, `deliver` and `pr sync` refuse for every ticket of the checkout until
`CLI device scenario --revert`. When the build writes files git tracks (`build_writes.py`), the
patch goes to the base checkout instead, and the run's checkout is not touched.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import cache_dir, run_dir, workflow_root

APPLIED_FILE = "scenario-applied.json"
RECORD_FILE = "scenarios.json"
FOLDER = "scenarios"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")


def _git(target: Path, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(target), *args], input=stdin, capture_output=True, check=False)


def tree_state(target: Path) -> str:
    """The checkout's working state: tracked changes against HEAD and every untracked file's bytes."""
    digest = hashlib.sha256(_git(target, "diff", "HEAD", "--binary").stdout)
    others = _git(target, "ls-files", "--others", "--exclude-standard", "-z").stdout.split(b"\0")
    for name in sorted(item for item in others if item):
        path = target / name.decode("utf-8", "replace")
        digest.update(name + b"\0" + (path.read_bytes() if path.is_file() else b"") + b"\0")
    return digest.hexdigest()[:20]


def applied(target: Path) -> dict[str, Any] | None:
    """The scenario patch still applied to the checkout (a call that died before reverting), or None. Any ticket's:
    they share the files. A patch found in the code counts with no marker too (somebody deleted it)."""
    root = workflow_root(target)
    for marker in sorted(root.glob(f"*/{APPLIED_FILE}")):
        try:
            left = json.loads(marker.read_text(encoding="utf-8"))
        except ValueError:
            left = {"name": "unknown"}
        return {**left, "ticket": marker.parent.name, "marker": str(marker)}
    for patch in sorted(root.glob(f"*/{FOLDER}/*.patch")):
        files = _in_code(target, patch)
        if files:
            return {"name": patch.stem, "patch": str(patch), "ticket": patch.parent.parent.name, "files": files}
    return None


def _in_code(target: Path, patch: Path) -> list[str]:
    """The files that carry the patch now: it comes off them and does not go on again."""
    def fits(name: str, *way: str) -> bool:
        return _git(target, "apply", "--check", *way, f"--include={name}", str(patch)).returncode == 0

    return [name for name in _patch_files(patch.read_text("utf-8", "replace")) if fits(name, "-R") and not fits(name)]


def refusal(target: Path) -> str | None:
    """Why a command that builds, commits, checks or decides must not run now, or None."""
    left = applied(target)
    if not left:
        return None
    return (f"the forced scenario `{left.get('name')}` of {left['ticket']} is still applied to the checkout"
            + (f" (patch: {left['patch']})" if left.get("patch") else "")
            + ": run `CLI device scenario --target TARGET --revert` first (the patch never reaches a commit)")


def _patch_files(text: str) -> list[str]:
    return sorted({match for match in re.findall(r"(?m)^\+\+\+ b/(\S+)", text)})


def _check_patch(target: Path, patch: Path) -> tuple[str, list[str]]:
    if not patch.is_file():
        raise ValueError(f"no patch at {patch}")
    text = patch.read_text(encoding="utf-8")
    files = _patch_files(text)
    if not files:
        raise ValueError("the patch changes no file (a unified diff with `+++ b/<path>` lines is expected)")
    tests = [name for name in files if re.search(r"(^|/)(test|androidTest|testFixtures)/", name)]
    if tests:
        raise ValueError("a scenario patch never touches tests: " + ", ".join(tests))
    from android_workflow.redaction import secret_findings

    if secret_findings(text):
        raise ValueError("the patch holds something that looks like a credential: force the state without it")
    check = _git(target, "apply", "--check", str(patch))
    if check.returncode:
        raise ValueError("the patch does not apply to this checkout: " + check.stderr.decode()[-400:])
    return text, files


def build(target: Path, name: str, patch: Path, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Apply, build the APK, revert: one call, so the checkout is only patched while Gradle runs."""
    from android_workflow import build_writes
    from android_workflow.base import _run as run_build, find_apks
    from android_workflow.cli import read_json, worktree_build_lock
    from android_workflow.locks import PRIORITY_DEVICE, build_slot
    from android_workflow.replay import _digest, _pick_apk, slot_waiter

    if not NAME_RE.match(name):
        raise ValueError("--name: lowercase letters, digits and dashes, 2 to 41 characters")
    left = refusal(target)
    if left:
        raise ValueError(left)
    agent_dir = run_dir(target)
    folder = agent_dir / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    kept = folder / f"{name}.patch"
    if patch.resolve() != kept.resolve():
        shutil.copyfile(patch, kept)
    text, files = _check_patch(target, kept)
    if config is None:
        path = cache_dir(target) / "project-config.json"
        config = read_json(path) if path.is_file() else {}
    command = (config.get("commands") or {}).get("build")
    if not command:
        raise ValueError("Setup recorded no build command: a scenario APK cannot be built")
    from android_workflow.cli import source_fingerprint

    fingerprint = source_fingerprint(target)
    before = tree_state(target)
    marker = agent_dir / APPLIED_FILE
    log = folder / f"{name}-build.log"
    timeout = int((config.get("execution") or {}).get("command_timeout_seconds") or 900) * 2
    on_wait = slot_waiter(target, f"the {name} scenario build")
    kept_apk = folder / f"{name}.apk"
    # A build that writes the ticket's files would leave them changed after the revert: it gets the patch elsewhere.
    apart = build_writes.build_apart(target, command, config, kept_apk, log, on_wait, kept) \
        if build_writes.known(target) else {}
    # The device APK of this run came from that checkout, so a build that fails there now fails for the patch.
    if apart.get("apk") or "code" in apart and (agent_dir / "device-build.apk").is_file():
        code, apk, started, checkout = apart.get("code", 0), apart.get("apk"), apart["started"], "untouched"
    else:
        checkout = "restored"
        with worktree_build_lock(target), build_slot(f"scenario build ({target.name})", config, on_wait=on_wait,
                                                     priority=PRIORITY_DEVICE, owner=target):
            marker.write_text(json.dumps({"name": name, "patch": str(kept), "before": before, "at": time.time()}) + "\n",
                              encoding="utf-8")
            applied_now = _git(target, "apply", str(kept))
            if applied_now.returncode:
                marker.unlink(missing_ok=True)
                raise ValueError("the patch did not apply: " + applied_now.stderr.decode()[-400:])
            started = time.time()
            try:
                code = run_build(command, target, log, timeout)
                built = _pick_apk(find_apks(target, started), config) if code == 0 else None
                apk = None
                if built is not None:
                    apk = kept_apk
                    shutil.copyfile(built, apk)
            finally:
                reverted = revert(target)
        if reverted.get("status") != "reverted":
            raise ValueError("the scenario patch could not be reverted: " + str(reverted.get("reason")))
    result: dict[str, Any] = {
        "status": "built" if apk else "failed", "name": name, "patch": str(kept), "files": files,
        "fingerprint": fingerprint, "build_seconds": round(time.time() - started, 1), "log": str(log),
        "checkout": checkout,
    }
    if apk:
        result.update({"apk": str(apk), "sha256": _digest(apk)})
    else:
        result["reason"] = f"the build failed (exit {code}): see {log}" if code else "the build wrote no APK"
    records_path = agent_dir / RECORD_FILE
    records = read_json(records_path) if records_path.is_file() else {}
    records[name] = {key: result[key] for key in ("status", "patch", "files", "fingerprint", "apk", "sha256") if key in result}
    records[name]["lines"] = sum(1 for line in text.splitlines() if line[:1] in "+-" and line[:3] not in {"+++", "---"})
    records_path.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    return result


def revert(target: Path) -> dict[str, Any]:
    """Take a left-over scenario patch off the checkout and check it is as it was before the apply."""
    left = applied(target)
    if not left:
        return {"status": "clean"}
    marker, patch, refused = left.get("marker"), Path(str(left.get("patch") or "")), ""
    if patch.is_file() and tree_state(target) != left.get("before"):
        only = [f"--include={name}" for name in left.get("files") or []]
        back = _git(target, "apply", "-R", *only, str(patch))
        refused = back.stderr.decode()[-300:].strip() if back.returncode else ""
    if refused or left.get("before") and tree_state(target) != left.get("before"):
        if patch.is_file() and (not refused or _git(target, "apply", "--check", str(patch)).returncode == 0):
            return {"status": "failed", "reason": "the patch is out of the code, but the checkout differs from before it "
                    f"(a build or an edit changed a file meanwhile): check `git diff`, then delete {marker}"}
        return {"status": "failed", "reason": "the patch may still be in the code"
                + (f" (`git apply -R` refused: {refused})" if refused else "")
                + f": take out by hand every line {patch if patch.is_file() else 'it'} added and put back every line it "
                "removed" + (f". Only when none is left, delete {marker}" if marker else "")}
    if marker:
        Path(marker).unlink(missing_ok=True)
    return {"status": "reverted", "name": left.get("name")}


def apk_for(target: Path, name: str) -> dict[str, Any]:
    """The scenario APK built for this very source, or a reason it cannot be used."""
    from android_workflow.cli import read_json, source_fingerprint
    from android_workflow.replay import _digest

    path = run_dir(target) / RECORD_FILE
    record = (read_json(path) if path.is_file() else {}).get(name) or {}
    apk = Path(str(record.get("apk") or ""))
    if record.get("status") != "built" or not apk.is_file():
        return {"status": "missing", "reason": f"no APK for scenario `{name}`: `CLI device scenario --name {name} --patch FILE`"}
    if record.get("fingerprint") != source_fingerprint(target) or _digest(apk) != record.get("sha256"):
        return {"status": "stale", "reason": f"scenario `{name}` was built for another source: build it again"}
    return {"status": "ok", "apk": str(apk), "sha256": record["sha256"], "patch": record.get("patch")}


def listed(target: Path) -> dict[str, Any]:
    from android_workflow.cli import read_json

    path = run_dir(target) / RECORD_FILE
    return {"applied": applied(target), "scenarios": read_json(path) if path.is_file() else {}}

"""Builds that write files of the change: a version number, a build stamp, a generated source git tracks.

The gate, the review and the Device verdict are valid for the ticket's files as they were. A build in the
ticket's checkout that rewrites one of them ended all three, and nothing in the file says who wrote it: the
build and someone who edits the same line meanwhile leave the same trace. So the kit never guesses. Once a
build of the repository was seen writing such files, the device APK is built in the repository's base checkout
(`base.py`), from a snapshot of the ticket's files. That build cannot touch the ticket, so every change in the
ticket's checkout is an edit and ends the gate and the review, as always.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from android_workflow import base

RECORD_FILE = "build-writes.json"
FORGET_SECONDS = 30 * 86400  # a build that no longer writes them goes back to the ticket's checkout


def dirty(checkout: Path) -> dict[str, str | None]:
    """The digest of each tracked file that differs from the index, and of each new file of a source set."""
    changed = base._git(checkout, "diff", "--name-only", "-z", "--relative", "--ignore-submodules=all").stdout.split("\0")
    new = [name for name in base._git(checkout, "ls-files", "--others", "--exclude-standard", "-z").stdout.split("\0")
           if "src" in Path(name).parts[:-1]]
    return {name: base._sha256(checkout / name) if (checkout / name).is_file() else None
            for name in (*changed, *new) if name and ".ai" not in Path(name).parts}


def written(before: dict[str, str | None], after: dict[str, str | None]) -> list[str]:
    return sorted(name for name in {*before, *after} if before.get(name, "") != after.get(name, ""))


def _record(repo_id: str) -> Path:
    return base.home(repo_id) / RECORD_FILE


def known(target: Path) -> list[str]:
    """The files a build of this repository was seen writing, [] when none was."""
    repo = base.repository(target)
    try:
        record = json.loads(_record(repo["id"]).read_text(encoding="utf-8")) if repo else {}
    except (OSError, ValueError):
        return []
    return record.get("files") or [] if time.time() - float(record.get("at") or 0) < FORGET_SECONDS else []


def learn(repo_id: str, files: list[str], alone: bool) -> None:
    """`alone`: the build ran where nobody edits, so `files` are its own. Else an edit may have made them: a
    guess that costs one build apart, which confirms it or drops it."""
    path = _record(repo_id)
    if not files:
        try:
            if alone and not json.loads(path.read_text(encoding="utf-8")).get("alone"):
                path.unlink()
        except (OSError, ValueError):
            pass
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"files": files, "alone": alone, "at": time.time()}, indent=2) + "\n", encoding="utf-8")


def build_apart(target: Path, command: str, config: dict[str, Any], keep: Path, log: Path,
                on_wait: Callable[[list[dict[str, Any]]], None] | None = None,
                patch: Path | None = None, *, fingerprint: str | None = None) -> dict[str, Any]:
    """The APK of the ticket's files as they are now, built in the base checkout and copied to `keep`.
    `patch`: a forced scenario's, applied there only.
    `{apk, writes, started, waited_seconds}`, or `{reason, code}` when it could not be built there."""
    from android_workflow.cli import fingerprint_paths, snapshot_tree, source_fingerprint
    from android_workflow.locks import PRIORITY_DEVICE, build_slot, exclusive
    from android_workflow.replay import _pick_apk

    files = fingerprint_paths(target)
    fingerprint = fingerprint if fingerprint is not None else source_fingerprint(target, files)
    repo, tree = base.repository(target), snapshot_tree(target)
    head = base._git(target, "rev-parse", "HEAD").stdout.strip()
    if not repo or not tree or not head:
        return {"reason": "the ticket's files could not be copied"}
    actual = base._git(target, "diff", "--submodule=short", "--ignore-submodules=none")
    committed = base._git(target, "diff", "--submodule=short", "--ignore-submodules=dirty")
    if actual.returncode or committed.returncode or actual.stdout != committed.stdout:
        return {"reason": "a submodule has edits that no commit holds, or its state could not be checked"}
    limit = float((config.get("execution") or {}).get("base_build_timeout_seconds") or base.DEFAULT_BASE_TIMEOUT)
    with exclusive(base.home(repo["id"]) / "build.lock"):
        try:
            path, _ = base.prepare_checkout(target, repo, head)
        except RuntimeError as error:
            return {"reason": str(error)}
        # HEAD stays the ticket's commit (a version read from git is the same); only the files are the snapshot's.
        moved = base._git(path, "read-tree", "--reset", "-u", tree, timeout=600)
        if moved.returncode:
            return {"reason": moved.stderr.strip() or "git read-tree failed"}
        if (path / ".gitmodules").is_file():
            modules = base._git(path, "submodule", "update", "--init", "--recursive", timeout=600)
            if modules.returncode:
                return {"reason": modules.stderr.strip() or "could not check out the ticket's submodules"}
        app = path / base._git(target, "rev-parse", "--show-prefix").stdout.strip()
        if source_fingerprint(app, files) != fingerprint:
            return {"stale": True, "reason": "the source changed before the isolated build could copy it"}
        # The base checkout also builds other commits and scenarios. Gradle can reuse its intermediates,
        # but an APK left there cannot prove this snapshot built successfully.
        old_apks = base.find_apks(app, 0.0)
        for old in old_apks:
            tracked = base._git(path, "ls-files", "--", str(old.relative_to(path)))
            if not old.resolve().is_relative_to(path.resolve()) or tracked.returncode or tracked.stdout:
                return {"reason": "an existing APK in the base checkout cannot be safely replaced"}
        for old in old_apks:
            old.unlink()
        if patch:
            # `--index`: the next checkout then takes away a file the patch creates, as it does the ticket's new ones.
            forced = base._git(app, "apply", "--index", str(patch))
            if forced.returncode:
                return {"reason": forced.stderr.strip()}
        before = dirty(app)
        with build_slot(f"{'scenario' if patch else 'device'} build ({target.name})", config, on_wait=on_wait,
                        priority=PRIORITY_DEVICE, owner=target) as slot:
            started = time.time()
            code = base._run(command, app, log, limit)
        writes = written(before, dirty(app))
        apk = _pick_apk(base.find_apks(app, 0.0), config)
        if code or not apk:
            return {"reason": f"exit {code}, see {log}" if code else f"the build wrote no APK, see {log}", "code": code,
                    "started": started}
        learn(repo["id"], writes, alone=True)
        shutil.copyfile(apk, keep)
    return {"apk": keep, "writes": writes, "started": started, "waited_seconds": slot.get("waited_seconds")}


def told(target: Path, apart: dict[str, Any], before: dict[str, str | None], changed: bool) -> tuple[str, str]:
    """What `device build` says about the files: its `note`, and the end of its line in the stage log.
    `before`: `dirty` when a build in the ticket's checkout began. `changed`: the ticket's files are not as
    they were when the build was asked."""
    said, short = [], ""
    if apart.get("writes"):
        names = ", ".join(apart["writes"])
        short = f", in the base checkout: this build writes {names}"
        said.append(f"this build writes {names}: it ran in the base checkout, away from the ticket's files")
    elif apart.get("reason") and not ("code" in apart and apart["code"] == 0):
        said.append(f"the build in the base checkout failed ({apart['reason']}), so it ran in the ticket's checkout")
    if changed and apart.get("apk"):
        short += "; the ticket was edited meanwhile: the gate and the review run again"
        said.append("the ticket's files were edited during the build: the gate, the review and the next install's build run again")
    elif changed:
        said.append("the source changed during the build: the next install builds again")
        wrote = written(before, dirty(target))
        repo = base.repository(target) if wrote else None
        if repo:
            learn(repo["id"], wrote, alone=False)
            short = f"; {', '.join(wrote)} changed meanwhile: the gate and the review run again"
            said.append(f"{', '.join(wrote)}: written by the build or edited meanwhile, the kit cannot tell, so the gate and "
                        "the review run again. The next device build runs in the base checkout, away from the ticket's files")
    return ". ".join(said), short

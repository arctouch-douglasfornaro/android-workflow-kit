#!/usr/bin/env python3
"""Persist first-run profile facts without Gradle, network, or human prompts."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

PRUNE = {".ai", ".git", ".gradle", ".idea", "build", "out", "node_modules", ".kotlin"}
CONFIG_NAMES = {
    "settings.gradle", "settings.gradle.kts", "build.gradle",
    "build.gradle.kts", "gradle.properties", "gradle-wrapper.properties",
    ".editorconfig", "gradlew", "AndroidManifest.xml",
}


VERSION_ONLY_COORDINATE = re.compile(r'("[\w.\-]+:[\w.\-]+):[^"$:\s]+(?=")')
VERSION_ONLY_ASSIGNMENT = re.compile(r'\bversion(\s*=\s*|\s+)"[^"$]*"')
WRAPPER_VERSION = re.compile(r"gradle-[\d.]+(?:-\w+)?-(?:bin|all)")
TOML_SECTION = re.compile(r"^\s*\[([^\]]+)\]\s*$")
TOML_VALUE = re.compile(r'^(\s*[\w.\-]+\s*=\s*)"[^"]*"(.*)$')


def structural_text(name: str, data: bytes) -> bytes:
    """Build files with dependency versions blanked, so a version bump is not a structure change.

    Plugins, modules, tasks, aliases and conventions stay in the text. Only literal versions go:
    catalog `[versions]` values, `version = "x"`, `group:name:x` coordinates and the wrapper's
    distribution version.
    """
    if not (name.endswith((".toml", ".gradle", ".gradle.kts")) or name == "gradle-wrapper.properties"):
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if name == "gradle-wrapper.properties":
        return WRAPPER_VERSION.sub("gradle-VERSION", text).encode()
    lines = []
    section = ""
    for line in text.splitlines():
        header = TOML_SECTION.match(line) if name.endswith(".toml") else None
        if header:
            section = header.group(1).strip()
        elif name.endswith(".toml") and section == "versions":
            line = TOML_VALUE.sub(r'\1""\2', line)
        line = VERSION_ONLY_ASSIGNMENT.sub(r'version\1""', line)
        line = VERSION_ONLY_COORDINATE.sub(r"\1", line)
        lines.append(line)
    return "\n".join(lines).encode()


def digests(root: Path) -> tuple[str, str]:
    """`(exact, structural)` digests of the build configuration.

    Content, not checkout timestamps; include module and convention-plugin configuration. The
    structural one ignores dependency version bumps only.
    """
    exact, structural, _ = scan(root)
    return exact, structural


def scan(root: Path) -> tuple[str, str, dict[str, str]]:
    """`digests` plus the structural digest of each file, so a changed build names its files. Only what builds
    the app counts: rule and skill documents (`.ai/`, AGENTS.md) are read by agents at run time, never Setup."""
    root = root.resolve()
    exact = hashlib.sha256()
    structural = hashlib.sha256()
    shapes: dict[str, str] = {}
    convention_roots = []
    for settings in (root / "settings.gradle", root / "settings.gradle.kts"):
        if settings.is_file():
            for relative in re.findall(r"""includeBuild\s*\(?\s*["']([^"']+)["']""",
                                       settings.read_text()):
                candidate = (root / relative).resolve()
                if candidate.is_relative_to(root):
                    convention_roots.append(candidate)
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in PRUNE
                         and not Path(directory, d).is_symlink())
        for name in sorted(files):
            path = Path(directory, name)
            rel = path.relative_to(root).as_posix()
            relevant = (name in CONFIG_NAMES or name.endswith((".gradle", ".gradle.kts", ".toml"))
                        or rel.startswith(("buildSrc/src/", "build-logic/", "gradle-common/"))
                        or ("/src/" in rel and name.endswith((".kt", ".java"))
                            and "gradle" in rel.lower())
                        or (name.endswith((".kt", ".java", ".groovy", ".properties"))
                            and any(path.is_relative_to(p) for p in convention_roots)))
            if relevant:
                content = path.read_bytes() if not path.is_symlink() else os.readlink(path).encode()
                shape = structural_text(name, content)
                shapes[rel] = hashlib.sha256(shape).hexdigest()
                for hasher, data in ((exact, content), (structural, shape)):
                    hasher.update(rel.encode() + b"\0")
                    hasher.update(data)
                    hasher.update(b"\0")
    return exact.hexdigest(), structural.hexdigest(), shapes


def configuration_digest(root: Path) -> str:
    return digests(root)[0]


EXEMPLAR = re.compile(r"`([\w./\-]+\.(?:kt|kts|java|xml|gradle|md)):(\d+)`")


def missing_exemplars(profile_text: str, root: Path) -> list[str]:
    """Files the profile cites as `path:line` that no longer exist; a moved line is not missing."""
    return sorted({path for path, _ in EXEMPLAR.findall(profile_text) if not (root / path).is_file()})


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".setup-")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


# Sections agents append to as they learn (a Device run's navigation hop): never a reason to set up again.
LEARNED_SECTIONS = ("Device recipes",)


def trusted_text(text: str) -> str:
    """The profile without its learned sections: what Setup verified and acceptance covers."""
    for heading in LEARNED_SECTIONS:
        text = re.sub(rf"^## {re.escape(heading)}\s*$.*?(?=^## |\Z)", "", text, flags=re.M | re.S)
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def profile_digest(path: Path) -> str:
    return hashlib.sha256(trusted_text(path.read_text(errors="replace")).encode()).hexdigest()


def accepted_snapshot_path(root: Path) -> Path:
    return root / ".ai/workflow/_setup/profile-accepted.md"


def write_probe(root: Path) -> Path:
    probe = root / ".ai/workflow/_setup/probe.md"
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("android_probe.py")), "--repo-root", str(root)],
        capture_output=True, text=True, check=True,
    )
    atomic_write(probe, result.stdout)
    return probe


def changed_files(before: dict[str, str], now: dict[str, str]) -> list[str]:
    return sorted(path for path in set(before) | set(now)
                  if not path.startswith(".ai/") and before.get(path) != now.get(path))


def metadata_path(root: Path) -> Path:
    return root / ".ai/workflow/_setup/profile-state.json"


def load_metadata(root: Path) -> dict:
    path = metadata_path(root)
    if not path.exists():
        return {}
    return json.loads(path.read_text())


def minimal_profile(root: Path) -> str:
    settings = next((n for n in ("settings.gradle.kts", "settings.gradle")
                     if (root / n).is_file()), "")
    wrapper = "./gradlew" if (root / "gradlew").is_file() else ""
    return f"""# Project profile

Generated automatically on first use. Empty cells are unknown, not defaults.
This local profile is excluded from feature delivery. Preserve human-owned rows.

## Provenance
| What | Value |
|---|---|
| Generated by | feature_setup.py; partial until project-explorer completes required facts |
| Configuration tracking | .ai/workflow/_setup/profile-state.json (content fingerprint) |

## Layout
| What | Value |
|---|---|
| Settings file | {settings} |
| Gradle wrapper | {wrapper} |
| Android Gradle project | |
| App module(s) | |
| UI toolkit | |
| DI | |

## Build commands
Record exact tasks per module/variant, with source evidence; do not infer JVM from absence
of an Android plugin literal. Follow convention plugins and version-catalog aliases.

| Module | Plugin / variant | Compile | Unit tests | Lint | Evidence |
|---|---|---|---|---|---|

## Lint engine
| What | Value |
|---|---|
| Engine | |
| Check task | |
| Format task | |

## Tests
| What | Value |
|---|---|
| Libraries | |
| Screenshot engine / task | |
| At-risk consumers | |

## Device
| What | Value |
|---|---|
| Debug package / launcher | |
| Existing AVD authorized for automatic start | |
| Reusable flow / entry point | |
| Event-log observation | |
| APK build / install commands | |

## Feature overview docs
| What | Value |
|---|---|
| Glob | |

## Environment repairs
Record verified, authorized repairs only. No credentials.

## Code patterns
One row per area with an exemplar the planner and reviewer can cite. <=25 rows.

| Area | Pattern used here | Exemplar (path:line) |
|---|---|---|

## Project conventions that are blocking, not stylistic
| Convention | Check / evidence |
|---|---|

## Test data
No invented accounts, credentials, or server state.

## Extra convention sources
| Topic | Path |
|---|---|
| Repository rules | {"AGENTS.md" if (root / "AGENTS.md").is_file() else ""} |
"""


def ensure(root: Path, source: Path | None = None, no_probe: bool = False,
           accept: bool = False, force: bool = False, expected_configuration: str | None = None) -> dict:
    root = root.resolve()
    if not any((root / n).is_file() for n in ("settings.gradle", "settings.gradle.kts")):
        raise ValueError("No Gradle settings file; refusing to create an Android profile")
    profile = root / ".ai/project-profile.md"
    fingerprint, structure, files = scan(root)
    if expected_configuration and fingerprint != expected_configuration:
        raise ValueError("Configuration changed during recheck; run --ensure again")
    state = load_metadata(root)
    copied = False
    refreshed = False
    untouched_minimal = (
        profile.exists() and not state.get("complete") and profile.read_text() == minimal_profile(root)
    )
    if (not profile.exists() or untouched_minimal) and source:
        source = source.resolve()
        source_state = load_metadata(source)
        source_profile = source / ".ai/project-profile.md"
        if source_profile.is_file() and source_state.get("complete"):
            source_exact, source_structure = digests(source)
            same_configuration = source_state.get("configuration") == fingerprint and source_exact == fingerprint
            same_structure = (
                source_state.get("configuration") == source_exact
                and source_structure == structure
                and not missing_exemplars(source_profile.read_text(), root)
            )
            if same_configuration or same_structure:
                atomic_write(profile, source_profile.read_text())
                if accepted_snapshot_path(source).is_file():
                    atomic_write(accepted_snapshot_path(root), accepted_snapshot_path(source).read_text())
                state = {**source_state, "configuration": fingerprint, "structure": structure}
                if state.get("accepted_files") is not None:
                    state["accepted_files"] = files  # same structure as the source's accepted build
                copied = True
    created = not profile.exists()
    if created:
        atomic_write(profile, minimal_profile(root))
    if created:
        state = {}
    digest = profile_digest(profile)
    raw_digest = hashlib.sha256(profile.read_bytes()).hexdigest()
    # A raw digest is what states written before learned sections were left out recorded.
    if state.get("profile_digest") not in (digest, raw_digest) and not copied:
        state["complete"] = False
    if (state.get("complete") and state.get("accepted_files") is None
            and state.get("configuration") == fingerprint):
        # Accepted before per-file digests existed and still fresh: this build is the accepted one.
        state["accepted_files"] = files
        state["accepted_profile_digest"] = digest
    accepted_files = state.get("accepted_files") or {}
    build_only = {path: value for path, value in accepted_files.items() if not path.startswith(".ai/")}
    excluded_local_files = build_only != accepted_files and build_only == files
    if (
        not created and not copied and not force
        and state.get("complete") and state.get("configuration") != fingerprint
        and (state.get("structure") == structure or excluded_local_files)
        and not missing_exemplars(profile.read_text(), root)
    ):
        # Only dependency versions moved: the profile still describes this build, no agent needed.
        state["configuration"] = fingerprint
        state["structure"] = structure
        if excluded_local_files:
            state["accepted_files"] = files
        refreshed = True
    if accept:
        if created or not profile.read_text().strip():
            raise ValueError("Complete the persisted profile before accepting it")
        if state.get("configuration") != fingerprint:
            raise ValueError("Configuration changed; run --ensure before accepting the profile")
        state["complete"] = True
        state["accepted_files"] = files
        state["accepted_profile_digest"] = digest
        atomic_write(accepted_snapshot_path(root), trusted_text(profile.read_text()))
    # A cited file that moved is found on every run, not only with a build change: the CLI re-points it by code.
    fresh = (state.get("configuration") == fingerprint and state.get("complete", False)
             and not missing_exemplars(profile.read_text(), root))
    needs_explorer = force or not fresh
    why: list[str] = []
    changed: list[str] = []
    cited: list[str] = []
    if needs_explorer:
        if force:
            why.append("forced")
        if created:
            why.append("missing")
        baseline = state.get("accepted_files")
        if created or baseline is None or not state.get("accepted_profile_digest"):
            why.append("not_accepted")
        else:
            if digest != state.get("accepted_profile_digest"):
                why.append("profile_edited")
            changed = changed_files(baseline, files)
            if changed:
                why.append("build_changed")
            cited = missing_exemplars(profile.read_text(), root)
            if cited:
                why.append("cited_file_missing")
            if not why:
                why.append("not_accepted")
    probe_path = root / ".ai/workflow/_setup/probe.md"
    if needs_explorer and not no_probe and not accept:
        write_probe(root)
    next_state = {
        "configuration": fingerprint,
        "structure": structure,
        "complete": bool(accept or (fresh and not force)),
        "profile": str(profile),
        "profile_digest": digest,
    }
    for key in ("accepted_files", "accepted_profile_digest"):
        if state.get(key) is not None:
            next_state[key] = state[key]
    atomic_write(metadata_path(root), json.dumps(next_state, indent=2) + "\n")
    snapshot = accepted_snapshot_path(root)
    return {
        "profile": str(profile), "created": created, "copied_from_worktree_source": copied,
        "configuration": fingerprint,
        "refreshed_without_agent": refreshed,
        "requires_explorer": not next_state["complete"],
        "why": why,
        "changed_build_files": changed,
        "cited_files_missing": cited,
        "accepted_snapshot": str(snapshot) if "profile_edited" in why and snapshot.is_file() else None,
        "probe": str(probe_path) if probe_path.exists() else None,
        "status": "ready" if next_state["complete"] else "partial",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--source-repo", type=Path)
    parser.add_argument("--ensure", action="store_true")
    parser.add_argument("--no-probe", action="store_true")
    parser.add_argument("--accept", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--expected-configuration")
    args = parser.parse_args()
    try:
        print(json.dumps(ensure(args.repo_root, args.source_repo, args.no_probe,
                                args.accept, args.force, args.expected_configuration)))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())

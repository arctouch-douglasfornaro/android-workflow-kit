"""Kit options a project set up before they existed: suggested once, never again once declined.

`OPTIONS` is the registry. `pending(target)` lists the ones the project's `.ai/android-workflow.json`
(its main checkout's for a worktree) neither sets nor declined, with a value inferred from the repo when
there is one; `CLI setup` returns them as `new_options`. `CLI options` records the developer's answer:
`--set KEY=JSON` writes that one key (nothing else in the file changes), `--decline KEY` never suggests it
again, `--later KEY` skips it for a day. A key added to the registry later is suggested on its own.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable

CONFIG = Path(".ai") / "android-workflow.json"
LATER_SECONDS = 20 * 3600  # "later" comes back on the next day's run, not on the next command
CODEOWNERS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


def _codeowners(root: Path) -> list[str] | None:
    """The owners CODEOWNERS names most often (its `*` line first): a guess for `pr.reviewers`."""
    for name in CODEOWNERS:
        path = root / name
        if not path.is_file():
            continue
        counts: dict[str, int] = {}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            pattern, *owners = line.split()
            for owner in owners:
                if owner.startswith("@"):
                    counts[owner[1:]] = counts.get(owner[1:], 0) + (100 if pattern == "*" else 1)
        if counts:
            return [name for name, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0]))][:5]
    return None


# key: dotted path in the config. present: other keys that count as configured (a legacy switch).
OPTIONS: list[dict[str, Any]] = [
    {"key": "pr.reviewers", "since": "2026-12-08",
     "what": "who is asked to review (and the author assigned) once a PR is ready; never on a draft",
     "example": ["login", "org/team"], "infer": _codeowners},
    {"key": "review.post_mode", "since": "2026-12-08",
     "what": "how android-review posts: default (a clean APPROVE/COMMENT by itself), full (every review and "
             "reply, a possible security finding included), manual (always asks)",
     "choices": ["default", "full", "manual"], "default": "default", "present": ["review.auto_post"]},
]


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def home(target: Path) -> Path:
    """The checkout whose config holds the answer: the main one when TARGET is a worktree's top level,
    else TARGET itself (a folder inside another repository is never sent to that repository)."""
    import subprocess

    from android_workflow.review_inbox import script_home

    try:
        top = subprocess.run(["git", "-C", str(target), "rev-parse", "--show-toplevel"], text=True,
                             capture_output=True, check=False, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        top = ""
    if not top or Path(top).resolve() != target.resolve():
        return target
    return script_home(target)


def _has(config: dict[str, Any], dotted: str) -> bool:
    node: Any = config
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def pending(target: Path, now: float | None = None) -> list[dict[str, Any]]:
    root = home(target)
    config = _read(root / CONFIG)
    answers = config.get("options") if isinstance(config.get("options"), dict) else {}
    declined = set(answers.get("declined") or [])
    later = answers.get("later") if isinstance(answers.get("later"), dict) else {}
    now = time.time() if now is None else now
    out = []
    for option in OPTIONS:
        key = option["key"]
        if key in declined or any(_has(config, k) for k in [key, *option.get("present", [])]):
            continue
        try:
            if now - float(later.get(key) or 0) < LATER_SECONDS:
                continue
        except (TypeError, ValueError):
            pass
        infer: Callable[[Path], Any] | None = option.get("infer")
        suggested = infer(root) if infer else option.get("default")
        out.append({"key": key, "since": option["since"], "what": option["what"],
                    **({"choices": option["choices"]} if option.get("choices") else {}),
                    **({"suggested": suggested} if suggested is not None else {"example": option.get("example")})})
    return out


def _write_config(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def answer(target: Path, set_values: list[str] | None = None, decline: list[str] | None = None,
           later: list[str] | None = None, now: float | None = None) -> dict[str, Any]:
    known = {option["key"]: option for option in OPTIONS}
    root = home(target)
    paths = [root / CONFIG] + ([target / CONFIG] if target.resolve() != root.resolve() and (target / CONFIG).is_file() else [])
    changes: list[tuple[str, Any]] = []
    for item in set_values or []:
        key, sep, raw = item.partition("=")
        key = key.strip()
        if not sep or key not in known:
            raise ValueError(f"--set wants KEY=JSON with KEY one of {', '.join(known)}: {item!r}")
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw.strip()
        choices = known[key].get("choices")
        if choices and value not in choices:
            raise ValueError(f"{key} is one of {', '.join(choices)}")
        if key == "pr.reviewers":
            if isinstance(value, str):
                value = [part.strip() for part in value.split(",") if part.strip()]
            if not isinstance(value, list) or not all(isinstance(v, str) and re.fullmatch(r"@?[\w.-]+(/[\w.-]+)?", v)
                                                      for v in value):
                raise ValueError("pr.reviewers is a list of GitHub logins or org/team")
        changes.append((key, value))
    for key in [*(decline or []), *(later or [])]:
        if key not in known:
            raise ValueError(f"unknown option {key!r}: one of {', '.join(known)}")
    stamp = time.time() if now is None else now
    for path in paths:
        config = _read(path)
        for key, value in changes:
            node = config
            *parents, last = key.split(".")
            for part in parents:
                if not isinstance(node.get(part), dict):
                    node[part] = {}
                node = node[part]
            node[last] = value
        if decline or later:
            answers = config.setdefault("options", {})
            if decline:
                answers["declined"] = sorted(set(answers.get("declined") or []) | set(decline))
            for key in later or []:
                answers.setdefault("later", {})[key] = round(stamp, 3)
        _write_config(path, config)
    return {"status": "recorded", "set": [key for key, _ in changes], "declined": decline or [], "later": later or [],
            "config": str(root / CONFIG), "pending": [o["key"] for o in pending(target, now)]}

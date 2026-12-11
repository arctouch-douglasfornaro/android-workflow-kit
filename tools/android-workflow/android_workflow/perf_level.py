"""How much performance measurement a ticket pays for: a level the CLI decides, stored in `ticket-spec.json`.

- **0**: the change touches `@Composable` code and nothing frame-sensitive: the cheap checks only
  (`perf stability`, and the recompositions of each replay flow traced once on the base and on the change;
  no extra runs, no medians, no frames). A rise past `device.perf_thresholds` is a warning in the PR and
  for the Reviewer, never a PARTIAL device check.
- **1**: a ticket that names jank, scrolling, slowness or frames, or a diff or plan with frame-sensitive
  code (a lazy list or grid, a pager, scroll/fling/nestedScroll, `animate*`/Animatable/transitions, image
  loading or decoding). Generic UI, navigation or interaction alone is 0 or nothing. The replay measures each flow (Compose
  trace, frames, memory, cold start, medians of several runs) and `perf stability` diffs the compiler
  reports. This is what every performance ticket measured before levels existed.
- **2**: an explicit performance ticket that asks for frame, startup or benchmark numbers, or names
  Macrobenchmark: a release/benchmark build. It needs a preflight (does the build log in, does the
  device meet the benchmark module's minSdk) that does not exist yet, so the effective level is capped at 1.
- No level: no `@Composable` change and no performance signal. Nothing new runs.

The Planner raises or lowers the level with a reason (`update-spec --perf-level N --perf-reason "…"`);
later refreshes keep its choice. Each level has a time budget (`perf.budget_minutes`, one value per
level): past it, or when a precondition fails, the level drops by one and the reason is kept for the PR.
It never asks the developer and never blocks. A run whose spec has no `perf` (started before levels)
keeps the old rule: a performance skill in `skills.json` means today's full measurement (level 1).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import SKILL_DIR

INSTRUCTIONS = SKILL_DIR / "performance.md"
PERF_TOPICS = frozenset({"performance", "compose-performance"})
MAX_LEVEL = 2
PREFLIGHT_CAP = 1  # level 2 needs a preflight the kit does not have yet
NO_PREFLIGHT = "no preflight yet: a level-2 benchmark build needs one (login in that build, the device's API level)"
DEFAULT_BUDGET_MINUTES = [10, 10, 60]  # per level: 0, 1, 2

# Level 2: the ticket asks for numbers a benchmark build measures, or names one.
BENCHMARK = re.compile(r"macro\s*-?benchmark|baseline\s+profile|\bbenchmark", re.I)
NUMBERS = re.compile(
    r"frame\s+(?:time|timing|rate|metrics?|duration)s?|\bfps\b|janky\s+frames|\bp9[059]\b|"
    r"start-?up\s+(?:time|numbers|metrics?|duration)|\bcold\s+start|\bwarm\s+start|"
    r"time\s+to\s+(?:initial|full)\s+display|\bttid\b|\bttfd\b", re.I)
# Level 1: a ticket that names a performance symptom.
PERF_TEXT = re.compile(r"\bjank|\bscroll|\bslow|\blag(?:s|gy|ging)?\b|stutter|\bframes?\b|performance", re.I)
# Level 1: code that is sensitive to frame time, in the diff or named by the plan. Generic UI code is not.
PERF_CODE = re.compile(
    r"\bLazy(?:Column|Row|VerticalGrid|HorizontalGrid|VerticalStaggeredGrid|HorizontalStaggeredGrid)\b|"
    r"\b(?:Horizontal|Vertical)Pager\b|\bRecyclerView\b|\bViewPager2?\b|"
    r"\b(?:vertical|horizontal)Scroll\b|\bscrollable\b|\bnestedScroll\b|\bfling\w*|\bFlingBehavior\b|"
    r"\banimate[A-Z]\w*|\bAnimatable\b|\bAnimated(?:Visibility|Content)\b|\bCrossfade\b|"
    r"\b(?:update|rememberInfinite)Transition\b|"
    r"\bAsyncImage\b|\b(?:SubcomposeAsyncImage|rememberAsyncImagePainter)\b|\bGlide\b|\bPicasso\b|\bcoil\d?\b|"
    r"\bImageRequest\b|\bBitmapFactory\b|\bImageDecoder\b")
COMPOSABLE = re.compile(r"@Composable\b")


def compute(text: str, diff: str = "", plan: str = "", touched_code: str = "",
            asked: str | None = None) -> tuple[int | None, str]:
    """(level, reason). `text`: the ticket and its AC; `asked`: the ticket's own words (title, description,
    reproduction), what level 2 reads: the Planner's AC name frame metrics on every performance ticket, so
    they never make one level 2 (the Planner raises it with a reason instead); `diff`: the changed lines
    (whole new files); `plan`: plan.md; `touched_code`: the files the change touches or the plan expects to."""
    asked = text if asked is None else asked
    found = BENCHMARK.search(asked)
    if found:
        return 2, f"the ticket names {found.group(0).strip()}"
    found = NUMBERS.search(asked)
    if found:
        return 2, f"the ticket asks for {found.group(0).strip().lower()} numbers"
    found = PERF_TEXT.search(text)
    if found:
        return 1, f"the ticket names a performance symptom ({found.group(0).strip().lower()})"
    for code, where in ((diff, "the diff"), (plan, "the plan")):
        found = PERF_CODE.search(code)
        if found:
            return 1, f"{where} touches frame-sensitive code ({found.group(0)})"
    if COMPOSABLE.search(diff) or COMPOSABLE.search(touched_code):
        return 0, "the change touches @Composable code, nothing frame-sensitive: cheap checks only"
    return None, "no @Composable change and no performance signal"


DIFF_LIMIT = 400_000


def diff_text(target: Path, changes: list[dict[str, Any]]) -> str:
    """The change's own lines: added and removed lines of tracked files, whole content of new ones."""
    from android_workflow.live import _base, _git

    tracked = [item["path"] for item in changes if item.get("status") not in {"??", "A"}]
    fresh = [item["path"] for item in changes if item.get("status") in {"??", "A"}]
    lines: list[str] = []
    if tracked:
        raw = _git(target, "diff", "-U0", "--no-color", "--no-ext-diff", _base(target), "--", *tracked) or ""
        lines += [line[1:] for line in raw.splitlines()
                  if line[:1] in "+-" and not line.startswith(("+++", "---"))]
    for path in fresh:
        try:
            lines.append((target / path).read_text(encoding="utf-8", errors="replace")[:DIFF_LIMIT])
        except OSError:
            continue
    return "\n".join(lines)[:DIFF_LIMIT]


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict[str, Any]) -> None:
    from android_workflow.cli import write_json

    write_json(path, value)


def resolve(perf: dict[str, Any]) -> dict[str, Any]:
    """Fill `level` and `reason` from what the CLI computed, the Planner's override, the cap and the drops."""
    computed = perf.get("computed") or {}
    override = perf.get("override") or {}
    base = override.get("level") if "level" in override else computed.get("level")
    why = (f"set by the Planner: {override.get('reason')}" if "level" in override
           else str(computed.get("reason") or ""))
    perf.pop("cap", None)
    if base is None:
        perf["level"] = None
        perf["reason"] = why
        return perf
    level = int(base)
    if level > PREFLIGHT_CAP:
        level = PREFLIGHT_CAP
        perf["cap"] = NO_PREFLIGHT
        why += f"; capped at {PREFLIGHT_CAP}: {NO_PREFLIGHT}"
    drops = perf.get("drops") or []
    if drops:
        level = max(level - len(drops), 0)
        why += "; " + "; ".join(f"dropped {item['from']} → {item['to']}: {item['reason']}" for item in drops)
    perf["level"] = level
    perf["reason"] = why
    return perf


def settle(agent_dir: Path, text: str, diff: str, plan: str, touched_code: str,
           asked: str | None = None) -> dict[str, Any] | None:
    """Compute the level and store it in `ticket-spec.json` → `perf`; the Planner's override and the drops stay."""
    path = agent_dir / "ticket-spec.json"
    spec = _read(path)
    if not spec:
        return None
    level, reason = compute(text, diff, plan, touched_code, asked)
    perf = dict(spec.get("perf") or {})
    perf["computed"] = {"level": level, "reason": reason}
    resolve(perf)
    if spec.get("perf") != perf:
        spec["perf"] = perf
        _write(path, spec)
    return perf


def override(agent_dir: Path, spec: dict[str, Any], level: str, reason: str | None) -> dict[str, Any]:
    """The Planner's level (`0`, `1`, `2` or `none`), with the reason it must give. Changes `spec` in place."""
    if not (reason or "").strip():
        raise ValueError("--perf-level needs --perf-reason: why this ticket measures more or less than the CLI said")
    value = None if str(level).lower() == "none" else int(level)
    if value is not None and not 0 <= value <= MAX_LEVEL:
        raise ValueError(f"--perf-level is 0, 1, 2 or none (got {level})")
    perf = dict(spec.get("perf") or {})
    perf["override"] = {"level": value, "reason": reason.strip()}
    perf.pop("drops", None)  # a new decision starts from its own level
    perf.pop("spent_seconds", None)
    spec["perf"] = resolve(perf)
    return spec["perf"]


def _skill_rule(agent_dir: Path) -> int | None:
    """Before levels: a performance skill in `skills.json` meant the full measurement, which is level 1."""
    picked = _read(agent_dir / "skills.json")
    for items in picked.values():
        if isinstance(items, list) and any(set(item.get("topics") or []) & PERF_TOPICS
                                           for item in items if isinstance(item, dict)):
            return 1
    return None


def current(agent_dir: Path) -> dict[str, Any]:
    """The run's level: `{"level": int | None, "reason": str, ...}`, from the spec or (an older run) the skills."""
    spec = _read(agent_dir / "ticket-spec.json")
    perf = spec.get("perf")
    if isinstance(perf, dict) and "level" in perf:
        return perf
    level = _skill_rule(agent_dir)
    return {"level": level, "legacy": True,
            "reason": "a run from before levels: a performance skill was picked" if level is not None
            else "a run from before levels: no performance skill picked"}


def level(agent_dir: Path) -> int | None:
    return current(agent_dir).get("level")


def checks(agent_dir: Path) -> bool:
    """Level 0 or more: the change touches @Composable code, so `perf stability` diffs the compiler reports
    and the replay traces Compose recompositions once per flow (base and change), with no extra runs."""
    return level(agent_dir) is not None


def measures(agent_dir: Path) -> bool:
    """Level 1 or more: the replay measures each flow and `perf stability` runs."""
    value = level(agent_dir)
    return value is not None and value >= 1


def budget_seconds(config: dict[str, Any] | None, at: int) -> float | None:
    """The time budget of a level from `perf.budget_minutes` (one value per level); None or 0 = no limit."""
    values = ((config or {}).get("perf") or {}).get("budget_minutes", DEFAULT_BUDGET_MINUTES)
    if isinstance(values, (int, float)):
        minutes = values
    elif isinstance(values, dict):
        minutes = values.get(str(at), values.get(at))
    elif isinstance(values, list) and 0 <= at < len(values):
        minutes = values[at]
    else:
        minutes = None
    return float(minutes) * 60 if isinstance(minutes, (int, float)) and minutes > 0 else None


def drop(agent_dir: Path, reason: str) -> dict[str, Any] | None:
    """One level down, with why (for the PR). Never below 0; a run with no level stays without one."""
    path = agent_dir / "ticket-spec.json"
    spec = _read(path)
    perf = spec.get("perf")
    if not isinstance(perf, dict) or perf.get("level") in (None, 0):
        return None
    was = int(perf["level"])
    perf.setdefault("drops", []).append({"from": was, "to": was - 1, "reason": reason, "at": round(time.time(), 1)})
    spec["perf"] = resolve(perf)
    _write(path, spec)
    return spec["perf"]


def spend(agent_dir: Path, seconds: float) -> None:
    """Add device time spent measuring to the run's count (what the budget is checked against)."""
    path = agent_dir / "ticket-spec.json"
    spec = _read(path)
    perf = spec.get("perf")
    if not isinstance(perf, dict) or seconds <= 0:
        return
    perf["spent_seconds"] = round(float(perf.get("spent_seconds") or 0) + seconds, 1)
    _write(path, spec)


def over_budget(agent_dir: Path, config: dict[str, Any] | None) -> str | None:
    """Why measuring must stop (the level's budget is spent), or None."""
    perf = current(agent_dir)
    at = perf.get("level")
    if at is None or perf.get("legacy"):
        return None
    limit = budget_seconds(config, int(at))
    spent = float(perf.get("spent_seconds") or 0)
    if limit is not None and spent >= limit:
        return f"level {at}'s budget of {limit / 60:g} min is spent ({spent / 60:.1f} min measured)"
    return None


def for_agents(agent_dir: Path) -> dict[str, Any] | None:
    """What `skills.json` carries for the agents: the level, its reason, and at level 1+ the file to read."""
    perf = current(agent_dir)
    if perf.get("level") is None:
        return None
    shown = {"level": perf["level"], "reason": perf.get("reason") or ""}
    if perf["level"] >= 1:
        shown["read"] = str(INSTRUCTIONS)
    return shown


def line(agent_dir: Path) -> str | None:
    """`Performance level N: reason.` for the report and the PR; None when the run has no level."""
    perf = current(agent_dir)
    if perf.get("level") is None or perf.get("legacy"):
        return None
    reason = str(perf.get("reason") or "").strip().rstrip(".")
    return f"Performance level {perf['level']}: {reason}."

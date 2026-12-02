"""Deep links first: a flow reaches a screen the feature map links to through that link, never by tapping
its way there.

The feature map's `Deep link` column says which surfaces have one. `CLI device scaffold` starts `_nav.yaml`
from it, and `CLI device replay` checks every flow before it runs: a flow that launches the app, taps
through screens and then waits on a selector of a linked surface gets its start rewritten to `launchApp`,
a wait on the first screen, `openLink` and the wait on the surface. The steps after the arrival stay.

Only a link in the app's own scheme (`notes://note/1`) is rewritten: an `http(s)://` link may open the
browser on a debug build (App Links are not verified there) and a link with a placeholder
(`{username}`) needs a value the map does not hold, so those are reported and the flow is left alone.
A flow whose AC is the navigation itself says so with `# aw-taps: <why>` and keeps its taps.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from android_workflow import feature_map

LINK = re.compile(r"\b([a-z][a-z0-9+.-]*://[^\s`'\"|)]+)", re.I)
STEP = re.compile(r"^-\s*([A-Za-z]+)\s*:?\s*(.*?)\s*$")
# What a flow does to reach a screen. Anything else before the arrival (a capture, a recording, input)
# means the flow is doing more than navigating, and it is left alone.
NAVIGATION = frozenset({"tapOn", "doubleTapOn", "longPressOn", "extendedWaitUntil", "assertVisible",
                        "scrollUntilVisible", "scroll", "swipe", "back", "hideKeyboard", "waitForAnimationToEnd"})
TAPS = frozenset({"tapOn", "doubleTapOn", "longPressOn"})
WAITS = frozenset({"extendedWaitUntil", "assertVisible"})
TAPS_KEPT = re.compile(r"^\s*#\s*aw-taps\s*:\s*\S", re.M)
FIRST_SCREEN_TIMEOUT = 30000
SURFACE_TIMEOUT = 15000


def link_of(cell: str) -> str | None:
    """The first `scheme://...` in a feature map `Deep link` cell (it may also hold the adb command)."""
    match = LINK.search(cell or "")
    return match.group(1).rstrip(".,;") if match else None


def rewritable(link: str) -> bool:
    return not re.search(r"[{}<>]", link) and not link.lower().startswith(("http://", "https://"))


def selectors_of(cell: str) -> list[str]:
    quoted = re.findall(r"`([^`]+)`", cell or "")
    found = quoted or [part.strip() for part in (cell or "").split(",")]
    return [item.strip().strip("'\"") for item in found if item.strip() and item.strip().lower() != "none"]


def linked_surfaces(home: Path) -> list[dict[str, Any]]:
    """Every surface of the feature map that has a deep link: its link, its selectors, and whether a flow
    may be rewritten to start from it."""
    path = feature_map.map_path(home)
    if not path.is_file():
        return []
    surfaces, _ = feature_map.parse(path.read_text(encoding="utf-8", errors="replace"))
    launcher = next((selectors_of(row.get("Selectors", ""))[0] for row in surfaces
                     if re.fullmatch(r"(?i)\W*(1\.\s*)?cold launch\W*(→.*)?", row.get("How to reach", "").strip())
                     and not re.search(r"(?i)\btap", row.get("How to reach", ""))
                     and selectors_of(row.get("Selectors", ""))), None)
    found = []
    for row in surfaces:
        link = link_of(row.get("Deep link", ""))
        if link:
            # The app's first screen, waited on before the link: the first selector on the way there.
            on_the_way = re.findall(r"`([^`\s]+)`", row.get("How to reach", ""))
            found.append({"surface": row.get("Surface", ""), "link": link,
                          "selectors": selectors_of(row.get("Selectors", "")), "rewritable": rewritable(link),
                          "first_screen": on_the_way[0] if on_the_way else launcher})
    return found


def _split(text: str) -> tuple[list[str], list[list[str]]]:
    """`(head, steps)`: the lines before the first top-level step, then one list of lines per step (its
    nested lines and the comments after it)."""
    head: list[str] = []
    steps: list[list[str]] = []
    in_commands = "\n---" not in "\n" + text  # a flow without the appId header is all commands
    for line in text.splitlines():
        if not in_commands:
            head.append(line)
            in_commands = line.strip() == "---"
            continue
        if line.startswith("-"):
            steps.append([line])
        elif steps:
            steps[-1].append(line)
        else:
            head.append(line)
    return head, steps


def _name(step: list[str]) -> str:
    match = STEP.match(step[0])
    return match.group(1) if match else ""


def selector(step: list[str]) -> tuple[str, str] | None:
    """`(kind, value)` the step targets: `id` or `text`. A tap on a point has none."""
    body = "\n".join(step)
    for kind in ("id", "text"):
        match = re.search(rf"^\s*{kind}\s*:\s*['\"]?([^'\"\n#]+?)['\"]?\s*$", body, re.M)
        if match:
            return kind, match.group(1).strip()
    match = STEP.match(step[0])
    inline = match.group(2).strip().strip("'\"") if match else ""
    if not inline:  # `extendedWaitUntil:` / `visible: "Search"`
        visible = re.search(r"^\s*visible\s*:\s*['\"]?([^'\"\n#]+?)['\"]?\s*$", body, re.M)
        inline = visible.group(1).strip() if visible else ""
    if inline and not inline.startswith("{"):
        return "text", inline
    return None


def _wait(kind: str, value: str, timeout: int) -> list[str]:
    return ["- extendedWaitUntil:", "    visible:", f"      {kind}: \"{value}\"", f"    timeout: {timeout}"]


def check(text: str, surfaces: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What to do with one flow: `None` when it does not tap its way to a linked surface; else the surface,
    its link, the navigation steps a link replaces and, when the link may be used, the rewritten flow."""
    if TAPS_KEPT.search(text):
        return None  # the taps are what an AC proves (`# aw-taps: <why>`)
    head, steps = _split(text)
    names = [_name(step) for step in steps]
    if "openLink" in names or "launchApp" not in names:
        return None
    launch = names.index("launchApp")
    taps: list[int] = []
    for index in range(launch + 1, len(steps)):
        name = names[index]
        if name not in NAVIGATION:
            return None
        if name in TAPS:
            taps.append(index)
            continue
        target = selector(steps[index]) if name in WAITS and taps else None
        row = next((row for row in surfaces if target and target[1] in row["selectors"]), None)
        if row is None:
            continue
        found = {"surface": row["surface"], "link": row["link"],
                 "replaced": [names[i] for i in range(launch + 1, index)]}
        if not row["rewritable"]:
            return {**found, "rewritten": False,
                    "reason": "a placeholder in the link" if re.search(r"[{}<>]", row["link"])
                    else "an http(s) link may open the browser on a debug build"}
        settled = launch + 1
        while settled < taps[0] and names[settled] in WAITS:
            settled += 1  # the waits on the first screen the flow already has stay
        first_screen = [line for step in steps[launch + 1:settled] for line in step]
        if not first_screen:
            tapped = selector(steps[taps[0]])
            if tapped is None:
                return {**found, "rewritten": False, "reason": "the first tap has no selector to wait on"}
            first_screen = _wait(*tapped, FIRST_SCREEN_TIMEOUT)
        arrival = [] if name == "extendedWaitUntil" else _wait(*target, SURFACE_TIMEOUT)  # type: ignore[misc]
        lines = (head + [line for step in steps[:launch + 1] for line in step] + first_screen
                 + [f"# aw-deep-link: {row['surface']} (the CLI replaced {len(found['replaced'])} navigation "
                    "steps with the feature map's deep link)", f"- openLink: \"{row['link']}\""]
                 + arrival + [line for step in steps[index:] for line in step])
        return {**found, "rewritten": True, "text": "\n".join(lines).rstrip("\n") + "\n"}
    return None


def prefer(folder: Path, home: Path) -> list[dict[str, Any]]:
    """Before a replay: rewrite each flow of FOLDER (helpers too) that taps its way to a surface with a deep
    link, and report the ones whose link cannot be used."""
    surfaces = linked_surfaces(home)
    if not surfaces or not folder.is_dir():
        return []
    found = []
    for path in sorted([*folder.glob("*.yaml"), *folder.glob("*.yml")]):
        try:
            result = check(path.read_text(encoding="utf-8"), surfaces)
        except OSError:
            continue
        if result is None:
            continue
        text = result.pop("text", None)
        if text:
            path.write_text(text, encoding="utf-8")
        found.append({"flow": path.name, **result})
    return found


def for_plan(lines: list[str], home: Path) -> dict[str, Any] | None:
    """The linked surface the plan's navigation recipe goes to: its link written in the recipe, else its
    name."""
    surfaces = linked_surfaces(home)
    text = "\n".join(lines)
    by_link = [row for row in surfaces if row["link"] in text]
    by_name = [row for row in surfaces if row["surface"]
               and re.search(rf"(?<!\w){re.escape(row['surface'])}(?!\w)", text, re.I)]
    picked = by_link or sorted(by_name, key=lambda row: -len(row["surface"]))
    return picked[0] if picked else None

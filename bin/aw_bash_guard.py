#!/usr/bin/env python3
"""PreToolUse guard for the android-workflow agents' Bash calls (Claude Code hook).

It refuses the two commands that left runs waiting for hours:

- a wait loop (`until …; do sleep …; done`, `while …; do … sleep …`) sent to the background: when the
  job it waits on writes nothing or never matches, the loop never ends, and the host holds the agent's
  final report while any background job of the agent still runs;
- `pgrep -f` / `pkill -f`: the pattern is in the shell's own command line, so `pgrep -f` always finds
  the loop that runs it, and `pkill -f` also hits the builds of other runs.

Only the workflow's own agents (`agent_type` aw-*) are checked; every other session's call passes.
`link.sh` installs it as a PreToolUse hook in ~/.claude/settings.json. Reads the hook event on stdin;
exit 2 with the reason on stderr blocks the call and tells the agent why. Anything it cannot parse passes.
"""
from __future__ import annotations

import json
import re
import sys

WAIT_LOOP = re.compile(r"\b(until|while)\b[\s\S]*?;\s*do\b[\s\S]*?\bsleep\b")
PROCESS_MATCH = re.compile(r"\bp(grep|kill)\b[^|;&\n]*\s-[a-zA-Z]*f")

LOOP_REASON = (
    "Refused: a background loop that waits for another job. When that job writes nothing or never "
    "matches, the loop never ends, and the host holds your final report while it runs. Run the command "
    "itself instead: in the foreground with a timeout (up to 600000 ms), or in the background on its "
    "own, and the host tells you when it exits. To wait for a workflow step, run `CLI next --wait`."
)
PROCESS_REASON = (
    "Refused: `pgrep -f`/`pkill -f` match their own shell (the pattern is in its command line) and the "
    "builds of other runs on this machine. Wait on the command itself (foreground, or `wait $pid` on the "
    "pid you started), or ask the CLI (`CLI next --wait`)."
)


def verdict(event: dict) -> str | None:
    """The reason to refuse this tool call, or None."""
    if event.get("tool_name") != "Bash" or not str(event.get("agent_type") or "").startswith("aw-"):
        return None
    tool_input = event.get("tool_input") or {}
    command = str(tool_input.get("command") or "")
    if PROCESS_MATCH.search(command):
        return PROCESS_REASON
    if tool_input.get("run_in_background") and WAIT_LOOP.search(command):
        return LOOP_REASON
    return None


def main() -> int:
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    reason = verdict(event) if isinstance(event, dict) else None
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

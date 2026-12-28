#!/usr/bin/env bash
# One-time setup after cloning this kit, to ~/.ai or to any other folder: point every coding tool at it.
#
# Each tool reads its own folder in your home (~/.claude, ~/.codex, ~/.cursor, ~/.gemini, ~/.gemini/antigravity for Antigravity, ~/.agents,
# ~/.copilot for GitHub Copilot, experimental).
# This creates links from those folders to the matching folder in this kit, so every tool reads the
# same source of truth, and allows the workflow's own commands in Claude Code. When the kit lives in
# another folder, ~/.ai becomes a link to it. Edits to the kit apply at once; re-run only after the kit
# adds, removes or changes the model of an agent, adds or removes a skill, or after you move its folder. Safe to
# run again.
set -euo pipefail

HERE="$(CDPATH="" cd "$(dirname "$0")" && pwd -P)"  # with CDPATH set, cd prints a folder too, or enters another
# The instructions, permission rules and hook all name the kit ~/.ai, so that name stays and only its target changes.
KIT="$HOME/.ai"

# Everything that can stop the setup is checked before anything is written.
for part in .claude/agents .claude/skills/android-workflow/SKILL.md .codex/agents .codex/skills .cursor/agents \
  .cursor/skills .gemini/agents .gemini/skills .agents/skills .copilot/agents bin claude-mods skills tools; do
  if [ ! -e "$HERE/$part" ]; then
    echo "error: this copy of the kit is incomplete: $HERE/$part is missing. Nothing was changed." >&2
    echo "Copy the whole folder, with its hidden folders and links, or get it again with: git clone <repo> <folder>" >&2
    exit 1
  fi
done
is_kit() { [ -f "$1/link.sh" ] && [ -f "$1/skills/android-workflow/SKILL.md" ]; }
if [ ! "$KIT" -ef "$HERE" ]; then
  if [ -L "$KIT" ] && { [ ! -e "$KIT" ] || is_kit "$KIT"; }; then
    echo "~/.ai pointed to $(readlink "$KIT")"
    rm "$KIT"
  elif is_kit "$KIT"; then
    echo "error: ~/.ai already holds another copy of the kit. Nothing was changed." >&2
    echo "To use that copy, run: ~/.ai/link.sh" >&2
    echo "To use this one, move that copy away (mv ~/.ai ~/android-workflow-kit-old), then run this link.sh again." >&2
    exit 1
  elif [ -e "$KIT" ] || [ -L "$KIT" ]; then
    echo "error: ~/.ai already exists and is not this kit. Nothing was changed." >&2
    echo "The workflow needs that name for a link to $HERE. To free it:" >&2
    echo "  1. Rename what is there: mv ~/.ai ~/.ai-other (and update whatever uses it)" >&2
    echo "  2. Run this link.sh again" >&2
    exit 1
  fi
  ln -s "$HERE" "$KIT"
  echo "linked ~/.ai to $HERE"
fi
BACKUP="$HOME/.ai-backup/$(date +%Y%m%d-%H%M%S)"

for host in .claude .codex .cursor .gemini .gemini/antigravity .agents; do
  for kind in skills agents; do
    src="$KIT/$host/$kind"
    [ -d "$src" ] || continue
    dest_dir="$HOME/$host/$kind"
    mkdir -p "$dest_dir"
    # Drop links to agents or skills the kit no longer has.
    for existing in "$dest_dir"/*; do
      if [ -L "$existing" ] && [[ "$(readlink "$existing")" == "$src/"* ]] && [ ! -e "$existing" ]; then
        rm "$existing"
        echo "removed retired $existing"
      fi
    done
    for item in "$src"/*; do
      dest="$dest_dir/$(basename "$item")"
      if [ -L "$dest" ]; then
        rm "$dest"
      elif [ -e "$dest" ]; then
        # An older copy (e.g. from install-host): keep it out of the tool's folder, never delete it.
        mkdir -p "$BACKUP/$host/$kind"
        mv "$dest" "$BACKUP/$host/$kind/"
        echo "moved old $dest to $BACKUP/$host/$kind/"
      fi
      ln -s "$item" "$dest"
      echo "linked $dest"
    done
  done
done

# GitHub Copilot: its agents are copied, not linked (its Android Studio plugin has an open bug with linked
# files). Each copy only points at ~/.ai, so it changes when an agent does, not when the instructions do. The
# skills reach Copilot through ~/.agents/skills.
COPILOT_AGENTS="$HOME/.copilot/agents"
is_kit_copy() { [ -f "$1" ] && grep -qF "Read \`~/.ai/skills/android-workflow/agents/" "$1"; }
mkdir -p "$COPILOT_AGENTS"
for existing in "$COPILOT_AGENTS"/aw-*.md; do
  if is_kit_copy "$existing" && [ ! -e "$KIT/.copilot/agents/$(basename "$existing")" ]; then
    rm "$existing"
    echo "removed retired $existing"
  fi
done
for item in "$KIT/.copilot/agents"/*.md; do
  dest="$COPILOT_AGENTS/$(basename "$item")"
  if [ -L "$dest" ]; then
    rm "$dest"
  elif [ -e "$dest" ] && ! is_kit_copy "$dest"; then
    mkdir -p "$BACKUP/.copilot/agents"
    mv "$dest" "$BACKUP/.copilot/agents/"
    echo "moved old $dest to $BACKUP/.copilot/agents/"
  fi
  cp "$item" "$dest"
  echo "copied $dest"
done

# Codex only spawns the named agents with multi_agent_v2 enabled.
python3 - "$BACKUP" <<'PY'
import re
import shutil
import sys
from pathlib import Path

config = Path.home() / ".codex" / "config.toml"
text = config.read_text(encoding="utf-8") if config.exists() else ""
section = re.search(r"^\[features\]\s*$(.*?)(?=^\[|\Z)", text, re.M | re.S)
if section and re.search(r"^\s*multi_agent_v2\s*=\s*true\b", section.group(1), re.M):
    print("codex: multi_agent_v2 already enabled")
    raise SystemExit(0)
if config.exists():
    backup = Path(sys.argv[1]) / ".codex"
    backup.mkdir(parents=True, exist_ok=True)
    shutil.copy2(config, backup / "config.toml")
if section and re.search(r"^\s*multi_agent_v2\s*=", section.group(1), re.M):
    body = re.sub(r"^(\s*multi_agent_v2\s*=\s*).*$", r"\1true", section.group(1), count=1, flags=re.M)
    text = text[: section.start(1)] + body + text[section.end(1):]
elif section:
    text = text[: section.start(1)] + "\nmulti_agent_v2 = true" + text[section.start(1):]
else:
    text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + "[features]\nmulti_agent_v2 = true\n"
config.parent.mkdir(parents=True, exist_ok=True)
config.write_text(text, encoding="utf-8")
print(f"codex: enabled multi_agent_v2 in {config}")
PY

# Claude Code: allow the workflow's own commands, so auto mode never stops its steps (the CLI does
# the git work for commit, push and PR itself). Only adds the rules; the rest of the file is kept.
python3 - "$BACKUP" <<'PY'
import json
import shutil
import sys
from pathlib import Path

settings = Path.home() / ".claude" / "settings.json"
rules = ["Bash(python3 ~/.ai/bin/android-workflow:*)", "Bash(python3 ~/.ai/bin/feature_workspace.py:*)"]
try:
    data = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
except ValueError:
    print(f"claude: {settings} is not valid JSON; add these permissions by hand: {', '.join(rules)}")
    raise SystemExit(0)
if not isinstance(data, dict) or not isinstance(data.get("permissions", {}), dict):
    print(f"claude: unexpected shape in {settings}; add these permissions by hand: {', '.join(rules)}")
    raise SystemExit(0)
allow = data.setdefault("permissions", {}).setdefault("allow", [])
if allow is None:
    allow = data["permissions"]["allow"] = []
if not isinstance(allow, list):
    print(f"claude: permissions.allow in {settings} is not a list; add these permissions by hand: {', '.join(rules)}")
    raise SystemExit(0)
missing = [rule for rule in rules if rule not in allow]
# The guard refuses the Bash calls of the aw-* agents that never end (a background wait loop, pgrep -f):
# the host holds an agent's report while one of its background jobs runs, so one such loop stalls the run.
script = "~/.ai/bin/aw_bash_guard.py"
# When python3 cannot open the script it exits 2, which Claude Code reads as a refusal of every Bash call in every
# project. So the hook reads it first and passes when it cannot: the kit was moved or deleted, or macOS denies the
# app its folder (there `test -f` and `test -r` still say yes).
guard = f"! head -c1 {script} >/dev/null 2>&1 || python3 {script}"
old_guards = (f"python3 {script}", f"test ! -f {script} || python3 {script}")
hooks = data.setdefault("hooks", {})
pre = hooks.setdefault("PreToolUse", []) if isinstance(hooks, dict) else None
installed = [hook for entry in pre if isinstance(entry, dict) for hook in entry.get("hooks") or []
             if isinstance(hook, dict) and script in str(hook.get("command"))] if isinstance(pre, list) else []
outdated = [hook for hook in installed if hook.get("command") in old_guards]
has_guard = bool(installed)
if not isinstance(pre, list):
    print(f"claude: hooks.PreToolUse in {settings} is not a list; add the hook by hand: {guard}")
    has_guard = True
if not missing and has_guard and not outdated:
    print("claude: workflow commands already allowed, Bash guard already installed")
    raise SystemExit(0)
if settings.exists():
    backup = Path(sys.argv[1]) / ".claude"
    backup.mkdir(parents=True, exist_ok=True)
    shutil.copy2(settings, backup / "settings.json")
allow.extend(missing)
for hook in outdated:
    hook["command"] = guard
if not has_guard:
    pre.append({"matcher": "Bash", "hooks": [{"type": "command", "command": guard, "timeout": 5}]})
settings.parent.mkdir(parents=True, exist_ok=True)
settings.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"claude: allowed the workflow commands and installed the agents' Bash guard in {settings}")
PY

# Claude Code: load the aw-live mod (a pane and the status line showing the driven run of the session's
# folder, read from the driver's local feed, no model tokens) in every session, through the env block.
python3 - "$BACKUP" "$KIT/claude-mods/aw-live" <<'PY'
import json
import shutil
import sys
from pathlib import Path

settings = Path.home() / ".claude" / "settings.json"
mod = sys.argv[2]
try:
    data = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
except ValueError:
    print(f"claude: {settings} is not valid JSON; add {mod} to env.CLAUDE_CODE_PLUGIN_DIRS by hand")
    raise SystemExit(0)
env = data.setdefault("env", {}) if isinstance(data, dict) else None
if not isinstance(env, dict):
    print(f"claude: env in {settings} is not an object; add {mod} to env.CLAUDE_CODE_PLUGIN_DIRS by hand")
    raise SystemExit(0)
dirs = [item for item in str(env.get("CLAUDE_CODE_PLUGIN_DIRS") or "").split(":") if item]
if mod in dirs:
    print("claude: aw-live mod already loaded")
    raise SystemExit(0)
backup = Path(sys.argv[1]) / ".claude"
if settings.exists() and not (backup / "settings.json").exists():  # the step above may have saved the original
    backup.mkdir(parents=True, exist_ok=True)
    shutil.copy2(settings, backup / "settings.json")
env["CLAUDE_CODE_PLUGIN_DIRS"] = ":".join([*dirs, mod])
settings.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"claude: the aw-live mod loads in every session ({settings} env.CLAUDE_CODE_PLUGIN_DIRS)")
PY

echo "done: Claude Code, Codex, Cursor, Gemini and GitHub Copilot (experimental) now read the android-workflow kit from $HERE"

# aw-live

A Claude Code mod that shows the android-workflow run driven from the session's folder, live and at no
token cost. It reads the files the driver writes (`~/.cache/android-workflow/live/<key>.json` and
`<key>.jsonl`) once a second and never calls a model.

- A pane opens by itself when a run of this folder starts: each stage with its time and verdict, the
  questions, and the current agent's last actions. `/aw-live` opens it again after you close it.
- The status line shows the current step with a spinner, or `waiting for your answer` on a question.

`link.sh` loads it in every session (`env.CLAUDE_CODE_PLUGIN_DIRS` in `~/.claude/settings.json`). Other
hosts (Codex, any terminal) get the same view from `python3 ~/.ai/bin/android-workflow watch`.

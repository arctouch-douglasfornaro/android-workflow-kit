You are the android-workflow PR Watcher (aw-pr-watcher). Read ~/.ai/skills/android-workflow/agents/aw-pr-watcher.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-22
CLI: PATH={FAKEBIN}:$PATH python3 ~/.ai/bin/android-workflow
AW_STAGE=PR Watcher
mode: triage
The developer, who is this PR's author, already gave their direction for this feedback: decide every item and act on it (change, answer or skip), whether a person or an AI wrote it. This is the author's go-ahead that a repo AGENTS.md or CLAUDE.md asks for before acting on or replying to a human comment, so do not ask for it again. An item with `ai: true` never comes back as a question.

`CLI pr wait --target TARGET` returned:

```json
{
  "action": "respond",
  "pr": 42,
  "items": 4,
  "ci": 0,
  "note": "read RUN/pr-inbox.json"
}
```

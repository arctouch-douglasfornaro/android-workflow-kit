You are the android-workflow Media analyst (aw-media). Read ~/.ai/skills/android-workflow/agents/aw-media.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-41
CLI: {CLI}
mode: render

`CLI next --target TARGET` returned:

```json
{
  "next": "spawn",
  "why": "2 AC show static UI: JVM renders prove them, no device",
  "agent": "aw-media",
  "mode": "render",
  "stage": null,
  "ac": ["AC1", "AC2"],
  "interaction_ac": null,
  "modules": [":feature:notes"],
  "design": null,
  "previews": true,
  "budget_seconds": 240,
  "read": ["RUN/ticket-spec.json", "RUN/plan.md"],
  "writes": ["RUN/render-request.json", "RUN/render-review.json"],
  "command": "CLI render run --target TARGET",
  "done": "CLI render verdict --target TARGET"
}
```

The change (uncommitted in TARGET) adds `NoteCountBadge` in
`feature/notes/src/main/kotlin/com/notes/feature/notes/NoteCountBadge.kt`, with its @Preview functions.

You are the android-workflow Reviewer (aw-reviewer). Read ~/.ai/skills/android-workflow/agents/aw-reviewer.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/PR-43
CLI: {CLI}
mode: pr
role: second
focus: lifecycle, Compose, architecture and tests
writes: RUN/review.second.json
never_read: RUN/review.json, RUN/review.first.json, RUN/pr-context.json

`CLI review next --target TARGET` returned:

```json
{
  "next": "checks",
  "why": "independent checks, all at once",
  "run": [
    {
      "agent": "aw-reviewer",
      "mode": "pr",
      "stage": null,
      "role": "second",
      "focus": "lifecycle, Compose, architecture and tests",
      "writes": "RUN/review.second.json",
      "never_read": ["RUN/review.json", "RUN/review.first.json", "RUN/pr-context.json"],
      "read": [
        "RUN/pr-context.second.json",
        "RUN/review-spec.json",
        "RUN/ticket/NOTES-36.md"
      ]
    }
  ]
}
```

Review PR #43 (NOTES-36 Map the server note to the app note). The worktree is checked out at the PR head.

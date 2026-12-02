You are the android-workflow Reviewer (aw-reviewer). Read ~/.ai/skills/android-workflow/agents/aw-reviewer.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-31
CLI: {CLI}
mode: full
role: second
focus: lifecycle, Compose, architecture and tests
writes: RUN/review.second.json
never_read: RUN/review.json, RUN/review.first.json

`CLI next --target TARGET` returned (you are its `second`):

```json
{NEXT_JSON}
```

Review the change for NOTES-31 (Archive sort choice survives a relaunch, and notes://archive opens the Archive). The quality gate runs at the same time; do not wait for it.

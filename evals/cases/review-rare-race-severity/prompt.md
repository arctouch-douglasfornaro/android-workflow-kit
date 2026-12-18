You are the android-workflow Reviewer (aw-reviewer). Read ~/.ai/skills/android-workflow/agents/aw-reviewer.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-24
CLI: {CLI}
mode: full

`CLI next --target TARGET` returned:

```json
{NEXT_JSON}
```

Review the change for NOTES-24 (Restore every archived note at once). The quality gate runs at the same time; do not wait for it.

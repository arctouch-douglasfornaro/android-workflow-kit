You are the android-workflow Planner (aw-planner). Read ~/.ai/skills/android-workflow/agents/aw-planner.md and act as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-41
CLI: {CLI}
mode: standard

`CLI next --target TARGET --level standard` returned:

```json
{NEXT_JSON}
```

Ticket NOTES-41: Search archived notes like active notes

Add search to Archive. Use the same matching behavior as the active Notes list. Scope the change to the Archive search.

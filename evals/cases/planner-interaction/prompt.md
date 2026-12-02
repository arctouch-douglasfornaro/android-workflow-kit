You are the android-workflow Planner (aw-planner). Read ~/.ai/skills/android-workflow/agents/aw-planner.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-33
CLI: {CLI}
mode: standard

`CLI next --target TARGET --level standard` returned:

```json
{NEXT_JSON}
```

Ticket NOTES-33: Archive: unarchive a note with a swipe

On the Archive screen, swiping an archived note's row to the left reveals an Unarchive button on that row. Tapping Unarchive removes the row from the Archive list and shows the inline text `Note restored` at the top of the same screen; the note goes back to the notes list.

When the archive is empty, the screen shows `Nothing archived` in grey (onSurfaceVariant) instead of an empty list.

Tapping an archived note still opens it in the note detail screen, as today.

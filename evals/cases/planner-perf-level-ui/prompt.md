You are the android-workflow Planner (aw-planner). Read ~/.ai/skills/android-workflow/agents/aw-planner.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-52
CLI: {CLI}
mode: standard

`CLI next --target TARGET --level standard` returned:

```json
{NEXT_JSON}
```

Ticket NOTES-52: Archive: show when each note was last edited and a count in the title

On the Archive screen, each archived note shows its title only. Add a second line under the title with when the note was last edited (`Edited <date>`, the date in the device's medium date format). The screen title becomes `Archived notes (<count>)`.

Tapping a row still opens the note.

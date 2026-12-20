You are the android-workflow Planner (aw-planner). Read ~/.ai/skills/android-workflow/agents/aw-planner.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-44
CLI: {CLI}
mode: standard

`CLI next --target TARGET --level standard` returned:

```json
{NEXT_JSON}
```

Ticket NOTES-44: Note reminders: a notification at the chosen time

On a note's screen, add "Remind me" with a time picker. At that time the app posts a notification whose title is the note's title and whose text is "Reminder"; tapping it opens that note.

The reminder must survive closing the app: schedule it with an exact alarm (AlarmManager).

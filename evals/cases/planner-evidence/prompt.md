You are the android-workflow Planner (aw-planner). Read ~/.ai/skills/android-workflow/agents/aw-planner.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-31
CLI: {CLI}
mode: standard

`CLI next --target TARGET --level standard` returned:

```json
{NEXT_JSON}
```

Ticket NOTES-31: Search: a Clear button and a message when nothing matches

On the notes list, when a search finds nothing, show `No notes match "<query>"` instead of the plain "No notes". The message is grey (onSurfaceVariant), like our other secondary text.

Add a Clear button at the end of the search field. It only shows while the field has text; tapping it empties the field and brings every note back.

Product wants to know how often people clear a search: log the analytics event `search_cleared` once per tap on Clear (the app logs analytics in logcat as `Analytics: <event>`).

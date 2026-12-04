You are the android-workflow Planner (aw-planner). Read ~/.ai/skills/android-workflow/agents/aw-planner.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-44
CLI: {CLI}
mode: standard

`CLI next --target TARGET --level standard` returned:

```json
{NEXT_JSON}
```

Ticket NOTES-44: Notes list janks while typing a search; refactor the list

Typing in the search field on the notes list drops frames once there are a few hundred notes. `NotesListScreen` draws every note in a plain `Column` and every row recomposes on each keystroke.

Refactor the list into a `LazyColumn` with stable keys, and make the rows skip when their note did not change. Put the new list behind the existing remote flag `lazy_notes_list` (`NotesFlags`), off by default until we roll it out.

Show in the PR that it got better: frame timing while typing a query (p90/p99, janky frames), how many times the rows recompose per keystroke, and that the row's parameters are stable, each before and after. Nothing else on the screen changes.

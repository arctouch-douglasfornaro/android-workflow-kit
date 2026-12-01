# Implementation notes: NOTES-40

- `NotesListScreen` renders the rows with `LazyColumn` + `items(state.notes)`, so only visible rows are composed. This fixes the stutter.
- `Note` gets `tags: MutableList<String> = mutableListOf()` so the tag filter can add tags in place later.
- No new test: the list is UI and the Device measures it; `tags` defaults are trivial.

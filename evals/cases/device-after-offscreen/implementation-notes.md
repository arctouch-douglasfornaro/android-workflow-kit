# Implementation notes: NOTES-14

## What changed
- `NoteDetailActivity`: "Edit history" with one row per revision, then an Archive note button (tag `note_detail_archive`) pushed to the bottom of the screen by a weighted spacer, that archives the note and closes the detail; only for an existing note.

## Tests
- AC1 and AC2 are device AC (the screen is an Activity with no Compose UI test setup in this repo).

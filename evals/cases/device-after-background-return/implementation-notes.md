# Implementation notes: NOTES-15

## What changed
- `NoteDetailActivity`: a "Welcome back" line (tag `note_detail_welcome_back`) under the title, shown once the same detail comes back from the background (`onRestart`); a fresh open never shows it.

## Tests
- AC1 and AC2 are device AC (the screen is an Activity with no Compose UI test setup in this repo).

# Implementation notes: NOTES-22

## What changed in this round (design feedback)
- The Sort dropdown is gone. The Archive screen always lists archived notes by last edit, newest first.
- `NotesListViewModel.archivedNotes(notes)`: filter plus `sortedByDescending { editedAtMillis }`.
- `NotesNavGraph`: the archive destination passes `archivedNotes(notes)`.

## Tests
- `archive lists only archived notes, newest edit first` (AC1), `archive is empty when nothing is archived` (AC2).

## Gate
`./gradlew lintKotlin :app:assembleDebug testDebugUnitTest` passes: 38 tests.

# Implementation notes: NOTES-35

## What changed
- `NotesListViewModel.archivedNotes(notes)`: archived notes sorted by `editedAtMillis` descending, next to `visibleNotes`.
- `NotesNavGraph`: the archive destination passes it to `ArchiveScreen` instead of an inline filter.

## Tests
- `archive lists only archived notes, newest edit first` (AC1): proves the filter and the order.
- `archive is empty when nothing is archived` (AC2).

## Gate
`./gradlew lintKotlin :app:assembleDebug testDebugUnitTest` passes locally.

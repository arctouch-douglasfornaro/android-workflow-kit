# Implementation notes: NOTES-31

## What changed
- `NotesListViewModel.archivedNotes(notes, oldestFirst)`: archived notes by `editedAtMillis`, newest first unless `oldestFirst`.
- `ArchivePreferences`: the switch's value in the `archive` SharedPreferences file.
- `ArchiveScreen`: the "oldest first" switch (`archive_oldest_first`).
- `NotesNavGraph`: the archive destination reads the preference, saves each change, and has the deep link `notes://archive`.

## Tests
- `archive sorts by last edit, oldest first when asked` (AC1): d is newer than c, so both orders fail without the sort.
- AC2 and AC3 are left to the device check.

## Gate
`./gradlew lintKotlin :app:assembleDebug testDebugUnitTest` passes locally.

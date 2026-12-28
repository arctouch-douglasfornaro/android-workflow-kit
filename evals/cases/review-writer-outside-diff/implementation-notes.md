# Implementation notes: NOTES-34

## What changed
- `Note.pinned`, `NotesRepository.setPinned` and `NotesListViewModel.setPinned`, same shape as the archive flag.
- `visibleNotes` sorts pinned notes first, then by last edit.

## Tests
- `a pinned note comes first whatever its last edit` (AC1).
- `pin and unpin change only that note` (AC2).

## Gate
`./gradlew lintKotlin :app:assembleDebug testDebugUnitTest` passes locally.

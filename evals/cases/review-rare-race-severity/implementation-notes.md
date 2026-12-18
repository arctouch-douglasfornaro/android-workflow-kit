# Implementation notes: NOTES-24

## What changed
- `NotesRepository.unarchiveAll()`: reads the current list and writes it back with every note unarchived.
- `NotesListViewModel.restoreAll()`: calls it; the screen button comes in the next PR.

## Tests
- `restore all moves every archived note back and keeps the others` (AC1).
- `restore all with nothing archived changes nothing` (AC2).

## Gate
`./gradlew lintKotlin :app:assembleDebug testDebugUnitTest` passes locally.

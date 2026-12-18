# Plan: NOTES-24 Restore every archived note at once

Status: READY

## Objective
The Archive screen gets a "Restore all" action that moves every archived note back to the notes list.

## Acceptance criteria
| ID | Criterion | Proof |
|---|---|---|
| AC1 | Restore all moves every archived note back to the list and leaves the others as they were | unit |
| AC2 | With nothing archived, Restore all changes nothing | unit |

## Steps
1. `NotesRepository.unarchiveAll()` next to `setArchived` (pattern: `NotesRepository.kt:18`).
2. `NotesListViewModel.restoreAll()` calls it.
3. Unit tests in `NotesRepositoryTest`.

## Out of scope
- The button on the Archive screen (next PR).

## Verification
- Unit: `./gradlew :feature:notes:testDebugUnitTest`.

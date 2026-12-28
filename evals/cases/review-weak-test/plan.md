# Plan: NOTES-35 Archive shows the newest edit first

Status: READY

## Objective
The Archive screen lists archived notes newest edit first, like the notes list.

## Acceptance criteria
| ID | Criterion | Proof |
|---|---|---|
| AC1 | Archive shows only archived notes, ordered by last edit, newest first | unit |
| AC2 | With nothing archived, Archive shows no rows | unit |

## Steps
1. `NotesListViewModel.archivedNotes(notes)` next to `visibleNotes`.
2. `NotesNavGraph` passes it to `ArchiveScreen`.
3. Unit tests in `NotesListViewModelTest`.

## Verification
- Unit: `./gradlew :feature:notes:testDebugUnitTest`.

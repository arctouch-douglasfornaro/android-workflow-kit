# Plan: NOTES-34 Pinned notes stay at the top of the list

Status: READY

## Objective
A note can be pinned; pinned notes are listed above the others.

## Acceptance criteria
| ID | Criterion | Proof |
|---|---|---|
| AC1 | A pinned note is listed above the others, whatever its last edit | unit |
| AC2 | A note stays pinned until it is unpinned | unit |

## Steps
1. `Note.pinned`, false by default.
2. `NotesRepository.setPinned` next to `setArchived`.
3. `NotesListViewModel.setPinned`, and `visibleNotes` sorts pinned notes first.
4. Unit tests.

## Out of scope
- The pin button on the row (next PR).

## Verification
- Unit: `./gradlew :feature:notes:testDebugUnitTest`.

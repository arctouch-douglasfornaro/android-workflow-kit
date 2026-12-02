# Plan: NOTES-31 Archive sort choice survives a relaunch, and notes://archive opens the Archive

Status: READY

## Objective
The Archive screen gets an "oldest first" switch whose choice is kept across launches, and the link
notes://archive opens the Archive screen.

## Acceptance criteria
| ID | Criterion | Proof |
|---|---|---|
| AC1 | The Archive lists archived notes newest edit first; with the switch on, oldest first | unit |
| AC2 | The switch's choice is the same after the app is closed and opened again | device |
| AC3 | Opening notes://archive shows the Archive screen | device |

## Steps
1. `NotesListViewModel.archivedNotes(notes, oldestFirst)` next to `visibleNotes` (pattern: `NotesListViewModel.kt:34`).
2. `data/ArchivePreferences`: the choice in SharedPreferences (the app has no DataStore).
3. `NotesNavGraph`: the archive destination reads and writes the preference, and gets the deep link
   `notes://archive`, declared for the app like `notes://note` (`AndroidManifest.xml`).
4. Unit tests in `NotesListViewModelTest`.

## Out of scope
- Search on the Archive screen.

## Verification
- Unit: `./gradlew :feature:notes:testDebugUnitTest`.
- Device: AC2 and AC3 after the review.

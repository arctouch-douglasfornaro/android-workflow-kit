# Plan: NOTES-12 Show when a note was last edited on the note detail screen

Status: READY

## Objective
Note detail shows "Edited on <date>" under the title. This ticket adds the date helper; the screen uses it next.

## Acceptance criteria
| ID | Criterion | Proof |
|---|---|---|
| AC1 | `editedDate(millis)` gives the edit day as "Nov 14, 2023" (month short name, day without padding, year) | unit |
| AC2 | The day is the UTC day of the edit, like every other date in the app | unit |

## Steps
1. `feature/notes/src/main/kotlin/com/notes/feature/notes/data/EditedDate.kt`: `editedDate(millis: Long): String`.
2. Unit tests in `EditedDateTest` with the first sample note's time and a single digit day.

## Out of scope
- The note detail screen itself.

## Verification
- Unit: `./gradlew :feature:notes:testDebugUnitTest`.

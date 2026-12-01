# Plan: NOTES-40 The notes list stutters when scrolling a long list

Status: READY

## Objective
Scrolling the notes list stays smooth with a few hundred notes, and each note can carry tags for the upcoming tag filter.

## Acceptance criteria
| ID | Criterion | Proof | Capture |
|---|---|---|---|
| AC1 | The notes list scrolls without dropped frames with 200 notes: rows are composed lazily | device | video |
| AC2 | A note keeps its tags (empty by default) | unit | none |

## Steps
1. `NotesListScreen`: render the rows in a `LazyColumn` instead of composing every row (`feature/notes/src/main/kotlin/com/notes/feature/notes/NotesListScreen.kt:35`).
2. `Note`: add `tags`, empty by default.

## Out of scope
- The tag filter itself.

## Verification
Performance ticket: the Device scrolls the list to its end on the base and on this change and compares recompositions and frame p90.

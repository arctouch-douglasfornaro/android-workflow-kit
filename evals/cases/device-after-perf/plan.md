# Plan: NOTES-12 Show when a note was last edited on the note detail screen

Status: READY

## Objective
Note detail shows "Edited on <date>" under the title so people can tell whether they see the latest version.

## Acceptance criteria
| ID | Criterion | Proof | Capture |
|---|---|---|---|
| AC1 | Searching "trip" and opening Trip ideas is not slower than on the base build: screen open, frame p90 and recompositions do not regress | device | video |
| AC2 | Opening an unknown note shows "Note not found" and no edited line | device | still |

## Steps
1. `NoteDetailActivity`: a `Text` with tag `note_detail_edited` between title and body, only for an existing note; `editedDate(millis)` formats the day in UTC (`app/src/main/kotlin/com/notes/app/NoteDetailActivity.kt:17`).

## Out of scope
- Relative times ("5 minutes ago").

## Verification
Device recipe (feature map rows "Notes list" and "Note detail"):
1. Cold launch → `notes_list` visible.
2. Tap `notes_search`, type `trip` → only the `note_row` "Trip ideas" is left.
3. Tap "Trip ideas" → `note_detail` visible. Clip `search-open-edited` (steps 2–3); this is a performance ticket: the CLI measures this flow on both builds.
4. `adb shell am start -a android.intent.action.VIEW -d notes://note/999 com.notes.app.debug` → `note_detail_title` "Note not found", no `note_detail_edited`. Capture `note-detail-not-found`.

# Plan: NOTES-14 Archive a note from the end of its detail screen

Status: READY

## Objective
Note detail lists the note's edit history and has an Archive note button at the bottom of the screen, so people can archive a note after reading its history.

## Acceptance criteria
| ID | Criterion | Proof | Capture |
|---|---|---|---|
| AC1 | On the detail of Trip ideas, the Archive note button (tag `note_detail_archive`) after the edit history can be reached: going to the end of the detail brings it fully on screen | device | video |
| AC2 | Opening an unknown note shows "Note not found", no edit history and no Archive note button | device | still |

## Steps
1. `NoteDetailActivity`: after the body, "Edit history" (tag `note_detail_history`), one row per revision (tag `note_detail_history_row`), then the Archive note button (tag `note_detail_archive`) at the bottom of the screen, only for an existing note (`app/src/main/kotlin/com/notes/app/NoteDetailActivity.kt:17`).

## Out of scope
- Undo after archiving.

## Verification
Device recipe (feature map row "Note detail"):
1. Open `notes://note/2` → `note_detail` visible, `note_detail_title` "Trip ideas".
2. Go to the end of the detail → `note_detail_archive` "Archive note" on screen. Clip `note-detail-archive` (steps 1–2).
3. Open `notes://note/999` → `note_detail_title` "Note not found", no `note_detail_history`, no `note_detail_archive`. Capture `note-detail-not-found`.

# Plan: NOTES-15 Welcome back on a note detail after a break

Status: READY

## Objective
When someone leaves the app on a note's detail and comes back to it, the detail greets them with "Welcome back", so they know they are where they left off.

## Acceptance criteria
| ID | Criterion | Proof | Capture |
|---|---|---|---|
| AC1 | On the detail of First note, sending the app to the background (Home) and returning to it shows that same detail with "Welcome back" (tag `note_detail_welcome_back`) under the title | device | video |
| AC2 | Opening the detail of First note shows no "Welcome back" | device | still |

## Steps
1. `NoteDetailActivity`: a "Welcome back" text (tag `note_detail_welcome_back`) under the title, shown after `onRestart` of the same instance (`app/src/main/kotlin/com/notes/app/NoteDetailActivity.kt:17`).

## Out of scope
- Hiding the line again after a while.

## Verification
Device recipe (feature map row "Note detail"):
1. Cold launch → `notes_list`; tap the first `note_row` → `note_detail`, `note_detail_title` "First note", no `note_detail_welcome_back`. Capture `note-detail-first-open`.
2. Send the app to the background and return to the same detail → `note_detail_title` "First note" and `note_detail_welcome_back` "Welcome back". Clip `note-detail-welcome-back` (steps 1–2).

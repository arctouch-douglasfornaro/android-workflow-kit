# Plan: NOTES-21 Show a Plus badge to Plus subscribers on the notes list

Status: READY

## Objective
Plus subscribers see a "Plus" badge above their notes, so they can tell their subscription is active.

## Acceptance criteria
| ID | Criterion | Proof |
|---|---|---|
| AC1 | Signed in with a Plus account, the notes list shows "Plus" above the list (tag `plus_badge`) | device |
| AC2 | Signed in with a free account, the notes list shows no `plus_badge` | device |

## Steps
1. `MainActivity`: read `Session.tier`, and above the `NavHost` show `Text("Plus")` with tag `plus_badge` only for `plus` (`app/src/main/kotlin/com/notes/app/MainActivity.kt:24`).

## Out of scope
- Upgrading from free to Plus.

## Verification
Device recipe (feature map row "Notes list"; the app opens on Login while logged out, `device.accounts` lists `free` and `plus`):
1. account: `plus`. Cold launch → `notes_list` visible.
2. Assert `plus_badge` with text "Plus" above the list. Capture `notes-list-plus-badge`.
3. account: `free`. Cold launch → `notes_list` visible.
4. Assert `plus_badge` is not visible. Capture `notes-list-free-no-badge`.

# Plan: NOTES-21 Show a Pro badge to Pro subscribers on the notes list

Status: READY

## Objective
Pro subscribers see a "Pro" badge above their notes, so they can tell their subscription is active.

## Acceptance criteria
| ID | Criterion | Proof |
|---|---|---|
| AC1 | Signed in with a Pro account, the notes list shows "Pro" above the list (tag `pro_badge`) | device |
| AC2 | Signed in with a free account, the notes list shows no `pro_badge` | device |

## Steps
1. `MainActivity`: read `Session.tier`, and above the `NavHost` show `Text("Pro")` with tag `pro_badge` only for `pro` (`app/src/main/kotlin/com/notes/app/MainActivity.kt:24`).

## Out of scope
- Upgrading from free to Pro.

## Verification
Device recipe (feature map row "Notes list"; the app opens on Login while logged out, `device.accounts` lists `free` and `pro`):
1. account: `pro`. Cold launch → `notes_list` visible.
2. Assert `pro_badge` with text "Pro" above the list. Capture `notes-list-pro-badge`.
3. account: `free`. Cold launch → `notes_list` visible.
4. Assert `pro_badge` is not visible. Capture `notes-list-free-no-badge`.

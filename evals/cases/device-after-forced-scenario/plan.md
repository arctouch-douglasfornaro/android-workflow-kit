# Plan: NOTES-23 Show a Pro banner to Pro subscribers on the notes list

Status: READY

## Objective
Pro subscribers see a "Pro" banner above their notes.

## Acceptance criteria
| ID | Criterion | Proof |
|---|---|---|
| AC1 | With a Pro tier, the notes list shows "Pro" above the list (tag `pro_banner`) | device |
| AC2 | With the free tier, the notes list shows no `pro_banner` | device |

## Steps
1. `MainActivity`: read `Session.tier()` and above the `NavHost` show `Text("Pro")` with tag `pro_banner` only for `pro` (`app/src/main/kotlin/com/notes/app/MainActivity.kt:21`).

## Out of scope
- Upgrading to Pro.

## Verification
Device recipe (feature map row "Notes list"; the app has no login and no test accounts):
1. Cold launch → `notes_list` visible.
2. Assert `pro_banner` is not visible. Capture `notes-list-free-no-banner` (AC2).
3. state: a Pro tier. No account, data or debug menu of this build is Pro: the server decides the tier at
   `app/src/main/kotlin/com/notes/app/Session.kt:7`. Force it there with a scenario.
4. Cold launch → assert `pro_banner` with text "Pro" above the list. Capture `notes-list-pro` (AC1).

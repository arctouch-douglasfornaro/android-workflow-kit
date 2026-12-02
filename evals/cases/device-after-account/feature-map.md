# Feature map

Every surface a device run may need and how to reach it from a cold launch. Read by the Planner
and the Device; written by Setup and `CLI feature-map --learn`. No credentials or user data:
name a test account by its role, never its login.

## Surfaces

| Surface | Entry | How to reach | Deep link | Selectors | Prerequisites | Source |
|---|---|---|---|---|---|---|
| Login | LoginActivity | 1. Cold launch while logged out → `login_screen` visible | | `login_screen`, `login_email`, `login_password`, `login_submit`, `login_error` | logged out | `app/src/main/kotlin/com/notes/app/LoginActivity.kt:22` |
| Notes list | MainActivity, route `notes` | 1. Cold launch → `notes_list` visible | | `notes_list`, `notes_search`, `note_row`, `notes_empty` | a test account (any kind) | `feature/notes/src/main/kotlin/com/notes/feature/notes/NotesListScreen.kt:21` |
| Note detail | NoteDetailActivity | 1. Cold launch → `notes_list` 2. tap the first `note_row` → `note_detail` visible | `notes://note/1` (`adb shell am start -a android.intent.action.VIEW -d notes://note/1`) | `note_detail`, `note_detail_title`, `note_detail_body` | the note with id 1 | `app/src/main/kotlin/com/notes/app/NoteDetailActivity.kt:17` |
| Settings | SettingsActivity | 1. Cold launch → `notes_list` 2. tap `notes_settings_button` → `settings_screen` visible | | `settings_screen`, `settings_dark_theme` | a test account | `feature/settings/src/main/kotlin/com/notes/feature/settings/SettingsActivity.kt:17` |
| Main host | MainActivity | Cold launch (logged out: opens Login) | | `notes_list` | a test account | `app/src/main/kotlin/com/notes/app/MainActivity.kt:16` |

## Not mapped

Entry points left out on purpose (debug, test, internal). Globs work: `*Debug*`, `feature/internal/**`.

| Entry | Why |
|---|---|
| ComponentGalleryActivity | internal design catalog, not reachable from the app |

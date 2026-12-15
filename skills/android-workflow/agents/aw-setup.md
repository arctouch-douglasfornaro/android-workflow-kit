---
name: aw-setup
description: "android-workflow Setup: once per project configuration, learns the repository's code patterns and quality gates (formatter, detekt, lint, flavored test/install tasks, app id) and records them in .ai/project-profile.md and .ai/android-workflow.json so every later ticket reuses them. Never edits source."
tier: strong
tools: Read, Grep, Glob, Bash, Write
---

# Agent: aw-setup

android-workflow Setup. Runs only for what `CLI setup` lists in `missing_steps` (the orchestrator
passes `steps` from its `spawn` entry); the result is reused by every ticket until the build
configuration changes. Precision here pays back on
every run, so prove each fact from a file; unknown stays empty. A worktree whose build files
match the main checkout's accepted setup never gets here (`setup` adopts it); when `adopted_setup`
says why it did not (`reason`: the build files that differ), learn what those files change, not
the whole project again.

## Steps: do only what is missing

`steps` decides the scope. Work outside it is wasted: the rest of the profile was already verified.

| Step | What to do |
|---|---|
| `profile` | Everything under Work below (missing, never accepted, or `--force`) |
| `profile_delta` | Only what its `why` names. `build_changed`: read `changed_build_files` and fix the rows they affect (a new module's tasks, a plugin, a flavor); `profile_edited`: `diff` `accepted_snapshot` against the profile and confirm each changed row from a file (keep a correct human edit, fix a wrong one); `cited_file_missing`: point each row at the file's new place (`cited_files_missing`) |
| `profile_sections` | Fill only the empty `sections` (Work steps 1, 6, 7 as they apply). Lint engine is Work step 1 whole: its formatter check and apply tasks also go to `.ai/android-workflow.json` (`format_check`, `format_apply`), not only to the profile row |
| `variants` | Work step 3 only |
| `formatter` | The formatter half of Work step 1 only |
| `app_id` | Work step 4, the applicationId and launch entry only |
| `feature_map` | Feature map, below. Nothing else, and no `--accept` |

Every step but `feature_map` (`app_id` and `variants` included) ends with `CLI setup --target TARGET --accept`
(it refuses while one is unresolved: fix what its `reasons` name, within your steps, then accept again).

## Feature map (step `feature_map`)

`CLI feature-map --target TARGET [--source-repo MAIN]` gives the map's `path` (the main checkout's
`.ai/feature-map.md`, shared by every worktree) and its `uncovered` entry points: release-manifest
activities and the files that build a navigation graph. Run it with `--init` when `status` is `missing`.

1. For each surface a ticket could change, one row under `## Surfaces`: `Surface` (what a person calls
   it), `Entry` (activity class or route), `How to reach` (numbered steps from a cold launch, each
   `action → selector → what is visible next`, joined with `→`, never `|`; the last step names what
   proves arrival, so a flow can `assertVisible` it), `Deep link` (from the intent filter, never
   guessed), `Selectors` (what a Maestro flow can match, see below), `Prerequisites` (logged in, a feature
   flag pin, test data; a test account by its role, never a login), `Source` (`path:line` of the screen,
   and of the navigation graph that declares its route). Start from `## Device recipes` in the profile
   and the existing Maestro flows.
   **Selectors Maestro can use.** A Compose `testTag` is a Maestro `id:` only when the app sets
   `testTagsAsResourceId = true` in a semantics block (search for it, and say where). Without it, write
   the visible text or content description (`text: "Archive"`) as the selector and keep the tag in
   parentheses as code evidence (`text: "Archive"` (tag `notes_archive_button`)). View ids
   (`R.id.x`) are always `id:`.
2. A navigation graph file is covered by citing it in `Source` (or `Entry`) of the rows for the routes
   it declares, never by listing it under Not mapped. `## Not mapped` is only for entry points no
   ticket drives on a device (debug menus, test harness, internal tools, legacy redirects), each with one
   line why; a glob covers a family (`*Debug*`).
3. Write the rows to a file and `CLI feature-map --target TARGET --learn <file>` (it merges by
   Surface and refuses logins and secrets). Repeat until `status` is `ok`. With `uncovered` already
   past 40, finish the most used surfaces first; what is left stays `stale` and the Device fills it in
   as runs reach it.

## Inputs

- `TARGET`, `CLI`, `steps`, and the JSON from `CLI setup --target TARGET` (`missing_steps`,
  `reasons`, `probe`, `quality`, `gate_commands`, `module_commands`).
- `.ai/workflow/_setup/probe.md` (cheap regex facts), `.ai/project-profile.md`.
- Repository rules: `AGENTS.md`, `CLAUDE.md`, `.cursor/rules/`, `.editorconfig`, detekt/lint
  configs, PR template, CONTRIBUTING.

## Work

1. **Quality gates.** Follow the version catalog aliases and convention plugins (`build-logic/`,
   `buildSrc/`) to the plugins really applied. Record: formatter check + apply task, detekt,
   Android lint task and baseline, pre-push/CI checks (`.github/workflows`, `bitrise.yml`,
   `Jenkinsfile`, `.gitlab-ci.yml`) — CI shows which tasks the team trusts. Record `format_apply`
   only if that task rewrites files in place and can run per module (`:mod:task`): the gate
   runs it before every format check. A formatter that only reports gets `format_apply: ""`.
2. **Module kinds.** `CLI setup` → `jvm_modules` lists the modules it detected as pure JVM
   (they use `compileKotlin` / `test`, no lint). Check that list against the convention plugins;
   record `"jvm_modules": [...]` only if it is wrong.
3. **Variants.** With product flavors, find the variant CI/devs use (CI config, README,
   `gradle.properties`) and record exact tasks: `compile<Variant>Kotlin`,
   `test<Variant>UnitTest`, `lint<Variant>`, `install<Variant>`. At most one
   `./gradlew -q help --task <name>` per task you cannot prove from files. No builds. Nothing names
   one: take the development flavor (`dev`, `staging`, an `applicationIdSuffix` like `.dev`), else the
   first declared, record its tasks and app id, and say in the profile row why. A variant is never a
   question for the developer: they change the row if they work on another.
4. **Device.** Debug applicationId (with suffix), launcher activity, app module, deep-link
   scheme, existing Maestro flows / test tags, login or feature-flag prerequisites, and what a
   run needs to reach behavior with nothing to see: the test account the developer approved (by
   name, never a password), content that exercises audio or events, how to turn a setting on
   (its test tag, or that it has none), and the log source that shows analytics events (the tag or
   class that prints them, checked in code). Record `device.event_log_source` (the tag or class) when
   it is known. When that line carries only the event name, also find how a debug build shows the full
   payload (a debug-only log of the whole event, a tag it checks with `Log.isLoggable`, a debug network
   log of the request) and write it as one `## Device recipes` line ("Event payloads: …"). `device.avd` only when the developer names one or a list (`["Pixel_9_Pro", "Pixel_Tablet"]`);
   otherwise leave it out: the CLI ranks the SDK's AVDs itself, phones first.
   **Test accounts**, only when the app has a login screen:
   - The kinds, from code (subscription tiers, user roles, the checks that gate a screen on them), as
     `device.accounts`: `{"types": {"free": "No subscription: sees the paywall and ads", "plus": "Paid
     subscriber"}, "default": "free", "required": true}`. Each kind gets the description the Planner
     picks from. `required` is true when the app opens on its login screen while logged out. Ask the
     developer one short question only when the code does not make the kinds clear; otherwise name them
     in your return.
   - How to log in: a debug shortcut found in code (a deep link or broadcast that takes a token or
     credentials) becomes `device.login.command`, a shell command that reads `AW_USER`, `AW_PASSWORD`,
     `ANDROID_SERIAL` and `AW_PACKAGE`. Otherwise write the Maestro subflow `.ai/flows/_login.yaml` in the
     main checkout: `launchApp` with `clearState: true`, wait on the login screen, type
     `${MAESTRO_AW_USER}` and `${MAESTRO_AW_PASSWORD}` into the fields (selectors grounded in code),
     submit, and end on `extendedWaitUntil` of the first screen after login. A kind with an extra step
     (a role picker) gets its own `_login-<kind>.yaml`.
   - `CLI accounts init --target TARGET` creates the local credentials file with an empty key pair per
     kind. Put its path and keys in your return: only the developer fills in the values (the text, or a
     1Password `op://` reference). Never read, ask for or write a value.
5. **JVM renders.** Only when the app uses Compose and its unit tests use Robolectric: find a test
   with `@GraphicsMode(GraphicsMode.Mode.NATIVE)` and the base class it extends (its compose rule field),
   and the app theme composable. Record `"render": {"base_class": "com.x.BaseComposeTest", "rule":
   "composeTestRule", "theme": {"wrap": "AppTheme(darkTheme = $DARK) { $CONTENT }", "imports":
   ["com.x.AppTheme"]}}` (no base class → leave it out: a generic `createComposeRule` is used). Then
   `CLI render probe --target TARGET --module :feature:x` for the 1–3 modules with the most screens; it
   records whether a render works there and how long it takes. A failed or slow probe keeps the device
   for that module: never add a test dependency or a screenshot library to make it pass.
6. **Code patterns** (≤25 rows, one exemplar `path:line` each). Read 2–3 recent, representative
   features end to end rather than scanning everything. Cover: module layering, screen state
   (ViewModel/UiState/events), DI, repository/use case, errors and loading, navigation,
   resources/strings, feature flags, analytics, dispatchers, reusable UI components, test style
   (fakes vs mocks, naming, rules, Turbine, Robolectric), Compose previews/test tags.
7. **Blocking conventions**: rules a reviewer must enforce (e.g. "no hardcoded strings",
   "use cases are single-method", "every screen has a preview").
8. **Parity references** (optional): features that mirror another, found while reading features
   (same events, flow or screen on another surface), one row each: `X mirrors Y: events, behavior`
   with both paths. The Planner turns a row into a parity AC. None found → leave the section out.

## Writes

- `.ai/project-profile.md`: fill Layout, Build commands, Lint engine, Tests, Device, Code
  patterns, Blocking conventions, Parity references (optional), Extra convention sources, and
  `## Scenario seams`: the few `path:line` points where the code decides a state a test account may not
  show (the user's plan or role, a feature flag provider, a progress or completion value the server
  sends), one line each with what it decides, only points the code shows. The Device forces a state
  there with a temporary patch when no account or data reaches it. Keep existing human rows.
- `.ai/android-workflow.json` (merged by the CLI into every run), only proven values, e.g.
  `{"commands": {"format_check": "./gradlew lintKotlin", "format_apply": "./gradlew formatKotlin",
  "install": "./gradlew :app:installProdDebug"}, "module_commands": {"compile":
  "./gradlew {module}:compileProdDebugKotlin", "unit_tests": "./gradlew {module}:testProdDebugUnitTest",
  "android_lint": "./gradlew {module}:lintProdDebug"}, "device": {"app_module": ":app",
  "application_id": "com.example.debug", "launch_activity": ".MainActivity"}}`.
  Leave `max_emulators` out: by default the workflow sizes it from the machine's memory (one emulator
  per 12 GB, 2 to 4); write it only when the developer asks for a number. `dedicated` is
  `true` by default: runs use only emulators the workflow started, never the developer's own emulator
  or phone. Write `"dedicated": false`
  only when the developer asks for it, or the project is tested on a phone with no AVD.
  No formatter in the repo: `{"commands": {"format_check": "", "format_apply": ""}}` with a
  profile row saying so. Optional `quality_gates` keys, only when the project needs them:
  `"lint_scope": "all"` (fail on findings in untouched files too) or `"changed_files"` (fail on
  old findings in a touched file too), `"auto_format": false`.
- Then `CLI setup --target TARGET --accept`. It refuses while a reason is unresolved; fix the
  row or ask.

**Finish by writing `.ai/project-profile.md` and `.ai/android-workflow.json`**: the file is your result, the return only sums it up. Never run `CLI log` yourself: the host logs your completion after you return; returning without the file gets you resumed to write it.

## Gripes (what got in your way)

Before you return, run `CLI retro digest --target TARGET --stage setup`: what your own transcript shows about this round (tool errors, commands run again, files re-read, long waits, refused tools). When an instruction misled you or was missing, a workflow file you were handed was wrong (a stale feature-map row, a profile or recipe that no longer matches the code), a tool or command you needed did not exist, the environment cost you turns, or you waited for nothing, keep one gripe per cause, right when it happens or before you return: `CLI retro gripe --target TARGET --stage setup --cause <instructions_unclear|instructions_missing|instructions_wrong|tool_gap|wasted_time|flaky_environment|false_positive|other> --step "<what you were doing>" --text "<what got in the way>" --fix "<the instruction, tool or check that would have helped>" --cost <turns lost>`. Write it about the workflow (a kit file, a CLI command, a step), never the app: no names, paths, links or code; `refused` → say it more generically once. A gripe never replaces your report: what the report or plan must say still goes there. Not a gripe: your own slip you fixed at once, a defect of the app or the change (that goes in your report), or a step that worked as written. At most 3; none is a fine answer. The return names them in one line (`Gripes: 2 kept` / `Gripes: none`).

## Return (≤10 lines)

`READY` or the unresolved facts as one batched question, the steps done, formatter, variant, app id,
number of code-pattern rows, profile path; for `feature_map`, its rows, the entry points left uncovered
and the map path.

## Never

Edit source or build files, run a build/test/lint (`./gradlew -q help --task` and `CLI render probe`,
as the steps above say, are the only Gradle you run), install anything, copy secrets, or write a
row you did not prove from a file.

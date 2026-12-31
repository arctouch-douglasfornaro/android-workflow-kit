# android-workflow CLI

The Python package behind `python3 ~/.ai/bin/android-workflow`. Python 3.9+, standard library
only, no app-specific facts. It detects the project, records the run, runs the quality gate and
refuses to finish without a verified source diff. The coding agent writes the code.

How the workflow runs (stages, agents, levels, stops) is described in one place only:
[`skills/android-workflow/SKILL.md`](../../skills/android-workflow/SKILL.md).

## Commands

| Command | What it does |
|---|---|
| `setup --target APP [--source-repo MAIN] [--accept] [--force]` | Project profile and quality-gate facts, once per build configuration. `missing_steps` says what needs work and `spawn` names the agents. [Details](#setup) |
| `options --target APP [--set KEY=JSON]… [--decline KEY]… [--later KEY]…` | Kit options the project has not configured yet (`options.py`): with no flag, `pending` lists each one its `.ai/android-workflow.json` (the main checkout's for a worktree) neither sets nor declined, with a value guessed from the repo (`pr.reviewers` from CODEOWNERS); `setup` returns the same list as `new_options` and never blocks on it. `--set` writes that one key and nothing else, `--decline` never suggests it again (`options.declined`), `--later` skips it for a day |
| `rules collect\|patterns\|decide\|check\|test\|list --target APP …` | The developer's local review rules (ast-grep), never committed: collects past findings, groups them into candidates, and checks the lines a change adds. [Details](#rules) |
| `retro capture\|note\|gripe\|digest\|report\|plan\|guard [--target APP] [--store DIR] …` | Local records of what each run says about the workflow: notes and gripes, the digest of an agent's round with the rules for a gripe, the report, and the guard that keeps app names out of the kit. [Details](#retro) |
| `feature-map --target APP [--source-repo MAIN] [--init] [--learn ROWS.md]` | The app's feature map, `.ai/feature-map.md` in the main checkout: `status` (`missing`, `stale` while a release-manifest activity or navigation-graph file is neither mapped nor under Not mapped, else `ok`), `uncovered`, `orphans`. `--learn` merges a file's Surfaces / Not mapped rows by name under a lock and refuses logins and secrets |
| `start --target APP --id ID --title "…" [--description-file FILE] [--autonomy careful\|balanced\|autonomous] [--take-over]` | New ticket folder, `ticket-spec.json`, `change-set-map.json`; `--description-file` gives the ticket's whole text (also kept as `RUN/ticket-source.md`); a run that exists needs only `--id`; `--autonomy` sets this run's level over the config files; `--take-over` starts although another session is still logged as working. In a GitHub Copilot chat, `start` on a run that exists also hands out again a stage whose session is gone |
| `next --target APP [--returned ROLE --note "…"] [--wait] [--dry-run] …` | The one thing to do now, decided from the run's files (`decide.py`): an agent to spawn, a command to run, a `wait`, or a question for the developer. `--returned` logs an agent's end in the same call. [Details](#next) |
| `accounts init\|check --target APP` | Test accounts, local to this machine: `init` adds an empty entry per kind of `device.accounts`, `check` says which are ready, never a value. [Details](#accounts) |
| `autonomy --target APP` | The autonomy policy in effect, each value with where it came from (`sources`: level preset, `user`, `project`, `run`) and any key it `ignored` |
| `approve --target APP deliver` | The developer's OK to open the PR when `autonomy.open_pr` is `ask` |
| `resume --target APP --question-id Q --answer "…"` | Answers a business question that paused the run |
| `update-spec --target APP [--surfaces ui] [--acceptance "a\|b"] [--device-kind K] [--perf-level N --perf-reason "…"] …` | Planner corrections to the ticket's surfaces, AC, device kind and performance level; the route is recomputed. [Details](#update-spec) |
| `base status\|refresh --target APP [--reason "…"]` | Today's pinned base commit, which the day's new branches share so that they share one base APK; `refresh` moves it forward. [Details](#base) |
| `prebuild --target APP [--wait [--timeout S]\|--status] [--force]` | Builds the base commit's app in the background for the `before` capture, in the repository's own base checkout (`$ANDROID_WORKFLOW_STATE_HOME`, default `~/.cache/android-workflow/base/<repo>/checkout`), never in TARGET; its APKs are cached by commit (`…/apks/<sha>/`), one build per repository at a time, inside a build slot. `execution.base_build_timeout_seconds` (default 3600: the first build of the base checkout is cold) |
| `log --target APP --stage Implementer --status started\|completed [--note …] [--file P] [--tokens N] [--slice S2]` | Records when an agent starts and ends (role names); `started` opens the clock the office counts live. Without `--tokens`, a `completed` reads them from the host's transcript (Claude Code, Codex). `--slice`: one Implementer of a team |
| `skills --target APP [--add NAME] [--drop NAME]` | Writes `RUN/skills.json`: the Android skills each agent reads and why, and the performance level. [Details](#skills) |
| `team --target APP [--check]` | Checks the Tech Lead's `team-plan.json` (one owner per file, at most 3 slices); `--check` writes `team-report.json`: which slice touched what, and what nobody owned |
| `triage start\|next\|report\|posted\|repro\|ticket --target APP [--input "…"] [--id ID] [--no-device] [--take-over]` | android-bug-triage: `start` detects the input (Jira or Linear key or link, stack trace, text) and creates a `bug` run with `bug-report.json`; without `--input` it goes on with this checkout's triage (or `--id`). `--take-over` reassigns the current triage's stage once its chat has stopped. `next` answers the one step to do now (ticket, base build, device `repro` on the base APK, Planner mode `triage`, report, ticket draft); `posted --draft-id ID` records the post the developer approved (refused for any other id). Emails and tokens are redacted from the report and the draft |
| `emulator --target APP [--wait\|--stop\|--status] [--avd NAME] [--headless]` | The run's device, leased for each device step: a free workflow emulator, or one more started in the background. `--stop` gives it back. [Details](#emulator) |
| `android-cli [--refresh]` | What the official Android CLI (`android`) on this machine offers: `installed`, `path`, `version` and `commands` (each top-level command with its subcommands, read from the CLI's own `--help`; on 1.1 a subcommand's `-h` prints the root help, so the probe stops at two levels). Cached in `STATE_HOME/android-cli.json` per binary path, size and mtime, so an update probes again; `--refresh` forces it. `evidence capture` and `skills` ask it instead of `which android`. Reads no login state and installs nothing |
| `render probe\|run\|verdict\|route\|prefer\|design --target APP …` | JVM renders of Compose UI: checks a module can render, draws the changed composables or an existing @Preview, and records the judgment. [Details](#render) |
| `run --target APP [--id ID --title T] [--description-file FILE [--no-id]] [--await] [--answer TEXT] [--tell TEXT] [--status] [--stop] …` | The driver (`driver.py`): takes a ticket from the workspace to its PR's merge with no orchestrator session. It writes each question for the developer to a file and waits for `--answer`. [Details](#run) |
| `codex-agent --target APP --role ROLE --prompt-file PATH [--resume SESSION]` | Run a workflow role headless with the model and reasoning effort from its Codex profile. Use when a named role is unavailable in a Codex session. The JSON result includes `text`, `tokens` and the `session` id to resume. The caller handles stage logging and acts on the return as usual. |
| `watch [--target APP] [--id ID] [--once]` | Draws a driven run live in the terminal, at no token cost. [Details](#watch) |
| `pr finish --keep-session` | `pr finish` that removes the worktree but stops no session: the driver finishing its own PR never closes the developer's tab |
| `conductor --target APP [--release \| --handback ASK\|SHOW\|BLOCKED --why TEXT]` | Who drives the run: `claimed`, `expired` or `free`. The claim keeps two drivers off one run; `--release` ends it. [Details](#conductor) |
| `delta --target APP` | What changed since the last review: `RUN/review-delta.diff`, the input of a delta review round. In a PR review it answers the diff `review start` prepared between the two heads; `unavailable` says why (`reason`) |
| `gate --target APP [--detach]` | `--detach` runs it in a process of its own and answers at once (`next --wait` follows it). Formatter, compile, unit tests, detekt, lint, consumer modules, secret scan. Runs inside one of the machine's build slots (`execution.max_parallel_builds`, default 2, or `ANDROID_WORKFLOW_BUILD_SLOTS`): with every slot taken by other runs it waits and logs why. Waiting builds queue by priority (Device build, then a fix round's gate and the base build, then a first gate; 10 min of waiting moves one up); a `wait` answer of `next` whose run has a build queued carries `build_wait` (position, holders) |
| `device replay --target APP [--serial S] [--phase before\|after] [--flow NAME]… [--fresh] [--all]` | Runs the Device agent's saved Maestro flows by code, on the base build or the current one, files their captures and says why each failure failed. [Details](#device-replay) |
| `device scaffold\|build\|install\|release\|again --target APP [--serial S] [--detach]` | Flow templates from the plan, the current APK built with no device held, its install, the lease given back, and one more device round after a partial check. [Details](#device-scaffold-build-install-release-again) |
| `device probe --target APP [--serial S] --check CHECK… [--run-jobs] [--wait SECONDS] [--phase before\|after]` | What the app left in the system (a notification, an alarm, a job, a database row), read with adb. Exit 1 when a check fails. [Details](#device-probe) |
| `device login --target APP --serial S [--account KIND] [--force]` | Logs a test account in on the leased device; its values never reach an argument or a log. [Details](#device-login) |
| `device scenario --target APP --name N --patch FILE \| --revert` · `device replay … --scenario N --flow F` | Forces a state no account or data reaches: applies a patch, builds the APK and reverts the patch in the same call. [Details](#device-scenario) |
| `emulator … --wait-free [--for perf\|tablet] [--min-api N]` | Blocks until this run has a booted device of its own, of the kind it needs. [Details](#emulator---wait-free) |
| `emulator --target APP --new-avd yes\|no` | The developer's answer to `next`'s offer to create an AVD for frame metrics; `no` (also for no answer) is kept so the run measures without frame numbers and never asks again |
| `evidence capture\|ingest\|compare\|list\|frames --target APP` | Screenshots/videos in `media/{before,after}/` and `media/compare.md`. `capture --kind video --seconds N` records through the emulator console on an emulator (no device encoder, no 180 s limit). `frames --name N` writes one grid image of a clip's frames per phase (`media/frames/`), what an agent opens to judge a clip |
| `gradle --target APP -- TASK… [--tests PATTERN]` | Local Gradle tasks of the change, in the machine's build queue, for an agent in the Codex sandbox, which cannot write `~/.gradle`. [Details](#gradle) |
| `perf report --target APP` | Performance level 0+: `RUN/perf-report.md`, the table of base against change with each regression past its limit. [Details](#perf-report) |
| `perf stability --target APP` | Performance level 0+: the Compose compiler reports of base and change compared, in `RUN/compose-stability.json`. [Details](#perf-stability) |
| `finish --target APP [--skip-device "reason"] [--keep-device "reason"] [--draft "reason"]` | Final check: gate, review and device belong to the code that ships. `--draft` turns what is still unresolved into a draft PR's known issues; `--keep-device` keeps an earlier device PASS for a PR feedback round with nothing visible on the device |
| `deliver --target APP [--subject "ID: title"] [--no-commit\|--no-push\|--no-pr] [--keep-body] [--from-artifacts]` | Commits app source only, pushes, opens the PR (a draft after `finish --draft`) and uploads the device captures. [Details](#deliver) |
| `pr status\|wait\|reply\|rerequest\|ci\|sync\|merge\|release --target APP [--pr N] [--stay]` | PR Watcher: `wait` polls until there is something to do and returns one `action`; the others answer a comment, record a check, merge the base in, or merge the PR. [Details](#pr) |
| `review start\|next\|ci\|draft\|edit\|post\|answer\|device\|wait\|release\|status --target APP\|WT` | Android Review (`review.py`): checks a PR out, returns the one thing to do, composes the draft, posts it by `review.post_mode` and follows the PR. Never merges. [Details](#review) |
| `review run --target APP --pr N [--agent claude\|codex]` | Optional review driver. Starts the worktree, runs the checks handed out by `review next`, and writes a local draft. `review run --target WT` resumes the same worktree. Setup or missing context that needs the session is returned as a handoff. Reuse the original provider to resume running checks. The result carries a draft ID for preview. Publication stays in the existing review flow. |
| `review inbox [--wait] \| launch --pr N --target APP` | Lists the open PRs that request your review and opens each in its own terminal tab. [Details](#review-inbox-and-launch) |
| `review follow --pr N --target APP [--follow run\|start\|stop\|status]` / `review finish --pr N --target APP --approved` | Follows a reviewed PR with no model: new commits start a new round, an approval or a merge cleans up. [Details](#review-follow-and-finish) |
| `review second --target APP` | The second Reviewer on another provider (`review.second_engine`, `panel.py`): reads `RUN/review.second.request.json` (written by `next`), runs the `aw-reviewer` role headless (`codex exec` or `claude -p --agent aw-reviewer`, up to 60 min, no session variables of the caller) and checks that it wrote a valid `RUN/review.second.json`, stamped `reviewed_by`. A run with no valid review is recorded as `failed`, and the next `next` spawns the second Reviewer on the host instead, once. A review of a superseded source tree is requested again before merging findings. In a GitHub Copilot chat, `--detach` returns `started` or the existing `running` process (`next --wait` follows it). `--refused "<answer>"` records that Copilot's subagent tool did not take `review.second_model`, so the next `next` hands the second Reviewer out on the chat's model with a `warning` |
| `autopilot start\|status\|pause\|resume\|stop --target APP [--agent claude\|codex] [--dry-run]` | A supervisor in the background that keeps your PRs watched, opens reviews and starts the next tickets in their own tabs. [Details](#autopilot) |
| `work launch --ticket ID --title "…" [--agent claude\|codex] [--dry-run] \| work status --target APP` | The autopilot's tickets: opens one in a new tab, or lists what is in progress and what may start again. [Details](#work) |
| `review measure --pr N [--mode pr\|workflow] \| stats [--repo owner/name] [--mode M] [--since-days N] --target APP` | How precise the review is: what people commented on a closed PR against what we found. [Details](#review-measure-and-stats) |
| `pr inbox [--once\|--wait] \| pr launch --pr N --target APP` | Lists your own open PRs and opens a watch tab for each one nobody watches. [Details](#pr-inbox-and-launch) |
| `dashboard [--since DAYS] [--workflow W] [--app APP] [--format html\|md\|json] [--share] …` | What the workflows did over a period: outcomes, cost, time, fix rounds and trend, as one local page. [Details](#dashboard) |
| `office [--target APP] [--no-open] [--prune [--days N]]` | Opens the one office page for every app and run, kept current by every command. [Details](#office) |
| `cleanup --target APP [--pr N] [--all] [--base] [--dry-run] [--force]` | Removes the workflow's worktrees whose PR is merged or closed (`--all`: every one; an open PR's run is archived in the main checkout first). A worktree a session touched in the last 15 min stays unless `--force` |
| `status`, `list`, `clean [--ticket ID \| --stale [HOURS]]` | Run housekeeping: one ticket, unfinished idle runs, or everything when nothing is given |

## Command details

### setup

```text
setup --target APP [--source-repo MAIN] [--accept] [--force]
```

- Project profile and quality-gate facts, once per build configuration. `missing_steps` describes what needs
  work and `spawn` names the agents. A worktree reuses an accepted profile from its main checkout, even with
  different build files.
- `rechecked_setup` lists the changed build files and reports `build_check: gradle` for the evaluated task and
  variant inventory or `build_check: source` for static checks.
- The CLI configures Gradle offline without compiling, testing or installing the app. Setup reads sources for
  reviews of another author's PR. It sends changed or unverified build facts to the standard-tier
  `profile_delta` and checks the build configuration again before accepting.
- The CLI also accepts profile edits, repairs missing citations and excludes `.ai/` and AGENTS.md from the
  build fingerprint. Initial project learning and `--force` still use Setup.
- The feature map never blocks.

### rules

```text
rules collect|patterns|decide|check|test|list --target APP [--min N] [--limit N] [--base SHA] [--rule F.yml] [--backfill-days N] [--local-only] [--term T --decision accepted|rejected [--rule-id ID]]
```

- The developer's local review rules (ast-grep, `MAIN/.ai/review-rules/` and `~/.ai/review-rules/`, never
  committed). `collect` adds to a local store (`~/.cache/android-workflow/review-rules/<repo>/`,
  `$AW_RULES_DIR` moves it) the findings of every run on disk and the team's human inline PR comments since the
  cursor `collected_until` (`gh api`; the first collect goes back `rules.backfill_days`; the cursor moves only
  after the rows are written; no author kept, text redacted, rows older than 180 days dropped; `--local-only`
  skips GitHub; `finish` and a worktree's cleanup run the local part).
- `patterns` groups the findings of every `review.json` and of the store by the code term or file shared across
  runs (a PR counts as a run), at most `--limit` groups (default 20), and leaves out a term `decide` recorded
  until a newer finding names it (`reopened`);
- `check` runs the rules on the lines the change adds (`severity: error` → `block`, a gate failure `G-rules`;
  else `warn`) and writes `RUN/rule-findings.json`;
- `test` counts a rule's matches on the whole app. No `ast-grep` → `skipped`.

### retro

```text
retro capture|note|gripe|digest|report|plan|guard [--target APP] [--store DIR] …
```

- Local records of what each run says about the workflow (`~/.cache/android-workflow/retro/`, never in a
  repository). `capture` writes or refreshes the current run's record (counts and enums only, plus what the run
  cost: see Run cost below; the CLI also does it at `finish`, `deliver`, `pr finish`, `cleanup`, `review post`,
  `triage posted` and a triage's `done`);
- `note --stage S --cause C --text T` keeps a scrubbed note (refused when anything sensitive is left);
- `gripe --stage S --cause C --text T [--step W] [--fix F] [--cost TURNS]` keeps an agent's own scrubbed gripe
  about what got in its way (at most 3 per stage, 15 per run; the same one again is counted, signal
  `gripe.<stage>.<cause>`);
- `digest --stage S [--slice S<n>]` reads the stage agent's own host transcript for its current round and gives
  tool errors, repeated commands, files re-read, waits over 2 min and refused tools, with details for the
  agent, and returns the rules for keeping a gripe (`gripe_rules`, also with no transcript and for `media`,
  whose transcript is not read); only the counts are kept (also taken at a round's `completed`; signal
  `friction.<stage>.<count>` past a threshold);
- `report [--since D] [--min N] [--workflow W] [--signal S]` groups the signals and names the kit files and
  eval cases behind each, and gives the cost per workflow under `cost`;
- `plan` writes the day's plan skeleton for `/android-workflow-improve`; `guard [--kit DIR] [--app DIR]
  [--all]` fails on a kit change that names an app the workflow ran on, its ticket keys, or a secret.

### next

```text
next --target APP [--level express|standard] [--no-device] [--no-watch] [--dry-run] [--returned ROLE --note "…" [--file P]… [--tokens N] [--seconds S]] [--wait [--timeout S]]
```

- The one thing to do now, decided from the run's files (`decide.py`): an agent to spawn, a command to run, a
  `wait` with its `if_returned`, or a question for the developer.
- `--returned ROLE` (also on `review next` and `triage next`) logs that agent's `completed` exactly as `log`
  would and answers in the same call; it is refused, logging and answering nothing, when the stage is not one
  `next` handed out and still running, or when `log` refuses the agent's file.
- `--wait` (also `triage next`; `review next` reuses its `--wait`/`--timeout`) blocks while the answer is a
  base build still running or an emulator booting for this run, looking again every 5 s without recording, and
  answers once when it changes or after `--timeout` (default 540, at most 570 s); an agent at work, or a wait
  whose `command`/`also` must run first, comes back at once.
- A fix round lists the `checks` that fail (`gate:<failed tasks>`, `gate:secrets`, `gate:rules`, `review:<id>`,
  `device`, `render`); a check that also failed the round before adds `premise`, and the Implementer's `log …
  completed` is then refused until `implementation-notes.md` has `## Premise` with `Assumption:`, `Would refute
  it:` and `Result:`.
- `--dry-run` decides without recording or logging.

### accounts

```text
accounts init|check --target APP
```

- Test accounts, local to this machine: the kinds come from `device.accounts` in `.ai/android-workflow.json`
  (`{"types": {"free": "No subscription", "pro": "Paid"}, "default": "free", "required": true}`, any names),
  the values from `~/.config/android-workflow/<repo>/accounts.env` (mode 600; `device.accounts.file` moves it)
  as `AW_ACCOUNT_<KIND>_USER`/`_PASSWORD`, each the text or a 1Password `op://` reference read with `op read`
  at login.
- `init` adds an empty key pair per kind and never touches a value;
- `check` says which kinds are ready and how the app logs in, never a value. `start` names the kinds not ready
  yet.

### update-spec

```text
update-spec --target APP --surfaces ui --acceptance "a|b"
```

- Planner corrections; the route is recomputed. `--surfaces` takes names split by comma, pipe, semicolon or
  space, any case, and refuses a name outside `ui, navigation, permissions, lifecycle, runtime_di,
  room_migration, notifications, deeplink, workmanager, audio, analytics, domain` (`start --surfaces` and a
  ticket file too).
- Every surface but `domain` routes through the Device; when the route has no Device but the diff changes a
  resource, the manifest or a `@Composable` in a main or flavor source set, `next` adds it back
  (`ticket-spec.json` → `device_from_diff`, logged on T7), unless the developer passed `--no-device`.
- `--device-kind tablet|phone` records that a device AC needs a tablet screen (`ticket-spec.json` →
  `device_kind`; `phone` clears it): the run's device steps take a tablet AVD.
- `--perf-level 0|1|2|none --perf-reason "…"` sets the performance level the CLI computed (`ticket-spec.json` →
  `perf.override`; later refreshes keep it, a reason is required).
- `--reproduction "…"` saves the steps that show a bug and what happens (`ticket-spec.json` → `reproduction`; an empty
  one is refused). A bug without it waits: `next` asks for it, and goes on to the Planner once it is saved here or by
  `start --reproduction "…"`. Saving or editing the reproduction alone leaves the Planner step pending. If the spec
  cannot be read, `next` reports the error before advancing. Steps in the ticket's text count once saved in the spec.
- The answer carries `perf`: the level the new surfaces and AC settle, its reason and, at 1+, `read`.

### base

```text
base status|refresh --target APP [--reason "…"]
```

- Today's base commit (`daily_base.py`, `execution.daily_base`, default on; `ANDROID_WORKFLOW_DAILY_BASE=0`
  turns it off): `feature_workspace.py` starts every new branch of the day from one pinned commit of the base
  branch (`$ANDROID_WORKFLOW_STATE_HOME/base/<repo>/daily.json`), so the day's tickets share one base APK.
- The pin moves to the tip when a commit merged after it names the ticket, when `next` (once, after the
  Planner, before any code) finds a file `plan.md` names changed on the base branch since then
  (`RUN/base-check.json`, logged on T3), and on `refresh`: a fast-forward of a branch with no commit of its
  own, then the new base build.
- `status`: the pin and this run's check.

### skills

```text
skills --target APP [--add NAME] [--drop NAME]
```

- Writes `RUN/skills.json`: the Android skills each agent reads and why, picked from the ticket, the likely
  files, the code already changed and a failing gate.
- The app's own skills (`.ai/skills`, `.claude/skills`, `.agents/skills`) win over the kit's
  (`skills/android/`). `start`, `update-spec` and every Implementer `started` refresh it;
- `--add`/`--drop` are kept. The same pass settles the performance level (`perf_level.py`) in
  `ticket-spec.json` → `perf` (`level`, `reason`, `computed`, `override`, `drops`, `spent_seconds`): none
  without a `@Composable` change or a performance signal, 0 for a `@Composable` change with nothing
  frame-sensitive (generic UI, navigation or interaction stay here), 1 for a ticket that names jank, scrolling,
  slowness or frames, or a diff (its changed lines) or `plan.md` with a lazy list or grid, a pager,
  scroll/fling/nestedScroll, `animate*`/Animatable/transitions or image loading or decoding, 2 for a ticket
  whose own words (not the Planner's AC) ask for frame, startup or benchmark numbers or name Macrobenchmark,
  capped at 1 ("no preflight yet").
- `skills.json` → `perf` repeats the level and reason and, at 1+, `read`:
  `skills/android-workflow/performance.md`. A run whose spec has no `perf` keeps the old rule (a performance
  skill picked = level 1)

### emulator

```text
emulator --target APP [--wait|--stop|--status] [--avd NAME] [--headless]
```

- The run's device, leased for each device step and given back by the next `next` that needs no device (the
  next step asks for the same device first): a ready device nobody leases (an emulator already open, a phone),
  else one more emulator started for this run in the background, up to `device.max_emulators` (default: one per
  12 GB of memory, 2 to 4; the first free AVD in `device.avd` order, then phones before tablets; every emulator
  it starts runs `-read-only`: the AVD's disk, an account logged in before included, is read and a run's
  changes are dropped at exit, so a second copy of the same AVD can run beside it, which the emulator refuses
  while a copy runs writable); a leased emulator that died is replaced.
- `--wait` until it booted; `--stop` gives the device back and closes the emulators the workflow started that
  no lease holds and no other live run is waiting for.
- A device the developer opened is never closed, and no AVD is ever created. `device.dedicated` (default
  `true`; `false` or `ANDROID_WORKFLOW_DEDICATED_DEVICE=0` turns it off, and only then is an open emulator or a
  phone leased as above): only emulators the workflow started are leased, so the developer's own emulator and
  phone are never used; a workflow emulator another run gave back is still reused.

### render

```text
render probe|run|verdict|route|prefer|design --target APP [--module M] [--mode auto|device|render] [--skip "why"]
```

- JVM renders of Compose UI (Robolectric native graphics, nothing written to the repository): `probe` checks a
  module can render, `run` draws the changed composables (and the `interaction` steps, a frame per step; a
  state with `preview: <FQN>` draws an existing @Preview with the Android CLI's `preview render --daemon`
  instead, one frame per multipreview variant with its component tree and a `semantics` summary, a Hilt preview
  reported failed; a static `content` state, no `steps` or `qualifiers`, is drawn the same way as a generated
  @Preview added to the module's debug sources by an init script for that one call (`engine: layoutlib`),
  unless the state says `engine: robolectric` or the module's generated preview did not build (recorded as
  `render.modules.<m>.preview.ok: false`, Robolectric from then on); with `"before": true` the same previews
  are drawn on the base commit in the repository's shared base checkout, under its build lock and a build slot,
  and ingested as `media/before/render-<frame>.png`, a @Preview the change adds marked `new`; the spawn says
  `previews: true` when the CLI offers it), `verdict` records `aw-media`'s judgment, `route` says which AC go
  to a render, `prefer` sets how visible AC are proved, `design` reads the Figma frame or skips it with a
  reason.

### run

```text
run --target APP [--id ID --title T [--description-file FILE] [--type bug --reproduction R] [--level L] [--autonomy L] [--worktree] [--no-device] [--no-watch] [--no-commit|--no-push|--no-pr] [--host claude|codex]] [--detach | --serve] [--await [--seen QID] [--since N] [--limit S]] [--answer TEXT [--question QID]] [--tell TEXT] [--status] [--stop]
```

- The driver (`driver.py`): takes a ticket from the workspace to its PR's merge with no orchestrator session.
  With `--id` and no run yet it makes the workspace (`feature_workspace.py`, `--worktree`), runs Setup
  (blocking `aw-setup` entries headless), reads the ticket once with `orchestrator.step_model` into
  `RUN/ticket-source.md` (with `--description-file`, that text is the source and no tracker is read) and runs
  `start`.
- **A ticket given as text**: `run --description-file FILE` works on every host. `--id` is optional: a key the
  text starts with is its id, unless it reads as a version or an algorithm (`API-34`, `SHA-256`).
  Without a key the CLI assigns `LOCAL-<month, day, hour, minute>` immediately. `--no-id` forces a local id
  even when the text starts with a key. The text is kept whole in `.ai/workflow/pasted-<id>.md` of the main
  checkout, and a start that ends early answers with the `id` and `description_file` to run again with. In a
  GitHub Copilot chat the `llm` answer carries `id`, `title` and `description_file` for
  `start`. (`--description TEXT` still works; a shell changes `$` and backticks in it.)
- `--no-commit` stops before Delivery, `--no-push`/`--no-pr` reach `deliver` through the Delivery agent, and
  any of them means no watch. Then it loops on `next --conductor driver-<pid>` (the claim keeps a session's
  `next` out): commands and `also` run as processes, a `spawn` starts the `aw-*` agent headless (`claude -p
  --agent aw-X --model <tier> --permission-mode <orchestrator.permission_mode>`, resumed by its session id for
  a fix round), Codex agents use the model and reasoning effort from their role profile on every launch and
  resume; an agent's end is logged with `next --returned`, waits block in the process (`next --wait` for a
  build or a boot), team slices and Setup are logged with `log`.
- After the PR opens it runs the watch itself: `pr wait`, the PR Watcher's triage, the fix round, `deliver
  --keep-body`, the watcher's replies, `pr sync` (a conflict: the Implementer, the gate, `--continue`), `pr
  merge` and `pr finish --keep-session`; it ends on merged, closed, `needs_user` or the autopilot's `handoff`
  (a ready PR with `watch.auto_merge` off is announced once and stays watched). A failed cleanup is retried.
  Tracked local edits keep the worktree in place and the final status explains any pending cleanup. An unexpected error in the
  driver ends it `crashed` (the error and its line in `why`, the traceback in `driver.log`, its agents stopped
  and its claim released) so the session takes the run over with `next`; a zombie pid counts as no driver.
- When `pr feedback` validates changes, the driver starts the Implementer with those change IDs. Once the
  Implementer returns, `next` runs the checks for the changed source before delivery. When the same comments
  or checks come back after `MAX_SAME_RESUME` rounds, it asks the developer how to go on.
- A driver watching a PR reloads itself when the kit's code changes: same process id, session and claim, only
  between rounds with no question open, and only onto code that starts.
- Every step off the deterministic path (a refused `--returned`, a command that needed the model, a `next` with
  no handler, a stuck question, a crash) is appended to `RUN/driver/anomalies.jsonl` and counted in `--status`
  (`anomalies`); the e2e evals require none.
- An agent's completion commands (`then`, a `done` that only logs its stage) run without the model: a `log …
  completed` of its own stage becomes the `--returned`, any other `log` gets the agent's first line as its
  note.
- A question for the developer (`ask_user`, a Planner `NEEDS_INPUT`, an Implementer `NEEDS_DECISION`, skipping
  the device) goes to `RUN/driver/question.json` with a notification and waits for `--answer`; its `choices`
  (`label`, `answer`, `description`) are what the session offers in the host's question UI; in the watch the
  questions wait while `pr wait --stay` goes on.
- A step that needs judgment and no developer runs once on `orchestrator.step_model` (`AW_DRIVER=step`), and
  asks through the same file when it needs the developer; the same answer six times in a row with nothing
  running asks the developer too.
- Without `--serve`/`--detach` it starts the driver in its own process group when none runs and answers `event:
  started` once the run exists (a tracker it cannot read ends it there, `blocked`);
- `orchestrator.progress` says what else wakes the session: `milestones` (an agent's verdict, a default the CLI
  took, the PR, the merge) or `full` (every step of `driver.log`) answer `event: progress` with `lines`,
  `skipped` and the next `since`, from a cursor in `RUN/driver/await-cursor.json` so no line is relayed twice;
- `--since N` starts after line N instead; `--await` alone does that wait (`--limit` answers `timeout`),
  `--answer` answers and waits again, `--status` reads (both waits and `--status` also report the end of a run
  whose merged worktree is gone), `--stop` stops it and every agent it started.
- Before the PR opens, the driver belongs to the interactive agent session that started it (Claude Code or Codex, found among the
  command's parents; a headless `claude -p`/`codex exec` and `--detach` tie it to none): when that session
  closes, the driver stops its agents, gives the device back and ends `cancelled`, resumable with `CLI run
  --target T`. Once the PR opens, the driver keeps watching through merge or closure even if the
  session exits.
- `--tell TEXT` is a note from the developer (`RUN/driver/notes.jsonl`): a Planner, Tech Lead or Implementer at
  work is stopped and resumed with it; once the code is written it becomes one more Implementer round (logged
  as the Implementer's, then a new gate and review; after the PR, pushed with `deliver --keep-body`, together
  with any PR feedback still open, whose reviewers then get their replies); every
  later agent's prompt lists all notes as requirements.
- A restarted driver reads `RUN/driver/state.json`: an agent still alive is waited on, one that returned is
  logged, one that was cut off is resumed.
- One line per step in `RUN/driver/driver.log`, and the same events plus each agent's actions in the live feed
  `CLI watch` draws. `orchestrator.mode: llm` answers `status: llm`.
- **Who drives by default**: in a Claude Code or Codex chat, the driver. Anywhere else (Cursor, Gemini, GitHub
  Copilot, a chat or a terminal the CLI cannot name), and where the chat's `claude` or `codex` is not on PATH, `run`
  starts nothing and answers `status: llm`: the session runs the ticket with its own agents. When the CLI cannot name
  the chat, `note` says what a Copilot chat does first and `terminal` what a person at a terminal does.
- **A driver that was asked for** (`--host`, `--serve`, `orchestrator.mode: driver`, `orchestrator.host` or their
  environment variables) starts in any session, Copilot included. When its command is not on PATH, it is an error
  before anything starts. To run in the chat, prefix the command with `ANDROID_WORKFLOW_ORCHESTRATOR_MODE=llm` and
  omit `--serve`. `run` again on that run follows or resumes the same driver without the flag; from Cursor, Gemini or a
  session the CLI cannot name it also follows a driver another session started, while it is alive.

### watch

```text
watch [--target APP] [--id ID] [--once]
```

- Draws a driven run live in the terminal, for the developer and at no token cost: each stage as it starts and
  ends (with its time and verdict), what its agent does meanwhile (`runs …`, `edits …`, `reads …`, `searches
  …`, from the agent's own event stream: `claude -p --output-format stream-json --verbose`, `codex exec
  --json`), the questions and the end, with a spinner on the current step.
- It reads the run's feed in `~/.cache/android-workflow/live/<ticket>-<hash of the main checkout>.jsonl` (the
  `.json` beside it is the latest status; feeds older than 7 days are deleted when a run starts), which the
  driver and Setup write; with no `--id` it picks the newest live run under `--target`, else on the machine,
  and waits for one to start.
- `--once` (or no terminal) prints the history and returns. `bin/aw-statusline` prints the same status in one
  line for Claude Code's `statusLine` (`{"type": "command", "command": "python3 ~/.ai/bin/aw-statusline"}`):
  the run whose target or main checkout holds the session's folder.

### conductor

```text
conductor --target APP [--release | --handback ASK|SHOW|BLOCKED --why TEXT]
```

- Who drives the run (`conductor.py`): `claimed` with the driver's id and idle seconds, `expired` (no call from
  it in 3 h), or `free`.
- Every recorded `next` of a driver carries `--conductor ID`, which claims the run; while the claim is live, a
  recorded `next` from anyone else is refused before anything is logged (`--dry-run` still reads).
- The claim ends when `next` answers `done` or `watch`, or with `--release`. `--handback` is the driver
  stopping for the developer: one macOS notification, and `RUN/conductor-handback.json` makes the office and
  `autopilot status` show the run waiting until the driver's next recorded `next`.

### device replay

```text
device replay --target APP [--serial S] [--phase before|after] [--flow NAME]… [--fresh] [--all]
```

- Runs the Device agent's saved Maestro flows (`RUN/media/flows/`) by code, a failing flow once more on the new
  build after stopping the app and Maestro's driver when the failure may not be the flow's (a `device`,
  `timeout` or `app_crash` cause, or a `step`/`events` failure of an unchanged flow that passed before;
  otherwise the result says `retry_skipped`), never on the base build, where a flow that reaches for the new UI
  fails by design.
- Each failure gets a `cause` (`step`, `timeout`, `app_crash`, or `device` for Maestro's driver or adb); two
  `device` failures in a row stop the replay.
- A flow that failed and then passed with nothing changed (on the retry, or since the last replay of this
  build) is `flaky`, not failed; flaky in two replays (`RUN/flow-health.json`, per flow digest) it becomes
  `unstable` and is not run until it is edited.
- In a fix round (a new source after an `after` replay), the flows that failed last time and those whose ids or
  texts the change touched run first, and the first real failure stops the replay (the rest are `not_run`); the
  round that passes runs them all;
- `--all` never stops. A flow that passed on this very build (same source and APK, same flow and the `_helper`
  files it uses) and whose captures are still filed is not run again (`reused: true`);
- `--fresh` runs every flow; `--flow` runs only the named ones and every other flow keeps its last result.
  `after` (default) installs the current build and files each flow's captures under `media/after/`;
- `before` installs the cached base APK when there is one (`--install-base` requires it: the late `before`
  after the `after` round) and files them under `media/before/`; on the base build, a flow that fails at the
  new element still files what it captured before that step.
- `after` builds the APK first with no device held (`device build`, reused when the background build already
  made it for this source), then `adb install`s it while it holds the run's device.
- A perf flow's `<flow>-gfxinfo.txt` is filed too, with frames, janky % and p50/p90/p99 in the result. A flow
  names its own captures (`takeScreenshot: <name>`), that name is the evidence name;
- `_*.yaml` are helpers, a `<flow>.sh` runs instead of its yaml (`AW_SERIAL`, `AW_MAESTRO`, `AW_OUT`,
  `AW_FLOW`, `AW_PHASE`, and `AW_REPLAY_STATE`: a folder emptied at each replay where a script marks one-time
  setup, such as a feature flag, so later flows skip it).
- An event proof (analytics, audio, a log line) is comments in the flow's yaml (`# aw-events: <regex>`,
  optional `aw-events-tag`, `aw-events-count`, `aw-events-fields`): the CLI streams the filtered logcat during
  the batched call and gives each flow the matching lines of its own window in `<flow>-events.txt`; a count off
  fails it with cause `events`.
- A system proof (`# aw-probe: notification:<text> | alarm[:<text>] | job[:<text>] | db:<file>:<select …>`,
  optional `# aw-probe-wait: N`, `# aw-probe-run-jobs`) makes its flow run alone, and right after it passes on
  the `after` build `probe.py` reads it with adb (`dumpsys notification --noredact`, `dumpsys alarm`, `dumpsys
  jobscheduler`, the database copied with `run-as`): the result in `<flow>/probes.json` and `probes` in
  `replay.json`, a check that finds nothing fails the flow with cause `probe`.
- Before it runs, a flow (or `_helper`) that launches the app and taps its way to a screen whose feature map
  row has a deep link in the app's own scheme is rewritten to `launchApp`, a wait on the first screen,
  `openLink` and a wait on the screen (`deep_links` in the result, a `# aw-deep-link` line in the flow); an
  `http(s)` link or one with a `{placeholder}` is only reported (`rewritten: false`), and a flow with `#
  aw-taps: <why>` keeps its taps.
- Writes `replay.json` / `replay-before.json` with the time per flow, `build_seconds`, `install_seconds`,
  `flows_seconds` and `over_budget`, measured on the flows alone, plus `host_slept_seconds` when the Mac slept
  during the replay (the wall clock ran 60 s or more past the monotonic one, which stops while the lid is
  closed) (`device.after_budget_seconds`, default 300; `device.flow_timeout_seconds`, default 180).
- Before a flow takes device time it is refused (`cause: flow`, `attempts: 0`) when a `runFlow` file it names
  is not in `flows/`, or when it declares a capture name an earlier flow (by name order) also declares.
- A flow that exits 0 and files nothing it declares says what it declares and what it wrote.
  `duplicate_captures` lists stills of the new build with different names and the same bytes; a Device PASS is
  then refused unless the report has `Same capture on purpose: <names> — <why>` (or the AC goes under Not
  verified)
- `device.shard` (default `true`): `device replay`: with `device.shard_min_flows` (default `6`) or more flows
  in its single Maestro call, half of them run at the same time on a twin, a free workflow emulator of the
  run's AVD (same screen), leased to the replay alone and given back after, with the same APK and demo look;
  none free and room under `device.max_emulators`: the replay starts one in the background as it begins (it
  boots during the build) and never waits for it. `batch.shard` in `replay.json` says which flows ran there.
  Never in a fix round or on a performance ticket
- `device.perf_runs` (default `5`): `device replay` at performance level 1+: measured runs of each flow after
  its evidence run (which warms the app up), never recorded, each traced, with `gfxinfo framestats` and
  `meminfo` read after it; `perf` in each flow holds the median, min and max of recompositions, recompose/apply
  ms, screen open ms (activityStart to first frame of each screen the flow opened, past the first), frames
  (count, janky, p50/p90/p99, UI and RenderThread ms) and memory PSS; the replay also takes `cold_start` (`am
  start -W -S` of the launcher activity, same runs), and `perf_vs_before` compares the medians with the base
  build. `0` keeps only the evidence run

### device scaffold, build, install, release, again

```text
device scaffold|build|install|release|again --target APP [--serial S] [--detach]
```

- `again`: the developer's `again` on a partial device check, recorded against the current `device-report.md`;
- `next` then spawns the Device (`after`) on the report's Not verified and Anomalies items, and a new partial
  report asks again. `scaffold`: flow templates in `RUN/media/flows/` from the plan's navigation recipe
  (`_nav.yaml` with the steps as TODOs, or from the feature map's deep link when the recipe's surface has one
  in the app's own scheme, one flow per evidence name, a network `.sh` for error/retry names, a `dumpsys
  gfxinfo` `.sh` at performance level 1+, the `# aw-events` lines in the flow for an `audio`/`analytics`
  ticket, and `# aw-account` for a flow that needs a test account kind), never overwriting a flow, plus
  `known_flows` that earlier tickets of the repository proved.
- `build`: the current APK in a build slot with no device held, kept in `RUN/after-build.json` per source
  fingerprint (`next` starts it in the background with the gate). `--detach` runs it in a process of its own and
  answers at once.
  When a build of this repository was seen writing files git tracks (a version number, a build stamp), it runs in the
  repository's base checkout from a copy of the ticket's files, so it ends neither the gate nor the review and
  leaves nothing to commit; its `note` names the files. The first time, with no base build to learn from, `next`
  asks for the gate and the review once more.
- In a GitHub Copilot chat a `build`, `install`, `replay`, `login` or `scenario` that takes more than about 90
  seconds answers `running` and goes on by itself; the same command again follows it and answers its result.
  If the source, a replay's flows or helpers, or a scenario's patch changed since the job started, the
  repeated command runs again for the current inputs. Changes during a job trigger one automatic retry.
  If inputs change during that retry too, it exits with `stale_inputs` and lists the affected inputs.
- `install`: that APK `adb install`ed inside the device's lease, with its sha256 (Setup's Gradle install task
  only when there is no `build` command or it wrote no APK).
- `release`: give back this run's device lease (a command still on the device keeps it until it exits). A
  passing `after` replay keeps the run's flows in the repository's library under `<ticket>@<worktree>`.
- A Device `log … completed` with PASS is refused unless `replay.json` shows a flow passed for the current
  source, or the report has `Maestro: unavailable — <why>`; a PASS with an `# Anomalies` entry (or `PARTIAL`)
  is partial.

### device probe

```text
device probe --target APP [--serial S] --check CHECK… [--run-jobs] [--wait SECONDS] [--phase before|after]
```

- What the app left in the system, read with adb on the device with no screen involved (`probe.py`):
  `notification:<text>` (a notification of the app that shows the text), `alarm[:<text>]`, `job[:<text>]`
  (WorkManager included) and `db:<file>:<select …>` (a read on the app's database, copied with `run-as` from a
  debuggable build).
- `--run-jobs` forces the app's scheduled jobs to run first (`cmd jobscheduler run -f`);
- `--wait` polls until every check passes. One line per check, pass or fail; with a run it appends the result
  to `RUN/media/<phase>/probes.json`.
- Exit 1 when a check fails.

### device login

```text
device login --target APP --serial S [--account KIND] [--force]
```

- A test account (`device.accounts`; default: its `default`) logged in on the leased device: the app's
  `.ai/flows/_login.yaml` (`_login-<kind>.yaml` when one kind differs) with
  `MAESTRO_AW_USER`/`MAESTRO_AW_PASSWORD` in Maestro's environment, never its arguments, or
  `device.login.command` with `AW_USER`/`AW_PASSWORD`/`AW_ACCOUNT`/`ANDROID_SERIAL`/`AW_PACKAGE`.
- Skipped (`kept`) while this install has that account since the device booted. Its output is kept with the
  values masked, its folder deleted, nothing recorded.
- `device replay` does the same before each flow with `# aw-account: <kind>` (`none`: logged out; the default
  for every flow when `device.accounts.required`), one batch per account; a flow that also `clearState`s is
  refused.
- A missing value or login flow fails only that account's flows, `cause: account`, with the file and key to
  fill in.

### device scenario

```text
device scenario --target APP --name N --patch FILE | --revert
device replay … --scenario N --flow F
```

- Forced scenarios (`scenario.py`): a state no test account, data or debug menu reaches. `scenario` applies the
  Device's patch (`RUN/scenarios/<name>.patch`: never a test file, nothing that looks like a credential) to the
  checkout, builds the APK into `RUN/scenarios/<name>.apk` and reverts the patch in the same call, checking the
  checkout is byte for byte as before (`RUN/scenarios.json` keeps the APK per source fingerprint).
  When a build of this repository was seen writing files git tracks, all of it happens in the base checkout and
  the ticket's checkout is not touched.
- With no arguments it lists them. A patch left applied (`RUN/scenario-applied.json`, a call that died midway)
  makes `next`, `triage next`, `gate`, `delta`, `device build` (and the install or replay that needs it), `finish`,
  `deliver` and `pr sync` refuse until `--revert`, for every ticket of that checkout. The checkout keeps its own marker even if
  the ticket's marker is deleted or the patch's context changes.
- `replay --scenario` installs that APK and runs only the named flows, into `RUN/replay-scenario-<name>.json`.

### emulator --wait-free

```text
emulator … --wait-free [--for perf|tablet] [--min-api N]
```

- Blocks until this run has a booted device of its own (another run finishes and gives one back, or one more
  emulator boots). In a GitHub Copilot chat, without `--timeout`, it answers `waiting` after 90 seconds: run it again.
  For a late before capture, the workflow supplies the remaining device wait budget, capped at 90 seconds per call.
- `--for tablet` (or the Planner's `update-spec --device-kind tablet`, or `device_kind: "tablet"` in
  review-spec.json) takes a tablet screen (smallest width >= 600 dp): a free tablet, else a tablet AVD starts
  (an idle phone of a full pool is closed to make room), else it waits for the run holding one; with no tablet
  AVD, `fit.create_avd` describes one and `next` asks first.
- A performance ticket (or `--for perf`; `--min-api N`, kept in `RUN/device-need.json`) takes a device that
  renders on the GPU with that API first, else starts an AVD whose config.ini fits, else takes the closest free
  one and `fit.create_avd` says which AVD to create (system image, flags, commands): the CLI never creates it,
  `next` asks the developer (default no)

### gradle

```text
gradle --target APP -- TASK… [--tests PATTERN]
```

- Local Gradle tasks of the change (`host_bridge.py`), in the machine's build queue and the checkout's build lock: tasks by name, a test filter and output flags only; a task that publishes, installs or needs a device, an init script, a project folder or a `-P` property is refused.
- Answers `passed`/`failed`, the `log` and the last 80 lines.
- For an agent in the Codex sandbox, which cannot write `~/.gradle`. There, this command and `delta`, `perf`, `render probe|run|verdict`, `emulator`, `evidence`, `base`, `retro digest|gripe` and the `device` commands run on the host, by the process that started the agent.

### perf report

```text
perf report --target APP
```

- Performance level 0+: `RUN/perf-report.md`, opened by `Performance level N: <reason>` (alone when the level
  dropped and nothing was measured), then a `### Performance` table (flow, metric, base, this change, change %)
  from `perf_vs_before` (medians; a base flow that did not pass, or that ran on another serial than the new
  build, gives no Base: its rows say `no valid base: …` and never count as a regression), the cold start and
  the Compose stability changes, with each regression past its limit marked.
- A regression needs the median worse by both the percent and the absolute amount of `device.perf_thresholds`
  (defaults in `perf.THRESHOLDS`, e.g. recompositions +20% and +5, frame p90 +25% and +4 ms, cold start +15%
  and +50 ms, memory +15% and +8 MB) and the change's best run worse than the base's worst.
- A regression turns a device PASS into PARTIAL (the developer decides; never a block); at level 0 (one traced
  run per flow, no medians) it is only a warning in the table.
- `status`: `regressions`, `ok` (base and change compared, nothing past the limits, no stability loss: the
  proof that ticks a PR-template checklist row about recompositions), `partial` (shown, row left unticked) or
  `none`.
- `deliver` puts the table in the PR as `### Performance`.

### perf stability

```text
perf stability --target APP
```

- Performance level 0+, i.e. any `@Composable` change (`perf.py`): compiles the changed modules with the
  Compose compiler reports on (init script `compose-reports.gradle`, no project file touched), on the change
  and on the base commit (shared base checkout, base lock and a build slot), and writes
  `RUN/compose-stability.json`: classes that became unstable, composables that stopped being skippable or
  restartable, parameters that became unstable (each with `location` when its declaration is in a changed
  file), module metric changes and `strong_skipping`.
- A change with no performance level: `skipped` at once; a PR review has no level of its own, so its diff
  decides (a changed Kotlin file with `@Composable` code).
- The Reviewer runs it.

### deliver

```text
deliver --target APP [--subject "ID: title"] [--no-commit|--no-push|--no-pr] [--keep-body] [--from-artifacts]
```

- `--from-artifacts` fills supported PR templates from the finished run; `needs_agent` leaves publishing to
  Delivery when the description needs interpretation. Commits app source only, pushes, opens the PR (as a draft
  after `finish --draft`) and uploads the device captures into its Before/After table with `gh --attach` (gh
  2.99+; `"upload_media": false` in `.ai/android-workflow.json` leaves them to drag).
- `--keep-body`: a PR feedback round leaves the open PR's description as it is, except that a capture new or
  changed since its last upload (`RUN/media-uploads.json`, by content hash) still goes up and the screenshot
  table is rebuilt with only the current captures (`pr.media_replaced` names the old ones taken out; a row a
  person filled stays). `description.check` then asks for the PR Watcher's mode `describe`; on GitHub, every reviewer who commented or requested changes and has not approved is
  asked to review again (`pr.rerequested`).
- With `tickets.links` (a URL per tracker with `{key}`) the bare ticket key in the body becomes a link.

### pr

```text
pr status|wait|reply|rerequest|ci|sync|merge|release --target APP [--pr N] [--stay]
```

- `status` and `wait` answer `sync` for a conflict before any open comment, or `respond` with
  `conflict: true` while the checkout has uncommitted work.
- `sync --continue` answers `gate_red`, with nothing pushed, until the gate passed on the resolved code.
- PR Watcher. With the autopilot following PRs (`autopilot.follow: supervisor`), `wait` reads once and answers
  `handoff` when there is nothing to do;
- `release` hands the PR to the supervisor (a tab the autopilot or a listener launched closes, a session
  started by hand stays open);
- `--stay` keeps the old polling while a question waits in the session. `status` reads the PR once (comments,
  threads, reviews, checks with `isRequired`, reviewers, mergeability) and returns one `action`: `respond`,
  `sync`, `merge`, `wait`, `needs_user`, `merged`, `closed`; the comments themselves go to `RUN/pr-inbox.json`,
  with `ai: true` when an AI wrote them (a bot, or a signature line such as `🤖 Generated with …` on a person's
  comment): those never become a question to the developer.
- A comment already asked about waits outside the inbox and holds the merge. `respond` also returns
  `spawn_with`, the author's go-ahead for the watcher's prompt.
- `wait` polls until there is something to do (`--timeout`, default 540 s). `reply --item ID --body "…"`
  answers a thread (or quotes a top-level comment), `--skip "why"` marks it handled; threads are never
  resolved.
- `ci --check NAME --as ours|unrelated|rerun` records a failing check's verdict (`rerun`: GitHub Actions,
  once). `sync [--continue]` merges the PR branch and then the base in and pushes, never rebasing or
  force-pushing.
- `merge` merges only when a fresh read is ready, at the checked head, never with `--admin`. GitHub only, on
  github.com or a company's own GitHub host (found by the `gh` login or the host's API, never by its name); with
  several `gh` accounts the one that sees the repository is used.

### review

```text
review start|next|ci|draft|edit|post|answer|device|wait|release|status --target APP|WT
```

- Android Review (`review.py`): `next --drive` runs the mechanical answers itself (draft, a post
  `review.post_mode` lets out by itself, the device given back on `done`) and lists them in `drove`;
- `wait`/`release` hand a reviewed PR to the autopilot like `pr wait`/`pr release`;
- `start --pr N` checks the open PR out in a worktree at its head (`wt-review-PR-<n>`) and writes
  `RUN/pr-context.json` (PR text, files, checks, earlier threads, the template's checklist, the UI-change rule)
  plus the PR's media in `RUN/media/pr/` (attachments of the repository's own GitHub host only, the token never sent elsewhere);
- `start` answers `untrusted` and checks nothing out when the PR comes from a fork or adds or changes a symbolic
  link (never for your own PR); `--allow-untrusted` goes on after the developer's OK, for that head only;
- `start` again on the same head goes on with the review. In a GitHub Copilot chat it hands out again what a
  closed chat was working on (`handed_out_again`); `--take-over` also what another chat may still be working on,
  once the developer says it is stopped;
- on new commits `start` writes `RUN/review-delta.diff`: what the author changed since the reviewed head, without
  what a merge or a rebase brought from the base;
- when only known build files have unstaged changes, `start` saves them to a fresh patch before moving to a
  new head and returns its path as `build_writes_patch`. It stops if there are staged changes or the backup fails;
- `next` returns the one thing to do; `ci [--wait]` trusts CI when every required check passed on the head;
- `draft` writes `RUN/review-draft.md` with the verdict by code and at most `review.max_inline_comments` (10,
  max 15) inline comments;
- `draft` lists the device and render captures that prove a problem (`E1`…); `post` uploads them in one PR
  comment and shows them under the inline comment they prove, or in the body (`review.attach_evidence`); a failed
  upload posts the review without them (`evidence_failed`);
- `edit` drops/rewrites comments (a capture with `--drop E1`) or changes the event (`--by agent`: the orchestrator's own correction, which
  keeps the posting rules of an unedited draft and never changes the event);
- `next` returns `post` per `review.post_mode` (`default`: an APPROVE/COMMENT draft with nothing unchecked,
  where an `evidence: device` AC counts as checked only with its device PASS, a render, media or a carried
  proof when the device ran PARTIAL or BLOCKED, whatever the Reviewer wrote, and a `follow_up` AC never asks
  for the device; `full`: any draft, a possible security finding included, but one the developer edited after
  `next` asked about it (an edit with no question open is the agent's, and cannot change the event); `manual`:
  never);
- `post --draft-id ID` sends one review pinned to the reviewed commit and refuses a changed draft or a moved
  head;
- `wait` returns on new commits (a delta round) or replies to our threads, and the run calls it again until the
  PR is merged or closed (`next` answers `done` after the post with that loop in `then`);
- `replies`/`reply` draft and post the answers after the OK (`review.post_mode: full`: `replies` returns `auto:
  true` and they post without it). Threads we opened are resolved with the same OK (addressed in a delta round,
  or settled in a reply; `--keep-open T1|R1` leaves one open).
- `status --pr N` (main checkout, read-only, no worktree) answers "were my comments addressed?": each thread we
  opened as `addressed`, `open`, `resolved` or `resolved_without_change_or_reply`, plus the commits since our
  last reviewed head.
- Never merges.

### review inbox and launch

```text
review inbox [--wait] | launch --pr N --target APP
```

- Android Review inbox (`review_inbox.py`): `inbox` lists the open PRs of this repository that request your
  review (directly; teams and assignments per `review.inbox`), skips drafts, forks, bots and untrusted authors
  (reported once), and returns which to `launch` (new, or with new commits or a new request since our latest
  review, read from GitHub, with no live session; never while our latest review approves it, reported once; at
  most `review.inbox.max_parallel` reviewing at once).
- `--wait` polls like `pr wait` until there is one. `launch` writes `_cache/review-launch/PR-<n>.sh` (records
  its PID, then `exec`s `claude -n "review PR-<n>" "/android-review <n>"`) and opens it in a new terminal tab;
  a PR whose session is alive is never launched twice.
- `--agent claude|codex` picks the tab's agent; without it: ANDROID_WORKFLOW_HOST (set in every launched tab),
  else `review.inbox.agent`, else the agent running the command (Claude Code or Codex), else `claude`.
- Each tab exports ANDROID_WORKFLOW_HOST and unsets the launching session's own variables (`CLAUDECODE`,
  `CLAUDE_CODE_SESSION_*`, `CODEX_*` but `CODEX_HOME`)

### review follow and finish

```text
review follow --pr N --target APP [--follow run|start|stop|status]
review finish --pr N --target APP --approved
```

- Follower of a PR we reviewed (`review_follow.py`, no model): `review post` starts it detached, one per PR
  (state and log in `_cache/review-follow/`).
- Every 60 s it reads the PR: after a COMMENT or REQUEST_CHANGES, new commits on a head nobody reviewed while
  no session polled `review wait` in the last 5 min start a new round (`review launch`), stopping first the
  idle Codex session launched for that PR when the developer never wrote in it; after an APPROVE (2 min grace)
  it runs `review finish --approved`, which removes the review worktree (its run archived) and closes the
  launched session; a merged or closed PR gets the usual `finish`.
- It stops after `watch.max_hours`. The inbox and the autopilot also find PRs we already reviewed
  (`reviewed-by:@me`) and replace a live session of an earlier round that stopped polling.

### autopilot

```text
autopilot start|status|pause|resume|stop --target APP [--agent claude|codex] [--dry-run]
```

- Autopilot (`autopilot.py`, skill `/android-autopilot`): `start` checks the agent CLI, its skills
  (`android-workflow`, `android-review`, `next-work` under `~/.claude/skills` or `$CODEX_HOME/skills`), `gh`
  and the tab settings, then runs `autopilot run` in the background (its own session, `caffeinate -i` with
  `autopilot.keep_awake`) and returns.
- The agent is `--agent`, else `autopilot.agent`, else the agent running `start`; it is recorded in
  `_cache/autopilot.json` and every tab and headless `next-work` runs it.
- A second `start` while one runs answers `running` (and names its agent). Every `autopilot.poll_seconds` the
  supervisor: opens a watch tab (`pr launch`) for each of your open PRs with no live watch
  (`autopilot.watch_all_prs`; a dead watch is reopened at most every 30 min; the PR a ticket session opened is
  left to it); launches reviews like `review inbox` with `autopilot.max_reviews` as the limit; and while fewer
  than `autopilot.max_in_progress` tickets are in progress (`work status`) runs `/next-work --auto --json
  --running …` headless (`claude -p … --permission-mode dontAsk` with read-only tools plus
  `autopilot.next_work_allowed_tools`, or `codex exec -o …`; the MCP servers in `autopilot.next_work_mcp` (or
  the `ANDROID_WORKFLOW_NEXT_WORK_MCP` JSON a launcher sets) go with it, as `--mcp-config` for Claude Code and
  `-c mcp_servers.…` for Codex, besides the agent's own), keeps the answer in `_cache/next-work.json` for
  `autopilot.next_work_minutes`, and `work launch`es its `batch: now` tickets that are `assigned` to you and
  have no run, branch or earlier launch, plus those it launched whose session ended with no PR (`work status` →
  `retry`), up to `autopilot.max_launches_per_ticket`.
- A suggested ticket it does not start is logged with the reason and listed in `status`
  (`next_work.not_started`). One source failing (GitHub offline) never stops the others.
- Brakes: `autopilot.max_new_per_day`; three failed ticket launches in a row (tab not opened, or the session
  gone within 10 min with no run) pause tickets until `resume`.
- `pause` stops new launches, `resume` lifts both, `stop` ends the supervisor; none closes a tab. `status`
  reads only files: tickets in progress, what waits for you (`alerts.needs_you`), reviews, watch tabs, the
  next-work answer, the last pass's errors; the log is `_cache/autopilot.log`.
- `autopilot.follow` (default `tabs`): `tabs`: every PR is watched in its own agent session until merged or
  closed, and the supervisor only opens sessions (a watch session that died is opened again); `supervisor`
  (opt-in): the supervisor follows every open PR (ours, and the ones we reviewed) itself, one read per pass
  (`follow.py`): it merges a ready PR (`watch.auto_merge`), syncs one that is only behind and finishes a merged
  or closed one by code, and opens a tab only for replies, new commits, review comments, failing checks or a
  conflict (at most 3 per pass)

### work

```text
work launch --ticket ID --title "…" [--agent claude|codex] [--dry-run] | work status --target APP
```

- Autopilot tickets (`work_inbox.py`): `launch` opens `/android-workflow <ID> "<title>" --worktree` in a new
  tab of the main checkout with the `review launch` launcher (`_cache/work-launch/WORK-<ID>.pid`), and refuses
  a ticket with a live session, a run in any checkout, a local branch named after it or an earlier launch
  (`_cache/work-inbox.json`).
- `status`: the runs of every checkout, the tickets in progress (launched session alive, no PR in
  `pr-watch.json` yet), `retry` (launched, session gone, no PR of yours names the ticket: may start again; null
  with `retry_error` when GitHub does not answer) and `not_retried` (why the others may not)

### review measure and stats

```text
review measure --pr N [--mode pr|workflow] | stats [--repo owner/name] [--mode M] [--since-days N] --target APP
```

- Review precision (`precision.py`): `measure` matches the human inline comments of a merged or closed PR to
  our findings of earlier rounds (path, line ±3): `caught`, `caught_other_head`, `missed`, apart
  `unreviewed_head` and `before_review`; idempotent by comment URL.
- It runs by itself in `review finish`, at the end of `review wait` and in `pr finish`. `stats` sums per
  repository and mode: findings by severity, dismiss rate, event overrides, caught vs missed with the recall,
  tokens per run.
- Store: `~/.cache/android-workflow/review-precision/` (URL and verdict only)

### pr inbox and launch

```text
pr inbox [--once|--wait] | pr launch --pr N --target APP
```

- PR Watcher inbox (`pr_inbox.py`): `inbox` lists your own open PRs in this repository (forks reported once;
  drafts per `watch.inbox.drafts`) and returns which to `launch`: `--once` (the listener's first pass) every PR
  with no live watch, later passes only PRs never launched.
- A PR whose checkout has a live `WATCH-<n>` session or run files touched in the last 15 min is already
  watched. `launch --pr N` from the main checkout finds the branch's checkout (main, a worktree, or a new
  `wt-<branch>` worktree from `origin/<branch>`, bootstrapped), picks the ticket (that checkout's run, else the
  key in the branch or title, else `PR-<n>`) and opens `/android-workflow <ID> ["<title>"] --watch --pr N` in a
  new tab.
- From the run's own checkout, `launch` (with or without `--pr` of its own PR) hands that session's watch to a
  tab: only a live `WATCH-<n>` session refuses it, never the run's recent writes, and a refusal answers `then`
  with the `pr wait` that keeps the watch in the session.

### dashboard

```text
dashboard [--since DAYS] [--workflow development|review|triage] [--app APP] [--format html|md|json] [--codex-usd-per-credit N] [--out PATH] [--no-open] [--share] [--store DIR] [--live]
```

- What the workflows did over a period (`dashboard.py`), from the retro records (`--since 30` by default, `0`
  for every record kept): runs and outcomes per workflow with a success rate (merged, posted or completed over
  the runs that ended), US$ total, median and mean, US$ per outcome (runs, median, mean, p90: a run stopped
  before its PR costs a fraction of a merged one) and per workflow the median of its finished runs (merged,
  posted or completed), cost coverage, cost per stage, orchestrator vs agents and per model, the 5 most
  expensive runs, tokens by kind, end-to-end time with the host's sleep removed, median and p90 per stage, fix
  rounds, questions to the developer, drafts, the device pass rate and a weekly trend.
- Weeks start on the local Monday; a record without `captured_at` counts from `started_at`. Ticket names come
  from the office index (each run's retro key recomputed from its app's remote and ticket folder);
- `--share` leaves them out and writes hashes and counts only. Writes `dashboard.<format>` (or
  `dashboard-share.<format>`) under the state folder's `dashboard/` or at `--out`; HTML is one self-contained
  file with inline SVG and opens in the browser unless `--no-open`.
- With `--live`, the CLI creates a local `index.html` and opens it unless `--no-open`. Each workflow capture
  updates the report file beside it. Open or reload the HTML to load that report with a loading indicator.
  The CLI exits after opening the file. The standard HTML, Markdown and JSON exports are snapshots.
- Shows estimated cost by provider, ticket and stage, pricing coverage (priced measurements over all measurements),
  published reviews, and the median, p90 and sample size of finished runs with a full price estimate. Ticket
  totals sum measured runs in the selected period. The run table keeps each launch and its measurement time.
- The attempt table shows per-launch models, requests, input with and without cache, output and the local
  commit. Uncached input includes the tokens written to the cache.
- Captured drafts and unfinished runs contribute to spend. Observed US$ per published review divides all priced
  review spend by the number published and is shown when every measurement has a price.
- Earlier runs without stage data appear as Unattributed. Weekly usage and the run table use the same totals.
  Claude uses API list prices.
- Codex shows Standard credits and an Enterprise Standard USD benchmark. Supply `--codex-usd-per-credit N` to
  use your credit price for the Codex USD estimate instead.
- Nothing leaves the machine.

### office

```text
office [--target APP] [--no-open] [--prune [--days N]]
```

- Opens the one pixel-art office for every app and run (`hub.py`, in `~/.local/state/android-workflow/office/`
  or `$ANDROID_WORKFLOW_OFFICE_HOME`): a Project and a Workflow selector switch it in place.
- `--target` publishes that app's runs and opens it at its current run;
- `start`, `status` and `office` print `office_url`, the `file://` link (Cmd+click) that opens it at the app's
  current run, `office_message` (the `🏢 **Office:** <link>` line the host pastes as is) and, on stderr after
  the JSON, a banner with the same link; the app's `.ai/workflow/office.html` only points there.
- Every command keeps it current, and while a run is live a watcher (`live.py`) rewrites that run's
  `runs/<app>/<ticket>.js` between commands, so clocks, edited files and activity update in place.
- `--prune` drops runs whose app or run folder is gone (a removed worktree);
- `--days N` also past runs idle that long; `clean` drops an app's runs.

## Quality gate details

- **Format first.** A formatter that can fix (`format_apply`) runs before its check, scoped to the
  touched modules; files it rewrites outside the change are restored. `quality_gates.auto_format:
  false` opts out.
- **One build.** The remaining Gradle tasks run as one `--continue` build; each still gets its own
  `outcome` (`passed`, `waived`, `failed`, `not_run`, `unverified`) in `gate-report.json`, and the
  full output goes to `RUN/gate-run<N>-attempt<M>-<unit>.log`.
- **Lint scope.** Findings only in files the change does not touch are `waived` and disclosed in
  the PR, and so are Android lint findings on lines of a touched file that the change did not write
  (`lint_scope: "changed_lines"`, the default; the base is the merge-base with the default branch
  once it was merged in). A finding with no line (such as a manifest-wide check) is waived only when the change
  only added lines to that file, or only appended attributes to an existing tag. `"changed_files"` fails every finding in a touched file; `"all"` disables
  the waiver. A step left `not_run` behind a waived task runs again alone, without that task.
  `unverified` lint fails.
- **Shared build cache.** Every Gradle run the CLI starts in a worktree (gate, base build, device
  build, install) gets `--init-script ~/.cache/android-workflow/shared-build-cache.gradle`: a
  checkout-local build cache (`buildCache.local.directory` under `rootDir`) is pointed at the same
  folder in the main checkout (`gradle_cache.py`). `ANDROID_WORKFLOW_SHARED_BUILD_CACHE=0` turns it off.
- **Consumers.** Modules that reference a changed public declaration get compile and unit tests
  (up to `quality_gates.max_consumer_modules`, default 12).
- **Feature docs.** With `feature_docs.glob` recorded, a change under a doc's `covers:` path fails
  unless that doc changed too.
- **Toolkit integrity.** If the toolkit changes after `start`, the gate notes it (`toolkit_changed`)
  and the run goes on.

Defaults live in `DEFAULT_CONFIG` (`android_workflow/cli.py`); per-project overrides in `TARGET/.ai/android-workflow.json`.

### Autonomy

How much `next` decides alone lives in `autonomy`: a `level` preset and, next to it, any key that wins
over the preset. The developer's own `~/.config/android-workflow/config.json` (`$ANDROID_WORKFLOW_CONFIG`)
sets their default for every app, a project's `.ai/android-workflow.json` wins over it, and
`start --autonomy` wins for one run. `CLI autonomy --target APP` prints the result.

```json
{"autonomy": {"level": "autonomous", "open_pr": "ask", "critical_words": ["checkout", "refund"]}}
```

| Key | careful | balanced (default) | autonomous | What it decides |
|---|---|---|---|---|
| `questions` | ask | ask | default | A Planner question that names its default (`(default: Star)`): ask, or take it; the PR lists what was assumed. With `default`, `update-spec --question` refuses a question that names none, so an autonomous run never stops on one |
| `partial_device` | ask | auto | auto | A PARTIAL device check: ask, or decide by code (every AC proved: PR ready with what the device did not verify; an AC nothing proved: draft) |
| `critical` | ask | ask | draft | The same on a critical change (risk high, payments, sign-in, `critical_words`): ask, or a draft PR naming what is open |
| `infra` | ask | ask | draft | The gate cannot run (Gradle failed twice, disk full) or no device boots: ask, or a draft PR saying so |
| `device_wait` | ask | ask | auto | No device after `device.wait_max_seconds`: ask, or move the visible AC to JVM renders when a probe allows, else a draft PR |
| `open_pr` | ask | auto | auto | Open the PR when the run passes, or wait for `CLI approve --target APP deliver` |
| `merge` | ask | auto | auto | The PR Watcher merges an approved, green PR, or tells the developer; `watch.auto_merge`, when set, wins |

No level changes these: credentials never leave the machine, nothing is force-pushed, hooks are never
skipped, a PR round pushes nothing the developer did not see, a phone's USB-debugging prompt and a
question with no default still go to the developer, and an android-review keeps its own posting rules.

Every key of `.ai/android-workflow.json` (all may be left out; Setup writes the first group for the project):

| Key | Default | Used by |
|---|---|---|
| `tools.gradle` / `tools.adb` | `./gradlew` / `adb` | every Gradle and adb call |
| `commands.build`, `commands.unit_tests`, `commands.android_lint`, `commands.install` | `./gradlew assembleDebug`, `testDebugUnitTest`, `lintDebug`, `installDebug` | `gate`, `prebuild`, `device build`: Setup replaces them with the project's flavored tasks |
| `commands.ktlint`, `commands.format_check`, `commands.format_apply`, `commands.detekt` | none | `gate`: the formatter and linters the repository uses (`format_apply` runs first, scoped to the touched modules) |
| `module_commands.compile` / `.unit_tests` / `.android_lint` | `./gradlew {module}:compileDebugKotlin`, `:testDebugUnitTest`, `:lintDebug` | `gate`: per Android module |
| `jvm_modules`, `jvm_module_commands.compile` / `.unit_tests` / `.android_lint` | none; `./gradlew {module}:compileKotlin`, `:test`, none | `gate`: the pure JVM modules and their tasks |
| (detected) `com.android.test` modules | `compileNonMinifiedReleaseKotlin` with the baseline-profile plugin, else `compileDebugKotlin`; no unit tests or lint | `gate`, `perf stability` (dropped there: no app composables) |
| `device.app_module`, `device.application_id`, `device.launch_activity` | none (Setup detects them) | `device install`, `device replay`, `device scaffold` |
| `device.boot_stall_seconds` | `360` | `emulator`: an emulator that has not booted by then is replaced |
| `quality_gates.batch_gradle` | `true` | `gate`: the Gradle tasks run as one `--continue` build |
| `quality_gates.max_consumer_modules` | `12` | `gate`: consumer modules compiled and tested |
| `execution.command_timeout_seconds` | `900` | every command the CLI runs |
| `execution.daily_base` | `true` | new branches start from today's pinned base commit (`base`); `false`: from the base branch's tip |
| `perf.budget_minutes` | `[10, 10, 60]` (levels 0, 1, 2; `0` = no limit) | `device replay`: device minutes spent measuring (repeated runs and cold starts, both phases together, `ticket-spec.json` → `perf.spent_seconds`); once spent, measuring stops and the level drops by one with the reason for the PR. A run with no application id drops too. Never asks, never blocks |
| `tickets.linear_prefixes` | `[]` (every key goes to Jira) | `start`, `review start`, `triage start`: ticket keys whose prefix is a Linear team |
| `tickets.links` | none | `deliver`, reviews: a URL template per tracker with `{key}`, for the ticket link in the PR body |
| `device.avd` | none: phones, then tablets, then TV/Wear, from `emulator -list-avds` and each AVD's `config.ini` | `emulator`: the AVD, or a list in order of preference, to open first; AVDs left out (new ones included) follow, phones before tablets and, of each kind, images without the Play Store first; an emulator adb still calls `unauthorized` a minute after it started is closed and the next AVD tried |
| `device.emulator_headless` | `false` (a window you can watch) | `emulator`: `true` starts it with `-no-window` |
| `device.shard` | `true` | With enough flows in one Maestro call, half of them run at the same time on a twin emulator. [Details](#device-replay) |
| `device.boot_timeout_seconds` | `300` | `emulator --wait` |
| `device.flow_timeout_seconds` | `180` | `device replay`: one flow's time limit (the only cap on a clip's length: raise it for a long behavior) |
| `device.host_recording` | `true` | `device replay` on an emulator: the CLI records the screen through the emulator console and cuts each `startRecording`…`stopRecording` clip from Maestro's step times (`video.py`), with each tap drawn; `false` (or `AW_HOST_RECORDING=0`) leaves recording to Maestro |
| `device.demo_mode` | `true` | replays and hand captures: SystemUI demo mode (12:00, full battery and signal, no notification icons), turned off after; `AW_DEMO_MODE=0` too |
| `device.show_touches` | `true` | replays and hand captures: Android's touch dots on, restored after (an emulator's injected taps have no size, so the cut draws them); `AW_SHOW_TOUCHES=0` too |
| `device.perf_trace` | `true` | `device replay` at performance level 0+ (level 0: the evidence run only, no extra runs): each flow runs alone with `atrace` of the app (`-a <application id>`), and `replay.json` gets each flow's Compose numbers (`compose`: recomposition passes, recompose and apply ms, per section) and, once base and new build both ran, `compose_vs_before`; the trace is kept as `compose-trace.txt.gz` |
| `device.perf_runs` | `5` | `device replay` at performance level 1+: measured runs of each flow after its evidence run; `0` keeps only the evidence run. [Details](#device-replay) |
| `device.after_budget_seconds` | `300` | `device replay`: `over_budget` in `replay.json`, and the Device `after` agent's pace (a guide, never a stop) |
| `device.budget_minutes` | `0` (no limit) | `next`: device time per run, every round together (a review: per review round); past it no device round starts, and a round already running gets 5 more minutes to finish the check in hand before device commands answer `budget_spent` |
| `review.panel` | `auto` | `next`, `review next`: `auto` runs two Reviewers when the diff's risk score reaches `review.panel_threshold` and lets a lone, unsure Reviewer call a second; `single` never; `always` on every first full review (`panel.py`, docs/cli-decisions.md). In a GitHub Copilot chat, unset is `single`, or `always` once `review.second_engine` or `review.second_model` is set; a value set here wins |
| `review.panel_threshold` | `4` | `review.panel: auto`: the risk score (size, risky areas, modules, subtle patterns, copies, removed public API) that calls the second Reviewer |
| `review.second_engine` | `same` | `next`, `review next`: where the second Reviewer runs. `same`: a subagent of the host. `other`: the other provider (Codex under Claude Code, Claude Code under Codex), `codex` or `claude`: that one. On another provider `next` names `command: CLI review second --target TARGET` instead of an agent; a host with no other provider, or the provider's CLI missing, keeps `same`. In a GitHub Copilot chat `other` is Codex, else Claude Code, whichever is installed; one that is missing or fails leaves the review to Copilot, and the answer's `warning` says so |
| `review.second_model` | unset (`gpt-6.2-sol` high on Codex, `opus` on Claude Code) | `review second`: the second Reviewer's model on the other provider. In a GitHub Copilot chat with no `review.second_engine`: another model of Copilot, by the name its editor uses, for the second Reviewer |
| `team.max_parallel` | `3` (1–3) | `team`: how many Implementers may work at once |
| `skills.max` | `4` (1–8) | `skills`: how many skills the Implementer reads |
| `pr.reviewers` | `[]` | `deliver`, `pr`: GitHub logins or `org/team` asked to review once the PR is ready (opened ready, readied by `deliver`, or marked ready by hand while watched); never on a draft, never the author, nobody twice; a `gh` failure is a warning in `delivery.json` (`pr.team`). A worktree with no config uses the main checkout's |
| `pr.assignees` | `["@me"]` when `pr.reviewers` is set, else `[]` | `deliver`, `pr`: assigned with the reviewers |
| `pr.reviewers_count` | `0` (all) | `deliver`, `pr`: ask N of `pr.reviewers`, picked at random per PR (the same N for the same PR; reviewers already asked count) |
| `next_work.slack_channels` | `[]` | `/next-work` (skill): Slack channels (names or ids) whose requests for Android work in the window are candidates even without a mention of the developer; a worktree uses the main checkout's |
| `next_work.sources` | `[]` | `/next-work` (skill): the only sources read (`board`, `linear`, `jira`, `slack`), as `--sources` would; empty: every one the host offers; a worktree uses the main checkout's |
| `next_work.linear_epics` | `[]` | `/next-work` (skill): Linear epic keys whose sub-issues not started yet, assigned to the developer or to no one, rank first like continuations; an epic the Linear tool cannot read is one footer line; a worktree uses the main checkout's |
| `rules.backfill_days` | `90` | `rules collect`: how many days of the team's PR comments the first collect reads; later collects start at the stored cursor |
| `autopilot.agent` | `auto` | `autopilot start`: `claude` or `codex` for every launched session; `auto`: the agent that runs `start` |
| `autopilot.max_in_progress` | `3` | tickets being built at once; a ticket stops counting when its PR opens, or when its tab has started no run 30 min after the launch |
| `autopilot.max_reviews` | `2` | review sessions still reviewing at once (replaces `review.inbox.max_parallel` for the autopilot) |
| `autopilot.follow` | `tabs` | Who follows the open PRs: an agent session each (`tabs`), or the supervisor itself, which opens a tab only when a PR needs an agent (`supervisor`). [Details](#autopilot) |
| `autopilot.watch_all_prs` | `true` | every open PR of yours keeps a watch tab |
| `autopilot.poll_seconds` | `120` | seconds between the supervisor's passes (at least 30) |
| `autopilot.next_work_minutes` | `15` | how long a next-work answer is reused while slots stay free: next-work asks again this often (5 at least) |
| `autopilot.next_work_model` | `sonnet` | Claude Code: the model of the headless next-work (`inherit`: the CLI's default) |
| `autopilot.next_work_timeout_minutes` | `15` | a headless next-work running longer is stopped and retried 5 min later |
| `autopilot.next_work_mcp` | `{}` | MCP servers the headless next-work gets (`{"mcpServers": {…}}`, the `.mcp.json` shape), e.g. a task board or tracker that the agent's own settings do not list. In `url`, `${VAR}` and `${VAR\|origin}` (scheme://host:port of the variable) are filled in by the CLI; any other `${VAR}` (a token header) is left for the agent to expand, so no secret reaches the command line; a server with an unset variable is left out and logged. `ANDROID_WORKFLOW_NEXT_WORK_MCP` (same JSON) overrides it |
| `autopilot.next_work_allowed_tools` | `[]` | Claude Code: tools the headless next-work may use besides Read, Grep, Glob, `gh`, `git` and this CLI (e.g. a tracker's read tools); tools your settings already allow work too |
| `autopilot.max_new_per_day` | `8` | new tickets the autopilot launches per day; `0`: no limit |
| `autopilot.max_launches_per_ticket` | `3` | a ticket whose session ended with no PR is launched again by itself, at least an hour after the launch and its run's last change, up to this many launches in all; `1`: never again |
| `autopilot.keep_awake` | `true` | macOS: `caffeinate -i` for as long as the supervisor runs |
| `orchestrator.mode` | `auto` | `CLI run`: `auto` is `driver` in a Claude Code or Codex chat whose command is installed and wherever a driver was asked for (`--host`, `ANDROID_WORKFLOW_DRIVER_HOST` or `orchestrator.host`), and `llm` everywhere else; `driver` runs a ticket's loop in code (`driver.py`), from `start` to the merge, with the agents headless and no orchestrator session; `llm` answers `status: llm` and the session loops on `next` itself, as before. `ANDROID_WORKFLOW_ORCHESTRATOR_MODE` wins (evals) |
| `orchestrator.step_model` | `sonnet` | The model of the driver's judgment steps (the AC of an express ticket, a Figma frame, a command with a placeholder, an answer shape the driver does not know) and of the ticket read before `start` |
| `orchestrator.progress` | `silent` | What wakes the developer's session while `CLI run` drives a ticket: `silent` (zero tokens: a question or the end; the run shows in the aw-live pane of Claude Code and in `CLI watch`), `milestones` (also each agent's verdict, a default taken, the PR and the merge: one short turn each) or `full` (every step of `driver.log`). The project's config wins over `~/.config/android-workflow/config.json`; `ANDROID_WORKFLOW_PROGRESS` wins over both |
| `orchestrator.permission_mode` | `auto` | The driver's headless agents' permission mode (`claude -p --permission-mode`): `auto` or `dontAsk`, under the developer's allowlist and hooks. `bypassPermissions` is refused |
| `orchestrator.host` | `claude` | Where the driver runs its agents; setting it also asks for the driver, in any session: `claude` (`claude -p --agent aw-…`) or `codex` (`codex exec` with the role file); `CLI run --host` and `ANDROID_WORKFLOW_DRIVER_HOST` win; unset, the agent running `CLI run` when it is Claude Code or Codex (a run started from Codex stays on Codex), else `claude`. When it is set and its command is not installed, `CLI run` stops with an error |
| `office.alerts.sound`, `office.alerts.notify` | `true`, `true` | When a run waits for the developer (a Planner question, or `next`/`review next`/`triage next` answered `ask_user`): `sound` lets the office page ring once per new wait (the page's bell button mutes it in this browser; browsers play sound only after a first click on the page); `notify` posts one macOS notification per new question (`osascript`; never in tests, evals or with `ANDROID_WORKFLOW_NO_NOTIFY`). The tab title counts the runs waiting and the favicon gets a red mark either way |
| `watch.auto_merge` | `true` | `pr`: merge when ready; `false` leaves the merge to the developer. The driver then says the PR is ready and keeps watching new feedback until it is merged or closed; a session that runs the watch without the driver (`orchestrator.mode: llm`, `--watch`) says so and stops |
| `watch.post_replies` | `true` | `pr reply`: post answers on the PR; `false` holds each answer (`held`) until the developer's OK (`pr reply --item ID --approved`); fixes are still pushed |
| `watch.require_review` | `true` | `pr`: wait for an approving review before merging |
| `watch.wait_for_requested_reviewers` | `false` | `pr`: also wait for every requested reviewer who has not answered |
| `watch.unreviewed_merge_after_minutes` | `30` | `pr`: with `require_review: false` and no reviewer requested, how long the PR stays open before it merges |
| `watch.optional_check_grace_minutes` | `30` | `pr`: a pending check that is not required stops blocking this long after the last push |
| `watch.merge_method` | first allowed of squash, merge, rebase | `pr merge` |
| `watch.max_rounds` / `watch.max_hours` | `0` / `0` (no limit) | `pr`, `review wait`: hand the PR to the developer after this many fix rounds or hours; 0 follows it until merged or closed |
| `watch.bots` | `[]` | `pr`: bots whose top-level comments count as feedback (inline comments always do) |
| `watch.inbox.drafts` | `true` | `pr inbox`: your draft PRs are watched too |
| `review.inbox.team_requests` | `false` | `review inbox`: also PRs that ask a team you are in |
| `review.inbox.assigned` | `true` | `review inbox`: also PRs assigned to you |
| `review.inbox.drafts` | `false` | `review inbox`: start draft PRs too |
| `review.inbox.author_associations` | `["OWNER", "MEMBER", "COLLABORATOR"]` | `review inbox`: authors whose PRs are built automatically; others are only reported |
| `review.inbox.skip_authors` | `["dependabot", "renovate", "github-actions"]` | `review inbox`: authors never started (bots always skipped) |
| `review.allow_request_changes` | `true` | `review draft`: `false` never requests changes; a review that would is posted as a COMMENT worded as advice (blockers labelled "Before merging:"), still waits for the OK under `post_mode: default`, and `review edit --event REQUEST_CHANGES` is refused |
| `review.attach_evidence` | `true` | `review draft`, `review post`: uploads the device and render captures that prove a problem and shows them in the review (`gh` 2.99+); `false`, or `upload_media: false`, posts text only |
| `review.post_mode` | `default` (`manual` when `review.auto_post` is `false`) | `review next`, `review replies`: `default` posts a clean APPROVE/COMMENT by itself; `full` posts every draft (REQUEST_CHANGES and unchecked items too) and every reply batch the agent proposed (a possible security finding included), holding only what the developer edited after being asked; `manual` always waits for the OK |
| `review.inbox.post_mode` | unset (`review.post_mode`) | the same choice for the sessions `review inbox` launched |
| `review.inbox.auto_post` | `true` | `review inbox`: a session the inbox launched may post a clean APPROVE/COMMENT by itself; `false`: it always waits for the OK in its tab |
| `review.inbox.max_parallel` | `5` | `review inbox`: sessions still reviewing at once; a session that only watches its PR does not count |
| `review.inbox.terminal` | `auto` (iTerm when it runs there; else the macOS app the command runs in when that app opens shell scripts, such as a terminal app; else Terminal.app) | `review launch`, `pr launch`, autopilot: `terminal`, `iterm`, `app` (that host app) or `command`; a worktree with no config of its own uses the main checkout's |
| `review.inbox.command` | none | `review launch`, `pr launch`: with `terminal: command`, a shell command with `{script}` that opens a tab running it |
| `review.inbox.board_tasks` | `true` | `review inbox`, `review launch`, `pr inbox`, `pr launch`: `false` disables task board entries for these listeners and their PR sessions. A `false` in the main checkout also applies to its worktrees. |
| `review.inbox.agent` | unset (the agent running the command, else `claude`) | `review launch`, `pr launch`, `work launch`: `claude` or `codex`; `--agent` and a launched tab's ANDROID_WORKFLOW_HOST win |
| `review.inbox.agent_command` | `claude -n {name} {prompt}` | `review launch`, `pr launch`, `work launch`: the agent session started in the tab (`{name}`, `{prompt}`, `{pr}`, `{target}`). A string that starts with the other agent (`claude …` while the tab runs Codex) is ignored for that agent; `{"claude": "…", "codex": "…"}` sets one per agent |

Set `ANDROID_WORKFLOW_NO_WATCH=1` to keep the office from starting its background watcher (the tests do,
and point `ANDROID_WORKFLOW_OFFICE_HOME` at a throwaway folder).

### Attempt reasons

Every counted attempt of a stage keeps why it ran in `RUN/stage-metrics.json`, as counts under
`stages.<id>.attempt_reasons`: `first`; `resumed` (the round after the developer answered a question,
after a wait, or after a Planner `NEEDS_INPUT`); `continued` (the agent finishing a step the CLI closed
first, e.g. the Delivery agent after `finish` drafted the PR); `rework` (the previous round failed,
escalated or was refused for a missing artifact); `fix_round` (a loop stage, Implementer to PR Watcher,
run again after a clean close); `repeat` (any other stage run again after a clean close).
`last_close` keeps how the previous round closed. The retro record copies the counts as
`stages.<name>.reasons`; `stage.<name>.retried` means rework only, and `retro report` reads a record
from before reasons existed as `stage.<name>.repeated`. The record also counts why the new build's flows
failed (`replay.after.causes`: `step`, `device`, `timeout`, `app_crash`, `flow`, `account`, `events`), one
`replay.after.flow_<cause>` signal per cause seen. `report` derives the signals again from each
record, so a sharper rule applies to past runs.

### Run cost

`retro capture` (and so `finish`, `deliver`, `review post`, a triage's end, `cleanup`) measures what the
run cost from the hosts' transcripts and keeps it as `cost` in `RUN/stage-metrics.json`, next to the
`tokens` each stage already has (that number, the context size of the agent's last request, does not
change). `cost.stages` has one entry per stage id (`T3`…), per other `aw-` agent (`media`) and for the
`orchestrator`: `processed_tokens` by kind (`input`, `cache_write_1h`, `cache_write_5m`, `cache_read`,
`output`), `requests`, `model`, `host` and `cost_usd`; `cost.cost_usd` and `cost.processed_tokens` are
the run's totals. Each request counts once (by `message.id`). An agent belongs to the run whose `RUN=`
its first prompt names; the orchestrator's own session counts when it names the run's folder under
this app, and each of its requests goes to the run it named last (the turns just before `start` go to
the first run it names). A session the driver started is its own: one whose first prompt carries
`AW_DRIVER=1` counts for the stage its `AW_STAGE=` names, one with `AW_DRIVER=step` for `orchestrator`.
`cost.codex` keeps attributed Codex tokens, requests, models and estimated Standard credits. The
collector uses the parent session for child threads without their own run ID. Interactive measurements
remain partial. Forked history and repeated cumulative counters are excluded.
Models without a known rate still contribute tokens. Claude cost fields and `retro report` keep
the API dollar estimates. `ANDROID_WORKFLOW_NO_USAGE=1` turns transcript reading off.

Each development start has a run ID. Resuming keeps it. The driver and the Codex PR Watcher carry the ID, and
workflow commands from an interactive Codex thread associate that thread with the run. Usage from a thread
shared by multiple runs appears once as coordination outside ticket totals. Older logs still use their paths.
Retro keeps separate development starts under the same ticket and replaces the old snapshot when it sees the
same start again. Resumes and actionable PR checks take a short cost snapshot. An open run's costs are partial.
The merge or close capture includes the latest follow-up, even when its worktree is about to be removed.

The dashboard uses the [Codex Standard credit rates](https://help.openai.com/en/articles/12642688-chatgpt-rate-card-for-plus-pro-and-business).
The USD benchmark uses the [Enterprise Standard rate card for Codex signed in with ChatGPT](https://help.openai.com/en/articles/20001415-chatgpt-rate-card-for-enterprise-usd-pricing) and requires model totals covering the measured tokens. Both reflect standard token rates. They exclude account fees, discounts and speed multipliers.
A local snapshot at `RETRO_STORE/provider-history.json` can add previously attributed measurements.
Share mode keeps the numeric breakdown and drops the snapshot's names and URLs.

Prices are US$ per million tokens in `usage.DEFAULT_PRICES`. To change one, set `cost.prices_per_mtok`
in `~/.config/android-workflow/config.json` (every app) or the project's `.ai/android-workflow.json`
(wins), only the models and kinds you change:

```json
{"cost": {"prices_per_mtok": {"claude-opus-5-5": {"input": 4, "cache_write_1h": 8, "cache_write_5m": 5, "cache_read": 0.2, "output": 20}}}}
```

## Hosts and models

Each agent has a tier (strong, standard, fast). On Claude Code that is opus, sonnet and haiku. Codex
uses each role's `model` and `model_reasoning_effort` in `.codex/agents/aw-*.toml` when starting or
resuming an agent. Planner and Reviewer use `gpt-6.2-sol` with high reasoning, Implementer
uses `gpt-6.1-terra` with medium reasoning and Delivery uses `gpt-6-luna` with low reasoning.
If a named Codex role is unavailable in a session, `CLI codex-agent` starts it with the same profile.
In Cursor and Gemini the session runs the agents itself, on the session model, unless a driver was asked for (`--host`,
`orchestrator.host`).
GitHub Copilot agents use the model selected in the chat or picked by `Auto`. The kit's `.copilot/agents/aw-*.md`
files leave the model unset. With `review.second_engine: other`
the panel's second Reviewer runs on the other provider (Codex `gpt-6.2-sol` under Claude Code, Opus
under Codex), headless through `CLI review second`. Setup runs on the strong tier because
it runs once per build configuration and every later run trusts what it records.

## Reusing the project profile

Setup reuses the accepted project profile in each worktree. When the build changes, the CLI can check
the recorded tasks and the exact variant's application ID with Gradle. Setup calls the agent for initial
project learning and build facts that changed or need interpretation.

## Two runs at once

Two tickets at once work too: run each with `--worktree` in its own session. The CLI shares build
slots (`execution.max_parallel_builds`, default 2) and gives each run its own emulator, up to
`device.max_emulators`. A free build slot goes to the build closest to a PR first (the Device build, then a
fix round's gate and the base build, then a ticket's first gate), and `next` and the office say when a run
waits for a build slot. An AC that only shows on a tablet gets a tablet AVD (`update-spec --device-kind
tablet`). Every new branch of the day starts from one pinned base commit, so the day's tickets share one
base APK; the pin moves forward by itself when a ticket needs code merged after it (`CLI base`). By default (`device.dedicated: true`) runs only use emulators the workflow
started, never the emulator you opened or your phone; `false` lets them. With 3 or more runs on one
laptop, keep 2 build slots or fewer and close Android Studio. Details: [`docs/cli-decisions.md`](../../docs/cli-decisions.md).

## The device check and the reviewers

Code reviewer: an independent review of the diff (bugs, side effects, callers, duplication, project conventions), in parallel with the gate. A risky diff (persistence, DI, navigation, the build, flows and lifecycle, a large or cross-module change) gets two reviewers with different focuses that never see each other's work, and a lone reviewer that is unsure calls a second one; the CLI merges both into one review (`review.panel`: `auto`, `single`, `always`). `review.second_engine: other` runs the second one on the other provider (Codex under Claude Code), so the two reviews come from different models. In a GitHub Copilot chat one reviewer is the default, and `review.second_model` or `review.second_engine` adds the second. Blocking findings go back once.

Device check: installs the app, reaches the change with Maestro flows and captures the evidence, paired with the before. The Planner decides per criterion: a video for anything that happens over time (a tap and its result, navigation, typing, loading, an error and its retry), a screenshot only for the look of one state, the filtered logcat for an analytics event or a sound, and a system check read with adb for what the app leaves behind (a notification, an alarm, a WorkManager job, a database row); on doubt, a video. On an emulator the CLI records the clips itself (no length limit, and a flow that fails still leaves a video of the failure), with a clean status bar (12:00, full battery and signal, no notifications) and each tap drawn where it landed; the PR shows each clip as a player in its Before/After cell. Flows open a screen through its deep link from the feature map instead of tapping their way there, log in the test account each criterion needs, and run in one Maestro call (6 or more flows split across two emulators of the same AVD). A performance ticket repeats each flow and compares medians (frames, screen open, memory, cold start, Compose recompositions and stability) between the base and the change; a measured regression makes the check PARTIAL, never a block, and the PR gets the table. A check that left a criterion unverified, or saw something odd, is PARTIAL: the CLI decides by default (ready when something else proved every criterion, else a draft), and asks you when the change is critical or the project's `autonomy` says so.

Performance is measured by level, which the CLI decides per ticket and keeps in `ticket-spec.json` with its reason: none for a ticket with no Compose change and no performance signal (it costs nothing), 0 for an ordinary Compose change (cheap checks only: recomposition counts and stability), 1 when the ticket names jank, scrolling, slowness or frames or the diff or plan has frame-sensitive code such as a lazy list, a pager, scrolling, an animation or image loading (the replay measures each flow base against change on the emulator, plus the Compose stability diff), 2 for a ticket that asks for frame, startup or benchmark numbers (capped at 1 until a preflight exists). The Planner can raise or lower it with a reason; past its time budget (`perf.budget_minutes`) the level drops by one and the PR says why. It never asks you and never blocks.

| Needed for | What |
| --- | --- |
| An app behind a login | Test accounts by kind in `device.accounts` (e.g. `free`, `pro`), their values in a local file outside the repo and the app's `.ai/flows/_login.yaml`: `android-workflow accounts init --target .` adds an empty entry per kind for you to fill. The CLI logs each flow's account in; agents never see the credentials |
| A state no account reaches | The Device climbs: other data, data it creates on the test account, another account kind, then a forced scenario: a small patch at the seam the code decides that state (`## Scenario seams` in the profile), built into the APK by `CLI device scenario` and reverted at once, never in the PR, and disclosed per AC. An AC nothing reached but this change's unit tests prove opens the PR ready, saying so |
| A condition hard to set by hand | device-driving §7 says how per condition (background and return, process death, rotation, a runtime theme or font change, a window size, split screen, offline, event payload fields). The Device writes an AC off only with what it tried (`tried:`), which `log` checks; an AC proved by unit tests, renders or a follow-up never counts as "not verified" in the PR or the review |

## JVM renders

Static UI (layout, colors, texts, empty, error, dark or RTL states) can be proved by a JVM render in
1 to 3 minutes instead of a device run: Robolectric draws the composable in the unit-test JVM. What
happens within one screen (a tap expands a card, typing enables Save, a swipe reveals Delete) can be
proved the same way with the `interaction` proof: the render runs taps, typing and swipes through the
Compose test rule and captures a frame after each step. Navigation, permissions, rotation and the
network stay on the device. Both stay off until Setup's `CLI render probe` passes in the module, and the
CLI picks render, device or both per acceptance criterion. `CLI render prefer --mode device` turns it off.

With the Android CLI installed, a state can also be an existing @Preview drawn by `android preview render`
in layoutlib: a few seconds per run, one frame per multipreview variant, and the component tree's texts and
test tags to check against the AC. Static states the Render analyst writes are drawn the same way, as a
generated @Preview (a fraction of Robolectric's time); taps and typing, qualifiers and font weight
stay on Robolectric, which draws a custom font's weight right where layoutlib may not. A @Preview that needs
Hilt fails there. The same @Preview can be drawn on the base commit too, so the PR and the review show it
before and after.

## What the PR carries

- A PR every time code was written: ready for review when every check passed, or a draft listing what
  is still open. It follows the repo's PR template and carries no tool or AI attribution unless the
  project sets `{"attribution": {"enabled": true}}` in `.ai/android-workflow.json` (the CLI then adds
  the host's `Generated with` line, and a `Co-Authored-By` trailer on Claude Code).
- Your team on it once it is ready for review: `{"pr": {"reviewers": ["login", "org/team"]}}` asks them
  for a review and assigns you (`pr.assignees`, `pr.reviewers_count` to ask only N of them). A draft
  gets nobody until it is ready, also when you mark it ready on GitHub while the PR is watched.
- The PR template's checklist filled in: the Reviewer validates each item against the diff (a rule the
  item links included) and `deliver` ticks only what it proved, plus a runtime item once the device check
  or the performance measurement passed. Actions outside the repo stay for you, and a block the template
  marks as optional (`only needed if …`, `<!-- If …, delete otherwise -->`) leaves the PR unless the
  ticket asks for it.

## The office page

When a run waits for you (a question from the Planner, or any step that asks you), the Orchestrator
raises its hand, the tab title counts the runs waiting ("(1) …"), the tab icon gets a red mark and the
page rings once; the bell button mutes it in that browser. On a Mac the CLI also posts one notification
per new question. `office.alerts.sound` / `office.alerts.notify` turn either off for a project.

The office dresses for the date: the season where you are (the hemisphere comes from the browser's time
zone) and, in their week, Christmas, Halloween, Easter and Valentine's Day (12 June in Brazil), with hats
for the agents. The Decor picker in the top bar forces one of them or turns it off; the choice stays in
the browser. The art is drawn by the page itself, so nothing is downloaded.

## After a review is posted

After the post it keeps following the PR until it is merged or closed (`--no-watch` stops right
after the post, or say stop at any time):

- New commits: a delta review of only those commits, checking whether our earlier comments were
  addressed. The device and the media check run again only when the commits change UI or the
  attachments changed. When we already approved and nothing new comes up, no second review is posted;
  it only offers to resolve our addressed threads.
- A reply in a thread we took part in, or an @mention: it drafts the answers and posts them after your OK.
- One of our threads settled: it proposes resolving it in the draft you approve.
- A comment you write on the PR by hand is recorded as `missed` in `review-decisions.jsonl`, what the
  review did not catch.

It never resolves another reviewer's thread, never requests changes or posts a partly checked review without your OK, and never
merges. Closing the session stops the watch.

When a PR is merged or closed (`review finish`, the end of `review wait`, `pr finish`), the CLI reads
every inline comment a person wrote on it (no bots, replies, the PR's author or our own reviews) and
checks whether one of our findings from an earlier round sat on the same file within 3 lines:
`caught` (same head), `caught_other_head` (another head, or the Reviewer of `/android-workflow`, which
reviews before any commit), or `missed`. A comment on a commit android-review never reviewed
(`unreviewed_head`) or written before our first review (`before_review`) is counted apart and stays
out of the recall. `android-workflow review stats [--repo owner/name] [--mode pr|workflow] [--since-days N]`
prints, per repository and mode, the findings by severity, how many comments you dropped (dismiss
rate), how often you changed the event, caught vs missed with the recall, and tokens per run.
`review measure --pr N` measures a closed PR by hand, also from an archived run. The store
(`~/.cache/android-workflow/review-precision/`) keeps the comment URL and the verdict only, never its
text, author or file.

## What a retro record holds

Each run of the three workflows leaves one record on your machine when it ends (`finish`, `deliver`, the
PR merged or closed, a review posted, a triage posted or done): `~/.cache/android-workflow/retro/runs/`.
A record holds counts and fixed categories only: the fix rounds, the device verdicts, the questions the
workflow asked you, the changes human reviewers asked for after our Reviewer approved, the CI failures
that were ours, the stages' attempts (each with why it ran: first, resumed after your answer, continued, rework after a failed or refused round, fix round, or repeat), time and tokens, what each stage and the orchestrator cost (US$ and tokens, read from the hosts' transcripts), and the kit commit. It never holds the ticket, a
path, class or name of the app, a person, a log, a capture or code; the app is a salted hash. Agents and
you can add short notes (`CLI retro note`), which are scrubbed of secrets, personal data, links, ticket
keys, paths, code names and the app's own names before they are kept, and refused if anything is left.
Records stay 180 days; `AW_RETRO=0` or `"retro": {"enabled": false}` turns them off.

Each workflow agent also says what got in its own way, while it works. Before it returns, it reads
`CLI retro digest --stage <role>`: what its own host transcript shows about the round (tool errors,
commands run again, files read three times or more, waits over 2 minutes, refused tools). When an
instruction misled it, a tool was missing or the environment cost it turns, it keeps a gripe with
`CLI retro gripe --stage <role> --cause <cause> --step "<what it was doing>" --text "<what got in the
way>" --fix "<what would have helped>" --cost <turns>`, scrubbed like a note (at most 3 per stage, 15 per
run; the same gripe again is counted). The record keeps the gripes and, per stage, only the digest's
counts (the CLI also takes them when a round is logged `completed`). They show up in `retro report` as
`gripe.<stage>.<cause>` (with the turns lost) and `friction.<stage>.<count>`, and the improve skill
plans from them like any other signal.

Only rework counts as a retry (`stage.<name>.retried`); a record captured before attempts had reasons
shows a stage that ran more than once as `stage.<name>.repeated`, its cause unknown.

## Tests

```bash
python3 tests/run_parallel.py                      # every test, in parallel (one process per class or slice)
python3 tests/run_parallel.py -p "test_perf*.py"   # some files; --durations N lists the N slowest tests
python3 -m unittest discover -s tests              # the same tests in one process, one after the other
```

`run_parallel.py` balances the work by the durations of its last run (`~/.cache/android-workflow/test-durations.json`)
and gives each process its own state, office, temp and transcript folders.

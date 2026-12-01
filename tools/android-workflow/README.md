# android-workflow CLI

The Python package behind `python3 ~/.ai/bin/android-workflow`. Python 3.9+, standard library
only, no app-specific facts. It detects the project, records the run, runs the quality gate and
refuses to finish without a verified source diff. The coding agent writes the code.

How the workflow runs (stages, agents, levels, stops) is described in one place only:
[`skills/android-workflow/SKILL.md`](../../skills/android-workflow/SKILL.md).

## Commands

| Command | What it does |
|---|---|
| `setup --target APP [--source-repo MAIN] [--accept] [--force]` | Project profile and quality-gate facts, once per build configuration. Every run checks; `missing_steps` names only what is missing (`profile`, `profile_delta` with the build files that changed or the rows edited since acceptance, `profile_sections`, `variants`, `formatter`, `app_id`, `feature_map`) and `spawn` the Setup agents for them (the feature map never blocks). A learned `## Device recipes` line is not an edit |
| `rules patterns\|check\|test\|list --target APP [--min N] [--base SHA] [--rule F.yml]` | The developer's local review rules (ast-grep, `MAIN/.ai/review-rules/` and `~/.ai/review-rules/`, never committed). `patterns` groups the findings of every archived `review.json` by the code term or file shared across runs; `check` runs the rules on the lines the change adds (`severity: error` → `block`, a gate failure `G-rules`; else `warn`) and writes `RUN/rule-findings.json`; `test` counts a rule's matches on the whole app. No `ast-grep` → `skipped` |
| `retro capture\|note\|report\|plan\|guard [--target APP] [--store DIR] …` | Local records of what each run says about the workflow (`~/.cache/android-workflow/retro/`, never in a repository). `capture` writes or refreshes the current run's record (counts and enums only; the CLI also does it at `finish`, `deliver`, `pr finish`, `cleanup`, `review post`, `triage posted` and a triage's `done`); `note --stage S --cause C --text T` keeps a scrubbed note (refused when anything sensitive is left); `report [--since D] [--min N] [--workflow W] [--signal S]` groups the signals and names the kit files and eval cases behind each; `plan` writes the day's plan skeleton for `/android-workflow-improve`; `guard [--kit DIR] [--app DIR] [--all]` fails on a kit change that names an app the workflow ran on, its ticket keys, or a secret |
| `feature-map --target APP [--source-repo MAIN] [--init] [--learn ROWS.md]` | The app's feature map, `.ai/feature-map.md` in the main checkout: `status` (`missing`, `stale` while a release-manifest activity or navigation-graph file is neither mapped nor under Not mapped, else `ok`), `uncovered`, `orphans`. `--learn` merges a file's Surfaces / Not mapped rows by name under a lock and refuses logins and secrets |
| `start --target APP --id ID --title "…" [--autonomy careful\|balanced\|autonomous]` | New ticket folder, `ticket-spec.json`, `change-set-map.json`; `--autonomy` sets this run's level over the config files |
| `autonomy --target APP` | The autonomy policy in effect, each value with where it came from (`sources`: level preset, `user`, `project`, `run`) and any key it `ignored` |
| `approve --target APP deliver` | The developer's OK to open the PR when `autonomy.open_pr` is `ask` |
| `resume --target APP --question-id Q --answer "…"` | Answers a business question that paused the run |
| `update-spec --target APP --surfaces ui --acceptance "a\|b"` | Planner corrections; the route is recomputed |
| `prebuild --target APP [--wait [--timeout S]\|--status] [--force]` | Builds the base commit's app in the background for the `before` capture, in the repository's own base checkout (`$ANDROID_WORKFLOW_STATE_HOME`, default `~/.cache/android-workflow/base/<repo>/checkout`), never in TARGET; its APKs are cached by commit (`…/apks/<sha>/`), one build per repository at a time, inside a build slot. `execution.base_build_timeout_seconds` (default 3600: the first build of the base checkout is cold) |
| `log --target APP --stage Implementer --status started\|completed [--note …] [--file P] [--tokens N] [--slice S2]` | Records when an agent starts and ends (role names); `started` opens the clock the office counts live. Without `--tokens`, a `completed` reads them from the host's transcript (Claude Code, Codex). `--slice`: one Implementer of a team |
| `skills --target APP [--add NAME] [--drop NAME]` | Writes `RUN/skills.json`: the Android skills each agent reads and why, picked from the ticket, the likely files, the code already changed and a failing gate. The app's own skills (`.ai/skills`, `.claude/skills`, `.agents/skills`) win over the kit's (`skills/android/`). `start`, `update-spec` and every Implementer `started` refresh it; `--add`/`--drop` are kept |
| `team --target APP [--check]` | Checks the Tech Lead's `team-plan.json` (one owner per file, at most 3 slices); `--check` writes `team-report.json`: which slice touched what, and what nobody owned |
| `triage start\|next\|report\|posted\|repro\|ticket --target APP [--input "…"] [--no-device]` | android-bug-triage: `start` detects the input (Jira or Linear key or link, stack trace, text) and creates a `bug` run with `bug-report.json`; `next` answers the one step to do now (ticket, base build, device `repro` on the base APK, Planner mode `triage`, report, ticket draft); `posted --draft-id ID` records the post the developer approved (refused for any other id). Emails and tokens are redacted from the report and the draft |
| `emulator --target APP [--wait\|--stop\|--status] [--avd NAME] [--headless]` | The run's device, leased for each device step and given back by the next `next` that needs no device (the next step asks for the same device first): a ready device nobody leases (an emulator already open, a phone), else one more emulator started for this run in the background, up to `device.max_emulators` (default: one per 12 GB of memory, 2 to 4; the first free AVD in `device.avd` order, then phones before tablets; the same AVD a second time runs `-read-only`); a leased emulator that died is replaced. `--wait` until it booted; `--stop` gives the device back and closes the emulators the workflow started that no lease holds and no other live run is waiting for. A device the developer opened is never closed, and no AVD is ever created. `device.dedicated` (default `true`; `false` or `ANDROID_WORKFLOW_DEDICATED_DEVICE=0` turns it off, and only then is an open emulator or a phone leased as above): only emulators the workflow started are leased, so the developer's own emulator and phone are never used; a workflow emulator another run gave back is still reused |
| `gate --target APP` | Formatter, compile, unit tests, detekt, lint, consumer modules, secret scan. Runs inside one of the machine's build slots (`execution.max_parallel_builds`, default 2, or `ANDROID_WORKFLOW_BUILD_SLOTS`): with every slot taken by other runs it waits and logs why |
| `device replay --target APP [--serial S] [--phase before\|after] [--flow NAME]… [--fresh] [--all]` | Runs the Device agent's saved Maestro flows (`RUN/media/flows/`) by code, a failing flow once more on the new build after stopping the app and Maestro's driver (never on the base build, where a flow that reaches for the new UI fails by design). Each failure gets a `cause` (`step`, `timeout`, `app_crash`, or `device` for Maestro's driver or adb); two `device` failures in a row stop the replay. A flow that failed and then passed with nothing changed (on the retry, or since the last replay of this build) is `flaky`, not failed; flaky in two replays (`RUN/flow-health.json`, per flow digest) it becomes `unstable` and is not run until it is edited. In a fix round (a new source after an `after` replay), the flows that failed last time and those whose ids or texts the change touched run first, and the first real failure stops the replay (the rest are `not_run`); the round that passes runs them all; `--all` never stops. A flow that passed on this very build (same source and APK, same flow and the `_helper` files it uses) and whose captures are still filed is not run again (`reused: true`); `--fresh` runs every flow; `--flow` runs only the named ones and every other flow keeps its last result. `after` (default) installs the current build and files each flow's captures under `media/after/`; `before` installs the cached base APK when there is one (`--install-base` requires it: the late `before` after the `after` round) and files them under `media/before/`; on the base build, a flow that fails at the new element still files what it captured before that step. `after` builds the APK first with no device held (`device build`, reused when the background build already made it for this source), then `adb install`s it while it holds the run's device. A perf flow's `<flow>-gfxinfo.txt` is filed too, with frames, janky % and p50/p90/p99 in the result. A flow names its own captures (`takeScreenshot: <name>`), that name is the evidence name; `_*.yaml` are helpers, a `<flow>.sh` runs instead of its yaml (`AW_SERIAL`, `AW_MAESTRO`, `AW_OUT`, `AW_FLOW`, `AW_PHASE`, and `AW_REPLAY_STATE`: a folder emptied at each replay where a script marks one-time setup, such as a feature flag, so later flows skip it). A logcat `.sh` that writes `<flow>-events.txt` (only the matching lines) passes on that count (`events`). Writes `replay.json` / `replay-before.json` with the time per flow, `build_seconds`, `install_seconds`, `flows_seconds` and `over_budget`, measured on the flows alone (`device.after_budget_seconds`, default 300; `device.flow_timeout_seconds`, default 180) |
| `device scaffold\|build\|install\|release --target APP [--serial S]` | `scaffold`: flow templates in `RUN/media/flows/` from the plan's navigation recipe (`_nav.yaml` with the steps as TODOs, one flow per evidence name, a network `.sh` for error/retry names, a `dumpsys gfxinfo` `.sh` on a performance ticket, a logcat `.sh` for an `audio`/`analytics` ticket that keeps only the lines matching `device.event_log_source` plus the event), never overwriting a flow, plus `known_flows` that earlier tickets of the repository proved. `build`: the current APK in a build slot with no device held, kept in `RUN/after-build.json` per source fingerprint (`next` starts it in the background with the gate). `install`: that APK `adb install`ed inside the device's lease, with its sha256 (Setup's Gradle install task only when there is no `build` command or it wrote no APK). `release`: give back this run's device lease (a command still on the device keeps it until it exits). A passing `after` replay keeps the run's flows in the repository's library under `<ticket>@<worktree>`. A Device `log … completed` with PASS is refused unless `replay.json` shows a flow passed for the current source, or the report has `Maestro: unavailable — <why>`; a PASS with an `# Anomalies` entry (or `PARTIAL`) is partial |
| `emulator … --wait-free` | Blocks until this run has a booted device of its own (another run finishes and gives one back, or one more emulator boots) |
| `evidence capture\|ingest\|compare\|list\|frames --target APP` | Screenshots/videos in `media/{before,after}/` and `media/compare.md`. `capture --kind video --seconds N` records through the emulator console on an emulator (no device encoder, no 180 s limit). `frames --name N` writes one grid image of a clip's frames per phase (`media/frames/`), what an agent opens to judge a clip |
| `perf stability --target APP` | Performance ticket (`perf.py`): compiles the changed modules with the Compose compiler reports on (init script `compose-reports.gradle`, no project file touched), on the change and on the base commit (shared base checkout, base lock and a build slot), and writes `RUN/compose-stability.json`: classes that became unstable, composables that stopped being skippable or restartable, parameters that became unstable (each with `location` when its declaration is in a changed file), module metric changes and `strong_skipping`. Any other ticket: `skipped` at once. The Reviewer runs it |
| `finish --target APP [--skip-device "reason"] [--keep-device "reason"] [--draft "reason"]` | Final check: gate, review and device belong to the code that ships. `--draft` turns what is still unresolved into a draft PR's known issues; `--keep-device` keeps an earlier device PASS for a PR feedback round with nothing visible on the device |
| `deliver --target APP [--subject "ID: title"] [--no-commit\|--no-push\|--no-pr] [--keep-body]` | Commits app source only, pushes, opens the PR (as a draft after `finish --draft`) and uploads the device captures into its Before/After table with `gh --attach` (gh 2.99+; `"upload_media": false` in `.ai/android-workflow.json` leaves them to drag). `--keep-body`: a PR feedback round leaves the open PR's description as it is. With `tickets.links` (a URL per tracker with `{key}`) the bare ticket key in the body becomes a link |
| `pr status\|wait\|reply\|rerequest\|ci\|sync\|merge --target APP [--pr N]` | PR Watcher. `status` reads the PR once (comments, threads, reviews, checks with `isRequired`, reviewers, mergeability) and returns one `action`: `respond`, `sync`, `merge`, `wait`, `needs_user`, `merged`, `closed`; the comments themselves go to `RUN/pr-inbox.json`. `wait` polls until there is something to do (`--timeout`, default 540 s). `reply --item ID --body "…"` answers a thread (or quotes a top-level comment), `--skip "why"` marks it handled; threads are never resolved. `ci --check NAME --as ours\|unrelated\|rerun` records a failing check's verdict (`rerun`: GitHub Actions, once). `sync [--continue]` merges the PR branch and then the base in and pushes, never rebasing or force-pushing. `merge` merges only when a fresh read is ready, at the checked head, never with `--admin`. GitHub only; with several `gh` accounts the one that sees the repository is used |
| `review start\|next\|ci\|draft\|edit\|post\|answer\|device\|wait\|status --target APP\|WT` | Android Review (`review.py`): `start --pr N` checks the open PR out in a worktree at its head (`wt-review-PR-<n>`) and writes `RUN/pr-context.json` (PR text, files, checks, earlier threads, the template's checklist, the UI-change rule) plus the PR's media in `RUN/media/pr/` (GitHub attachment hosts only, the token never sent elsewhere); `next` returns the one thing to do; `ci [--wait]` trusts CI when every required check passed on the head; `draft` writes `RUN/review-draft.md` with the verdict by code and at most `review.max_inline_comments` (10, max 15) inline comments; `edit` drops/rewrites comments or changes the event; `next` returns `post` for an APPROVE/COMMENT draft with nothing unchecked (`review.auto_post`); `post --draft-id ID` sends one review pinned to the reviewed commit and refuses a changed draft or a moved head; `wait` returns on new commits (a delta round) or replies to our threads; `replies`/`reply` draft and post the answers after the OK. Threads we opened are resolved with the same OK (addressed in a delta round, or settled in a reply; `--keep-open T1\|R1` leaves one open). `status --pr N` (main checkout, read-only, no worktree) answers "were my comments addressed?": each thread we opened as `addressed`, `open`, `resolved` or `resolved_without_change_or_reply`, plus the commits since our last reviewed head. Never merges |
| `review inbox [--wait] \| launch --pr N --target APP` | Android Review inbox (`review_inbox.py`): `inbox` lists the open PRs of this repository that request your review (directly; teams and assignments per `review.inbox`), skips drafts, forks, bots and untrusted authors (reported once), and returns which to `launch` (new, or re-requested after our review with no live session; at most `review.inbox.max_parallel` reviewing at once). `--wait` polls like `pr wait` until there is one. `launch` writes `_cache/review-launch/PR-<n>.sh` (records its PID, then `exec`s `claude -n "review PR-<n>" "/android-review <n>"`) and opens it in a new terminal tab; a PR whose session is alive is never launched twice |
| `review measure --pr N [--mode pr\|workflow] \| stats [--repo owner/name] [--mode M] [--since-days N] --target APP` | Review precision (`precision.py`): `measure` matches the human inline comments of a merged or closed PR to our findings of earlier rounds (path, line ±3): `caught`, `caught_other_head`, `missed`, apart `unreviewed_head` and `before_review`; idempotent by comment URL. It runs by itself in `review finish`, at the end of `review wait` and in `pr finish`. `stats` sums per repository and mode: findings by severity, dismiss rate, event overrides, caught vs missed with the recall, tokens per run. Store: `~/.cache/android-workflow/review-precision/` (URL and verdict only) |
| `pr inbox [--once\|--wait] \| pr launch --pr N --target APP` | PR Watcher inbox (`pr_inbox.py`): `inbox` lists your own open PRs in this repository (forks reported once; drafts per `watch.inbox.drafts`) and returns which to `launch`: `--once` (the listener's first pass) every PR with no live watch, later passes only PRs never launched. A PR whose checkout has a live `WATCH-<n>` session or run files touched in the last 15 min is already watched. `launch --pr N` from the main checkout finds the branch's checkout (main, a worktree, or a new `wt-<branch>` worktree from `origin/<branch>`, bootstrapped), picks the ticket (that checkout's run, else the key in the branch or title, else `PR-<n>`) and opens `/android-workflow <ID> ["<title>"] --watch --pr N` in a new tab |
| `office [--target APP] [--no-open] [--prune [--days N]]` | Opens the one pixel-art office for every app and run (`hub.py`, in `~/.local/state/android-workflow/office/` or `$ANDROID_WORKFLOW_OFFICE_HOME`): a Project and a Workflow selector switch it in place. `--target` publishes that app's runs and opens it at its current run; `start`, `status` and `office` print `office_url`, the `file://` link (Cmd+click) that opens it at the app's current run, `office_message` (the `🏢 **Office:** <link>` line the host pastes as is) and, on stderr after the JSON, a banner with the same link; the app's `.ai/workflow/office.html` only points there. Every command keeps it current, and while a run is live a watcher (`live.py`) rewrites that run's `runs/<app>/<ticket>.js` between commands, so clocks, edited files and activity update in place. `--prune` drops runs whose app or run folder is gone (a removed worktree); `--days N` also past runs idle that long; `clean` drops an app's runs |
| `status`, `list`, `clean [--ticket ID \| --stale [HOURS]]` | Run housekeeping: one ticket, unfinished idle runs, or everything when nothing is given |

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
  once it was merged in). `"changed_files"` fails every finding in a touched file; `"all"` disables
  the waiver.
  `unverified` lint fails.
- **Shared build cache.** Every Gradle run the CLI starts in a worktree (gate, base build, device
  build, install) gets `--init-script ~/.cache/android-workflow/shared-build-cache.gradle`: a
  checkout-local build cache (`buildCache.local.directory` under `rootDir`) is pointed at the same
  folder in the main checkout (`gradle_cache.py`). `ANDROID_WORKFLOW_SHARED_BUILD_CACHE=0` turns it off.
- **Consumers.** Modules that reference a changed public declaration get compile and unit tests
  (up to `quality_gates.max_consumer_modules`, default 12).
- **Feature docs.** With `feature_docs.glob` recorded, a change under a doc's `covers:` path fails
  unless that doc changed too.
- **Toolkit integrity.** If the toolkit changes after `start`, the gate is `blocked`.

Defaults live in `DEFAULT_CONFIG` (`android_workflow/cli.py`); per-project overrides in `TARGET/.ai/android-workflow.json`.

### Autonomy

How much `next` decides alone lives in `autonomy`: a `level` preset and, next to it, any key that wins
over the preset. The developer's own `~/.config/android-workflow/config.json` (`$ANDROID_WORKFLOW_CONFIG`)
sets their default for every app, a project's `.ai/android-workflow.json` wins over it, and
`start --autonomy` wins for one run. `CLI autonomy --target APP` prints the result.

```json
{"autonomy": {"level": "autonomous", "open_pr": "ask", "critical_words": ["streak", "premium"]}}
```

| Key | careful | balanced (default) | autonomous | What it decides |
|---|---|---|---|---|
| `questions` | ask | ask | default | A Planner question that names its default (`(default: Star)`): ask, or take it; the PR lists what was assumed. A question with no default always asks |
| `partial_device` | ask | auto | auto | A PARTIAL device check: ask, or decide by code (every AC proved: PR ready with what the device did not verify; an AC nothing proved: draft) |
| `critical` | ask | ask | draft | The same on a critical change (risk high, payments, sign-in, `critical_words`): ask, or a draft PR naming what is open |
| `infra` | ask | ask | draft | The gate cannot run (Gradle failed twice, disk full) or no device boots: ask, or a draft PR saying so |
| `device_wait` | ask | ask | auto | No device after `device.wait_max_seconds`: ask, or move the visible AC to JVM renders when a probe allows, else a draft PR |
| `open_pr` | ask | auto | auto | Open the PR when the run passes, or wait for `CLI approve --target APP deliver` |
| `merge` | ask | auto | auto | The PR Watcher merges an approved, green PR, or tells the developer; `watch.auto_merge`, when set, wins |

No level changes these: credentials never leave the machine, nothing is force-pushed, hooks are never
skipped, a PR round pushes nothing the developer did not see, a phone's USB-debugging prompt and a
question with no default still go to the developer, and an android-review keeps its own posting rules.

Optional overrides read by the newer commands (all may be left out):

| Key | Default | Used by |
|---|---|---|
| `device.avd` | none: phones, then tablets, then TV/Wear, from `emulator -list-avds` and each AVD's `config.ini` | `emulator`: the AVD, or a list in order of preference, to open first; AVDs left out (new ones included) follow, phones before tablets and, of each kind, images without the Play Store first; an emulator adb still calls `unauthorized` a minute after it started is closed and the next AVD tried |
| `device.emulator_headless` | `false` (a window you can watch) | `emulator`: `true` starts it with `-no-window` |
| `device.boot_timeout_seconds` | `300` | `emulator --wait` |
| `device.flow_timeout_seconds` | `180` | `device replay`: one flow's time limit (the only cap on a clip's length: raise it for a long behavior) |
| `device.host_recording` | `true` | `device replay` on an emulator: the CLI records the screen through the emulator console and cuts each `startRecording`…`stopRecording` clip from Maestro's step times (`video.py`), with each tap drawn; `false` (or `AW_HOST_RECORDING=0`) leaves recording to Maestro |
| `device.demo_mode` | `true` | replays and hand captures: SystemUI demo mode (12:00, full battery and signal, no notification icons), turned off after; `AW_DEMO_MODE=0` too |
| `device.show_touches` | `true` | replays and hand captures: Android's touch dots on, restored after (an emulator's injected taps have no size, so the cut draws them); `AW_SHOW_TOUCHES=0` too |
| `device.perf_trace` | `true` | `device replay` on a performance ticket: each flow runs alone with `atrace` of the app (`-a <application id>`), and `replay.json` gets each flow's Compose numbers (`compose`: recomposition passes, recompose and apply ms, per section) and, once base and new build both ran, `compose_vs_before`; the trace is kept as `compose-trace.txt.gz` |
| `device.after_budget_seconds` | `300` | `device replay`: `over_budget` in `replay.json`, and the Device `after` agent's pace (a guide, never a stop) |
| `device.budget_minutes` | `0` (no limit) | `next`: device time per run, every round together (a review: per review round); past it no device round starts, and a round already running gets 5 more minutes to finish the check in hand before device commands answer `budget_spent` |
| `team.max_parallel` | `3` (1–3) | `team`: how many Implementers may work at once |
| `skills.max` | `4` (1–8) | `skills`: how many skills the Implementer reads |
| `watch.auto_merge` | `true` | `pr`: merge when ready; `false` stops at "ready to merge" |
| `watch.require_review` | `true` | `pr`: wait for an approving review before merging |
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
| `review.inbox.max_parallel` | `5` | `review inbox`: sessions still reviewing at once; a session that only watches its PR does not count |
| `review.inbox.terminal` | `auto` (iTerm when it runs there, else Terminal.app) | `review launch`: `terminal`, `iterm`, or `command` |
| `review.inbox.command` | none | `review launch`: with `terminal: command`, a shell command with `{script}` that opens a tab running it |
| `review.inbox.agent_command` | `claude -n {name} {prompt}` | `review launch`: the agent session started in the tab (`{name}`, `{prompt}`, `{pr}`, `{target}`) |

Set `ANDROID_WORKFLOW_NO_WATCH=1` to keep the office from starting its background watcher (the tests do,
and point `ANDROID_WORKFLOW_OFFICE_HOME` at a throwaway folder).

## Tests

```bash
python3 -m unittest discover -s tests
```

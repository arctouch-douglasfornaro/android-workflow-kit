# What the CLI decides

The orchestrators (`skills/android-workflow`, `skills/android-review`) act on what `CLI next` and
`CLI review next` return and never re-derive these rules. This page is for people who maintain or
tune the CLI. The code wins where the two differ.

## Topics

**The loop and the driver**

- [android-workflow (`android_workflow/decide.py`)](#android-workflow-android_workflowdecidepy)
- [The orchestrator logs a returned agent and asks for the next step in one call](#the-orchestrator-logs-a-returned-agent-and-asks-for-the-next-step-in-one-call)
- [One driver per run, held by a claim](#one-driver-per-run-held-by-a-claim)
- [A script drives the ticket, not an orchestrator session](#a-script-drives-the-ticket-not-an-orchestrator-session)
- [A driver bug ends the run as `crashed`, and the session takes it over](#a-driver-bug-ends-the-run-as-crashed-and-the-session-takes-it-over)
- [The driver's contract with the CLI is tested from the CLI's side](#the-drivers-contract-with-the-cli-is-tested-from-the-clis-side)
- [A ticket can be a pasted text with no number](#a-ticket-can-be-a-pasted-text-with-no-number)
- [Codex launches use the role's profile](#codex-launches-use-the-roles-profile)
- [GitHub Copilot: the chat drives, and nothing depends on it staying open](#github-copilot-the-chat-drives-and-nothing-depends-on-it-staying-open)
- [Host commands for an agent in the Codex sandbox](#host-commands-for-an-agent-in-the-codex-sandbox)
- [A driven run shows itself in the terminal, not through the session](#a-driven-run-shows-itself-in-the-terminal-not-through-the-session)
- [The run's progress: a pane in Claude Code, a config for the chat](#the-runs-progress-a-pane-in-claude-code-a-config-for-the-chat)
- [Run files](#android-workflow-run-files)
- [Stage log and tokens](#android-workflow-stage-log-and-tokens)
- [A route without the Device is checked against the diff](#a-route-without-the-device-is-checked-against-the-diff)
- [Delivering from artifacts and continuing to watch](#delivering-from-artifacts-and-continuing-to-watch)

**Setup, skills and the base commit**

- [Setup suggests the kit options a project has not configured](#setup-suggests-the-kit-options-a-project-has-not-configured)
- [Setup keeps an accepted profile current by code](#setup-keeps-an-accepted-profile-current-by-code)
- [Android skills](#android-workflow-android-skills)
- [New untracked files under `src/` are the change](#new-untracked-files-under-src-are-the-change)
- [A build that writes the change's files runs away from them](#a-build-that-writes-the-changes-files-runs-away-from-them)

**Gate, builds and concurrency**

- [Concurrency and devices](#android-workflow-concurrency-and-devices)
- [Build faults that are not the change rerun on their own, and what the developer must do is said early](#build-faults-that-are-not-the-change-rerun-on-their-own-and-what-the-developer-must-do-is-said-early)
- [A gate fix round that changes nothing reruns the gate once before the draft](#a-gate-fix-round-that-changes-nothing-reruns-the-gate-once-before-the-draft)
- [A check that fails two rounds in a row makes the next fix test its premise](#a-check-that-fails-two-rounds-in-a-row-makes-the-next-fix-test-its-premise)
- [The agents' Bash calls that never end are refused before they run](#the-agents-bash-calls-that-never-end-are-refused-before-they-run)
- [A review starts both APK builds with the Planner whenever the PR changes app code](#a-review-starts-both-apk-builds-with-the-planner-whenever-the-pr-changes-app-code)

**Device, renders and performance**

- [JVM renders](#android-workflow-jvm-renders)
- [Video evidence](#android-workflow-video-evidence)
- [Performance tickets](#android-workflow-performance-tickets)
- [A replay reruns a failed flow only when the failure may not be the flow's](#a-replay-reruns-a-failed-flow-only-when-the-failure-may-not-be-the-flows)
- [Forced scenarios: patched for one build call, reverted in that call](#forced-scenarios-patched-for-one-build-call-reverted-in-that-call)
- [A device AC is written off only with what was tried](#a-device-ac-is-written-off-only-with-what-was-tried)
- [The Device stage reads what the app leaves in the system](#the-device-stage-reads-what-the-app-leaves-in-the-system)
- [`device again` instead of a spawn in an option](#device-again-instead-of-a-spawn-in-an-option)
- [The Android CLI is probed once per binary](#the-android-cli-is-probed-once-per-binary)
- [A render state can be an existing @Preview](#a-render-state-can-be-an-existing-preview)
- [Static render states draw in layoutlib, Robolectric keeps what it alone does right](#static-render-states-draw-in-layoutlib-robolectric-keeps-what-it-alone-does-right)

**The PR and its watch**

- [A ready PR gets the project's team as reviewers and assignees](#a-ready-pr-gets-the-projects-team-as-reviewers-and-assignees)
- [The workflow never undoes what the developer changed in the PR description](#the-workflow-never-undoes-what-the-developer-changed-in-the-pr-description)
- [The PR checklist is ticked from the Reviewer's proof, never the author's](#the-pr-checklist-is-ticked-from-the-reviewers-proof-never-the-authors)
- [A session hands its own PR watch over only to a live tab, and otherwise keeps it](#a-session-hands-its-own-pr-watch-over-only-to-a-live-tab-and-otherwise-keeps-it)
- [A finished PR ends its session, launched or started by hand](#a-finished-pr-ends-its-session-launched-or-started-by-hand)
- [AI comments posted from a person's account](#ai-comments-posted-from-a-persons-account)
- [PR listeners can run without a task board](#pr-listeners-can-run-without-a-task-board)
- [A company's GitHub is found by evidence, and a PR that cannot open is named](#a-companys-github-is-found-by-evidence-and-a-pr-that-cannot-open-is-named)

**Android review**

- [android-review (`android_workflow/review.py`)](#android-review-android_workflowreviewpy)
- [Review-rule candidates are collected from a cursor and grouped over everything kept](#review-rule-candidates-are-collected-from-a-cursor-and-grouped-over-everything-kept)
- [The review watch is the run's loop, and the agent's own draft edits do not hold the post](#the-review-watch-is-the-runs-loop-and-the-agents-own-draft-edits-do-not-hold-the-post)
- [A follower process keeps a reviewed PR followed after its session stops](#a-follower-process-keeps-a-reviewed-pr-followed-after-its-session-stops)
- [Review driver pilot ends at a local draft](#review-driver-pilot-ends-at-a-local-draft)
- [`delta` and `perf stability` in a PR review](#delta-and-perf-stability-in-a-pr-review)

**Autopilot**

- [The autopilot is a Python supervisor, not an agent session in a loop](#the-autopilot-is-a-python-supervisor-not-an-agent-session-in-a-loop)
- [A ticket whose session ended with no PR starts again by itself](#a-ticket-whose-session-ended-with-no-pr-starts-again-by-itself)
- [The autopilot can follow open PRs itself (opt-in); by default each PR has its own session](#the-autopilot-can-follow-open-prs-itself-opt-in-by-default-each-pr-has-its-own-session)

**Retro, cost and dashboard**

- [Run cost](#android-workflow-run-cost)
- [Retro guard](#android-workflow-retro-guard)
- [Attempt reasons and deterministic device checks](#android-workflow-attempt-reasons-and-deterministic-device-checks)
- [The retro records when the Mac slept during a run](#the-retro-records-when-the-mac-slept-during-a-run)
- [Agents keep their own gripes, and the CLI counts what their transcript shows](#agents-keep-their-own-gripes-and-the-cli-counts-what-their-transcript-shows)
- [The dashboard reads the retro records and borrows names from the office](#the-dashboard-reads-the-retro-records-and-borrows-names-from-the-office)
- [A run's cost is its own sessions, and a question is recorded once](#a-runs-cost-is-its-own-sessions-and-a-question-is-recorded-once)
- [Dashboard usage by stage and attempt](#dashboard-usage-by-stage-and-attempt)

## android-workflow (`android_workflow/decide.py`)

level `full` for high risk or complexity, lifecycle/room_migration/workmanager surfaces or a
payments/auth ticket; express picked by code for a look-only change (a color, text, size or icon word, no behavior word, at most 2 likely source files, low risk, not a bug): no Planner, no new test, a standard-tier review, `--proofs render` for its AC, a 180 s device check and no base build unless its APK is cached; Planner unless express; a team for 2+
independent parts and 4+ files (`update-spec --parallel-parts/--parallel-files`); gate and
Reviewer together, one fix round for both; a draft after the third red gate in a row, a review
still blocking after one fix, the second device FAIL in a row, a BLOCKED device, the device budget
spent when the developer set one (`device.budget_minutes`, default 0 = no limit, every Device round
together: no round starts past it, a round already running gets 5 more minutes to finish the check
in hand, then the CLI writes a PARTIAL/BLOCKED report of what was verified) or a fix round that changed nothing (in a PR round: `ask_user`, push nothing, never a draft); an approved review kept
when only formatting changed since; a device route for `ui`, navigation, lifecycle… and for `audio`
and `analytics` (an AC about sound or events adds them back whatever the Planner's list says); the
base build only for a visual change; the device `before` only with a passed base build and a
device, else a late `before` that replays the `after` flows on the base APK; a Device PASS
only on flows replayed for the current source (or `Maestro: unavailable — <why>`); a PASS with
Anomalies, or `PARTIAL`, is decided by `autonomy.partial_device` (by code on the default level: ready when
every AC is proved, else a draft; a critical change asks the developer); no device → an emulator is started for the run, and
`finish --skip-device "<reason>"` only when there is no SDK or AVD to start one.
The gate itself: formatter (fixing first when it can), then compile, unit tests, detekt and lint
for the touched modules in one build, plus compile and unit tests for modules that use a changed
declaration, a secret scan, and the developer's local review rules on the lines the change adds
(see Review rules: a `block` rule fails the gate as `G-rules`, a `warn` one is only reported). Lint or format findings only in files the change does not touch,
and Android lint findings on lines of a touched file that the change did not write, are
**waived** and disclosed in the PR; never "fix" a waived finding: it widens the diff. A step `--continue`
left `not_run` behind a waived task (app lint checking its libraries) runs again alone with that task
excluded (`-x`), so a failure outside the change never hides the lint of the change. Gradle failing
by itself (a lock timeout, a daemon that died or ran out of memory, "Could not create service") is
retried once and never a fix round; still failing, `next` asks the developer. The gate and the
device APK build never build in the same checkout at once.

## android-review (`android_workflow/review.py`)

- **Attribution**: off by default. With `"attribution": {"enabled": true}` in `.ai/android-workflow.json`
  (`"review": false` turns it off for reviews only), the draft carries the host's line (`🤖 Generated with
  Claude Code`, no link) under the review body, every inline comment and every thread reply, shown in
  `review-draft.md` and posted with it. Off, the CLI drops any such line before posting. Agents never write it.
- **Ticket**: every Jira key in the title, body or branch is read into `RUN/ticket/` before the
  Planner; the Planner and the Reviewer both read it.
- **Run**: the change set is the PR's diff (no ticket-text Localizer), and nothing is implemented: no
  generic `plan.md`, no `implementation-notes.md`, no Implementer hand-over. A delta round keeps
  `review-spec.json` (no Planner) when the PR title, body and Jira keys did not change. A merged or
  closed PR marks the run completed.
- **Delta diff** (`delta_start`): the new head against the reviewed head. When the author merged or rebased on a
  newer base since, against the tree `git merge-tree` writes for the reviewed head with that base merged in: a
  plain diff listed everyone's merged work as the author's, and the Reviewer reviewed it again. A conflict leaves
  its markers in that tree, so the diff shows how it was solved. A git too old for `merge-tree --write-tree`
  falls back to the plain diff: too much to read is safer than too little. Commits of the default branch merged
  straight into a PR whose base is another branch stay in, since they are new there.
- **Untrusted head** (`untrusted_head`): the inbox never launched a fork, but `review start` typed by hand built
  one with no question. It now answers `untrusted` before the checkout for a fork or an added or changed symbolic
  link (an agent reading the worktree would follow it to a file outside). The developer's OK
  (`--allow-untrusted`) is kept in `review-state.json` for that head only, so new commits ask again. The
  developer's own PR is never asked about.
- **Copied code**: a new source file that is mostly a copy of a file the PR changed or deleted (a
  split, a legacy fork) gets `RUN/copy-diff/<name>.diff` (original at the base vs the new file); the
  Reviewer explains every divergence (intended, or a finding).
- **Local review rules**: the Reviewer also runs the developer's own ast-grep rules
  (`CLI rules check`, android-workflow SKILL → Review rules) on the lines the PR adds; a hit it
  confirms becomes a draft comment like any other finding, posted only with the developer's OK.
  The rules never go to the PR's repository.
- **Device** only when the diff changes UI: Android resources (`res/layout|drawable|values|…`),
  the manifest, `@Composable`/`@Preview` code, screen/view classes (never test sources: `src/test`,
  `src/androidTest`, `sharedTest`, `testFixtures`), or when the spec has an AC with
  `evidence: device` (behavior only a running app shows: an analytics event, a logcat side effect, a
  background job…), UI change or not. The Planner may waive it for a
  pure refactor pinned by tests (`device: skip` + reason in the spec), never for a resource or
  manifest change. The Reviewer can require it (`CLI review device --require`), which beats the
  waiver. `after` = PR head, `before` = the base APK replayed
  by code. No UI change → the review says "Device: not needed: no UI change". At most two
  Device rounds per review round, and `device.budget_minutes` of device time when the developer sets
  one (default 0, no limit): past either, the CLI records BLOCKED (or PARTIAL) with what was verified
  and the draft follows.
  **Carry-over:** in a delta round, a device PASS/PARTIAL of an earlier head is reused (T7 skipped, no
  APK builds) while the PR's commits since that head change no UI; the review says "PASS on abc1234
  carried over: the new commits change no UI" and the carried report still proves the device AC. A UI
  change since then, a force-push that dropped that head, `--require` or the Reviewer's
  `device_required` → the device runs again. So does any PR commit since that head when the device ran
  only for a behavior AC (`evidence: device` on a PR that changes no UI).
- **Reviewer tier** (round 1, from the diff only; the PR text never lowers it): standard when the diff
  has at most `review.small_diff_lines` (150; `0` = always strong) changed lines in at most 5 files and
  no risky area — DI (`@Module`, `@Provides`, `@Binds`, `di/`), Room/serialization (`@Entity`, `@Database`,
  `Migration`, `@Serializable`, `@SerializedName`, `schemas/`, ProGuard), navigation (`res/navigation`,
  `NavHost`, deep links), the manifest, Gradle/build logic, preferences/DataStore, `GlobalScope`,
  `runBlocking`, `CancellationException`, or a payment/auth word in a path. Otherwise strong.
  `pr-context.json` → `reviewer` keeps the tier and why.
- **Review panel** (`panel.py`, both workflows; the first full review only, never a delta): a risk score
  from the diff alone picks one Reviewer or two. Points: size (150+ lines 1, 400+ lines 2; 12+ files 1),
  each risky area 2 (manifest, navigation, build, persistence, DI, serialization, coroutine scope,
  auth/payment; at most 4), 3+ modules 1, subtle patterns in added lines (flows, Compose effects,
  lifecycle, threads; 1 each, at most 2), copied files of a refactor 1, a public declaration changed or
  removed 1. At `review.panel_threshold` (4) or more → two Reviewers in parallel, the first on acceptance,
  runtime, concurrency and errors, the second on lifecycle, Compose, architecture and tests; neither sees
  the other's work. In android-review the second one reads `pr-context.second.json`, a copy with no PR body and
  no comments from anyone: with the author's story in hand both Reviewers tend to miss the same thing. A lone first review calls a second Reviewer when it sets `second_opinion: true`, marks
  a blocking finding `inferred: true`, or lists `unverified_risk`. The second writes `review.second.json`;
  the CLI merges it into `review.json` (the first is kept as `review.first.json`): a finding both raised
  (same file, lines ≤3 apart, same problem) becomes one with `raised_by: 2` and the higher severity, one
  only the second raised joins as `R2-<id>`, an AC either proves unmet is unmet. In android-review a
  concern both raised makes the event `COMMENT` even with `approve_with_concerns`. `review.panel`:
  `auto` (default; GitHub Copilot has its own, see its section), `single` (never two, never escalates) or `always`. The stage log records why 1 or 2
  (`panel` row) and the merge (`merged` row).
- **Second Reviewer on another provider** (`review.second_engine`): two Reviewers of one model share its
  blind spots, so the second can run on the other provider (`other`: Codex under Claude Code and the
  reverse). It is not a subagent of the host: `next` writes `RUN/review.second.request.json` and names a
  background `CLI review second`, which runs the same `aw-reviewer` role headless (`codex exec`,
  `claude -p --agent`) with the entry's fields and the RUN path spelled out. The CLI checks the file it
  wrote, so the host's wait and merge stay as they were. A run that ends with no valid review falls back
  to the host's own subagent once (`status: fallback`), never a loop. The headless run has no sandbox and
  no approvals, like a subagent of the host: the Reviewer reads code and runs the CLI. It is not shown by
  name among the host's agents; its review carries `reviewed_by` and the `merged` row names the provider.
- **JVM renders** (same rules as android-workflow, *How visible AC are proved*): an AC with
  `evidence: render` in `review-spec.json` is static UI a render proves. All visible AC `render` and the
  render probe passed in the module → no device, no APK builds: `aw-media` mode `render` renders the PR
  head and judges it, and the draft says "Device: not run — PASS from JVM renders". Device AC too → the
  device runs and the renders run alongside (`with_agent`). No device → renders instead of "not verified".
  A Figma link in the PR or ticket → `fetch_design` first. `CLI render prefer --mode device` turns it off.
- **Media gate**: attachments are read only when the PR changes UI, an AC has `evidence: media`, or the
  device was required; otherwise `aw-media` does not run (`review-state.json` → `media_skipped`).
- **Media** carry-over: a delta round keeps `media-review.json` (no `aw-media`) when the spec was kept
  and every attachment is the same (link, status, SHA-256); any change runs the Media analyst again.
  The device is this run's own lease, as in android-workflow; with `device.dedicated` (default `true`) it is
  always an emulator the workflow started, never the developer's own emulator or phone.
- **CI** never holds the review: it is read once (`review ci`) and shown in the body (passed, failing,
  still running or none, an optional failure as info). The review never waits for it, never runs the
  local gate because of it, and it changes neither the verdict nor the auto post. A PR-template check
  left unfilled or a check still running does not stop the run.
- **Acceptance** is reconciled at draft time with what ran after the Reviewer: a device scenario
  `ACn …: PASS` proves an AC (FAIL makes it unmet), media shown proves it, and an attachment the tool
  could not download is marked "not checked", never held against the author. Each AC keeps its
  `source` (`pr_body` | `jira` | `template`; an AC with none whose text is a checked PR-template item
  is `template`). In `review.json` the Reviewer marks `on_base: true` on an unmet AC the base build
  fails the same way (a device line `ACn …: FAIL, also fails on base` does the same), and an AC that
  waits for a product or design answer gets `status: open` (or `question: "…"`): shown as ❓ with it.
- **Inferred findings are asked, not stated**: a finding the Reviewer marks `inferred: true` (reasoned, no line
  proves it) is posted as "Question: …" with its fix as "If so: …". An inferred blocker that the second
  Reviewer did not raise too becomes a `COMMENT` ("possible blocker to confirm with the author") instead of a
  REQUEST_CHANGES, and is a gap, so `post_mode: default` still waits for the OK. One both raised, or a possible
  security hole, stays blocking. Our own tickets (android-workflow) are unchanged: there it is fixed, not asked.
- **Verdict** — approve with comments unless the PR itself introduces a blocker: a blocking finding,
  a device FAIL, or an unmet AC the PR claims →
  `REQUEST_CHANGES`. Never from a PR-template item (listed only), a failure the base has too, or a
  device FAIL whose every failing scenario is on the base, nor from an AC the Planner marked
  `follow_up` (deferred by the ticket or the PR: ⏭️ in the body; media or render findings about it are
  at most concerns). An AC waiting for an answer → `COMMENT`; else `APPROVE`. CI never changes it. With
  nothing blocking, an unproven claim (⚠️) and a BLOCKED or PARTIAL device do not hold the approval: the body says what
  could not be verified. **Concerns and nits approve** (posted with it as comments;
  `review.approve_with_concerns: false` makes concerns `COMMENT` again). `review.max_event: "COMMENT"`
  caps what the CLI picks: `REQUEST_CHANGES` is then only the developer's `edit --event`. Own PR →
  always `COMMENT` (GitHub's rule). `review.allow_approve: false` → `COMMENT` instead of approve.
  `review.allow_request_changes: false` (a team that never blocks a colleague's PR) → `COMMENT` instead of
  `REQUEST_CHANGES`, and `edit --event REQUEST_CHANGES` is refused. The words follow the event: the first line
  reads "A few things I'd fix before this merges." and a blocker is labelled **Before merging:** instead of
  **Blocking:**; the config reason stays in the draft's `reasons` for the developer, never in the body. Under
  `post_mode: default` that COMMENT still waits for the OK, as the REQUEST_CHANGES it replaces would.
  `edit --event` rewrites the body's generated first line to match the new event.
- **Quiet delta round**: we already approved an earlier head and the delta Reviewer, the media and
  CI found nothing new (every earlier thread addressed, no device needed) → no CI wait and no second
  review: a draft with `Event: none` that only resolves our addressed threads after the OK, or `done`
  at once when there is nothing to resolve.
- **Body**: the headline, `verified` (what the Reviewer proved, with evidence), checks, device,
  acceptance, other notes. The device line says what ran: "before (base) and after (this PR)" only
  when both were captured, "after only; base replay missing (why)", or "BLOCKED — … not verified".
  A met AC with no text is left out.
- **Comments**: at most `review.max_inline_comments` inline (default 10, max 15), blocking first,
  then concerns, then nits (prefixed `nit:`; `review.nits_inline: false` moves them to the body); a comment off the diff's lines or past the cap goes in
  the body under *Other notes*. A finding with a valid `suggestion` carries GitHub's suggested-change
  block (the author's "Commit suggestion"); one the CLI cannot apply (off the hunk, >10 lines,
  overlapping, no change) is posted as the text fix and listed under `suggestions_as_text` in the draft result.
- **Captures in the review** (`review_evidence.py`, `review.attach_evidence`, on by default; `upload_media: false`
  wins): a capture goes up only when it proves a problem of this PR: an AC the device or the renders saw fail (not
  one the base fails too), or a render finding that names its frames. A nit, a PASS or a clean approval uploads
  nothing. The AC finds its captures through the flow's `# aw-ac:` and the names on its line of the device
  report; a `video` AC shows its clip, a `still` one its screenshot, next to the base's when there is one. A finding
  with that `ac` carries it under its inline comment, else the body does. GitHub's review API takes no file, so
  `post` uploads through one PR comment (`gh pr comment --attach`) and reuses its URLs, which render as images and
  players in inline comments and bodies too. `RUN/media-uploads.json` keeps each URL by hash (a retry uploads nothing
  twice), the draft id covers the files' hashes (a capture taken again is a new draft), and a failed upload
  posts the review without media (`evidence_failed`). The PR author's media is never uploaded again.
- **Redraft**: a draft records what it was composed from (spec, `review.json`, media, device report and
  captures, gate, render, CI verdict and check states); when any of it changes after the draft (a device
  run the developer required late), `next` returns `draft` again and names what changed. An `edit`
  keeps that record, so an edited draft is redrafted only when a check actually changed; that redraft
  carries the developer's comment and thread edits (by finding and thread, not by C1/R1/T1) and reports
  `edits_kept` / `edits_not_kept`: an edited body or event is composed again, since both summarize the
  checks. `draft` run again on unchanged checks starts over with no edits.
- **Auto post**: `next` returns `post` instead of `ask_user` when the draft is APPROVE or COMMENT (with its
  concerns and nits as comments) and its `gaps` is empty (CI is not one): the device
  PASS when the PR changes UI (or the Planner's waiver), no AC `unverified`, `unmet`, `unchecked` or
  `open`, and no security finding. REQUEST_CHANGES, any gap, a draft the developer edited on this head
  (`touched` carries over a redraft) or `review.post_mode: manual` keeps the `ask_user`, whose `why`
  lists the gaps.
- **Post mode** (`review.post_mode`, `review.inbox.post_mode` for inbox sessions): one setting with
  three values instead of more booleans. `default` is the rule above; `manual` asks for everything
  (the old `auto_post: false`, still read when `post_mode` is unset); `full` posts every draft and
  every reply batch the agent proposed, a possible security finding included. It holds one thing: a draft
  or batch the developer edited after being asked (they are in the loop, so their OK posts it). An inbox `post_mode` wins over the project's
  for the sessions it launched, so a developer can run unattended tabs fully automatic or fully
  manual without changing how their own reviews post.
- **Post**: one review via `POST /repos/{o}/{r}/pulls/{n}/reviews` pinned to the reviewed commit;
  refused when the draft changed since the OK, was never shown (`next` returning it with `show`, or
  `review shown`; every `edit` or redraft resets it), a check changed after the draft (`inputs_changed`)
  or the PR head moved. The PR is never merged from this mode.
- **Others, read again at the post**: the review reads the PR once at the start and the post can come an hour
  later, so `post` reads it again. A new comment from a person (`seen_comments` in `pr-context.json`; bots, our
  own comments and an approval's text do not count) refuses the post and resumes the Reviewer on `new_comments`,
  at most twice per head so a busy PR still gets its review. A review that comes out the same keeps its draft id,
  and an OK already given for that id stands (`approved_draft`). Another person's open change request
  (`latestOpinionatedReviews`) turns our APPROVE into a `COMMENT` that names them: an approval next to it reads as
  overruling a colleague. It never adds a REQUEST_CHANGES, and an `edit --event APPROVE` after it is posted.
- **Others' comments**: `pr-context.json` carries `other_threads` (inline threads others opened, open
  first, max 40) and `discussion` (PR comments and review bodies, max 30). A finding may repeat a point
  from one of them with more detail (`thread` → the comment links it); `replies` (agree, disagree,
  still_open, addressed; max 5) are listed in the draft under *Replies in others' threads*, posted as
  thread replies right after the review with the same OK (`edit --drop R1` / `--set R1 "text"`),
  recorded as they land (a retry never posts twice) and never resolve the thread.
- **Resolving threads**: only threads **we opened**, only with the developer's OK, never on a thread
  of another reviewer. Two ways: (1) a delta round — the Reviewer marks each of our earlier threads
  `addressed`; the addressed ones are listed in the draft under *Threads to resolve* and resolved
  right after the review posts; (2) the watch — `aw-pr-watcher` mode `review` proposes `resolve` for a
  thread that is settled (the author was right, or the head confirms the fix); it is resolved right
  after its reply lands, never when the reply failed or the item is `ask_user`. Each resolution is
  recorded as it lands (a retry never resolves twice); a failure (no permission) is reported, never
  fatal. On the developer's own PR (android-workflow) threads are still never resolved by us.
- **Replies** (watch): the inbox is the last comment of every open thread we took part in when it is
  not ours (bots left out), plus top-level comments/reviews that @mention us after our first review.
  One batch per round, posted only with the approved id: a thread reply in the thread, a quoting PR
  comment otherwise. Each posted reply is recorded at once (a retry never posts it twice); dropped and
  skipped items are handled; `ask_user` items stay open until the developer answers.

Config, per project in `.ai/android-workflow.json`:
`{"review": {"max_inline_comments": 10, "allow_approve": true, "allow_request_changes": true, "media_max_mb": 100,
"nits_inline": true, "approve_with_concerns": true, "max_event": null, "auto_post": true, "post_mode": "default",
"attach_evidence": true, "panel": "auto", "panel_threshold": 4}}` (`panel` and `panel_threshold` also apply to android-workflow).

Attachments of a private repo download through the signed URL GitHub renders in the PR's
`body_html` (`private-user-images…?jwt=`); the plain `user-attachments` link answers a login page.
Every `CLI review edit` is logged in `review-decisions.jsonl`: dropped and rewritten comments by
severity with their text, the event override (from, to and the computed reasons) and the body diff:
the measure of which findings developers find useless. The watch also logs as `missed` each comment
the developer writes on the PR by hand after our post (inline, review body or PR comment): what the
review did not catch.
Precision (`precision.py`): each round's findings go to the run's `review-findings.jsonl` (android-review
on post, pinned to the head; the workflow's Reviewer when T6 is logged, with no head). When the PR is
merged or closed, every human inline comment (no bot, reply, PR author, or review whose id we posted;
never matched by signature) is matched by path and line ±3 against findings of rounds older than it:
`caught` / `caught_other_head` / `missed`, plus `unreviewed_head` (android-review never saw that commit)
and `before_review`, both outside the recall. Idempotent by comment URL in
`~/.cache/android-workflow/review-precision/`; `CLI review stats` sums them per repo and mode. A run with
no ledger (from before it existed) gets one round rebuilt from review.json and the first post.
- **Inbox** (`review_inbox.py`): the listener never reviews and reads no PR title, body or code; it
  launches one ordinary `/android-review N` session per PR in its own terminal tab, so every draft and
  OK stays in that PR's session. Drafts, forks, bots and authors outside `review.inbox.author_associations`
  are reported once, never launched (launching builds the PR's code locally). `review finish` / `pr
  finish` stop a session by the PID its launcher recorded only when that process is older than the PID
  file (a reused PID is not ours); a session started by hand has no PID file and is found by its working
  folder (*A finished PR ends its session, launched or started by hand*).
- **New round from the inbox** (`review_inbox.due`): a PR we already reviewed gets a new session (none
  alive) when GitHub shows something new since our latest review round: the head moved past the commit
  we reviewed, or our review was requested again after it. Read from GitHub on every poll, not from the
  inbox having seen the PR leave the list and come back: an assigned or team-requested PR never leaves
  it, and a listener that was off (autopilot started daily) missed the gap, so those PRs were never
  reviewed again. Never while our latest approval or change request is an approval (reported once per
  head and request; `/android-review N` starts one by hand); a dismissed approval counts as none. The
  query uses `reviews(author:)`, not `latestReviews`, which leaves out a reviewer whose review is asked
  again; an empty COMMENTED review is a thread reply, not a round. Each round launches once (head and
  request time recorded at launch), so a session the developer stopped is not reopened for the same round.
- **Worktree**: the PR head is always checked out in its own worktree, never in the developer's checkout.

## android-workflow: Concurrency and devices

Overlaps that cannot race on the working tree are safe: Planner and Implementer with the base build
(it builds the base commit in its own checkout, `~/.cache/android-workflow/base/<repo>/`, never in
TARGET) and the emulator boot, the Implementer with the `before` capture, the gate with the Reviewer,
Implementers of a team with each other (one owner per file).

**A ticket never works on another one's branch**, whatever its id looks like. `feature_workspace.py` used to
check only ids shaped like `ABC-123`: any other id, in a checkout on somebody's branch, committed there and took
the uncommitted work along. Now every branch carries its ticket's id, and a checkout on any other branch gives the
ticket a worktree. A key counts as a whole word (`ABC-1` is not `ABC-12`). Any other id can be an ordinary word
of a branch name, so the exact name is needed, or the ticket's own run in that checkout.

**Two runs at once** (two tickets, two worktrees) share the machine, and the CLI keeps them apart:
- heavy builds (gate, base build, Device build) take one of `execution.max_parallel_builds` slots
  (default 2; `ANDROID_WORKFLOW_BUILD_SLOTS`) and wait for a free one, logged in the stage log. The
  waiters queue (`locks/build-queue.json`) by priority: the Device build, a forced scenario's build and
  the install task first (an agent sits on the device stage waiting), then a fix round's gate and the
  base build (shared by every run on that commit and needed by each `before`), then a first gate and
  the compose reports. Ten minutes of waiting moves a build up one priority, so a first gate is never
  starved. Agents that look like they are waiting for a device are often waiting for a build slot instead.
  The slots stay at 2 (the CPU is already saturated) and the order changed, and `next` (`build_wait` in a
  wait answer), the office desk and a T7 `waiting` row now say a run waits for a build slot;
- a run whose AC only shows on a tablet asks for one (`update-spec --device-kind tablet`, review-spec
  `device_kind`, or the Device's `CLI emulator --wait-free --for tablet`): `claim` starts a tablet AVD,
  closes an idle phone of a full pool to make room, or waits for the run holding the tablet; with no
  tablet AVD, `next` asks before one is created (default no);
- one base build per repository at a time; its APKs are cached by base commit, so the second run on
  the same base gets them at once. New branches start from today's base (`daily_base.py`): before it,
  each worktree started from the tip of the moment, so a day of five tickets meant five base commits,
  five base builds and Gradle state shared by none. The pin moves forward, never back, only when a
  ticket needs newer code: a commit merged after it names the ticket, a file `plan.md` names changed
  on the base branch (checked once after the Planner, when the branch has no commit yet and a
  fast-forward is safe), or an agent asks (`CLI base refresh`). A branch with commits of its own is
  never moved here: merging the base branch is `pr sync`'s job;
- each run has its own device: the first time it needs one it leases a ready device nobody uses (an
  emulator already open, a phone), else one more emulator starts just for it, up to
  `device.max_emulators` (default: one per 12 GB of memory, 2 to 4; AVDs in `device.avd` order (a name or a list), then phones before tablets; a busy or failing one falls back to the next AVD that is not
  running, else a second copy runs `-read-only` once the first has booted); past that, `next`
  answers `wait_device` naming who holds each device. `device.dedicated` (default `true`): only
  emulators the workflow started are leased, never the developer's own emulator or phone; one another
  run gave back is still reused. `false` (or `ANDROID_WORKFLOW_DEDICATED_DEVICE=0`) lets a run lease an
  emulator already open or a phone. A run holds its device only while it is on it: the `next` that
  answers anything else (the Implementer, the gate, the review, a question, delivery) gives it back
  (a command still installing keeps it until it exits) and the emulator stays open for whoever needs
  one. The next device step asks for the same device first, else another of the same AVD, else any free
  one; a `before` captured on another model is set aside and replayed on the new device, so the PR pairs
  like with like. A leased emulator that dies, or is not booted after `device.boot_stall_seconds`
  (360), is closed and replaced. `emulator --stop` closes only what this run held: an emulator another run
  holds is refused by name;
- the Device APK is built before the device is held (`CLI device build`, started with the gate):
  holding the device costs an `adb install`, not a Gradle build;
- with 3 or more runs, keep `max_parallel_builds` at 2 (or 1) and close Android Studio: a cold
  build of a large app per run, plus emulators, swaps the machine.

## android-workflow: JVM renders

Decided by code in `CLI next` (`android_workflow/render.py`), zero tokens. `--no-device` turns the
device off, never the renders: the module probes still run while the Planner reads, so a `render` or
`interaction` AC is proved on the JVM in a run with no device. A **render** draws a
composable with Android's real graphics in the unit-test JVM (Robolectric `GraphicsMode.NATIVE` +
`captureToImage`), in 1–3 minutes, with no emulator: the generated test lives in `RUN/render/` and joins
the module's test sources through a Gradle init script for that one call, so the repository is never
written and the source fingerprint never moves. A render state may also run **steps** (`interaction`):
click, long click, type, clear, swipe, scroll to, advance the test clock, assert shown or gone, and
`capture`, each frame `<state>-<capture>.png`. The steps are data the CLI turns into Compose test calls,
never Kotlin the agent writes; the agent's only code is the composable call and `declarations` (fakes and
sample data, top level, no imports). It proves what one screen does under input; navigation, the system,
real time, the network and other windows (a Dialog draws in its own window, outside the capture) stay
on the device.

- **Off** until `CLI render probe` passed in a module within `render.budget_seconds` (240): with no probe
  on record every route is the device, exactly as before. The probe result lives in
  `.ai/android-workflow.json` → `render.modules`; `render.base_class`, `render.rule`, `render.theme`
  (`{"wrap": "AppTheme(darkTheme = $DARK) { $CONTENT }", "imports": [...]}`) and `render.qualifiers`
  come from Setup.
- The Planner's `--proofs` (one per AC: `unit | render | interaction | device | both`) decide the
  **route**; `interaction` routes like `render` (its AC are in `render_ac`, listed again in
  `interaction_ac` for the Render analyst), and like `render` it falls back to the device when no probe
  passed in the module:
  - `render`: every visible AC is `render` or `interaction` and no runtime surface (navigation, deep link, permissions,
    lifecycle, notifications, WorkManager, Room migration, audio, analytics). No device `before`, no
    APK, no emulator; the Render analyst's verdict becomes `device-report.md` (`Proof: JVM render`) and
    its images go to `media/after/render-*.png`, so finish, the PR table and the office read it as usual.
  - `both`: device AC (or a runtime surface) and render AC. The device runs as before; the renders run in parallel (no wall
    time added) for the states it cannot reach. A failing render is a fix round (`R1`).
  - `device`: anything else, and whenever unsure.
  - No device at all (none free or no SDK) and renders on: the renders prove what a screen shows
    instead of nothing; device-only AC stay not verified (a PARTIAL the developer decides on).
- The developer overrides with `CLI render prefer --mode device|render|auto` (`device` = never render).
- A Figma link in the ticket → `fetch_design` once, and the Render analyst compares against it.

## android-workflow: Video evidence

- **Per AC, by the Planner.** `update-spec --evidence "video|still|events|none"` (one per AC; review mode:
  `capture` on each device AC of review-spec.json). Not given → `video.infer_evidence`: `events` for what
  cannot be seen, `still` for the look of one state (static terms, or "Opening X shows Y" with no
  stronger verb), `video` for input, navigation, timing and on doubt. A behavior marked `still` comes back
  as `evidence_warnings`. The Device spawn gets `evidence.by_ac`; flows name their AC with `# aw-ac:`.
- **Recorded by the CLI on an emulator.** Maestro's `startRecording` uses the device encoder, missing on
  many emulator images (`Encoder failed (err=-38)`, seen on the API 29 eval emulator), and a flow that
  fails before `stopRecording` leaves an unreadable file. The replay runs a prepared copy
  (`_aw-rec-<flow>.yaml`, same folder so `runFlow` resolves) whose recording steps are `evalScript`
  markers, records with `adb emu screenrecord` (host side) in 170 s segments, and cuts each clip from the
  markers' times in `commands.json` (same clock), joined across segments: no length cap but the flow
  timeout. A failed flow keeps `failure-<name>.mp4` (`failure_video`), never evidence on the new build;
  on the base build the partial clip is the before. A phone keeps Maestro's own recording.
- **Look.** Demo mode and `show_touches` around every replay and hand capture, restored after (a key that
  did not exist is deleted, not set to 0). Injected taps have no touch size, so the cut draws each
  `Tapping at (x, y)` from Maestro's log as a translucent disc for about 0.4 s.
- **Checked.** `replay.json` → `video_missing` (a flow that names a video AC filed no clip) and
  `video_unmapped` (no flow names it); never a replay failure, but `next` says to fix the flow. Retro
  counts the AC per capture and `device.video_missing`.
- **PR.** First upload: a markdown link that `gh --attach` uploads (GitHub already renders an uploaded
  asset link in a table cell as a player). `record` learns the URL from the link or, when `gh` wrote a
  bare URL, from the row's cell; one more `pr edit` then writes `<video src=… controls></video>`, and later
  deliveries write the tag directly.
- **Feedback rounds.** `deliver --keep-body` keeps the PR's prose, but a capture new or changed since its
  upload (`RUN/media-uploads.json`, by SHA-256) still goes up, or the PR would show the old clip after a
  fix. When one does, the screenshot table is rebuilt from the current captures; a row a person filled
  stays, and so does the rest of the body. Nothing new and nothing old: no `pr edit` at all.
- **The UI changed after the PR opened.** Only the current captures are evidence. A row the workflow wrote
  earlier leaves the PR when its capture is gone or was archived (`archive_stale_after`), and so does a
  `before` whose `after` was archived with no new one. The ledger cannot be the only proof that a row is
  ours: a worktree made again starts without it, and the old rows then passed for a person's. The row's
  shape (capture name, the alt text or player `pr_media` writes, a GitHub asset URL) tells instead. The
  prose needs judgment, so `deliver --keep-body` answers `description.check` whenever captures changed and
  the PR Watcher (mode `describe`) rewrites the sections that still describe the old UI.

## android-workflow: Performance tickets

- **Levels (`perf_level.py`).** One mode measured everything or nothing: a performance skill picked meant
  atrace, framestats, cold start, memory, medians and `perf stability`. A release/Macrobenchmark build can
  take hours and measure nothing (a slow build, a login that does not work in that build, emulators below
  the benchmark module's minSdk) and grow the PR with measurement-only wiring, while the cheap checks (a
  recomposition-count test, `perf stability`) find the cause. So the CLI now decides a level per ticket,
  at the point the spec and skills settle (`skills.select`, run by `start`, `update-spec` and each
  Implementer `started`), from the ticket text, the diff's changed lines, `plan.md` and the files touched:
  none (no `@Composable` change, no performance signal: nothing new runs), 0 (`@Composable` code with
  nothing frame-sensitive: cheap checks, wired later), 1 (the ticket names jank, scrolling, slowness or
  frames, or the diff or plan has a lazy list or grid, a pager, scroll/fling/nestedScroll,
  `animate*`/Animatable/transitions or image loading or decoding: today's full replay measurement and
  `perf stability`), 2 (the ticket asks for frame, startup or benchmark numbers or names Macrobenchmark).
  Level 2 needs a preflight (login in the benchmark build, the device's API level) that does not exist
  yet, so the effective level is capped at 1 and the reason says "no preflight yet". Giving level 1 to
  every UI, navigation or interaction ticket would measure most runs, at a high cost in device time, for
  tickets whose cause the cheap checks find. So level 1 needs a frame-sensitive signal, read from the
  diff's changed lines (a whole screen file that holds a LazyColumn the change never touches does not
  count), and its budget is 10 minutes. Level 2 reads only the ticket's own words (title, description,
  reproduction): the Planner's AC name frame p90 or janky frames on every performance ticket, and would
  otherwise make each one a benchmark ticket; the Planner raises the level with a reason when the ticket
  really asks for numbers. The level and its reason live in `ticket-spec.json` → `perf`;
  `flows._perf_ticket` is now "level ≥ 1", so every gate that used it (the gfxinfo `.sh`, the replay's
  trace and repeated runs, `perf stability`, the GPU device choice and the ask-before-creating-an-AVD
  question) follows the level.
- **Override and budget.** The Planner sets the level with `update-spec --perf-level N --perf-reason`
  (a reason is required; refreshes keep it, the way `skills --add/--drop` stay). Each level has a
  budget of device minutes (`perf.budget_minutes`, default 10/10/60): the replay adds what its repeated
  runs and cold starts took to `perf.spent_seconds`, and once the budget is spent it stops measuring and
  drops the level by one; a missing application id drops it too. The drop and its reason go in the
  perf report's first line and so in the PR. It never asks and never blocks, like the rest of
  performance.
- **Accounts on measured flows.** Level 1 reaches tickets that sign in, so the gfxinfo `.sh` that
  replaces a flow in a measured replay now meets flows with `# aw-account:`; the replay logs in the
  account of the yaml the `.sh` drives (an eval of a two-account ticket ran both flows as the last
  account logged in before this).
- **Old runs.** A spec with no `perf` (a run started before levels) keeps the old rule: a performance
  skill in `skills.json` is level 1, and no budget applies to it.
- **Instructions by level.** The long performance rules left the Planner's and Implementer's base prompts
  for `skills/android-workflow/performance.md`, which `skills.json` → `perf.read` names only at level 1+,
  so a ticket below it pays no tokens for them. The Macrobenchmark rules of level 2 wait in
  [`performance-level-2.md`](performance-level-2.md) until the CLI has the preflight: no run can reach
  them today. Nothing is added to the app (no dependency, no build file edit).
- **Runtime.** `atrace --async_start -a <application id> view gfx am` around each flow, `--async_stop -z`
  after; the text is parsed in Python (no trace_processor on the host). Compose's own sections
  (`Compose:recompose`, `Compose:applyChanges`, `Recomposer:recompose`…) are paired begin/end per thread.
  They count recomposition passes per frame, not per composable: per-composable sections need
  `compose-runtime-tracing`, which the workflow never adds. In a performance ticket the replay does not
  batch flows, so each flow's numbers are its own. Counts were identical across base and new build on
  the same flow; times moved about 20% in a single run, so a lone run is a hint, not a verdict.
- **Compile time.** `perf stability` compiles the changed modules with `--init-script
  compose-reports.gradle -Daw.composeReports=<dir>` and `--rerun` on each `compile<Variant>Kotlin` (a cached
  task writes no report), on the change and on the base checkout (under its lock and a build slot), and
  diffs `*-classes.txt`, `*-composables.txt` and `*-module.json`. Kotlin 2.x only so far (the Compose
  Gradle plugin); a Kotlin 1.x project fails the compile step and the Reviewer says stability was not
  compared. The Reviewer runs it (the host passes no new spawn field, so no SKILL.md change) and turns
  confirmed changes into findings; with strong skipping an unstable parameter matters only when a new
  instance reaches it each composition.
- **Repeated runs.** After the evidence run (which warms the app up), `device.perf_runs` (5) more runs of each
  flow, never recorded (their recording steps still become markers, so Maestro's encoder never fails them),
  each traced, with `gfxinfo framestats` (Flags 0 frames only: total from intended vsync, UI thread from
  input to sync queued, RenderThread from sync start) and `meminfo` (total PSS) read right after; medians,
  min and max go to `perf`, and `perf_vs_before` compares medians. A cold start is measured apart, the
  same number of times (`am start -W -S` of the launcher activity the package manager resolves).
- **Screen open.** The system's `launching:` slice exists only when a process starts, and `Displayed` was
  missing for an in-app Activity on API 29, so the time to open a screen is taken on the app's main thread:
  `activityStart` to the end of the first `Choreographer#doFrame` after `activityResume` (create to first
  frame; the tap and the system's part are left out). The first screen of a run is the flow's own
  `launchApp`, warm or cold as Maestro left the process, which changes the time several-fold, so it never
  counts. A Compose destination inside one Activity has no such mark: not measured.
- **Report and verdict.** `perf report` turns `perf_vs_before` into `RUN/perf-report.md` and the PR's
  `### Performance` section (`deliver`). A metric regresses only when its median is worse by both a
  percent and an absolute amount (`device.perf_thresholds`) **and** the change's best run is worse than
  the base's worst: a median can double while the two ranges overlap, which is noise. Frame metrics of a
  flow that drew fewer than 20 frames are never a regression (a deep link that draws one screen has too
  few frames for a p99). A regression makes `recorded_verdict` return `partial` for a device PASS, so the
  developer decides (the kit's rule: performance reports, never blocks). The Device copies the table under
  Evidence and lists the regressions under Anomalies; the Reviewer gets a performance checklist on a
  performance ticket; the Planner writes performance AC as an interaction plus what must not get worse.
- **Level 0: the cheap checks on every Compose change.** A PR template may ask the author to check
  recompositions. At level 0 (`@Composable` touched, nothing frame-sensitive) the Reviewer's
  `perf stability` runs and the replay traces each flow's evidence run on the base and on the change: no
  extra runs, no medians, no frames, no GPU device. The cost is the stability compile (the base checkout
  and its build cache are shared) and the lost batching of the replay (each traced flow runs alone, ~15 s
  of driver start per flow). One run per build is noisy, so a rise past `device.perf_thresholds` is a
  warning in the PR table and never a PARTIAL. `perf report` answers `ok` only when base and change were
  compared with nothing past the limits and no composable or class less stable: that is what ticks a
  checklist row about recompositions; stability alone, or no valid base, answers `partial` and leaves the
  row for the developer.
- **Valid base.** A base flow that did not pass stopped early, so its numbers measure another path; a base
  measured on another serial than the new build compares two devices. Either way that flow (or the cold
  start) has no Base: `perf_no_base` in `replay.json`, `no valid base: …` in the table, never a regression.
  Each replay result records its `serial` (a reused one keeps the device it ran on).
- **Device.** `perf_device` says emulator or physical; emulator numbers compare base and new build on that
  emulator only. A physical device is used only as the run's lease allows (`device.dedicated: false`).
- **Software or GPU rendering.** `perf_device.renderer` (`gpu`, `software`, `unknown`) is read from the
  device at measurement time (`perf.device_renderer`, read-only). The deciding signal is SurfaceFlinger's
  `GLES:` line, which names the host renderer ("Translator (Apple GPU)", "ANGLE (… Vulkan …)", or
  "SwiftShader"); getprop alone cannot say: on a Mac with a host GPU, emulators on API 29 and API 37 show
  `ro.hardware.egl=emulation`, `debug.hwui.renderer=skiagl` and `qemu.gles=1` while they draw on that GPU.
  getprop decides only when it is explicit (`ro.hardware.egl=swiftshader`, `*.qemu.gles=0`), then the
  emulator's `-gpu` flag, then config.ini (`hw.gpu.enabled=no`, `hw.gpu.mode` swiftshader*/guest; `auto`
  is `unknown`: the host decides at boot). Under software rendering, or with base and change on different
  renderers, the frame metrics (p50/p90/p99, jank, UI thread) leave the comparison and never regress
  (`perf_no_frames`, "No frames: software rendering" in the table); recompositions, screen open, cold
  start and memory still count. `unknown` keeps frames: nothing proves they are noise.
- **Jank on API 31+.** framestats carries each frame's `FrameDeadline` (two vsyncs: the renderer is
  pipelined), and a frame is janky past it, as gfxinfo's own "Janky frames" counts; the older format keeps
  "over one 60 Hz frame". On API 31+ a smooth scroll can have a p50 just over one 60 Hz frame: the old
  rule calls almost all of its frames janky, while gfxinfo and the deadline rule call almost none.
- **The device a measurement needs.** A performance ticket's device steps ask `claim` for
  `{"perf": true}` (`emulator.run_need`); `emulator --wait-free --for perf --min-api N` adds an API (a
  benchmark module's minSdk) and the run keeps it in `RUN/device-need.json`. A free device that fits comes
  first; none → an AVD whose config.ini fits starts when the pool may grow (`device.max_emulators` is
  unchanged), and with `--min-api` the run waits for a leased emulator that fits; else the run takes the
  closest free device and `fit.create_avd` names the AVD to create (system image, GPU flags, the
  sdkmanager/avdmanager commands), kept in `RUN/device-fit.json` for the report and the PR. A held device
  that does not fit is given back only while nothing was measured on it (base and change stay on one
  device). An emulator someone else opened is never restarted with other flags.
- **Creating an AVD needs the developer's yes.** The CLI never creates an AVD nor downloads an image. With
  `create_avd`, `next` answers `ask_user` (default no: measure without frame numbers): the one question of
  this flow, because a yes downloads several GB onto the developer's machine. Only an explicit yes runs the
  commands; a no, no answer or `autonomy.questions = default` → `emulator --new-avd no`, kept in
  device-need.json so the run never asks again and never blocks on it.
- **No escalation for measurement.** A performance ticket never asks the developer for a physical device,
  Layout Inspector counts or a remote flag toggle: frame timing runs on the leased emulator (this replay,
  plus a Macrobenchmark scenario when the project has a Macrobenchmark module, with the `EMULATOR` error
  suppressed, base then change on the same machine, labeled indicative); recomposition counts come from
  JVM/Robolectric Compose tests run on base and change; stability from `perf stability`; a flag the
  measured build needs comes from the app's debug-only override made available to the benchmark build
  type (none in the project → the Planner asks). These are agent instructions.
- **Benchmark modules.** A `com.android.test` module (Macrobenchmark, Baseline Profile) has no unit tests
  or Android lint, and with the baseline-profile plugin no debug variant: `gate` only compiles it, with
  `compileNonMinifiedReleaseKotlin` under that plugin and `compileDebugKotlin` otherwise, so the batch never
  fails on a task the module lacks. `perf stability` leaves it out (it draws no app composable).

## android-workflow: Android skills

Nobody asks for them: `start`, `update-spec` and every Implementer `started` refresh
`RUN/skills.json`, which names the skills each agent reads and why. The candidates are the app's own
skills (`TARGET/.ai/skills`, `.claude/skills`, `.agents/skills`) and the kit's (`skills/android/`). The
signals are the ticket text and surfaces, the likely files and the code already changed, and a failing
gate. A project skill on the same topic wins, and at most `skills.max` (4) go to the Implementer: each one
is read whole, on every round. The app's skills are never copied into the kit, which stays generic.

## android-workflow: Run files

Everything the run writes lives in `RUN` (gitignored, never committed): `ticket-spec.json`,
`change-set-map.json`, `plan.md`, `implementation-notes.md`, `gate-report.json`, `review.json`,
`device-report.md`, `pr-description.md`, `stage-log.md`, `stage-metrics.json`, `skills.json` and
`media/{before,after}/`; a team adds `team-plan.json`, `team-report.json` and
`slices/S<n>.md`. The PR Watcher adds `pr-watch.json` (its state: PR, replies posted, comments
handled, check verdicts), `pr-inbox.json` (the comments and checks to handle now), `pr-feedback.json`
and `pr-ci/` (failed CI logs). The shared cache is `TARGET/.ai/workflow/_cache/`, and `current.json` points
at the active ticket. A new ticket gets a new folder.

## android-workflow: Stage log and tokens

What a session writes, and when, is in `skills/android-workflow/execute.md` (*Chat log and telemetry*) and
`orchestrator.md` (*Completion is yours*). Why the CLI works this way:

- **One writer per round.** The orchestrator or the driver logs every `completed`; agents never run `CLI
  log`. Every `wait` on an agent carries `if_returned`, the exact `log` command, because a stage never
  logged leaves `next` waiting forever. A second `completed` of the same round (an older agent that still
  logs its own) merges into the first and is not counted twice.
- **`started` is a clock.** It starts the agent's time and lights its desk on the office page, which updates
  itself while the run is live. Setup's logs before `start` wait for that `start`, so they never land in the
  previous ticket's run. `--wait-seconds` keeps the time the developer took to answer out of the stage.
- **The transcript wins over a reported number.** When the host's transcript names the agent (Claude Code,
  Codex) the CLI reads its tokens from there, also while it works, and a different `--tokens` is kept as
  `tokens_reported`; `processed_tokens` adds up every request of the round (cached input included). An
  agent stage with no count from either gets a `warnings` entry.
- **A toolkit change since `start`** is noted in the stage log and fingerprinted again; the run goes on, and
  edits to role files or a skill never block the gate.

## android-workflow: Run cost

- **Measured at capture, from the transcripts.** The `tokens` that `log` keeps is the context size of an
  agent's last request: it fits the office's live figure, but it leaves out the orchestrator and the cache
  reads, and a run's sum comes out far below what the host processed. `retro capture` already runs at the
  end of every workflow, so it also adds up the run's requests (`usage.run_cost`) and keeps them as `cost`
  in `stage-metrics.json`. Resumes and actionable PR checks take a bounded snapshot too. The dashboard
  marks open runs partial and shows when the usage was last measured. `tokens` stays as it was: the office
  and `log --tokens` use it.
- **Each request once.** Claude Code writes a request once per content block with the same
  `message.id`; the last usage of that id counts, at the time of its first line.
- **Which session is the orchestrator's.** The main session that names `<this app>/.ai/workflow/<run>`.
  One session can serve several runs, so each request goes to the run named last before it; requests
  before the first mention go to that first run when they are at most 30 min before `start` (the
  skill loading and ticket reading come before `start`). A run of the same name in another app does
  not match: the mention must be under this app's folder.
- **Prices by TTL.** Claude Code's main session writes the cache with a 1 h TTL (2x the input price), its
  subagents with 5 min (1.25x). Pricing every write at 2x would overstate the subagents. The table lives
  in `usage.DEFAULT_PRICES`; `cost.prices_per_mtok` in the developer's or the project's config overrides a
  model or a kind. A model with no price keeps its tokens and is listed in `unpriced`, never priced as
  another model.
- **Codex** uses the transcript's token deltas after forked history and repeated counters are removed.
  Each new development start already has a UUID. The driver and detached Watcher carry it in prompts, and
  CLI actions associate interactive Codex threads with that UUID. Shared threads are measured once outside
  ticket totals. Logs without the UUID still use path attribution. The dollar and credit estimates use the
  respective Standard rate cards.
- **Development captures use the run ID.** Several starts of the same ticket may produce different PRs.
  Retro stores each start separately, and a salted ticket key joins them in the dashboard. A legacy snapshot
  with the same ticket and start timestamp is superseded when the run is captured again. Names still come
  from the local office index.
- **Live browser refresh is opt-in.** The exported dashboard is a portable snapshot. The live HTML
  opens a local file. Workflow captures replace the report alongside it, and the loader reads that
  file afresh on each visit. This lets the browser refresh without a server or permission to read
  raw transcripts.

## android-workflow: Retro guard

`retro guard` checks a kit change against every app checkout the office has seen. An eval's synthetic
app (`<state>/ws/<name>/<fixture>`, next to `<state>/evals`) is no app, even when that eval ran with
another `ANDROID_WORKFLOW_STATE_HOME`: otherwise the fixture's own names and ticket keys would flag
every new eval case.

## android-workflow: Attempt reasons and deterministic device checks

- **Why an attempt ran.** `stage.planner.retried` showed in many runs, and most of those were a Planner
  resumed after the developer's answer, or the Delivery agent finishing what `finish` drafted. Counting
  attempts could not tell that from rework, so each attempt now keeps its reason, read from how the
  previous round closed, and only `rework` makes `stage.<name>.retried`. `report` derives the signals
  again from each stored record, so a sharper rule applies to past runs; a record without reasons reads as
  `stage.<name>.repeated` and the improve skill keeps it on `watch`.
- **The retro missed the new build's replay.** `_replay` read `replay-after.json`, but the new build's
  replay is `replay.json`: no `replay.after.*` signal ever reached the report. Fixed, and the record now
  counts each failed flow's cause, so a recurring `step` or `device` failure has a name.
- **Checks over instructions.** A failure the run's own files can show is refused by code where it
  happens instead of a new line for an agent to read: a `runFlow` file that does not exist and a
  capture name two flows declare (refused before the flow takes device time), and a Device PASS on
  stills that are byte-identical under different names (a dark theme, a large screen or a rotation
  that never applied). The PASS has one way out, `Same capture on purpose: <names> — <why>`, for a
  screen that really does not change; the CLI message says so, so `aw-device.md` needs no new rule.

## A replay reruns a failed flow only when the failure may not be the flow's

`device replay` used to rerun every flow that failed on the new build. Almost every rerun failed again at
the same step (most often an assertion in the shared `_nav.yaml`), and those reruns took a large part of
the replay time. A `step` or `events` failure of a flow that never passed is now reported at once
(`retry_skipped`); a `device`, `timeout` or `app_crash` failure, or a step failure of an unchanged flow
that passed before (`flow-health.json` keeps `passed` per digest), still gets its one rerun. A flaky flow
is still caught: one that failed and then passes the next replay on the same build is marked `flaky`, as
before.

## A review starts both APK builds with the Planner whenever the PR changes app code

The head APK takes minutes to build. It used to start with the Planner only on a UI change; any other PR
started it after the Planner, so a device check that came up later (an event, a request header) waited for
the build. `review next` now starts the base build and the head APK with the Planner whenever the PR
changes code or resources the app runs (`runtime_change`: non-test `.kt`/`.java`, `res/`, the manifest). A
PR that only touches tests, docs, CI or build scripts still builds nothing early. A spec that later waives
the device leaves a build nobody installs: that cost is accepted for the minutes saved.

## The retro records when the Mac slept during a run

A stage that runs while the Mac sleeps looks far slower than it was, and a replay in it seems to ignore
its own timeout. On macOS, Python's `time.monotonic` stops while the Mac sleeps, so no timeout can fire,
while the stage log and Maestro's times use the wall clock and count the whole sleep. A replay now writes
`host_slept_seconds` when the wall clock runs 60 s or more past the monotonic one. `retro capture` reads
`pmset -g log` once a minute at most and records the sleep that falls between the run's start and its
capture (`host_slept_seconds`, signal `host.slept`). A timing comparison can then leave that run out
instead of blaming a stage. Nothing stops or retries because of a sleep: the run resumes as it was.
`AW_HOST_SLEEP=0` turns the `pmset` read off.

## A ready PR gets the project's team as reviewers and assignees

- `pr.reviewers` / `pr.assignees` / `pr.reviewers_count` live under `pr`, not `team`: `team` already
  means the Implementers the Tech Lead runs in parallel.
- Added when the PR is ready (opened ready, readied by `deliver`, or marked ready by hand and seen by
  the watch), never on a draft: a draft asking for review pings people for code that is not done.
- The CLI reads the PR first and adds only who is missing, so a redelivery or a second watch poll adds
  nobody twice, and a reviewer who already reviewed is not asked again (`pr rerequest` does that).
- `reviewers_count` picks at random seeded by the PR number: spread across the team, stable for one PR.
- A `gh` failure (an unknown login, no permission) is a warning in `delivery.json`: the PR is already
  open, and losing it over a reviewer list would be worse.

## Setup suggests the kit options a project has not configured

- `options.py` keeps a registry (key, since, what it does, how to guess a value). `setup` compares it with
  the project's `.ai/android-workflow.json` and returns `new_options`; reading a JSON file costs a project
  that answered everything nothing.
- The answer lives in the same config: a set key is configured, `options.declined` is never asked again,
  `options.later` comes back after a day. A key added to the registry later is new for every project,
  so it is asked on its own.
- The guess comes from the repo by code (CODEOWNERS for `pr.reviewers`) rather than from an `aw-setup`
  run: a full Setup for one key would cost more than the question.
- It never blocks: unattended review sessions call `setup` too, and only android-workflow asks.


## A conflict with the base comes before open comments

`assess` used to answer `respond` first, so a comment nobody could close (our own reply after the watch
state was lost, a review summary) hid the conflict for hours, and CI does not run on a conflicted PR
anyway. Now `sync`/`conflict` goes first and needs nobody's OK. The exception is uncommitted work in the
checkout, which `sync` never merges over: `respond` with `conflict: true`. A PR that is only behind still
answers its comments first. A merge left open by a session that ended is returned as the same `conflict`,
so the next session resolves it.

A resolved merge is pushed only on a green gate. The driver used to ignore the gate's answer, so a merge that
broke the build reached the PR. `pr sync --continue` checks it itself (the report's fingerprint is the code as
it is now), since a session without the driver runs the same command. The driver gives the Implementer three
fix rounds, then tells the developer once, leaves the merge open and tries again only when the code changes.

## The workflow never undoes what the developer changed in the PR description

- `pr body --section` keeps an image a person added to the section it replaces, never a capture row the
  workflow wrote or a tip inside an HTML comment: those came back as loose lines under the table.
- A capture row deleted from the PR's Before/After table stays deleted: when every capture of that row
  already went up to this PR unchanged (same hash in `media-uploads.json`) and the row is gone from the
  table, `pr_media.fill` leaves it out. A new or re-recorded capture for that row brings it back, since
  that is new evidence.
- `pr body --section` uses only the section's own text: the file is cut at the next heading of the
  section's level or above. An agent that copied the rest of the body after the section would otherwise
  paste every later section a second time. Cutting beats refusing: the section is still updated, and the
  rest of the PR keeps the text that is there now.

## The PR checklist is ticked from the Reviewer's proof, never the author's

- The Reviewer writes `review.json` → `pr_checklist` because it already reads the whole diff and the
  rules the project links; Delivery runs on a fast model and wrote the prose the boxes vouch for.
- `deliver` ticks `done` only with evidence, `device` only on a PASS device report and `performance` only
  when the measurement shows no regression: those two are proved after the review, so the Reviewer names
  the kind of proof and the CLI checks it at delivery.
- The item names stay in the project's template: the kit matches the Reviewer's rows by the item's text
  (link URLs and comments ignored) and recognizes no app-specific item.
- Optional blocks leave the PR by default: on most tickets nobody wants them, and a left-over block reads
  as an unfinished checklist. The Reviewer keeps one only when the ticket asks for it; a line the author
  filled in stays.

## A check that fails two rounds in a row makes the next fix test its premise

- Two attempts that fail the same check usually share one wrong assumption; a third attempt on that
  assumption fails too. So the round after them writes the assumption, the observation that would refute
  it and that observation's result before it edits anything.
- A check is named by what failed, not by its position: a gate step by its failed Gradle tasks (the `G<n>`
  numbers shift when another step goes red or green), a review finding by its id (a delta review keeps the
  ids still open), the device and the render as one check each.
- The repeat is read from `decisions.jsonl`: each fix round records its `checks`, so the next one compares
  with the round just handed, and a green round in between leaves no fix round to compare with.
- The `log … completed` refusal is what makes it a requirement rather than advice: an Implementer that skips
  the section is resumed, the same way a missing artifact is. Only the round handed last counts, so a later
  PR round that rewrites the notes is not held to it.
- The caps stay as they are (gate 2 fix rounds, review 1, device 2 fails): in practice the premise round is
  the gate's second fix. It changes what that round does, not how many rounds a run gets.

## Review-rule candidates are collected from a cursor and grouped over everything kept

- Fetching is incremental: `rules collect` reads the team's PR comments from the cursor `collected_until`
  on, in one paginated `repos/{repo}/pulls/comments?since=` call, so a collect three days after the last
  one reads three days. The first collect goes back `rules.backfill_days` (90).
- Grouping is not: `rules patterns` groups every row still kept (180 days), because a comment from two
  months ago and one from today only become a pattern together. A window per collect would never reach
  the minimum of two runs.
- The cursor moves only after the rows are on disk, and every row keeps the comment's id: a failed or
  repeated collect reads the same window again without duplicating anything.
- A decision is kept per term, not per group: a group's term set changes as rows come in, its main term
  does not. A decided term comes back (`reopened`) only when a finding newer than the decision names it.
- The store keeps the comment text (redacted, 500 characters), never the author: the text is what a rule
  is written from, and it stays on this machine, outside the app's repository.
- `finish` and a worktree's cleanup copy the run's own findings in without the network, so they outlive
  the worktree; the team's comments are fetched only when the developer runs `collect`.

## A route without the Device is checked against the diff

The Planner's surfaces decide whether the Device runs. A Planner may write `--surfaces "ui|analytics"`,
copying the `|` of `--acceptance`; a CLI that splits on commas only keeps one unknown name, finds no
device surface, and `next` finishes with the device `not_required` and says nothing. So `--surfaces`
accepts any separator and refuses an unknown name, so the Planner fixes it on the spot. Behind that,
`next` compares the route with the diff: a changed resource, manifest or `@Composable` (outside test
source sets) puts T7 back and records the files in `device_from_diff`. A file with a `@Composable` may
change only logic; running the device then costs minutes, while a missed device check ships an unseen
screen. Only the developer's `--no-device` keeps it off. `retro` counts unknown surfaces
(`spec.invalid_surface`) and diff-added devices (`spec.device_from_diff`) so a Planner habit that keeps
missing shows up in `retro report`.

## The orchestrator logs a returned agent and asks for the next step in one call

Each orchestrator turn re-reads the whole session. When an agent returned, the host spent two turns:
`log --status completed`, then `next`. `next --returned ROLE` folds them into one: it calls the same
`log_stage` with the same arguments, so the state, metrics and stage-log rows are those of `log` + `next`.
It only accepts a stage that `next` itself logged `started` and that is still running (Planner,
Implementer, Tech Lead, Reviewer, Device, Delivery); anything else is refused before writing, so a typo or
a late duplicate never records a round `next` was not waiting for. A refusal of `log` itself (a missing or
stale report) stops the call before `next` runs. `log` stays for Setup, the PR Watcher, team slices and
any host that prefers two calls.

`--wait` blocks only on waits the CLI can see end by itself: a base build already running and an emulator
already booting for this run. An agent at work ends with the host's own notice (Claude Code wakes the
session), so polling its output file only costs turns; the skills now say never to. A wait that needs its
`command` or `also` started (a build not started, every device busy, an emulator to start) returns at
once, because blocking there would wait for something no one started. The poll decides without recording
and records only the answer it returns, so `decisions.jsonl` gets one row per call, and the limit (570 s)
stays under the 10-minute command limit of the hosts' shells.

## One driver per run, held by a claim

A driver's recorded `next` carries `--conductor ID` and claims the run, and a recorded `next` from a session
or a second driver is refused before anything is logged: two loops on one run would log a stage twice. A
claim lapses after 3 hours without a call (longer than any agent round a driver waits on) or with
`conductor --release`, so a dead driver never locks a run.

The name is from what used the claim first: `orchestrator.model` could move the session's loop into a
cheaper-model subagent, the conductor, which handed every spawn and question back to the session. It was
opt-in and stayed unused, and the driver in code (*A script drives the ticket*) pays nothing for the loop,
so the mode was removed. A project config that still has `orchestrator.model` is read as if it did not.

## A session hands its own PR watch over only to a live tab, and otherwise keeps it

`pr launch --pr N` was the listener's path: it guessed that a checkout whose run files changed in the
last 15 min still had a session at work. The run's own session, handing its watch over right after
`pr sync`, tripped that guess on its own writes, got `running` with `next: nothing`, and ended the turn,
so nobody watched the PR. Now a `launch` for the checkout's own PR goes through the hand-off path (only a
live `WATCH-<n>` session refuses), and every refusal carries `then` with the `pr wait` that keeps the loop
where it is. SKILL.md also says that opening or readying the PR never ends the turn.

## A finished PR ends its session, launched or started by hand

`pr finish` and `review finish` used to stop only a session a launcher started (its PID file); a
`/android-workflow` session the developer opened by hand stayed open after the merge, and `pr wait`'s
`then` for a merged PR even named `cleanup --force`, which never stops anything. Now `then` names
`pr finish`, and with no PID file `finish` stops the agent (Claude Code or Codex) that runs it, after
`review.inbox.close_delay`, only when that agent's working folder is the PR's checkout or the app's main
checkout: a session in another folder (cleaning up from the kit, another repo) is never stopped.

## A gate fix round that changes nothing reruns the gate once before the draft

A fix round that comes back without a code change used to end in a draft at once: nothing changed, so
another round would only loop. When the round answered a red gate alone (the review approved), the cause
is often the environment, such as lint crashing on a stale build that the Implementer recompiled. That
sent tickets to a draft that someone then fixed by hand. Now `next` asks for one more gate run on the same
source (`checks` with `run: ["gate"]`). A green gate goes on as usual, and a second red on that source
still drafts. The state key `gate_rerun` holds the fingerprint and the red streak, so a repeated `next`
before the gate runs asks again and never drafts early. A no-change round after a review, device or render
failure still drafts at once.

## Forced scenarios: patched for one build call, reverted in that call

Some AC need a state that no test account, data or debug menu reaches (a value the server decides). The
Device writes the smallest patch at the seam that decides it, and `device scenario` applies it, builds
the APK and reverts it in one call that holds the checkout's build lock. A throwaway worktree would never
dirty the run's checkout, but it would rebuild the app from cold every time. The in-place call costs one
incremental build, and the tree check (tracked diff plus untracked bytes, before against after) proves
the checkout came back. A call that dies midway leaves the ticket marker and the checkout's own marker.
The checkout marker keeps blocking commands after the ticket marker is deleted, even when a nearby edit
prevents the patch from reversing cleanly. Older runs without a checkout marker can still be recognized when
their patch reverses cleanly. `--revert` names the markers to delete only after explaining how to verify that
the patch is gone. A change that is meant to have the
patch's very lines is stopped too: its way out is to delete that `.patch`. The APK is kept
per source fingerprint: after a code change it has to be built again. Its replay writes its own
`replay-scenario-<name>.json`, so the run's own `replay.json` (the plain build's evidence) stays as it was.

The tree check fails when the build itself writes a file git tracks. In a repository whose build was seen doing
that, the patch goes to the [base checkout](#a-build-that-writes-the-changes-files-runs-away-from-them), which
the device build can warm up. A scenario whose isolated compilation fails reports the error there. The same build
does not run again in the ticket's checkout.

A bug triage can share the checkout with that ticket, and its Planner reads the code, so `triage next` refuses too.
A PR review has a worktree of its own: `review start` finds the patch there and says how to take it off.

An AC that no rung of the ladder reached (other data, new data, another account, a forced scenario, a
render) but that unit tests of this change prove (`ACn: state unreachable: …; unit tests: …`, each named
test found in the change's test files) counts as proved. The kit's rule: the PR opens ready for review and
says so.

## The autopilot is a Python supervisor, not an agent session in a loop

One command does each day what a developer would otherwise do by hand: start the review listener, look for
the next tickets, start a run for each, and start the next ticket when one finishes. An agent session
polling for hours would pay for every idle pass and grow its context until it died with the host. The loop
needs no judgement, so it is plain Python (`autopilot.py`) started in its own session. Judgement stays
where it already was: `next-work` picks the tickets (run headless only when a slot is free, its answer
reused for `next_work_minutes`, 15 by default), and each review, watch and ticket is the ordinary workflow in its own tab, with the
same questions and posting rules as when the developer starts it.

A ticket holds a slot only until its PR opens. Several PRs can wait for review while there is work to do,
and counting them would stop new work for days. Watches take no slot.

The host is whoever runs `start`, recorded once: the supervisor runs detached, so it cannot read the
session's environment later. Each tab exports ANDROID_WORKFLOW_HOST and drops the launching session's
own variables; without that, Codex opened from Claude Code read `CLAUDECODE` and took itself for Claude,
and a watch handed to a new tab from Codex opened Claude. A configured `review.inbox.agent_command` that
starts with the other agent is ignored for that agent for the same reason.

Only tickets assigned to the developer start by themselves, and one with a run, a branch or an earlier
launch does not start again (except an interrupted one, next section). Three failed launches in a row pause
tickets, so a broken setup cannot open tab after tab.

## A ticket whose session ended with no PR starts again by itself

"Launched once" also blocked tickets that were never built. Of 33 launches in ten days (Dec 2026), 5 ended
with no PR; at least two of those were runs stuck on a driver fault (one agent resumed over and over) whose
tabs and worktrees were then removed. The supervisor refused them for good, wrote the refusal nowhere, and
sat for hours with three free slots.

- What tells "interrupted" from "done" is the PR, not the launch: no open or merged PR of the developer
  names the ticket. The PR list is read from GitHub, and when it does not answer nothing starts again.
- A PR closed without merging is a decision someone made, so that ticket stays with the developer.
- An hour since the launch and since the run's last change, no claim on the run and no branch of it in the
  main checkout: the developer may have closed the tab to work on it by hand.
- Three launches in all: a ticket that keeps failing, or that the developer keeps closing, stops coming back.
- next-work still decides: it reads the ticket in the tracker, so a cancelled or blocked one is left out.
- The relaunch keeps the first title, which names the branch, and `feature_workspace` returns the
  worktree the branch already has (it failed with "already exists" before), so `start` resumes the run.

## Build faults that are not the change rerun on their own, and what the developer must do is said early

A ticket can spend most of its time waiting on the developer for things no code change can fix:

- KSP's incremental snapshots go stale when several checkouts build on the same `~/.gradle` ("Number of
  loaded files in snapshots differs"). The gate escalated, the conductor handed back `BLOCKED`, and the
  run waited for a "yes" to rerun with `ksp.incremental=false`. Now the first build that fails that way
  marks its checkout and reruns once with `-Pksp.incremental=false` (`gradle_cache.KSP_OFF`), as every
  later Gradle run there does: the gate as a Gradle infrastructure retry, the base and device builds in
  `base._run`. Non-incremental KSP is slower per build, but only in a checkout that hit the fault.
- An account a capture needs (`account: free` in plan.md) had no credentials, found only when the Device
  logged in. The answer that spawns the Implementer now names those kinds (`accounts`) and notifies the
  developer once, so they fill the file while the code is written.
- A driver's hand-back was only text in a background tab. `conductor --handback` notifies and marks
  the run as waiting, as a CLI `ask_user` already did.
- The autopilot asks next-work every `next_work_minutes` (15) while a slot is free, even when the last answer had
  nothing it could start: a ticket assigned since then is picked up within that time. It runs on
  Sonnet: it ranks a list, it writes no code, and each of those asks costs about half.

## The agents' Bash calls that never end are refused before they run

A ticket run can stand still with nothing failing: an agent sends a wait loop to the background
(`until [ -s <task>.output ]; do sleep 5; done`, or `until …; ! pgrep -f "gradlew…"`) and then tries to
report. Claude Code holds a subagent's report while any of its background jobs runs, and these loops may
never end: the job they watch writes its output to another file, and `pgrep -f` always finds the shell
running the loop, whose command line holds the pattern. The session says "waiting for the Implementer" and
nothing wakes it until the developer asks.

An instruction alone would not hold (each role that waits improvises its own loop), so
`bin/aw_bash_guard.py` is a PreToolUse hook that `link.sh` installs in `~/.claude/settings.json`. It reads
`agent_type` and acts only for `aw-*` agents: a background command with a `sleep` loop, and any
`pgrep -f`/`pkill -f` (which also kills other runs' builds), are refused with the way out: run the command
itself, in the foreground or in the background on its own, or `CLI next --wait`. A hook in the agents' own
frontmatter would scope it more tightly, but Claude Code 2.1 does not run those for subagents. Codex has
no background jobs, so it needs no guard.

The hook reads the script's first byte before it runs it. `python3` exits 2 when it cannot open its file, and exit 2
is how a hook refuses a call: with the kit moved, deleted or in a folder macOS denies the app (Documents, Desktop,
Downloads), Claude Code refused every Bash call in every project. `test -f` and `test -r` are not enough: macOS
answers yes to both and then denies the read. `link.sh` replaces its two earlier commands when it runs again, and only
those exact texts, so a hook the developer wrote or changed stays.

A tab the autopilot launched that has not started its run 30 minutes later no longer holds a ticket slot
(`work_inbox.STARTING_GRACE_SECONDS`): one the developer takes over for another conversation would keep
its slot for as long as it stays open. It is still never launched twice.

## A device AC is written off only with what was tried

Many items a review calls "not verified" are no gaps at all (AC proved by unit tests or renders,
follow-ups, "state left on the account", "no UI change" worded as "not verified"); most of the rest are
reachable with a known technique (background and return, a runtime theme change, a window size, offline,
the event payload) the Device did not know. So:
- The review and the PR's `Not covered` drop the bullets that are no device gap (`NOT_A_DEVICE_GAP`
  in review.py), and a PR with no UI change says the device was not needed.
- device-driving §7 lists the techniques by condition; the Device looks the condition up there and in
  the state ladder first.
- `log --stage Device` refuses a PASS or PARTIAL whose Not verified names an AC without `tried:`. The
  rule lives in the CLI because an instruction alone did not stop "not checked" lines; a BLOCKED report
  is exempt (a missing device or a failed install leaves nothing to try).
- A `state unreachable` line needs a `scenario:` clause: what the forced scenario hit, or
  `none (<why no seam can force it>)`. The budget is no reason: it can go on browsing ids for data the
  server alone sets, with no forced scenario tried. So the ladder gives steps 1–3 one try each, a
  server-only value goes to the scenario after one look, and the review Planner names the `state` and
  `seam` of such an AC in review-spec.json.
- A base build that failed is rebuilt once before the late `before` gives up, and a review with no base
  capture says why (a hand-driven check has no flows to replay; a change with nothing on screen needs
  no base).


## Agents keep their own gripes, and the CLI counts what their transcript shows

Retro notes were written by the orchestrator at the end of a run, second hand and capped at 5: the
agent that lost the turns never said why. `retro gripe` lets each agent say it while it still has the
context (what it was doing, what got in the way, what would have helped, the turns it cost), scrubbed
like a note. `retro digest` gives the agent a mirror of its own round from the host transcript, so a
gripe rests on what happened (four failed runs of one command, a file read five times) and not on
memory. Only the counts reach the record: commands, paths and errors stay in the agent's context. The
CLI digests again at a round's `completed`, keyed by the round's start, so an agent that skips the step
still leaves its counts and one that runs it is not counted twice. The rules for a gripe (when, the
command, what is not one) are in the digest's answer (`friction.gripe_rules`) and not in the nine agent
files, which each paid for a copy on every turn; it returns them with no transcript too, so no host
loses them. Thresholds (`friction.THRESHOLDS`)
keep a single slip out of the report.

## The review watch is the run's loop, and the agent's own draft edits do not hold the post

Codex does not wake an agent when a background command ends, so a review session that ended its turn after
`done` stopped watching for good, and `done`'s old line "the watch ends with this session" read as "the run
is over". `done` now names `CLI review wait` as the next step until the PR is merged or closed, and the skill
says to run it in the foreground on such hosts. A draft the orchestrator corrected on its own was recorded as
the developer's edit, so `post_mode: full` waited for an OK nobody had been asked for; `review edit --by agent`
keeps the posting rules of an unedited draft, stays out of the usefulness record and cannot change the event.

`--by agent` still depended on the orchestrator remembering the flag: a Codex session rewrote the body and
event without it and `full` asked again. Who made an edit is now decided by the CLI: `next` marks a draft
`asked` when it answers `ask_user` for it (kept over a redraft of the same head, outside the draft id), and
only an edit after that counts as the developer's. Without an open question an edit is the agent's, and one
that changes the event is refused, since the event is the developer's call (`review.max_event` caps it for a
repository whose policy forbids an agent's APPROVE).

The reply batch follows the same rule: an edit is the developer's when the batch was shown for their OK or
the item was one of their `ask_user` calls; any other `--drop`/`--set`/`--keep-open` is the agent's and
`full` keeps posting. `full` also posts a draft with a possible security finding: it is the mode in which
nothing waits for the developer, and the CLI still tells them to raise it in the team's security channel.

## The autopilot can follow open PRs itself (opt-in); by default each PR has its own session

The default is `autopilot.follow: tabs`: the supervisor only picks up work and opens sessions, with each PR
watched in its own session until it is merged or closed. A ticket tab that hands its PR over closes itself
right after opening the PR, which reads as the session quitting before its goal. `supervisor` is an opt-in,
and the rest of this section is about it.

A watch tab spent a model turn over its whole session on every `review wait` or `pr wait` (every 5 to 9
minutes, for hours), and a model that ended its turn ended the watch. The decisions those waits feed were
already code (`watch.status`, the review inbox): wait, merge when ready, sync when only behind, finish when
merged or closed. `follow.py` runs them in the supervisor, one read per PR per pass, and opens a tab only
when an agent has work. A session hands the PR back with `release` once there is nothing to do (a launched
tab closes; a session the developer started stays open). The supervisor never follows a PR a session works
on: a live tab, a ticket session, or run files changed after the supervisor's own last read (`MARK_FILE`),
so its own writes never look like someone else's. At most 3 tabs open per pass, and the same PR gets a new
tab at most every 10 minutes.

`review next --drive` runs `draft`, an allowed `post` and the device hand-back on `done` in the same call:
each was a turn whose only content was running the command the answer named.

## The dashboard reads the retro records and borrows names from the office

`dashboard` reads the retro record of each run for cost (from `usage.run_cost` at capture time), stages,
rounds, verdicts and decisions. A record holds no ticket or app name on purpose; the office index does, and it lives on the same
machine, so the dashboard recomputes the retro key of every run the office lists (salted app hash of the
remote, workflow, ticket folder) and shows its ticket and title. `--share` skips that join and writes only
the counts and salted identifiers. The HTML is one file with inline SVG. The local run table filters in
the browser, and the share export renders a static table. Stage times are the
stages' wall clock (a stage the host slept through still counts it); only the end-to-end time removes
`host_slept_seconds`, because the record does not say which stage the sleep fell in.

Provider comparisons retain each provider's unit and use flat estimates by run, by workflow and by week
of the run's start. Claude estimates use API list prices. Codex dollars use the Enterprise Standard
USD rates for Codex signed in with ChatGPT, applied to the tokens by model and kind. Codex credits
use the separate Standard credit rate card. A developer can replace the Codex USD benchmark with a
price per credit. An absent price or incomplete model breakdown leaves the corresponding estimate
empty, and partial measurements and
standalone steps stay out of finished-run medians.

Codex captures require a driver prompt naming the run, or an interactive workflow session that
can be tied to one run. A child can inherit its parent's assignment. This avoids attributing all
sessions in the same checkout to each run. The dashboard can also read a local
`provider-history.json` in the retro store. Its version-1 snapshot holds a `through` epoch and
rows with a salted key, app hash, provider, workflow, scope, outcome, start epoch (`at`), tokens
by kind and measured estimates. Codex rows can include a `models` breakdown to enable USD pricing.
Optional names and PR links appear only in local mode.
A row's `match_key` identifies a covered retro run for the same provider so a later capture of
that run cannot add the same usage again. Runs started after the snapshot get their own measurements.

## PR listeners can run without a task board

Where the agent has a task board, the listeners add a task per PR, and a board that reads session names can
add one from the PR number in a launched session's name. A project with `review.inbox.board_tasks: false`
uses plain names for review and watch tabs and tells both the listeners and their agents to leave the board
alone. The main checkout's opt-out also applies to worktrees that carry their own copy of the settings.

## The Android CLI is probed once per binary

`CLI android-cli` reads what the installed `android` offers from its own `--help` and caches it per
binary path, size and mtime, so a stage asks `has("preview", "render")` instead of `which android`.
The CLI ships often and gains commands between versions: a capability check keeps an older install from
being called for a command it lacks. The probe stops at two levels because on 1.1 a subcommand's `-h`
prints the root help; a command whose help repeats the root command list is recorded with no subcommands.
It reads no login state: commands that need `android auth login` (`signals`, `device remote`) are not used.

## A render state can be an existing @Preview

`render.py` draws a `preview: <FQN>` state with `android preview render --daemon --component-tree` instead
of the generated Robolectric test. The preview path takes a fraction of the Robolectric run's time and
writes nothing to the working tree. The component tree gives each frame its texts, test tags, roles and
bounds, so an AC about a text or a tag is checked without reading the image. It stays a state kind inside
modules that passed the render probe, not a replacement: a @Preview only shows the states its author
wrote, interaction steps need the Compose test rule, and layoutlib cannot build a Hilt graph (the CLI
writes a blank 68-byte image and an ERROR issue, which the report turns into a failed capture).

## Static render states draw in layoutlib, Robolectric keeps what it alone does right

A static `content` state becomes a generated @Preview, added to the module's debug sources by an init
script for one `android preview render` call, as the Robolectric test is added to the test sources. It
takes a fraction of Robolectric's time, and the module's next debug compile takes a few seconds more (the
generated file leaves the source set). The images differed in two ways: layoutlib drew dark mode on a dark
background where the Robolectric capture had none, and it drew a bold span of the app's custom font as
regular where Robolectric drew it bold. So Robolectric stays for interaction steps, qualifiers, any state
that says `engine: robolectric` (typography), and modules where a generated @Preview does not build (no
preview tooling: recorded once, never retried). A compile error in the agent's own content is the agent's
to fix, not a reason to switch engines.

## A script drives the ticket, not an orchestrator session

The orchestrator was the largest part of the workflow's spend, almost all of it cache reads: every turn of
its session reread the whole context to carry out one answer of `next`. `next` already decides every step
from the run's files, so carrying the answer out needs no model. `--returned` and `--wait` (one call per
return, waits inside the CLI) cut turns but not the reread, and a cheaper-model subagent running the loop
stayed opt-in and unused (removed).

`CLI run` (`driver.py`) is the loop in code. Each answer kind has a handler: commands and `also` run as
processes, a `spawn` starts the agent headless and keeps its session id for the resume of a fix round, a
return is logged with `next --returned`, a wait blocks in the process, and after the PR opens the same
process runs the watch to the merge. Three choices shaped it:

- **Headless agents, not subagents.** Only a session can call the Agent tool, and a session is what costs.
  `claude -p --agent aw-X` (as the evals already run them) gives the same role file and tier; the office
  still shows each agent because the stages are logged through the CLI, and `usage.py` bills a session whose
  first prompt carries `AW_DRIVER=1` to its `AW_STAGE`. The agents run with `orchestrator.permission_mode`
  (`auto` by default) under the developer's allowlist and hooks; `bypassPermissions` is refused, since a
  real repository is not an eval sandbox.
- **Judgment goes to one short call, not to a session.** A few steps need words the run's files do not
  hold: the AC of an express ticket, a Figma frame, a command with a placeholder, an answer kind the driver
  does not know. Each is one headless call of `orchestrator.step_model` with the answer as input, which
  replies `DONE`, `BLOCKED` or `ASK`. So a new answer kind in `decide.py` never strands a run; it costs one
  cheap call until it gets a handler.
- **The developer through a file.** A question goes to `RUN/driver/question.json` with a notification and
  waits for `CLI run --answer`. The session that started the driver runs `CLI run` in the background and is
  woken only by a question or the end, so a run with no question costs the session two turns. In the watch,
  questions wait while `pr wait --stay` goes on, as the skill already required. The driver takes an answer up
  to a poll later, so `pending` hides a question whose answer is already on disk: a wait started in between
  asked the developer the same thing twice. `--answer` goes on waiting by itself.
- **A question carries its choices.** The driver's questions came with `options: null` unless `decide.py` had
  commands to offer, so the session printed them as text. `choices` holds what to offer in the host's question
  UI: the options, `retry`/`stop` for a stuck run, `go`/`stop` for a blocked one, or the default or
  recommendation the question names. The session adds the alternatives a question states only in its words.
- **The end outlives the worktree.** `pr finish` removes a merged PR's worktree with `RUN` in it before the
  driver writes its end there. A wait then failed with "no active workflow run", so `pending` reads the end
  from the live feed, which is outside the worktree.
- **A long watch follows the kit.** Each CLI command runs the code on disk while the driver kept the code it
  started with, so a fix to the driver never reached the run that needed it. In the watch it replaces its own
  process (`execv`) when the package changed. Two equal looks, a compile and one `--status` come first,
  because the kit is edited in place on `main`.
- **A spawn for an agent that is still running waits for it.** `next` reads the run's files, not the driver's
  processes. A `missing_artifact` note stays until `completed` is logged, so `next` asks for the same
  resume while the resumed agent is still working. A driver that relaunches the Planner on every such
  answer resumes one session over and over, rereading its context each time, with the copies writing
  `plan.md` over each other. `MAX_SAME_ANSWER` never fires, because an agent is always running. So the
  driver waits for the running agent's return. After `MAX_SAME_RESUME` (3) resumes in a row for the same
  reason it asks the developer.
- **The session owns the run until delivery opens a PR.** `CLI run` passes the interactive session's pid to
  the driver. Before PR creation, a closed session cancels the agents and releases the device.
  `CLI run --target T` resumes that run. Once the PR exists, the driver follows it through merge or
  closure and cleanup even if the starting session exits. Headless sessions and `--detach` have no owner.
- **A note from the developer reaches the agent that can act on it.** `CLI run --tell` appends to
  `RUN/driver/notes.jsonl`. A headless agent cannot read a message mid-turn, so a Planner, Tech Lead or
  Implementer at work is stopped and resumed (same session) with the note. Once the code is written, the
  driver logs one more Implementer round itself (`started`, then `--returned`), so `next` sees new source and
  runs the gate and the review again; after the PR the round is pushed like PR feedback. Every later prompt
  lists all notes as requirements, so the Reviewer checks them and Delivery puts them in the PR. No model
  routes the note: where the run is decides it.

One driver per run: it claims the run (`next --conductor driver-<pid>`). A restarted driver reads
`RUN/driver/state.json`: an agent process still alive is waited on (the agents run in their own process
group, so they outlive the driver), one whose stage `next` still waits for is logged, one that was cut off
is resumed with its session id. `pr finish --keep-session` removes the worktree without stopping the
session in the checkout: the driver is not that session, and the developer may be talking in it.
`orchestrator.mode: llm` keeps the old loop.

**The tool that opens the agents uses its own models.** `auto` used to start `claude` wherever the chat was not a
recognized Copilot one: a ticket sent from Cursor or Gemini ran on another product, its models and its bill, and died
with `No such file or directory: 'claude'` where that was not installed. Now `auto` is `driver` only in a Claude Code
or Codex chat, on that chat's own command. Any other session gets `status: llm`, whatever is on PATH, and so does a
Claude Code or Codex one whose command is missing. An explicit driver or host selection still wins in every session,
Copilot included. A missing command then stops the run before anything starts. To run it in the chat, set
`ANDROID_WORKFLOW_ORCHESTRATOR_MODE=llm` and remove `--serve` if present.

- **A run keeps the driver it was given.** `RUN/driver/state.json` records `asked`, so `CLI run --target T` without the
  flag resumes a driver that was asked for, on the same host. A driver another session started is followed while it is
  alive: `next` would refuse the session anyway. A driver that reloads itself names its `--host`, so it passes the
  hidden `--by-default` when nobody asked for it.
- **A person at a terminal is not told apart from an unnamed chat.** Both have no agent variable, and a TTY proves
  nothing: Copilot in Android Studio can run commands in the IDE's own terminal, which has one. So both get
  `status: llm`, and its `terminal` field says that `--host claude` or `--host codex` starts the driver. Guessing
  wrong the other way starts a paid agent nobody asked for.

`CLI run` returns `office_message`: the session that starts the driver never sees `start`'s output, so it
could not paste the office link the way the session loop did. Nothing opens a browser by itself; the
developer opens a page with `/android-workflow office` or `/android-workflow dashboard`, which run
`CLI office` and `CLI dashboard` and return the page's `url` and whether it `opened` (a sandboxed Codex
session cannot start a browser, so the link is the fallback). `CLI dashboard` takes `--target` like every
other command, because `$android-workflow dashboard` in Codex passed it and failed on the unknown flag.

A driver step (the ticket read included) gets the MCP server of the app the run was started in, when that app
offers one: a `<APP>_HOOK_URL` and `<APP>_MCP_TOKEN` pair in the environment names it, and `--mcp-config` hands
it over with its read-only tracker tools allowed. No app is named and nothing is configured; under an app that
sets no such pair, a step has only the servers the user registered. Only an address of this machine counts, so
a pair that belongs to something else never sends its token out. A headless `claude -p` loads only the
user's servers, so without this a ticket the autopilot starts on Claude is planned from its title ("Linear
connector unauthorized") and stops on a question, while the session that started it can read Linear. The
config names the token variable; the token never lands in an argument.

A ticket the tracker read cannot write to `RUN/ticket-source.md` stops the run before `start` (`blocked`,
with the read's own reason and the `--description` way out). Planning from the title can let a run answer
the Planner's "what does the ticket ask?" with the question's own default under
`autonomy.questions=default`, and deliver a PR with tests and no change.

The driver's agents run on the agent that started `CLI run` unless `--host`, `ANDROID_WORKFLOW_DRIVER_HOST` or
`orchestrator.host` says otherwise: a ticket started from Codex fell back to Claude when the session forgot
`--host codex`. On Codex the sandbox is set with `-c sandbox_mode="workspace-write"`, not a flag:
codex-cli 0.179 dropped `--full-auto`, which made the driver fall back to the session loop, and
`codex exec resume` takes no `--sandbox`.

## A ticket can be a pasted text with no number

A description pasted after the command, with no id, had no path: the skill read "no ticket id" as the listener,
and `run` needed an id. So a model had to improvise, and the easy improvisation is to change the code directly.

- `run` chooses the id before selecting a host. It uses `--id` or a ticket key at the start of the text.
  A key mentioned later or in the checked-out branch can belong to unrelated work. A leading version
  such as `API-34` also stays part of the text.
- Without a key, the CLI makes a local id from the clock and continues. Two in the same minute take
  the next free number. `--no-id` also selects a local id when the text starts with a key.
- **The text goes by file.** Inside double quotes a shell drops `$name` and runs what is between backticks, and the
  text also passes from `run` to the driver to `start`. The driver cut it at 4000 characters; it no longer does.
- **A direct change is never the fallback.** The skill now says so, also for a chat with another workflow's
  instructions or a custom agent: Copilot loads those by itself, and a person who typed the command cannot see
  them take over. It stops and says what is in the way. It does not override rules on code, security or approvals.
- `LOCAL-` counts as no tracker's key, so nothing looks for it in Jira or Linear. It names the branch and the run
  folder only: `deliver` takes it out of the commit and PR title, where no reader could look it up.

## A follower process keeps a reviewed PR followed after its session stops

A review session followed its PR only while the model kept calling `review wait`. Codex and Claude Code
sessions ended their turn after posting a REQUEST_CHANGES, after summarizing replies, or to ask the
developer about one, and the author's next commits were never reviewed; the sessions stayed open but
idle. `review post` therefore starts `review follow`, a detached Python loop per PR with no model:

- It defers to a live session: `review wait` stamps `watch.last_poll`, and a PR polled in the last
  5 minutes is left to that session.
- New commits on a head we have not reviewed start a new round in a new tab (`review launch --force`).
  The idle session launched for that PR is stopped first only when it is Codex and its transcript shows
  the developer never wrote in it; any other session stays (a second tab beats losing their words).
- Our part ends with an approval: after a 2-minute grace for the session's summary, `review finish
  --approved` removes the worktree (the run is archived first) and closes the launched session. The
  inbox already never relaunches an approved PR.
- `review replies` answers `nothing_to_post` when every reply needs no word from us, instead of a draft
  that asked the developer to approve nothing and so ended the watch.
- The inbox also searches `reviewed-by:@me`: GitHub drops our review request once we post, so a PR we
  asked changes on came back only when the author re-requested us. `due` still decides: new commits or a
  new request start a round, an approval never does.
- A live session of an earlier round no longer blocks a due round when it stopped polling: `review launch`
  stops it first when it is an idle Codex session the developer never wrote in, then starts the new one.

## A driven run shows itself in the terminal, not through the session

When the loop moved to `driver.py`, the agents stopped being the session's subagents, so Claude Code no
longer listed "Planner", "Implementer"… under the prompt. Waking the session on each milestone
(`--since`) put the stages back in the tab, but every wake was a model turn over the session's context.
The run now writes a feed no model reads:

- The agents run with an event stream (`claude -p --output-format stream-json --verbose`, `codex exec
  --json`); a thread of the driver reads it every second and appends what the agent does (`runs`, `edits`,
  `reads`, `searches`) to `~/.cache/android-workflow/live/<key>.jsonl`. Its last line is the same
  result object as before, so session ids, tokens and cost still come from it.
- The feed lives in the machine's state folder, not in RUN: Setup runs before the run folder exists, and
  a worktree changes TARGET mid-start. The key is the ticket slug plus a hash of the main checkout:
  the first eval run put three clones of one ticket in one feed.
- `CLI watch` draws it with a spinner in any terminal, whatever the host. `bin/aw-statusline` gives Claude
  Code's status bar one line; Claude Code redraws that bar on its own events, so the bar shows the step,
  not an animation. Codex has no command status line, so there only `watch` shows it.
- The session wakes only for a question or the end; `--since` stays for a host that wants milestones.
- The feed keeps a short form of each command with values of names like `*TOKEN*`, `*SECRET*` or
  `*PASSWORD*` masked, and nothing of the agents' text.

## The run's progress: a pane in Claude Code, a config for the chat

The status bar froze on the step it last drew: Claude Code redraws it on the session's own events, and
a session parked in `run --await` has none, so it showed "Planner" while the Reviewer worked.

- `claude-mods/aw-live` is a Claude Code mod: a pane that opens when a run of the session's folder
  starts, and a status line entry, both redrawn every second from the live feed by the mod's own code
  (`$.fs.read`, `$.clock.every`), no model call. `link.sh` loads it through `env.CLAUDE_CODE_PLUGIN_DIRS`.
  Nothing in it depends on the terminal that hosts Claude Code; Codex has no panes or custom status line,
  so there `CLI watch` in another terminal remains the view.
- The live status records `owner`, the pid of the agent session that started the run (`CLI run` finds it
  with `session_owner`, Claude Code gives the same pid to the mod as `CLAUDE_PID`). The pane and the status
  line show an owned run only in that session: the autopilot starts every tab in the main checkout, and
  matching by folder alone drew the newest run of the checkout in every tab. A run with no owner (detached,
  headless) still shows by folder; `CLI watch` ignores the owner.
- Owner liveness cancels work before the PR opens. The watcher keeps the same identity for display
  and continues after that session closes. PR state and cleanup are separate: a terminal PR can still
  need cleanup on resume. When the checkout goes away, only the external live feed records the end.
- `orchestrator.progress` (`silent` default, `milestones`, `full`) replaces the choice between `--since`
  and no `--since` in SKILL.md: the CLI reads it in `--await`, so the instructions do not branch. A
  cursor in `RUN/driver/await-cursor.json` keeps a resumed session or a new wait from relaying a line
  twice. `full` relays every timestamped driver.log line (not the agents' actions: those would be
  hundreds of turns), at most 16 per wake with `skipped` counting the rest.

## A run's cost is its own sessions, and a question is recorded once

- The orchestrator's cost is a session that started the workflow itself: the developer's
  `/android-workflow` prompt or the model's Skill call for it, read from the transcript's structure (a tool
  result quoting one does not count). Before, any session that named `.ai/workflow/<run>` was billed, and
  a long session debugging a run once tripled its cost.
- The driver's Setup runs before the run folder exists, so its prompt names no RUN: it is matched by
  `AW_STAGE=Setup` and `TARGET=`, its requests counted as T0 from `PRE_START_SECONDS` before the start to
  a minute after.
- `run_cost` stops after `COST_BUDGET_SECONDS` and says `incomplete`: `finish` and `retro` wait on it, and
  a slow transcript scan once held `finish` for its whole 30-minute timeout.
- `update-spec --question` numbers new questions from the count before the call (business-4 after three;
  the ids used to skip) and drops one whose text is already recorded. When the Planner returns
  NEEDS_INPUT after recording its questions and the CLI took their defaults, the driver no longer starts
  a step to record them: that step wrote each one again, reworded.
- The Planner plans from the relevant reference or existing behavior when it settles a detail.
  An Implementer that reports a blocker gets one recovery attempt, then the normal draft check
  decides whether there is a change to deliver. Delivery's approval comes from the configured
  policy and the host, so an agent's failure report does not create a second approval.

## The Device stage reads what the app leaves in the system

A screenshot cannot prove that a reminder alarm is scheduled, that a notification has the right text,
that a WorkManager job is queued or that a row reached the database, and those are the surfaces
(`notifications`, `workmanager`, `room_migration`) where a device check proved least. `probe.py` reads
them with adb and answers pass or fail per check:

- `dumpsys notification --noredact` (a record whose `pkg=` is the app and that shows the text),
  `dumpsys alarm` (an `Alarm{… <app>}` record), `dumpsys jobscheduler` (`JOB #…: … <app>/…`), and the
  database copied with `run-as` (plus its WAL and SHM) and queried read-only; a query must be a SELECT
  or WITH. The package is matched exactly: an app id that is a prefix of another's never matches it.
- `--run-jobs` forces the app's jobs (`cmd jobscheduler run -f <app> <id>`), so work waiting for a
  constraint or a period runs while the Device stage looks.
- In a flow it is `# aw-probe:` lines, like `# aw-events`: the replay runs that flow alone (in a batch
  the state after the call is the last flow's, not this one's) and checks right after it passes on the
  `after` build, so a fix round re-checks it with no agent turn. On the base build it is not run: the
  change is not there to find.
- Only one line per check reaches the agent: the full dumps carry other apps' notifications and the
  database carries user data.

## A bug that stopped for its reproduction goes on once the spec has one

`start` stops a bug with no `reproduction` (`run-state.json`: `escalated` at the Planner), and `next` read only that
state, while `update-spec` and a second `start` wrote only `ticket-spec.json`: the question came back forever. The spec
is now what decides. `next`, `update-spec` and `start` all leave the stop when the reproduction is there, so a run left
stuck by an older version goes on too. Saving only the reproduction leaves planning pending, including on a second
edit. Leaving the stop clears a stale Planner mark when the Planner never completed. If the spec is missing or
invalid, `next` reports the error and preserves the spec and run state. A blank reproduction does not count, and
steps found in the ticket's text count once saved in the spec.

## A driver bug ends the run as `crashed`, and the session takes it over

An exception in the driver (`pr wait` prints `items` as a count; the driver took its `len`) used to kill
the process without writing `ended`, so `--await` answered `stopped`, the session resumed it, it died the
same way, and `--status` said `running` because the dead pid was a zombie under the session's background
task. Nobody read the PR's comments meanwhile.

- `drive()` catches any exception: it writes `ended: crashed` with the error and its line, the traceback in
  `driver.log`, stops its agents, releases the conductor claim and notifies the developer.
- The session handles `crashed` by driving the rest from `execute.md` itself (a resume would hit the same bug),
  and treats a second `stopped` without progress the same way. A crash costs Opus turns, but the PR stays
  watched to the merge; the fix belongs in the driver.
- `_pid_alive` reads `ps -o stat=` and counts a zombie as dead.

## Setup keeps an accepted profile current by code

Setup used to run on the strong tier and do a full `profile` in a worktree when the main checkout's setup
was no longer accepted after the base branch moved (and rule documents under `.ai/` counted as build
files). The build facts the gate uses (formatter tasks, flavors, modules, app id, launcher) were already
detected by `configure()`; what the agent added on every such run was re-confirming a profile whose
knowledge (code patterns, conventions, seams, accounts) no build file changes.

- `setup_recheck.py` settles `build_changed`, `cited_file_missing` and `profile_edited` by code and accepts.
  Only a recorded fact the build contradicts goes to the agent, as `facts_changed`, on the standard tier.
- A worktree adopts any main checkout set up once (its profile, overrides and setup state are copied and then
  re-checked in the worktree); the main checkout is never written.
- `.ai/rules`, `.ai/skills` and AGENTS.md leave the build fingerprint: agents read them at run time.
- A moved cited file is found on every run, not only with a build change.
- What stays with the agent: the first Setup of a project (it reads features to learn patterns and
  conventions, which no script can), `--force`, an empty section, and the feature map (background).

The Gradle recheck reads the names of configured tasks and AGP's effective `applicationId` for each
application variant. A flavor prefix or an ID found by scanning namespaces could accept a removed
task or an obsolete suffix. `setup-inventory.gradle` configures the build offline with `help` and
leaves task execution to the gate. For another author's PR, Setup reads the source and sends any
unverified recorded install or app-variant facts to the existing delta. It rechecks the configuration
fingerprint before accepting, so a build change during the probe cannot inherit that result.
The CLI writes the source report only if the saved profile still needs an agent. A successful recheck
records elapsed time and zero model tokens in the Setup stage.

## The driver's contract with the CLI is tested from the CLI's side

A driver bug can reach a run as an answer the driver's fake CLI never produced: `pr wait` prints `items`
as a count, the Render spawn names the command its analyst runs, the Device "before" spawn logs itself
with `done`, an artifact resume carries `then … --note "<summary>"`. Fakes written by hand agree with the
driver's assumptions, not with the CLI.

- `tests/test_driver_contract.py` builds answers with the CLI's own producers (`watch._compact`,
  `render.render_agent`, `decide.missing_artifact_step`, the literal `done` in `decide.py`) and scans
  `decide.py`, `render.py` and `panel.py` for every `next` value and spawn field: a new `next` needs a
  `Driver.on_<next>`, a new field must be declared the driver's (`NOT_INPUT`) or the agent's
  (`AGENT_INPUT`). It fails on a driver that mishandles any of the answers above.
- The driver writes each step off its deterministic path to `RUN/driver/anomalies.jsonl`; the e2e evals check
  it is absent, so a real headless run of the whole loop also proves the contract.
- With the PR open, `next` returns `watch` for the completed run. After `pr feedback` validates changes, the
  driver logs a new Implementer round and passes it the change IDs. `next --returned Implementer` reopens the
  run for the gate and review. The contract test uses the actual watch and feedback decisions from the CLI.

## New untracked files under `src/` are the change

A new untracked file under a `src/` folder (a journey, a resource in a new folder) now counts as the change
in `fingerprint_paths`, as `deliver` already staged it: before, `next` saw "no diff" and sent the
Implementer back for a round with nothing to do.

## A build that writes the change's files runs away from them

Some builds write a file git tracks: a version number, a build stamp, a generated source. The device build runs
after the gate and the review, so its write ended both, and each new build ended them again.

- **The kit does not guess who wrote a file.** The build and a person who edits the same file, even the same line,
  meanwhile leave the same trace, and a stamp is different in every build, so building twice to compare proves
  nothing. Taking known files or lines out of the fingerprint would let an edit there skip the gate and the review.
- **So the build moves, not the rule.** Once a build of the repository was seen writing such files
  (`build_writes.py`), `device build` runs in the base checkout, from a snapshot of the ticket's files (tracked and
  new), with the ticket's own commit as HEAD. Whatever changes in the ticket's checkout is then an edit, and ends
  the gate and the review as before.
- **Nothing the device build writes reaches the commit or the PR**, and nothing is put back in the ticket: its files
  keep what was reviewed. `device build` and the stage log name the files the build writes. The isolated build clears
  previous APK output before compiling, so a successful command that produces no APK cannot reuse another
  snapshot's APK. The copy must match the ticket fingerprint before the build starts.
- **Seen how.** A base build runs where nobody edits, so what it writes is its own. With no base build yet (an
  express ticket), the first device build that finds a change asks for the gate and the review once, and the next
  one runs in the base checkout. That first sight is a guess: a build there that writes nothing drops it.
- **Only for those repositories.** The first build of the base checkout is cold, and it shares the base's lock. A
  build that cannot run there (a file git ignores, edits inside a submodule) runs in the ticket's checkout, with the
  reason. A repository not seen writing files for 30 days goes back to the ticket's checkout.
- **A review goes on after its own build wrote in its worktree.** That first build left a changed file there, and
  `review start` answered `dirty_worktree` for good: no new commits could be read, and a new chat could not go on.
  When every changed file is one the builds write and the index is clean, the review goes on. Before moving to a new
  head, `review start` saves those changes to a new `RUN/build-writes-*.patch` and returns its path as
  `build_writes_patch`. If it cannot save the patch, it leaves the files and head in place. Staged changes and
  changes to other tracked files still stop it. The Reviewer's verdict is for the PR's head, so a build that ends
  while the Reviewer works no longer makes it stale.

## `device again` instead of a spawn in an option

The partial-device question's `again` option said "spawn aw-device …": a session could follow it, but the
driver runs only CLI commands, so it handed the text to its cheap model, which may not spawn agents, and the
run asked the same question again in a loop. `CLI device again` records the choice against the current
report's hash, and `next` answers the normal Device spawn (serial, replay, capture plan). Keyed to the
report, the choice lapses when the Device rewrites it, so a second partial report asks again.

## Codex launches use the role's profile

Claude Code maps each stage's tier to its Claude model. Codex roles keep the model and effort in
their TOML profile for each launch and resume. The driver passes both as CLI arguments, including
for small reviews and fix rounds. Native Codex delegation uses the same profiles. When a session
cannot spawn the named role, the orchestrator uses the headless launcher with the same stage
prompt, and keeps the returned session id for later rounds. Launching a generic subagent would
inherit the parent model and can change both the work and its cost.

## Review driver pilot ends at a local draft

The review CLI already decides which checks to run. `review run` uses the development driver's
provider and process handling to carry out those decisions. It records pending work and uses the
normal artifact checks on return. The lock covers the PR across worktrees of one repository, where
the kit treats the PR as one run. The pilot refreshes CI before returning the draft to catch new
commits during an agent round. Previewing through the pilot leaves the draft's publication state
untouched. The existing review path applies the publishing policy when the developer continues.

## Dashboard usage by stage and attempt

The Dashboard reads provider usage from transcripts, including cache reads and retries. Headless agent
prompts carry an attempt ID and commit so a resumed session can attribute each request to its own
attempt. Stage and attempt views describe the same spend at different levels. Existing run totals
with no stage attribution appear under Unattributed. The shared report omits app commit hashes.

Claude API list pricing comes from the model documentation for
[Opus 5.6](https://platform.claude.com/docs/en/models/opus-5-6/overview) and
[Sonnet 5.6](https://platform.claude.com/docs/en/models/sonnet-5-6/overview).

## AI comments posted from a person's account

Many review comments are written by an AI and posted from a colleague's account, so GitHub reports a
user, not a bot. The inbox marks them `ai` from their signature line, and `pr feedback` refuses an
`ask_user` for them: the watcher takes its own recommendation. `bot` keeps its meaning (it filters bot
summaries), and an AI-signed review still counts as its account's approval or change request.

A run followed the app's rule to treat every non-bot comment as human and asked "how would you like to
address these?". `pr wait` then returned the same comments at once, and the driver resumed the watcher
over a hundred times in an hour. So `pr feedback` refuses that question, a comment already asked about
(`asked` in `pr-watch.json`) leaves the inbox and holds the merge until it is answered, and the driver
stops starting rounds when the same items come back `MAX_SAME_RESUME` times. It then asks the developer: a
notification alone woke no session, and the PR sat still until somebody asked for its status.

The role file already said the app's rule was met. In the eval, Codex still ranked the app's `AGENTS.md`
above a role file it had read and returned without triaging. The author's go-ahead therefore goes in the
prompt that starts the watcher: the driver adds it, and `pr wait` returns it as `spawn_with` for a session.

## Delivering from artifacts and continuing to watch

The driver tries to fill a supported PR format from artifacts after `next` authorizes Delivery. If
the body requires interpretation, the usual Delivery agent writes it. Both paths call the same
publication code, which applies the checklist, evidence and draft rules, and preserves edits made on
an existing pull request. A failed push or PR request remains a delivery error. A later attempt reads
the current branch and PR before deciding which operations remain.

Once the PR opens, the existing watch loop triages comments and checks, runs fixes through the
Implementer and gate, and pushes to the same PR. With manual merge
(`watch.auto_merge: false`), the driver announces that the PR is ready and continues polling for new
feedback or a merge. A session that runs the watch without the driver says the PR is ready and stops: each
poll there costs a turn over the whole session. Existing stop conditions and the supervisor handoff
still apply.

## `delta` and `perf stability` in a PR review

Both commands read what a development run records: the reviewed tree logged with the Reviewer stage and the
performance level in `ticket-spec.json`. A PR review has neither. `delta` answered `no_previous_review` in a
second round, and `perf stability` said the change had no `@Composable` code when only the level was missing.
In review mode `delta` now returns the diff `review start` prepared, and `perf stability` applies the level 0
rule to the PR's own files. The review still gets no level: one would add measured replays to its device check.

A development round whose review is not logged yet takes the tree from `review.json`. A tree git no longer has
is `unavailable`: `git diff` against it printed nothing, which read as "nothing changed".

### Host commands for an agent in the Codex sandbox

`codex exec` runs the agents with `workspace-write`: the worktree and the temp folder are writable, nothing
else. Checked with `codex sandbox` on the fixture app, the build queue's lock, `~/.gradle`, `~/.maestro` and the
repository's `.git/objects` were all refused, so `perf stability` failed, `delta` had no snapshot to compare and
no Gradle task ran.

`writable_roots` was the short fix and was not taken. The workflow's state folder holds
`shared-build-cache.gradle`, an init script the host's own Gradle runs, and the base checkouts it builds;
`~/.gradle` runs init scripts too. An agent that can write either can run code outside the sandbox. A writable
`.git` adds hooks.

The process that starts the agent runs a short list of CLI commands for it instead (`host_bridge.py`). The
sandboxed command leaves a request in the worktree and prints what the host's run printed. The list has builds,
device checks and reads of the run. `deliver`, `approve`, `finish`, `pr` and `review` are not on it: a command
off the list runs in the sandbox as before. The host parses the request with the CLI's parser and refuses
another target, a path outside the worktree and the temp folder, and the options that carry a developer's
answer. Project code still runs outside the sandbox when Gradle builds it, as the gate already does.

The agent can write the request folder, so the server opens files through the folder's descriptor and follows
no link. A driver that dies leaves its agent without a server: the command then runs in the sandbox as before.
Closing waits for the serving thread before it deletes the folder, because a heartbeat written meanwhile kept the
folder on disk. The wait has a limit, so a stuck thread never holds the driver's exit.

## `~/.ai` is the kit's name, not its place

`link.sh` used to refuse a kit outside `~/.ai`, and a developer who had copied it elsewhere got no setup at all.
The kit can now live in any folder, and `link.sh` makes `~/.ai` a link to it.

The name stays because the skills, the agent pointers, the eval prompts and the permission rules all say `~/.ai`, and
Claude Code compares a `Bash(…)` rule with the text of the command: `python3 ~/.ai/bin/android-workflow` is allowed
through the link, and the same script by its real path is not. Rejected: a neutral name (`~/.android-workflow-kit`)
rewrites about 120 files and makes everyone run `link.sh` again after a pull; an environment variable does not match
a permission rule; files generated at install time are copies, so an edit to the kit no longer applies at once.

- A `~/.ai` that is something else stops the setup before anything is written. `link.sh` replaces only a link that is
  broken or points to another copy of the kit, and prints where it pointed.
- An incomplete copy is refused: without the hidden folders, `link.sh` skipped them and still said `done`.
- The Python code never goes through `~/.ai` to find the kit: each copy runs its own code (`KIT_ROOT`).
  Only the developer's shared review rules are read from `~/.ai/review-rules/`, in the copy in use.

## GitHub Copilot: the chat drives, and nothing depends on it staying open

- **Copilot CLI and VS Code:** a scripted model, from the plan to the commit, and going on after a closed chat. That
  shows the mechanics, not that a real model follows the instructions.
- **Android Studio:** a real model took one ticket from the start to the open PR, without the device check.
- **Device checks:** a scripted Copilot CLI session exercised job waits and device leases with a stand-in build.
  A separate smoke test selected the Copilot host through the CLI environment, built a real APK, waited for a
  competing device lease, and used Maestro to capture the base and changed builds on an isolated emulator.
- **Still to verify in a real Copilot session:** the full device check and PR merge.
- **Not adapted:** the listeners, the autopilot and the cost of a run.

- **No driver.** The driver starts `claude -p` or `codex exec`, which a Copilot user may not have, so
  `orchestrator.mode: auto` (the default) is `llm` in a Copilot chat. A mode that is set, `--host`,
  `ANDROID_WORKFLOW_DRIVER_HOST` and `orchestrator.host` win.
- **Detection order.** VS Code runs Claude, Codex and Copilot sessions, and `AI_AGENT` can name Copilot in all
  of them. What Claude and Codex set in their own shells is read first, then Copilot's variables, then any
  other `CODEX_*`, which can be the developer's own API key.
- **Android Studio.** The plugin's agent runtime sets `AI_AGENT=github_copilot_jetbrains_agent` (read in the plugin's
  1.21.0, 1.22.0 and 1.23.1 releases), so it is recognized. The plugin can also run commands in the IDE's own
  terminal, which sets nothing that names a chat: `COPILOT_CLI_INSTALL_EVENT_DIR` is in every IDE terminal, the
  developer's own included, so it is not read as one. There `CLI run` says to set `ANDROID_WORKFLOW_HOST=copilot`.
- **Agents are copies, skills are links.** Copilot's Android Studio plugin has an open bug with linked agent
  files. A copy only points at `~/.ai`, so it goes out of date only when its model or description changes. VS Code also reads
  `~/.claude/agents` and offers those nine agents a second time under generated names: they point at the same
  files, but name a Claude model, so the chat spawns the ones called `aw-<role>`.
- **The chat's model for every agent.** The agent files name no model. A list of Claude models used to win over
  the model the developer had selected, whenever the plan had one of them, which nobody expects from a tool they pay
  for and chose a model in. What is lost: the Reviewer shares the blind spots of the model that wrote the code
  (it still starts with a clean context and reads the code before the author's notes), and a light model in the
  chat also plans and reviews. The list left Opus 5.6 out because GitHub's page of supported models says Anthropic
  keeps its prompts and outputs unless the company has a zero data retention agreement; now the developer's choice
  decides. Copilot CLI lets a person give one agent another model (`/subagents`).
  [Copilot CLI command reference](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-command-reference).
  For Android Studio, delegated model selection remains unverified: GitHub's subagent guide describes inheritance
  from the main session.
  [GitHub's subagent guide](https://docs.github.com/en/copilot/how-tos/copilot-in-your-ide/use-copilot-agents/use-subagents?tool=jetbrains).
- **One Reviewer, and a second only when configured.** With one model for everything, a second Reviewer costs the
  developer's credits and adds little. So an unset `review.panel` is `single` in a Copilot chat, whatever the
  risk score, and an unsure Reviewer calls nobody. `review.second_model` or `review.second_engine` is the
  developer asking for the second one: then every first full review gets two. An explicit `review.panel` wins.
- **A second Reviewer never changes in silence.** `second_model` alone is Copilot's own subagent, spawned with that
  model. Only the subagent tool knows whether it takes it, so the chat reports a refusal (`review second
  --refused`) and the Reviewer goes out again on the chat's model. The same happens when the other tool is not
  installed or its run fails. The answer carries a `warning` with the reason and who reviews instead, the
  stage log keeps it, and `reviewed_by` names both once the reviews are merged. The CLI cannot see which model a
  subagent ran on: it names the one that was asked for. `other` is Codex, else Claude Code: Copilot is
  neither, so there is no opposite to pick. Tried in Copilot CLI 1.0.129 with a stand-in provider: the agent
  without a model follows the chat's, `model` in the call wins, and an unknown one is refused.
- **The other tool's review leaves the chat.** It can take 60 minutes, more than a Copilot command may, so
  `review second --detach` runs it like the gate and `next --wait` follows it in blocks of 90 seconds. A chat
  that comes back waits for the process already recorded for the request. The process writes its own result file
  and publishes it only while it still owns the request. If the reviewed source tree changed, the workflow requests
  a second review of the current tree before merging findings.
- **Waits of 90 seconds.** A Copilot command has a time limit that differs by editor, and its end wakes nobody.
  The gate runs in a process of its own (`gate --detach`) and `next --wait --timeout 90` is repeated. `next --wait`
  follows only what already runs, a gate queued for a build slot included. A base build that has to start and a
  device in use keep their own command, with the same limit: `next --wait` starts no build, and answers at once
  when every emulator the run may open is taken. A late before capture waits for a busy device up to
  `device.wait_max_seconds` before recording why it was skipped, in a ticket and in `/android-review`.
  Each wait uses the remaining budget up to 90 seconds. After it returns, the chat asks the workflow for the next step.
- **Long device commands are jobs** (`device_jobs.py`). A build, an install, a replay, a login or a forced scenario
  runs in a process of its own; the call answers the result, or `running` after 90 seconds, and the same command
  again follows it. The command handles that polling because every host shares the agents' instructions.
  A result is handed over once and only while the job's starting inputs still match. Repository files, replay
  flows (including Maestro helpers) and scenario patches have separate keys. Input changes during the job give
  it one retry, since a build may rewrite a tracked input itself (a `build` then runs its retry in the
  [base checkout](#a-build-that-writes-the-changes-files-runs-away-from-them)). If inputs change again, the command exits with
  `stale_inputs` and names the affected inputs. A change after the job ended starts a fresh attempt.
  A run that a driver conducts has no jobs: the
  driver waits by itself. `emulator --wait` and `--wait-free` keep no state, so they are only cut short (`waiting`).
- **A device goes back with its Copilot process.** The lease keeps the process that the stages keep, so a closed
  editor frees the device at once instead of after three hours. That process is one per editor: closing one chat
  of an open editor frees nothing. A job outlives the chat's commands, so it is told that process
  (`ANDROID_WORKFLOW_COPILOT_JOB`). With no Copilot process above the command, the three hours stay.
- **One agent at a time**, no team split, the second Reviewer after the first, and a new agent for a fix round:
  resuming an agent and running several at once are not the same in every Copilot editor.
- **A session that died.** When a stage starts, the run keeps the chat's `COPILOT_AGENT_SESSION_ID` and the
  Copilot process above the command. `start` hands the stage out again only when it is this same chat (its
  agents run in the foreground, so a new command means none is running) or that process is gone. Anything else
  (another chat of an open editor, a stage started on another host, an editor that was not recognized) may
  still be alive: `next` asks, and only `start --take-over` releases it. Other hosts never release a stage
  this way.
- **A PR review and a bug triage follow the same rules** (`copilot.Flow`: each one's own `next` and `start`).
  `review next` used to name the Reviewer, the second one and the media analyst at once, all marked as started. A
  chat that spawns one at a time and dies left the others marked with nobody at work, so in Copilot each call hands
  out one and marks only that one. A Reviewer who was only reading new comments is asked that again, not a whole
  review.
- **Nothing follows a PR after its review.** The follower opens each new round in a Claude Code or Codex tab, which
  the developer did not choose, so a review posted from Copilot is excluded from automatic follow-up.
  `review wait` reads the PR once in Copilot and leaves follow-up in the chat. `/android-review N` reads it again.
- **`triage start` with no report goes on.** The chat that comes back does not have the report's words, and asking
  for them again could start another triage. The checkout's triage answers for them on every host. `--take-over`
  only applies to the current triage. A reproduction retry belongs to the chat that starts it.
- **An interrupted fix round is not a fix round.** Without a mark (`round_restarted_at`), the round of the dead
  session would count as one that ended with no change, and the run would end in a draft.
- **The watch ends the turn.** An endless loop of 90-second waits would spend the developer's credits.

## A company's GitHub is found by evidence, and a PR that cannot open is named

Checked with a local stand-in for a GitHub Enterprise Server, never with a real one.

- **Evidence, not the name.** A GitHub Enterprise Server can be on any host name, and a name with "github" in it
  can be something else. `hosts.py` takes a `gh` login kept for that host, else a `X-GitHub-*` header on
  `https://HOST/api/v3/meta`, which the server sends without a login too. github.com is never asked.
- **A token variable is no evidence.** `gh` answers `GH_ENTERPRISE_TOKEN` for any host that is not github.com, so
  trusting it would send a company's token to whatever host `origin` is on.
- **Every `gh` call names the host.** With one login only, `gh api` goes to that login's host, whatever the
  repository. `GH_HOST` keeps it on the repository's own, and the token goes in the variable `gh` reads there.
- **`curl` asks, not Python.** A company certificate is often trusted by the system only, and Python has its own list.
- **What is missing ends the run.** Not GitHub, no login, no answer or a refused PR: the change is committed and
  pushed, `delivery.json` keeps `pr.missing`, and `next` answers `done` with that reason. It is not asked again on
  its own, so nothing loops; `deliver` opens the PR later from the same commit.
- **Captures are dragged in by hand.** `gh` refuses to attach files on GitHub Enterprise Server, so `deliver` says so
  and opens the folder. A `ghe.com` tenant takes them like github.com.
- **The token goes on the first request of a download only.** The server answers an attachment link with a signed
  link on the same host, and answers 404 to that one when the token comes along.

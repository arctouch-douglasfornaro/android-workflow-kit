---
name: android-workflow
description: >-
  Host-driven Android ticket pipeline: plan, implement with tests, gate,
  independent review, device verification with before/after evidence, PR, and a
  PR Watcher that answers review comments, fixes CI and merges when approved.
  Use when the user types /android-workflow, /Android Workflow, or asks to run
  this workflow on an Android ticket, Jira or Linear id, or to watch or answer the
  comments of a PR this workflow opened ("Use o Android Workflow", "PR Watcher").
  With no ticket it listens for the developer's own open PRs and watches each
  one in its own session until merged ("watch my PRs", "fica ouvindo meus PRs").
---

# Android Workflow

This file is the single source of truth for the workflow. Each agent's own rules live in
`agents/aw-*.md` next to it.

**Goal:** a precise PR, fast and cheap. Every rule below serves one of the three: precision
(project patterns, verifiable AC, tests, gate, independent review, device proof), speed
(parallel work, scoped builds, skipped stages on simple tickets) and cost (small orchestrator
context, the cheapest model tier that does each job).

A ticket run goes to the **driver** first (*The driver*, below): the CLI runs the whole loop and you only
relay its questions; you need nothing else from this file for it. When there is no driver (`CLI run`
answers `status: llm`, or a `--watch`/listener invocation), you are the **orchestrator**: the Python CLI
detects, locates, gates and records, the agents do the work. **Then read `orchestrator.md` (next to this
file) first**: the rules every orchestrator follows (your job, the CLI and its loop, logging completion,
untrusted input, outward actions, tickets, retro notes). Here, in addition:
- a merge or sync conflict → the Implementer, never you;
- a screenshot or render the developer asks for → `aw-media` mode `render` (`CLI render run`), never
  a test written into the repository's sources;
- Figma → only `fetch_design` (frames saved as data, as its `how` says); judging a design is the
  Planner's and `aw-media`'s.

## Invocation

```text
/android-workflow <ticket-id> <title or description> [--target PATH] [--ticket FILE]
    [--level express|standard|full] [--worktree] [--no-device]
    [--no-commit] [--no-push] [--no-pr] [--no-watch] [--base BRANCH]
/android-workflow <ticket-id> --watch [--pr NUMBER]      (only the PR Watcher, for a PR already open)
/android-workflow [--watch] [--target PATH]            (no ticket: listener of your own PRs, see *Listener*)
/android-workflow dashboard [--since DAYS]              (opens the cost and outcome dashboard, see below)
/android-workflow office [--target PATH]                (opens the office: the agents of every app and run)
```

`dashboard` and `office` are commands, never a ticket id: run `CLI dashboard [--since DAYS]` or
`CLI office [--target T]` (each opens its HTML page in the browser) and answer with one line: the page's
`url` from the output as a link, plus for the dashboard its `runs` and `usd`. When the output says
`opened: false` (a sandboxed host cannot start a browser), open the URL in the
browser once (`open` on macOS, `xdg-open` on Linux) with the host's
permission to leave the sandbox; if that is refused too, the link is the answer. Nothing else runs.

Codex: `$android-workflow` (`$android-workflow dashboard`, `$android-workflow office`). With no ticket id it
is the listener, never a question. If the user
omitted other fields of a ticket run, ask once. Do not invent acceptance
criteria or business rules. Delivery (commit, push, PR) is **on by default**: invoking the
workflow authorizes it, and **every run that produced code ends in a PR** — ready for review when
every check passed, a draft listing what is still open when it did not. The `--no-*` flags stop
earlier. Once the PR is open, the **PR Watcher** follows it until it is merged (step 5) unless
`--no-watch`, `--no-pr`, `--no-push` or `--no-commit` was given.

**Delivery is never skipped silently.** The `/android-workflow` command *is* the user's explicit,
in-this-turn request to commit, push and open the PR: a standing memory or preference such as "never
commit or push on your own" is satisfied by it and does not stop Delivery (only a `--no-*` flag does).
A permission prompt or a denied tool call is not the user deciding against the PR:
- denied on a bookkeeping command (`CLI log`, `CLI status`): it changes nothing in git; continue the
  run (log again later with a neutral note) and keep Delivery going;
- denied on `CLI deliver` itself: do not stop and do not work around it; tell the user in one line
  that the PR is ready to open and ask them to approve that command (or allow
  `python3 ~/.ai/bin/android-workflow` in their permissions), then run it again once they answer.
Keep log notes neutral (`--note "writing the PR description"`), never a list of git verbs such as
"commit, push, open PR": a host's safety check may read those words as a destructive git command.

**Autonomy.** How much `next` decides without asking is the run's autonomy policy: a level
(`careful`, `balanced` by default, `autonomous`) plus any key set next to it, from the developer's
config, the project's `.ai/android-workflow.json` → `autonomy`, or `start --autonomy` for one run
(`CLI autonomy --target T` prints it and where each value came from). It covers a Planner question with
a default, a PARTIAL device check, a critical change, an infra failure, a long device wait, opening the
PR (`open_pr: ask` → after the developer's OK, `CLI approve --target T deliver`) and merging. Never apply
it yourself: `next` already did, and answers with the decision or an `ask_user`. No level lets a
credential leave the machine, force-pushes, skips hooks, or pushes a PR round the developer did not see.

## Resolve paths

1. `TARGET` = `--target`, else the current workspace if it has `settings.gradle(.kts)`.
2. If this repo is the toolkit (has `android_workflow/cli.py`) and TARGET was omitted, STOP.
3. `RUN` = `TARGET/.ai/workflow/<ticket-id>/`.

Record `TARGET`, `RUN` and `CLI` in the first chat message, and end that message with the office
the user opens to watch the agents: `office_message` from the `start` output, copied as is, on its
own line (a bold `Office:` label and a `file://` link that one click, Cmd+click in a terminal, opens
at this run; `status` prints it too). Never reword it, build that link yourself or read that page. Fetch the ticket (`orchestrator.md` →
Tickets) and pass it to the Planner.
A tracker with no GitHub autolink (Linear) gets a clickable ticket in the PR body when the project's
`.ai/android-workflow.json` has `tickets.links`, a URL per tracker with `{key}`
(`{"linear": "https://linear.app/<workspace>/issue/{key}", "jira": "https://<site>.atlassian.net/browse/{key}"}`):
`CLI deliver` turns the bare key into that link. The main checkout's value also counts for its worktrees.

## Agents

| Role | Agent | Tier | Runs |
|---|---|---|---|
| Setup | `aw-setup` | strong (only small steps: standard) | only for the `missing_steps` of `CLI setup`, with the tier its `spawn` entry names |
| Planner | `aw-planner` | strong | standard and full levels |
| Tech Lead | `aw-tech-lead` | standard | only for a team (`CLI next` decides, Execute 4): splits the plan into slices, then integrates them |
| Implementer | `aw-implementer` | standard | always: code **and** its unit tests; resumed for every fix round. A team runs up to 3 at once, one per slice |
| Reviewer | `aw-reviewer` | strong (delta rounds: standard) | at the same time as the gate, once the Implementer is done; a second one (`role: second`) when `next` names it |
| Device | `aw-device` | standard | `before` + `after` when `device_required` |
| Delivery | `aw-delivery` | fast | after `finish`, unless `--no-commit`: writes the PR body, runs `CLI deliver` |
| PR Watcher | `aw-pr-watcher` | standard | after the PR opens, unless `--no-watch`: triages new comments and failing checks, answers on the PR |

Tier maps to opus/sonnet/haiku on Claude Code; Codex uses the model and effort declared for each role;
Cursor and Gemini inherit the session model.

### Terms

- **Proof** (`--proofs`): what proves an AC: `unit | render | interaction | device | both`.
  **Capture** (`--evidence`): the media the device keeps for it: `video | still | events | none`.
  **Evidence name**: the name a recipe step gives one capture (``Capture `<surface>-happy` ``); it names
  the flow and its files in `media/before` and `media/after`.
- **Round**: a fix round the CLI counts (gate, review, device: `fix` from `next`). A **local retry** is an
  agent's own compile or test correction inside one round (the Implementer's two); the CLI never counts it.
- **The watch**: the `pr wait` loop of step 5. The **PR Watcher** is the agent (`aw-pr-watcher`) that
  loop spawns for each `action`.

### How to delegate, per host

Every spawn passes the same inputs: `TARGET`, `RUN`, `CLI`, `AW_STAGE=<Role>` (`AW_STAGE=Implementer/S2`
for a slice), the level, the mode or fix-round finding IDs, and nothing else — the agent reads its
files itself. On Codex, name the agent `aw_<role>` (`aw_implementer_s2` for a slice, `aw_tech_lead`):
its prompt is not readable on disk, so the name is how the office tells whose tokens it is reading.

| Host | Spawn | Resume for a fix round |
|---|---|---|
| Claude Code | Agent tool, `subagent_type: aw-<role>` | SendMessage to the agent id |
| Codex (needs `[features] multi_agent_v2 = true`) | `spawn_agent` with agent type `aw-<role>` (`~/.codex/agents/aw-<role>.toml`) | `send_message` / `followup_task` to the same agent |
| Cursor | delegate to subagent `aw-<role>` (`~/.cursor/agents/`) | new subagent with the finding IDs |
| Gemini CLI / Antigravity (`agy agents` lists them) | subagent `aw-<role>` (`~/.gemini/agents/`) | new subagent with the finding IDs |
| Other with subagents | generic subagent: "Read `<skill>/agents/aw-<role>.md` and act as that role. Inputs: …" | same |
| No subagents | run the role inline: read only that role file, do it, write its artifact, then drop it from working memory | — |

On Codex, if the named type is unavailable, put the same stage prompt in a temporary file and run
`CLI codex-agent --target TARGET --role aw-<role> --prompt-file PROMPT` in the background.
It returns the agent's `text`, `tokens` and `session`; use `--resume SESSION` for later rounds.
Use the named role or this command for every Codex stage. A generic Codex agent inherits the session
model, so a previous generic thread needs a new named or headless agent. If the configured launch
fails, report the error and pause that stage. For other hosts, an unavailable named agent uses the
generic-subagent row. Missing registrations: run `~/.ai/link.sh` once.

## Commands (exact syntax; do not probe with `--help`)

The commands you type yourself; the rest come whole in `next`'s answers (`command`, `how`, `then`),
and every command is in `tools/android-workflow/README.md`.

```text
python3 ~/.ai/bin/feature_workspace.py --repo-root T --ticket ID --title "…" [--worktree]
CLI setup    --target T [--source-repo MAIN]
CLI start    --target T --id ID --title "…" [--type bug --reproduction "…"] [--level L] [--autonomy L]
CLI next     --target T [--no-device] [--no-watch] [--level express|standard] [--dry-run] [--returned <Role> --note "…" [--file P]… [--tokens N]] [--wait]
CLI resume   --target T --question-id Q --answer "…"
CLI update-spec --target T [--surfaces ui] [--acceptance "a|b"] [--question "q1|q2"]
CLI log      --target T --stage <Role> --status started|completed --note "…" [--slice S2] [--file P]… [--tokens N] [--wait-seconds S] [--no-code "why"]
CLI finish   --target T [--skip-device "r"] [--no-device [--developer-said "quote"]] [--draft "r"] [--accept-partial "what"] [--keep-device "why"]
CLI deliver  --target T [--subject "ID: …"] [--keep-body] [--no-push|--no-pr]
CLI pr wait|status|feedback|merge|sync|launch|finish|release --target T [--pr N] [--timeout S] [--continue] [--stay]
CLI pr reply --target T --item ID (--body "…" | --skip "why" | --approved) [--edit]
CLI pr body  --target T --section "<heading>" --file F.md       CLI pr ci --target T --check NAME --as ours|unrelated|rerun --reason "…"
CLI pr base  --target T --set BRANCH       CLI pr rerequest --target T --reviewer LOGIN       CLI pr gh --target T -- <gh args>
CLI render prefer --target T --mode auto|device|render          CLI emulator --target T --stop
CLI office|status|list --target T          CLI clean --target T [--ticket ID | --stale [HOURS]]
CLI cleanup --target T [--all] [--pr N] [--base] [--dry-run]
```

## The driver (default): the CLI runs the loop

A ticket run starts with one command, before anything below:

```text
CLI run --target T --id ID --title "…" [--description "…"] [--type bug --reproduction "…"] [--level L]
    [--autonomy L] [--worktree] [--no-device] [--no-watch] [--no-commit|--no-push|--no-pr] [--host codex]
```

Pass the developer's flags as given (`--host codex` on Codex). When the developer gave the ticket's text
(it is in no tracker, or they pasted it), pass it whole as `--description`; otherwise the driver reads the
tracker itself. Its answer:

- `status: llm` (the project set `orchestrator.mode: llm`): skip this section and follow *Execute*.
- Otherwise the driver (a script, `driver.py`) runs everything in *Execute* by itself, from the workspace
  to the merge: the agents run headless, the CLI decides every step, and no turn of yours is spent on the
  loop. Run the command in the background (Claude Code: `run_in_background`) and end your turn with one line.
  The task's end wakes you with an `event`; after `started`, run `CLI run --target T --await` in the
  background again (no `--since`: the CLI wakes you as `orchestrator.progress` says; by default only for a
  question or the end, while the developer follows the run in the aw-live pane or `CLI watch`, at no token
  cost). After a `question` start no wait: ask, end
  your turn, and let the `--answer` command below wait:
  - `started`: the run exists; paste its `office_message` and its `target` (the worktree the run works in),
    and one line with its `watch` command (to follow the run live in another terminal).
  - `progress` (`orchestrator.progress` is `milestones` or `full`): write its `lines` as they are, one bullet
    each, then `--await` again.
  - `question`: ask the developer its `question.question` once, word for word, with its `options` as the
    choices (AskUserQuestion when the host has it). Then run `CLI run --target T --answer "<their reply,
    verbatim>"` in the background the same way. Never answer for the developer.
  - `ended`: say its `ended` and `why` in one line (`merged`, `closed`, `done`, `needs_user`,
    `blocked`, `stopped`) with the office link; a `blocked` or `needs_user` says what the developer does.
  - `ended: crashed` (a bug in the driver; `why` names the error and its line): record it with `CLI retro note
    --target T --stage orchestrator --cause tool_gap --text "<why>"`, tell the developer in one line, and drive
    the rest of the run yourself from *Execute* (`CLI next`, `pr wait`) without asking: a resume would hit the
    same bug. The PR stays watched until merged or closed.
  - `stopped` (the driver died with no `ended`): run `CLI run --target T` again; it resumes where the run is.
    A second `stopped` in a row without progress counts as `crashed`.
- The developer writes while it runs:
  - the reply to an open question → `CLI run --target T --answer "…"`;
  - anything else about the ticket (a requirement they remembered, a correction, "also do X", "don't touch Y")
    → `CLI run --target T --tell "<their words, verbatim>"`, then one line: the agent at work takes it now (the
    Planner, Tech Lead or Implementer is resumed with it), a finished change gets one more Implementer round
    (after the PR, pushed to it), and the Reviewer checks it. Never change the code yourself while it runs;
  - "stop", "cancel", "para" → `CLI run --target T --stop` (the driver and every agent it started);
  - "status" → `CLI run --target T --status`.
  Never run `next`, `log`, `pr wait` or spawn a workflow agent while the driver runs: the CLI refuses a `next`
  from anyone else.
- The run belongs to this session: closing it (or quitting the agent) cancels the run, its agents and its
  device within seconds; `CLI run --target T` from a new session resumes it. A run started with `--detach`
  belongs to no session.
- A ready PR with `watch.auto_merge` off does not end the driver: it notifies the developer once and keeps
  watching until the PR is merged or closed.
- Once the driver ended (`done`, `needs_user`, `blocked`, `stopped`) and the developer wants to change
  the PR, work in the run's `target` (its worktree) from this session, or `CLI run --target T` again to let
  the workflow do it.
- A host with no background notices: run it in the foreground with `--limit 570` (and `--await` once the run
  exists) and again while it answers `event: timeout`.

## Execute

1. **Workspace first, in-place by default:** run `feature_workspace.py` without `--worktree`
   unless the user asked for one. On this ticket's branch it continues there; on the base branch it
   creates or reuses `<user>/<ID>-<slug>` in the same checkout. With `--worktree`, or when it prints
   `auto_worktree:` (the checkout is on another ticket's branch, or another ticket's run is going
   there: never share one checkout between two sessions), `TARGET` becomes the printed
   `worktree_path`. `start` refuses a checkout where another ticket's agent is still working; only
   when the user confirms that session is gone, `start --take-over`. Starting a ticket in a new
   worktree closes its unfinished copy in the other checkout as `moved`. A new branch starts from
   today's base (`daily_base:` in its output): one pinned commit per repository per day, so every
   ticket of the day shares one base APK; it moves forward by itself when a ticket needs newer code. The script initialises what the main checkout already
   uses (initialised submodules, `local.properties`) and prints `bootstrap_*` lines; relay any
   `bootstrap_submodule … failed` or `bootstrap_not_copied` line to the user and STOP until they
   answer; no agent works around it (nor runs the repository's own worktree setup scripts).
   An `other_ticket_branches:` line means this ticket already ran: name those branches and ask
   whether to continue before `start`, so a repeat run is a choice, not an accident.
2. **Setup, once, on the final `TARGET`:** `CLI setup --target TARGET [--source-repo <main checkout>]`.
   `ready` → reuse. The CLI keeps an accepted profile current by itself, with no agent: a worktree adopts
   the main checkout's setup (`adopted_setup`), and a changed build, a moved cited file or an edited
   profile is re-checked by code (`rechecked_setup`); never copy the profile or run `setup --accept` by hand.
   Every run checks; only what is missing runs. For each entry in `spawn`, spawn `aw-setup` with its
   `steps` and `tier` and the JSON: a `blocking` entry (`needs_setup_agent`) finishes before `start`,
   its questions batched to the user once; the `feature_map` entry runs in the background and is never
   waited on (the Planner and the Device use the map when it is there). `profile` is a full Setup (a project
   never set up, or `--force`); `profile_delta` fixes only the `facts_changed` the code found wrong. A
   missing formatter or app id never blocks a domain-only ticket.
   `new_options` (kit options this project never answered) → ask the developer once, in one batched
   question with the start message: each key's `what`, its `suggested` value, and set / later / never.
   Record the answer with `CLI options --target TARGET --set KEY=JSON` / `--later KEY` / `--decline KEY`
   and go on; the run never waits on it, and a declined option is never asked again.
3. **Ticket:** `CLI start` (add `--type bug --reproduction "..."`, `--acceptance "a|b"`,
   `--surfaces` when known, and the developer's `--level` and `--no-device`). It writes `ticket-spec.json` (with the
   level the rules give) and `change-set-map.json` (the likely files).
   With `conductor` in the answer (Claude Code), spawn it and relay as `conductor.md` says, instead of looping yourself.
4. **From here on, `CLI next` decides.** Run `CLI next --target TARGET [--no-device] [--no-watch]`
   and do the one thing it returns, then run it again. It reads the run's files (state, verdicts,
   source fingerprints, round counts) and answers with `next` and a one-line `why`; the same files
   always give the same answer, and each answer is appended to `RUN/decisions.jsonl`. Do not
   re-derive what it decided (level, team or single, which checks to run, fix round or draft,
   device or skip): those rules live in the CLI, not in your reading of this file. When it hands a
   stage to an agent it already logged that stage `started` (`logged`), so do not log it again; a
   repeated `next` while the agent works says `wait`. Every background command that ends (the gate,
   `device build`, `pr wait`, an emulator), passed, failed or killed, is followed in that same turn by
   `CLI next` and one line to the developer: a session never goes quiet while the run waits on
   nothing. A gate whose process died is marked not finished by `next`, which runs it again.
   - The level is the CLI's: `express` for a look-only change (a color, text, size or icon on at most
     2 files, low risk, not a bug), which skips the Planner, writes no new test, gets a standard-tier
     review and one render or device capture with no base build; `full` for risky work; `standard`
     otherwise. Only the developer's `--level` overrides it.
   - `update_spec` (express): run `CLI update-spec` as `how` says, with the AC and surfaces from the ticket text (a
     visible change is `ui`), then `next`.
   - `spawn`: spawn (or, with `resume`, resume) `agent` with `mode`, `level`, `ids` (fix-round
     finding IDs), `read` (the reports they come from) and `premise` when present (the same check failed
     two rounds in a row: pass it as is), as in *How to delegate*. On Claude Code, `tier: standard`
     uses Sonnet. On Codex, each role keeps its configured model and reasoning effort for all rounds.
     `also` lists commands to start in the same turn, in the background (the emulator, the base
     build, a second `next` that says whether to capture the device `before`). `slices` → one
     `aw-implementer` per slice in the same turn, each logged with `--stage Implementer --slice S<n>`.
     `accounts` → tell the developer its `tell` in one line and go on (the CLI also notified them): the
     plan's captures log in as an account with no credentials on this machine yet.
     `first` → run it before spawning. `replay`, `scaffold`, `done` and `serial` → pass them to `aw-device`
     (the serial is leased to this run while it is on the device; the next answer that needs no device
     gives it back, and `released_device` says so). `budget_seconds` → pass
     it to `aw-device` (`before` writes the flows while the Implementer works, `after` replays them and judges).
   - `checks`: run what `run` lists in the same turn: `CLI gate --target TARGET` (long command
     timeout, e.g. 30 min) and/or `agent` (`aw-reviewer`, `mode` `full` or `delta` with the `fixed`
     IDs and the `tree` it reviews) in the background. A review.json of another tree is refused at `log`. The review only reads code, so it never waits for the gate.
     With `second` (the CLI's panel picked two Reviewers from the diff), spawn that second `aw-reviewer` in
     the same turn with its fields as given (`role: second`, `focus`, `writes`, `never_read`, `tree`), and
     pass `focus` to the first one. A `spawn` or `wait` with `role: second` is that second Reviewer too
     (an escalation of a lone review, or one still running). A `second` (or a `spawn` with `role: second`)
     that carries `command` runs on another provider (`review.second_engine`): run that command in the
     background (60 min timeout) instead of spawning an agent; it ends when the review is written, then
     `next`. It writes `RUN/review.second.json`, never
     logs the Reviewer stage, and never sees the first one's review.json; `next` merges the two. Start `also`
     in the background too (`CLI device build`: the APK the Device installs, built before it holds a
     device).
   - `fix` (a team): resume the Implementer of each slice in `routes` with its IDs (logged with its
     `--slice`), the Tech Lead for `Tech Lead`.
   - `wait`, `wait_prebuild`, `wait_device`: an agent, a build or a device is still busy; run
     `command` if given (long timeout or in the background), else wait for the agent's return, then
     `next`. A base build still running or an emulator `booting`: `CLI next --wait` does both in one call. A `wait` with `if_returned`: when that agent already returned, run it (its `completed`
     was never logged, so `next` would wait forever). `log … --status completed` refuses a stage whose
     file (plan.md, implementation-notes.md, review.json, device-report.md, pr-description.md) is
     missing, empty, the stub or older than the round's `started`; `next` then answers `spawn` with
     `resume` for that agent: resume it to write the file, never write it yourself. `wait_device` starting with `booting`: an
     emulator is starting for this run (`CLI emulator --wait`); otherwise it names the run holding each
     device and `CLI emulator --wait-free` returns once this run has one (a performance ticket already gets a
     GPU device first; one whose measurement needs an API, e.g. a benchmark module's minSdk, adds `--for perf --min-api N`; an AC only a tablet shows, `--for tablet`). A `wait` with `build_wait`: the run's build is queued for a build slot; keep waiting, it is not stuck. Past `device.wait_max_seconds`
     (900) of waiting it answers `ask_user` instead (keep waiting / JVM renders / skip the device).
   - `spawn` with `with_agent` (route `both`): spawn both in the same turn: `aw-device` for the AC that
     need a running app and the `with_agent` (`aw-media` mode `render`) for `render_ac`, the states the
     device does not reach. Tell the Device agent those AC are the renders' and not to spend its budget on them.
   - `spawn` of `aw-media` mode `render` (route `render`, or no device): pass `ac`, `interaction_ac`,
     `modules`, `design`, `budget_seconds`, `previews`; it writes `RUN/render-request.json`, runs `CLI render run`, judges the images and
     runs `CLI render verdict` (in the `render` route that verdict is the device report). No emulator, no APK.
   - `fetch_design`: the ticket links a Figma frame. With the Figma tool (MCP: `create_session`, then
     `get_design_context` for each `links` entry; `get_screenshot` too when the host can save it as a file)
     write each `writes` file as data: size, layout and spacing, colors, typography, texts. No Figma tool →
     `CLI render design --target TARGET --skip "<why>"`. Then `next`.
   - `replay_before`: run `command` (the saved flows on the cached base APK, no agent: the `before`
     column the run could not capture earlier), then `next`.
   - `finish`: run `command` as is. With `draft`, the PR opens as a draft listing what is open.
     **Never skip the device on your own.** `finish --no-device` is refused unless the run was started
     with `--no-device` or `--developer-said "<the developer's words, verbatim>"` quotes them; the stage log
     and the PR quote those words, and nothing says the developer asked otherwise.
     The one exception is the kit's rule: when the Device could not reach the changed
     surface by navigation (`Unreachable: <why>` in a BLOCKED or PARTIAL device-report.md, nothing under
     Anomalies), `next` answers `finish` (`--skip-device` / `--accept-partial` with that reason) and you run
     it without asking; the PR opens ready for review and says the device did not verify it.
   - `ask_user`: ask `question` once (batched), then run `then`. With `options` (a PARTIAL device
     check), offer them as the choices and run the one the developer picks. With `create_avd` (a performance
     ticket and no AVD that renders on the GPU): run its `yes` commands only on the developer's explicit yes;
     a no or no answer → its `no` option (the run measures without frame numbers, never waits); never create an AVD otherwise.
   - `watch` / `done`: step 5 / the Done summary; run `also` (`CLI emulator --stop`: gives the device
     back and closes the emulators the workflow started that no other run is waiting for) first.

   When an agent returns, log its `completed` yourself (agents never run `CLI log`; see *Chat log and
   telemetry*), then act on its first word. Verdicts in files (`approved`, `PASS`, `FAIL`, `PARTIAL`, the
   Device's `BLOCKED`) are `next`'s to read; these returns are yours:

   | Return | From | You do |
   |---|---|---|
   | `READY`, `TEAM`, `SINGLE`, a summary | any | `next` |
   | `NEEDS_INPUT` | Planner | unless `next` already says `ask_user`: `CLI update-spec --target TARGET --question "q1\|q2"`; ask, `CLI resume` each answer, `next` (it re-runs the Planner) |
   | `NEEDS_DECISION` | Implementer | ask the developer that one question; resume it with the answer (an AC change: `CLI update-spec --acceptance … --proofs …` first); never a redesign round on your own |
   | `NEEDS_OTHER_SLICE` | Implementer (slice) | resume the Tech Lead with it |
   | `BLOCKED` | Implementer | an environment error: tell the developer and stop |
   | `TOOLKIT_DEFECT` | Implementer | `finish --draft "<the defect>"`, then Delivery |
   | `NEEDS_APPROVAL` | Delivery | see *Invocation* |

   A red gate is never waived by hand; a gate that itself looks wrong (a misclassified waiver, a
   parser miss) is a toolkit defect: `finish --draft`. No agent edits the
   toolkit (`~/.ai`) during a run; `start` fingerprints the code that judges a run, and a change to it
   is noted in the stage log and fingerprinted again (the run goes on; never re-run `start` for it).
   `start` on a run that is not finished resumes it: every AC, stage, verdict and metric stays; a new
   AC is only appended.

   The rules `next` applies live in `android_workflow/decide.py` (summary: `docs/cli-decisions.md`).

5. **Watch the PR** (unless `--no-watch` or a `--no-*` flag stopped before the PR; `--watch` starts
    here for a ticket whose run exists, and with no run: `CLI start` with the PR's title, then this).
    A request such as "see the PR comments", "veja os comentários do PR" or "resolve the comments"
    is this loop too, never a one-shot look (`pr status` alone, or spawning `aw-pr-watcher` by hand):
    `pr wait` → watcher → fix → push → reply → `pr wait`. The CLI reads the PR; you act on the one
    `action` it returns, then run its `then` (the next command, `pr wait` again). Loop:
    `CLI pr wait --target TARGET [--pr N]`: it polls GitHub (every minute, slower while nothing
    changes) and returns as soon as there is something to do. Run it in the background where the
    host allows (Claude Code: `run_in_background` with `--timeout 3300`), else in the foreground
    with the default `--timeout 540` and a 10-minute command timeout; `timed_out` → run it again.
    The loop never pauses for the developer: while an `ask_user` waits for an answer, `pr wait --stay`
    keeps running in the background, and every `pr reply` returns `then` with the next `pr wait`.
    Only when the autopilot follows PRs itself (`autopilot.follow: supervisor`, off by default) does it take the PR from this session: `pr wait` reads
    once and, with nothing to do, answers `handoff` → `CLI pr release --target TARGET`, then end the turn
    with its `tell` line (a launched tab closes; the autopilot merges, syncs a PR that is only behind and
    finishes a merged one by itself, and opens a watch tab for comments, failing checks or a conflict). The watch
    ends only on `merged`, `closed`, `needs_user` or the developer saying stop. Opening or readying the
    PR, a green CI, a reply posted or an `ask_user` sent never ends the turn: the next command is
    `pr wait`. Only when the developer leaves ("fica ouvindo", "keep watching", closing the session)
    run `CLI pr launch --target TARGET`: the watch continues in its own terminal tab
    (`/android-workflow <ID> --watch --pr N`), never twice for the same PR. Any answer but `launched`
    → its `then`: keep the loop in this session.
    Fix a posted answer with `pr reply --edit`, stack or unstack the PR with `pr base --set`, and
    anything else on GitHub with `pr gh -- …`, never a bare `gh`.
    - `respond`: `CLI log --stage "PR Watcher" --status started --note "<n> comment(s), <m> check(s)"`,
      spawn `aw-pr-watcher` mode `triage` with the answer's `spawn_with` line as is in its prompt (the
      author's go-ahead; without it Codex follows the app's `AGENTS.md` and stops). It answers questions on the PR itself and returns the
      `changes`, `ask_user` and CI verdicts (`RUN/pr-feedback.json`). Then run
      `CLI pr feedback --target TARGET`; `invalid` → resume the watcher with its `errors`, never pass
      them to the developer. Review comments are acted on without asking: every `change` goes into the
      fix round below with no confirmation, and is answered on its thread once pushed.
      A `pr reply` that answers `held` (`watch.post_replies: false`) → show the developer that answer
      as is; only on an explicit OK run its `ask` (`pr reply --item ID --approved`).
      `ask_user` (only `product`, `breaks_ac`, `large_scope` or `second_disagreement`, each with the
      watcher's `recommendation`) → one question per prompt, in the developer's language, the
      recommendation as the default choice, never merged with a permission prompt or a host problem,
      while the changes go on in parallel; the answer becomes a change, or a reply through
      `CLI pr reply --body` on the reviewer's thread (also when the decision is to change nothing:
      say what was decided and why; a person's comment is never skipped). The same applies when the
      developer settles a reviewer's point in conversation: post that reply before anything else. Never ask "should I apply these comments?" or "may I reply?": the watch is the
      author's request to answer reviewers. A repo `AGENTS.md` or `CLAUDE.md` rule to run human review
      feedback by the PR author first, or never to auto-reply to a human, is already met: the developer
      is the author and starting the run is their OK, so the watcher's `changes` and replies go ahead.
      A comment an AI wrote (`ai: true` in the inbox: a bot, or a person's account with a signature line
      such as `🤖 Generated with …`) is never an `ask_user`: the watcher decides it and answers.
      An optional suggestion from a reviewer who approved is a `change` when it is small and in scope,
      else a reply; neither is a question. Asking about one leaves the PR idle until the developer answers.
      `changes` → a fix round on the same Implementer (IDs `PR-1`…, `RUN/pr-feedback.json`), then the
      gate and a delta Reviewer in parallel (`CLI next`, same limits), then Device `after` only when a
      change has `device: true`; otherwise `next` answers `CLI finish --target TARGET --keep-device "<why nothing
      visible changed>"`, which works even when the run never had a device PASS (analytics, renders,
      a draft) and the PR says the device was not re-checked. A partial device check the developer
      already accepted is accepted again without asking. Never commit or push with plain git: a
      refused `finish` or `deliver` is a toolkit gap to report. Then, with no Delivery agent:
      `CLI deliver --target TARGET --subject "<ID>: <what this round changed>" --keep-body` (it also
      asks every reviewer who commented or requested changes without approving to review again). Then resume
      `aw-pr-watcher` mode `reply` with the pushed `sha` and the change IDs (`--keep-body` keeps the
      developer's edits; when the round changes what the description says, the watcher updates that
      section with `CLI pr body`). A gate or review that stays
      red after its fix rounds: push nothing, tell the developer what is open, keep watching.
    - `sync` (`behind` or `conflict`): `CLI pr sync --target TARGET`. `synced` → wait again.
      `conflict` → the Implementer resolves the listed files (keeping both intents), the gate runs,
      then `CLI pr sync --target TARGET --continue` (new files: `git add` them first, it says which).
      Never rebase or force-push. A merged or closed PR is never pushed to again (`deliver` refuses).
    - `merge`: with `auto_merge` (the default) → `CLI pr merge --target TARGET` (it reads the PR again
      and merges only if still ready, never past branch protection); `not_ready` → wait again. Without
      `auto_merge` → tell the developer it is ready and stop (only the driver keeps watching then).
    - `wait` (`waiting_for`: running checks, reviewers who have not approved, a draft, branch rules):
      nothing to do; wait again. Say what it waits for once, not on every poll.
    Failing checks the CLI can classify never reach the agent: a runner or network failure (or a
    cancelled/timed-out job) is re-run once by `pr wait` itself (`wait` for `re-run of …`, logged).
    The rest reach `aw-pr-watcher` with a `hint` (`ours` when the log names a file this PR changed).
    - `merged` / `closed` → `CLI log --stage "PR Watcher" --status completed --note "<merged|closed>"`,
      then, last, `CLI pr finish --target TARGET` (removes this PR's worktree and ends this session,
      launched or started by hand in the run's checkout; `session.itself` → the summary in one message, nothing else runs), stop. Asked to
      delete worktrees → `CLI cleanup` (never `git worktree remove` or `rm -rf` by hand: an open PR's
      run is archived by it and `start` in a recreated worktree resumes it). `needs_user` (only when the project sets `watch.max_rounds` or `watch.max_hours`; both default to no limit) → tell the developer and stop.
    When a PR is ready to merge is the CLI's (approved and nobody asking for changes, required checks
    green, never a stacked PR; the `watch.*` keys in `tools/android-workflow/README.md`). Your own
    comments on the PR are answered like anyone else's (`own: true`); the watcher never answers its own
    replies. Threads are answered, never resolved.

## Listener (no ticket id)

`/android-workflow` or `/android-workflow --watch` with no ticket listens for the developer's own open
PRs and launches one watch session per PR: read `listener.md` (next to this file) and follow it.

Two runs at once (two tickets, two worktrees) are kept apart by the CLI: build slots, one
device leased per run (`wait_device` names who holds each), base APKs cached by commit. With 3 or
more runs, tell the developer to keep `execution.max_parallel_builds` at 2 or less and close
Android Studio.

## How visible AC are proved (JVM render or device)

`CLI next` picks the route (`device`, `render` or `both`) by code from the Planner's `--proofs`;
act on its `spawn`. A render draws a composable in the unit-test JVM; an `interaction` AC (behavior
within one screen) is rendered with steps (taps, typing, swipes) and a frame per step, listed in the
spawn's `interaction_ac`. Both are off until `CLI render probe` passed in the module. The developer overrides with
`CLI render prefer --mode device|render|auto`.

## Review rules (the developer's, local)

When the developer asks for review patterns or a local rule ("review patterns", "vira regra", "cria
uma regra local"), read `review-rules.md` (next to this file) and follow it.

## Android skills

`RUN/skills.json` names the skills each agent reads; the CLI refreshes it (`start`, `update-spec`,
every Implementer `started`) and the Planner corrects it (`CLI skills --add/--drop`). A project
skill on the same topic wins. Never copy a project's skills into the kit.

## Chat log and telemetry

Right before you spawn or resume an agent that `CLI next` did not already log (its answer says
`logged`; Setup, the PR Watcher and team slices are yours), run `CLI log --stage <Role> --status
started --note "<one line>"`: it starts that agent's clock and lights its desk in the office.
Completion and retro notes: `orchestrator.md`; a slice logs with `--slice S<n>`, and a pause to ask the
user adds `--wait-seconds S`. Speak in role names, one line per stage:
`Reviewer: approved, 0 blocking → review.json`.

## Stop

**Before any code exists** — a setup fact that blocks this ticket (e.g. unknown install task for a
UI ticket), an unanswered business question, a missing bug reproduction — there is nothing to put
in a PR: STOP, ask the user, and continue once answered.

**After the code exists** — red gate after 2 fixes, blocking review after one fix, second device
FAIL, device BLOCKED with a device connected, a toolkit defect — never end without a PR:
`CLI finish --target TARGET --draft "<why it stopped>"` records every unresolved check as a known
issue, then `aw-delivery` delivers a **draft** PR that lists them. Tell the user what unblocks it.
A later delivery of the same run with no open issues marks that draft ready for review by itself.

## Done

`finish` exited 0, TARGET has a source diff outside `.ai/workflow/`, and — unless a `--no-*` flag
stopped earlier — the PR is open (and, while watching, until it is merged, closed or handed to the developer): ready for review when the gate passed, the review is `approved`
and the device is PASS (or not required, or PARTIAL and accepted by the developer); a draft with its open
issues otherwise.
If the PR Watcher was still watching, say in one line that it stops with this session and that
`/android-workflow <ID> --watch` resumes it.
Show: PR URL (and whether it is a draft), changed files, stage log path, and whether the captures were
uploaded into the PR (`media.upload` with no upload warning). When they were not, show the absolute
`media/before` and `media/after` paths so the user can drag the evidence into the PR. End with `office_message` from
`CLI status --target TARGET`, as is, on its own line (also when you stop to ask the user).

The PR description on GitHub is the source of truth once the PR is open. Every update (`CLI deliver`,
`CLI pr body`) reads it first. A section edited there since the workflow's last post
(`RUN/pr-body-posted.md`) keeps that text. Only a section the workflow changed and nobody touched
on the PR is replaced, and a new section is added. `RUN/pr-description.md` then mirrors the PR.
Never write a description back over edits made on the PR.

Commit message and PR body are product copy only: no host/agent/tool names, no
`Generated with …`, `🤖`, `Assisted-by` or agent `Co-Authored-By`. Only when the project sets
`"attribution": {"enabled": true}` in `.ai/android-workflow.json` does `CLI deliver` add the host's
`Generated with` line to the PR body and its `Co-Authored-By` trailer to the commit (keys: `text`,
`commit_trailer`, `pull_request`, `review`: the review body and every `CLI pr reply`; `ANDROID_WORKFLOW_HOST` forces the host). Agents never write it.

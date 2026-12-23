# Android Workflow Kit

A tool-agnostic kit for running Android tickets end to end with coding agents
(Claude Code, Codex, Cursor, Gemini CLI and any
[Agent Skills](https://agentskills.io) host). The agent writes the code; a
standard-library Python CLI detects the project, localizes the change, runs the
quality gate and device checks, and refuses to finish without a real source diff.

**Goal:** a precise PR, fast and cheap to produce.

```mermaid
flowchart TD
    IN(["📥 Input<br/>Jira / description"]) --> ORC["🎛️ Orchestrator<br/>setup · branch · level"]
    ORC --> PL["🗺️ Planner"]
    PL --> IMP["🛠️ Implementer<br/>code + unit tests"]
    PL -. "independent parts" .-> TL

    subgraph TEAM ["👥 Team mode"]
        direction TB
        TL["Tech Lead<br/>splits into slices"] --> PAR["🛠️🛠️🛠️ up to 3 Implementers<br/>at once"]
        PAR --> TLI["Tech Lead<br/>integrates"]
    end

    subgraph CHECKS ["Checks · in parallel"]
        direction LR
        QG["✅ Quality gate"]
        CR["🔍 Code reviewer"]
    end

    IMP --> QG & CR
    TLI --> QG & CR
    QG & CR --> DEV["📱 Device check"]
    DEV --> DEL["🚀 Delivery<br/>commit · push · PR"]
    DEL --> PRW["👀 PR Watcher<br/>review comments · CI · base branch"]
    PRW --> MERGE(["🎉 Merge<br/>once approved and green"])

    CR -. "fix round" .-> IMP
    DEV -. "fix round" .-> IMP
    PRW -. "PR comments / CI" .-> IMP

    classDef io fill:#e8f5e9,stroke:#2e7d32,color:#1b5e20
    classDef agent fill:#e3f2fd,stroke:#1565c0,color:#0d47a1
    classDef check fill:#fff8e1,stroke:#f9a825,color:#6d4c00
    classDef team fill:#f3e5f5,stroke:#7b1fa2,color:#4a148c
    class IN,MERGE io
    class ORC,PL,IMP,DEL,PRW agent
    class QG,CR,DEV check
    class TL,PAR,TLI team
    style TEAM fill:transparent,stroke:#7b1fa2,stroke-dasharray:4 3
    style CHECKS fill:transparent,stroke:#f9a825,stroke-dasharray:4 3
```

Every routing decision the run's files can answer (level rules, team or single, fix round or draft, device or skip, CI re-runs) is made by `android-workflow next` in code, not by the agent's reading of prose: see [`decide.py`](tools/android-workflow/android_workflow/decide.py). When an agent comes back, one call (`next --returned <Role>`) records its round and returns the next step, and `next --wait` waits inside the CLI for a base build or an emulator boot. Each orchestrator turn re-reads the whole session, so these save a turn every time. By default no LLM runs that loop at all: `android-workflow run` (the driver, [`driver.py`](tools/android-workflow/android_workflow/driver.py)) takes the ticket from the workspace to its PR's merge in code. It starts each agent headless (`claude -p --agent aw-…`, or `codex exec`), logs its return, runs the gate and the background builds, watches the PR (watcher, fix rounds, push, replies, sync, merge) and writes each question for you to `RUN/driver/question.json` with a notification; the session that started it only relays those questions, so it spends a turn only when you are needed. To see the run as it goes, at no token cost, run `android-workflow watch` in any terminal: each stage as it starts and ends and what its agent does meanwhile (the commands it runs, the files it reads and edits), with a spinner on the current step. In Claude Code, the aw-live mod ([`claude-mods/aw-live`](claude-mods/aw-live), loaded in every session by `link.sh`) draws the same view in a pane beside the chat and the current step in the status line, refreshed every second without a model. `orchestrator.progress` decides whether the session also writes progress into the chat: `silent` (default, zero tokens), `milestones` (each agent's verdict, a default taken, the PR, the merge) or `full` (every driver step), each wake one short model turn. The run belongs to that session: closing it cancels the run and its agents (`android-workflow run --target T` resumes it). Anything you tell the session about the ticket while it runs becomes a note (`run --tell`): the Planner or Implementer at work is resumed with it, a finished change gets one more Implementer round (pushed to the PR if it is open), and the Reviewer checks it. A step that needs judgment but not you (the AC of an express ticket, a Figma frame) is one short call of a cheaper model (`orchestrator.step_model`). `orchestrator.mode: llm` in `.ai/android-workflow.json` keeps the session looping on `next` as before; there, `orchestrator.model: sonnet` moves that loop into a Sonnet subagent (Claude Code), handing back every question and draft to show. The agents keep their own tiers either way.

The workflow is described in one place: [`skills/android-workflow/SKILL.md`](skills/android-workflow/SKILL.md).
The repository mirrors `~/.ai`, which is where every host reads it from.

## Layout

| Path | What it is |
| --- | --- |
| `.claude/`, `.codex/`, `.cursor/`, `.gemini/`, `.agents/` | Ready-made folders for each tool. They hold only pointers: links to the skills and small agent files that say "read `~/.ai/skills/android-workflow/agents/aw-…md`". |
| `link.sh` | One-time setup: links those folders into your home so every tool finds them. |
| `skills/android-workflow/SKILL.md` | The workflow: stages, agents, levels, stops and delivery rules (single source of truth). |
| `skills/android-workflow/performance.md` | The performance rules the Planner and Implementer read only when the ticket's performance level is 1 or more (the CLI decides it, see step 8). |
| `skills/android-workflow/agents/` | The nine `aw-*` agents: setup, planner, tech lead, implementer, reviewer, device, media, delivery, PR watcher. |
| `skills/device-driving/` | How the Device agent drives the phone or emulator (Maestro first, adb fallback). |
| `skills/android-bug-triage/` | Bug triage: reproduces a reported bug on the device, finds the cause and drafts the ticket, then hands the run to `/android-workflow`. |
| `skills/investigate-first/` | Finding the cause of a bug or crash before editing: symptom, traced path, ranked hypotheses, cause with `file:line` or the blocker. |
| `skills/create-ticket/` | Writes a ticket (title, description, acceptance criteria, tech detail) as text; filing it in a tracker is a separate step. |
| `skills/android-autopilot/` | One command for the day: a background supervisor keeps each of your open PRs watched in its own session, and starts reviews and the next tickets (`/next-work`) in their own tabs, in the agent that started it. |
| `skills/next-work/` | Lists the next tickets to run with `/android-workflow` (from the developer's runs, PRs and branches, the host's task board, Linear, Jira and Slack) and which can run in parallel. Read-only; starts nothing. |
| `skills/android/` | Universal Android skills (Compose, Compose performance, performance, navigation, edge-to-edge, screenshots, Android CLI, ktlint) and `catalog.json`, the topics each one covers. The workflow picks them per ticket. |
| `tools/android-workflow/` | The Python package behind the `android-workflow` CLI, with its tests. |
| `bin/` | `android-workflow` launcher plus the helpers the CLI calls: `feature_setup.py` (project profile), `feature_workspace.py` (ticket branch/worktree) and `android_probe.py`. |

Setup reuses the accepted project profile in each worktree. When the build changes, the CLI can check
the recorded tasks and the exact variant's application ID with Gradle. Setup calls the agent for initial
project learning and build facts that changed or need interpretation.
| `skills/eval-playbook/`, `evals/`, `bin/skill_eval.py` | Evals for the agents' instructions: cases on a synthetic app, checks, a Codex judge and a score history. |
| `skills/android-workflow-improve/` | Plans improvements to the three workflows from the local retro records of their runs (`CLI retro`), and makes the ones you approve, proved by the evals. |
| `AGENTS.md` | Rules for coding agents changing this kit: which files change agent behavior, the evals and tests each change needs, the commit convention and keeping the kit generic. |

## Install

Requires Python 3.9+ (the `python3` that ships with macOS is enough; standard library only).

```bash
git clone https://github.com/arctouch-douglasfornaro/android-workflow-kit.git ~/.ai
```

Then, once:

```bash
~/.ai/link.sh
```

It links `~/.claude`, `~/.codex`, `~/.cursor`, `~/.gemini` and `~/.agents` to the matching folder in
this kit, enables `multi_agent_v2` in `~/.codex/config.toml` (Codex needs it to spawn agents) and
allows the workflow's commands in `~/.claude/settings.json`, where it also installs a Bash guard
(`bin/aw_bash_guard.py`, a PreToolUse hook) that refuses the `aw-*` agents a background wait loop or
`pgrep -f`/`pkill -f`: those never end, and the host holds an agent's report while one of its
background jobs runs.
Anything already there with the same name is moved to `~/.ai-backup/`, never deleted.

Everything points at one source of truth, so edits to the workflow apply at once in every tool. Run
`link.sh` again only when the kit adds or removes an agent or skill.

### Hosts

Each agent has a tier (strong, standard, fast). On Claude Code that is opus, sonnet and haiku. Codex
uses each role's `model` and `model_reasoning_effort` in `.codex/agents/aw-*.toml` when starting or
resuming an agent. Planner and Reviewer use `gpt-6.2-sol` with high reasoning, Implementer
uses `gpt-6.1-terra` with medium reasoning and Delivery uses `gpt-6-luna` with low reasoning.
If a named Codex role is unavailable in a session, `CLI codex-agent` starts it with the same profile.
Cursor and Gemini use the session model. With `review.second_engine: other`
the panel's second Reviewer runs on the other provider (Codex `gpt-6.2-sol` under Claude Code, Opus
under Codex), headless through `CLI review second`. Setup runs on the strong tier because
it runs once per build configuration and every later run trusts what it records.

## Use

### 1. Requirements on your machine

| Needed for | What |
| --- | --- |
| Always | Python 3.9+ (macOS already has it), `git`, and an Android project that builds with Gradle |
| Opening the PR | `gh` (GitHub) or `glab` (GitLab), logged in. Without it you get a link to open the PR by hand. With several GitHub accounts logged in, the one that can see the repository is used (no `gh auth switch`) |
| PR Watcher | `gh`, logged in (GitHub only) |
| Device check | A phone or emulator in `adb devices`, or just an emulator created once in Android Studio (Device Manager): the workflow opens it when nothing is connected. Maestro is installed automatically on first use |
| Jira tickets | A Jira connector (MCP) in your coding tool, so the ticket text is fetched for you |
| An app behind a login | Test accounts by kind in `device.accounts` (e.g. `free`, `pro`), their values in a local file outside the repo and the app's `.ai/flows/_login.yaml`: `android-workflow accounts init --target .` adds an empty entry per kind for you to fill. The CLI logs each flow's account in; agents never see the credentials |
| A state no account reaches | The Device climbs: other data, data it creates on the test account, another account kind, then a forced scenario: a small patch at the seam the code decides that state (`## Scenario seams` in the profile), built into the APK by `CLI device scenario` and reverted at once, never in the PR, and disclosed per AC. An AC nothing reached but this change's unit tests prove opens the PR ready, saying so |
| A condition hard to set by hand | device-driving §7 says how per condition (background and return, process death, rotation, a runtime theme or font change, a window size, split screen, offline, event payload fields). The Device writes an AC off only with what it tried (`tried:`), which `log` checks; an AC proved by unit tests, renders or a follow-up never counts as "not verified" in the PR or the review |

**Claude Code in auto mode:** `link.sh` also allows the workflow's own commands in
`~/.claude/settings.json` (`Bash(python3 ~/.ai/bin/android-workflow:*)` and
`feature_workspace.py`), so its git steps (commit, push, PR, all done by `CLI deliver`) never wait on a
safety check. It only adds those two rules and keeps a backup of the file.

### 2. Run it

Open the **Android app's folder** in your coding tool and type:

```text
/android-workflow APP-123 Show empty state on the profile screen
```

On Codex use `$android-workflow`. The first argument is the ticket id (a Jira key works); the rest
is the task. That's all: the workflow creates the branch, writes the code and tests, checks
everything and opens the PR.

**Without any flag**, this is what the workflow decides for you. Add a flag at the end of the
command only to change one of them:

| What | Default (no flag) | Flag to change it |
| --- | --- | --- |
| App | The folder your tool is opened in (it must have `settings.gradle`) | `--target PATH` |
| Branch | On `main` (or the repo's base branch): creates `<user>/<TICKET>-<slug>` in the same checkout. On any other branch: keeps working on it | `--worktree` to work in a separate folder instead |
| PR base | The repo's default branch (`origin/HEAD`, else `main`, `master` or `develop`) | `--base BRANCH` |
| Depth | Chosen by code: `express` for a look-only change (a color, text, size or icon on at most 2 files): no Planner, no new test, a lighter review and one render or screenshot with no extra build; `full` for risky areas (lifecycle, migrations, payments, auth); `standard` otherwise. Bugs are never `express` | `--level express\|standard\|full` |
| Device check | Runs when the change is visible or happens at runtime (audio and analytics events too, from the filtered logcat). It opens an emulator for the run: `device.avd` first (a name or a list), then phones before tablets. No emulator at all: skipped, and the PR says so | `--no-device` to always skip it |
| Delivery | Commits, pushes and opens the PR (a draft if some check is still failing) | `--no-pr`, `--no-push` or `--no-commit` to stop earlier |
| After the PR | The PR Watcher follows it until it is merged (below) | `--no-watch` to stop at the PR |

### 3. What happens

1. Branch: on the base branch it creates `<user>/<TICKET>-<slug>`; on any other branch it keeps working there.
2. Setup, first run only: learns the project's patterns and quality tools and saves them in `.ai/project-profile.md`, plus a map of the app's screens with their deep links and selectors in `.ai/feature-map.md`. Later tickets reuse both. When the kit gains an option the project has not set (a team of reviewers, how reviews post), the next run asks once: set it now, later, or never.
3. Depth: `express`, `standard` or `full`, from the ticket (see the table above).
4. Planner: reads the code and writes verifiable acceptance criteria. The unchanged app builds in the background in its own checkout, so the device can capture the before state.
5. Implementer: writes the change and the unit tests that prove it, following the Android skills the ticket needs (your app's own first). When the plan has independent parts, a Tech Lead splits it and up to 3 Implementers build the slices at once.
6. Quality gate: formatter, compile, unit tests, detekt and lint for the touched modules. Failures go back to the Implementer, up to 2 times.
7. Code reviewer: an independent review of the diff (bugs, side effects, callers, duplication, project conventions), in parallel with the gate. A risky diff (persistence, DI, navigation, the build, flows and lifecycle, a large or cross-module change) gets two reviewers with different focuses that never see each other's work, and a lone reviewer that is unsure calls a second one; the CLI merges both into one review (`review.panel`: `auto`, `single`, `always`). `review.second_engine: other` runs the second one on the other provider (Codex under Claude Code), so the two reviews come from different models. Blocking findings go back once.
8. Device check: installs the app, reaches the change with Maestro flows and captures the evidence, paired with the before. The Planner decides per criterion: a video for anything that happens over time (a tap and its result, navigation, typing, loading, an error and its retry), a screenshot only for the look of one state, the filtered logcat for an analytics event or a sound, and a system check read with adb for what the app leaves behind (a notification, an alarm, a WorkManager job, a database row); on doubt, a video. On an emulator the CLI records the clips itself (no length limit, and a flow that fails still leaves a video of the failure), with a clean status bar (12:00, full battery and signal, no notifications) and each tap drawn where it landed; the PR shows each clip as a player in its Before/After cell. Flows open a screen through its deep link from the feature map instead of tapping their way there, log in the test account each criterion needs, and run in one Maestro call (6 or more flows split across two emulators of the same AVD). A performance ticket repeats each flow and compares medians (frames, screen open, memory, cold start, Compose recompositions and stability) between the base and the change; a measured regression makes the check PARTIAL, never a block, and the PR gets the table. A check that left a criterion unverified, or saw something odd, is PARTIAL: the CLI decides by default (ready when something else proved every criterion, else a draft), and asks you when the change is critical or the project's `autonomy` says so.
   Performance is measured by level, which the CLI decides per ticket and keeps in `ticket-spec.json` with its reason: none for a ticket with no Compose change and no performance signal (it costs nothing), 0 for an ordinary Compose change (cheap checks only: recomposition counts and stability), 1 when the ticket names jank, scrolling, slowness or frames or the diff or plan has frame-sensitive code such as a lazy list, a pager, scrolling, an animation or image loading (the replay measures each flow base against change on the emulator, plus the Compose stability diff), 2 for a ticket that asks for frame, startup or benchmark numbers (capped at 1 until a preflight exists). The Planner can raise or lower it with a reason; past its time budget (`perf.budget_minutes`) the level drops by one and the PR says why. It never asks you and never blocks.
9. PR: commits only app code, pushes and opens the PR.
10. PR Watcher: follows the PR until it is merged (below).

The chat gets one line per stage, e.g. `Reviewer: approved, 0 blocking → review.json`.

Two tickets at once work too: run each with `--worktree` in its own session. The CLI shares build
slots (`execution.max_parallel_builds`, default 2) and gives each run its own emulator, up to
`device.max_emulators`. A free build slot goes to the build closest to a PR first (the Device build, then a
fix round's gate and the base build, then a ticket's first gate), and `next` and the office say when a run
waits for a build slot. An AC that only shows on a tablet gets a tablet AVD (`update-spec --device-kind
tablet`). Every new branch of the day starts from one pinned base commit, so the day's tickets share one
base APK; the pin moves forward by itself when a ticket needs code merged after it (`CLI base`). By default (`device.dedicated: true`) runs only use emulators the workflow
started, never the emulator you opened or your phone; `false` lets them. With 3 or more runs on one
laptop, keep 2 build slots or fewer and close Android Studio. Details: [`docs/cli-decisions.md`](docs/cli-decisions.md).

### 4. What you get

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
- Before/after evidence in `.ai/workflow/<TICKET>/media/`, with the PR template's Before/After table
  filled in. Nothing is uploaded: drag the files into the PR.
- A log in `.ai/workflow/<TICKET>/stage-log.md`, with time and tokens per stage in `stage-metrics.json`, and what the run cost (US$ and tokens per stage, orchestrator included) under its `cost` once the run ends.
- `android-workflow dashboard` draws every run of the period on one local page: runs and outcomes, US$
  per workflow, outcome, stage and model, the most expensive runs, tokens, time per stage, fix rounds and a weekly
  trend. Compare estimated dollars for Claude and Codex, and Codex Standard credits, by workflow, stage and run.
  The attempt view shows the model, commit, requests and token breakdown when the driver recorded them.
  Filter the run table by provider, workflow or ticket. Use `--format md` for a report or `--share` to omit
  ticket and app names.

Everything under `.ai/workflow/` stays on your machine and is git-ignored.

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

### 5. After the PR: the PR Watcher

Once the PR is open the workflow keeps following it:

- Review comments, from people and bots: a question gets an answer on the PR; a valid point becomes a
  fix round (Implementer, gate, delta review, device only when something visible changed), pushed as
  a new commit, and the thread gets a reply saying what changed. It answers threads but never resolves
  them. A product decision or a disagreement the code cannot settle comes to you in the chat, unless
  an AI wrote the comment (a bot, or a person's account with a line such as `🤖 Generated with …`): the
  Watcher decides those itself and answers on the thread.
- CI: a failing check is classified as ours (fixed), flaky (re-run once) or unrelated.
- Base branch: when the base moves or conflicts, it merges the base in, never a rebase or force-push.
- Merge: once approved, nobody still asking for changes and the required checks green, it merges with
  the repository's method, inside branch protection. A draft or a stacked PR never merges.

To watch a PR that is already open: `/android-workflow APP-123 --watch` (add `--pr 123` when the
branch is not checked out). The `watch` keys in `.ai/android-workflow.json` (`auto_merge`,
`require_review`, `merge_method`, `max_hours`, `bots`) are in the [CLI reference](tools/android-workflow/README.md).

To watch **all** your open PRs, run `/android-workflow` (or `/android-workflow --watch`) with no ticket in
the app's main checkout. It is a listener: each of your open PRs in this repository gets its own tab
running `/android-workflow <ID> --watch --pr N`, in the checkout of the PR's branch (a new `wt-<branch>`
worktree when none has it), until the PR is merged. A PR another session already watches is left
alone, PRs you open later get their tab too, and a tab you close stays closed until you start the
listener again. Forks are reported, never checked out; drafts are watched unless `watch.inbox.drafts`
is `false`. Tabs open with the `review.inbox` terminal and agent settings.

### 6. Watch the agents work

Each run has a live page that shows the agents as an office: one desk per agent, its clock and tokens,
the file the Implementer is editing and the run's activity as a chat. Click a desk to read what that
agent produced: the plan, the gate's checks, the review, the device report with before/after
screenshots, the PR description. One page covers every app and run.

When a run waits for you (a question from the Planner, or any step that asks you), the Orchestrator
raises its hand, the tab title counts the runs waiting ("(1) …"), the tab icon gets a red mark and the
page rings once; the bell button mutes it in that browser. On a Mac the CLI also posts one notification
per new question. `office.alerts.sound` / `office.alerts.notify` turn either off for a project.

The office dresses for the date: the season where you are (the hemisphere comes from the browser's time
zone) and, in their week, Christmas, Halloween, Easter and Valentine's Day (12 June in Brazil), with hats
for the agents. The Decor picker in the top bar forces one of them or turns it off; the choice stays in
the browser. The art is drawn by the page itself, so nothing is downloaded.

![The agent office: a team of three Implementers works, each with its clock and the file it is editing](docs/office.png)

![Clicking the Implementer opens its live changes](docs/office-panel.png)

The link appears in the chat when a run starts and in the final summary (`🏢 **Office:** file:///…`).
To open it yourself:

```bash
python3 ~/.ai/bin/android-workflow office                 # every app and run
python3 ~/.ai/bin/android-workflow office --target .      # at this app's current run
python3 ~/.ai/bin/android-workflow office --prune [--days 30]   # forget removed worktrees (and old runs)
```

It is a local file; nothing leaves your machine.


### 7. When it stops to ask you

**Before writing code**, when it would otherwise have to guess: a business rule the ticket does not
define, a bug without steps to reproduce it, or a project fact Setup could not find.

**After that**, only for a decision that is yours: a partial device check on a critical change, a gate or
device that cannot run, a long wait for a device, creating an emulator, or a review comment that changes the
product. `autonomy` in `.ai/android-workflow.json` sets how much it decides alone. Answer in the chat and it
continues.

### 8. Cleaning up old runs (optional)

Each run leaves its files (plan, notes, log, screenshots) in `.ai/workflow/<TICKET>/` inside the app.
They never go to git, but they pile up, one folder per ticket. From the app's folder:

```bash
python3 ~/.ai/bin/android-workflow list  --target .                    # which tickets have run here
python3 ~/.ai/bin/android-workflow clean --target . --ticket APP-123   # delete one ticket's files
python3 ~/.ai/bin/android-workflow clean --target .                    # delete them all
```

The project profile (`.ai/project-profile.md`) is kept, so the next run does not redo Setup.

### 9. Updating the kit

If you installed with `git clone`, run `git -C ~/.ai pull` to get the newest version. Every tool
uses it at once; nothing else to do.

More: the full workflow rules are in [`skills/android-workflow/SKILL.md`](skills/android-workflow/SKILL.md)
and the CLI reference in [`tools/android-workflow/README.md`](tools/android-workflow/README.md).

The development driver can deliver directly from implementation notes, the review and the verification
results. When the PR format requires interpretation, the Delivery agent writes the description.
After opening the PR, the driver uses the same watch loop to triage comments and CI, send code
changes through the Implementer and gate, and update the PR. It keeps watching when the merge is manual.

## Reviewing someone else's PR

```text
/android-review 123 [--no-watch]  # or the PR URL, from the app's folder
```

Checks the PR out in its own worktree, derives what it claims (PR body, Jira, the PR template's
checked items), reviews the code (architecture, side effects; two reviewers on a risky diff, as above), reads the attached screenshots and
videos, shows the PR's CI status (read once; it never changes the verdict) and, when the PR changes UI,
runs the device on the base APK and on the PR head. Then it shows the review it would post
(verdict, at most 10 inline comments, `nit:` for non-blocking ones) and posts it by itself when it
is an APPROVE or COMMENT with every check done (CI, device, each acceptance criterion). A
REQUEST_CHANGES, or anything left unchecked, waits for **your OK**
(`"review": {"allow_request_changes": false}` never requests changes: that review goes out as a COMMENT
worded as advice, its blockers marked "Before merging:", and still waits for your OK)
(`"review": {"post_mode": "manual"}` always asks; `"full"` posts every review and every proposed
reply by itself, a possible security finding included, holding only a draft you edited after it asked you).
With `attribution` on for the project, the review body ends with the host's `Generated with` line.

To try the review driver, run `python3 ~/.ai/bin/android-workflow review run --target . --pr 123 --agent codex`
from the app's checkout. The driver dispatches the checks and ends at a local draft or at a step that needs the
session, such as fetching a missing ticket. Use `review run --target WT` to continue the prepared review worktree.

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

### Listening for review requests

```text
/android-review            # no PR, from the app's main checkout
```

With no PR, `/android-review` reviews nothing itself. It listens for open PRs in this repository
that request **your** review and opens each one in a new Terminal.app or iTerm tab running
`claude -n "review PR-N" "/android-review N"`. Each tab is an ordinary review: it stops at the draft
and posts by itself only a fully checked APPROVE or COMMENT; the rest waits for your OK **in that tab**. When the host has a task board, the listener also adds one
task per PR to it.

- It picks up direct review requests, plus PRs assigned to you. Team requests are off by default.
- It reports drafts, forks, bots (dependabot, renovate, github-actions) and authors outside
  `OWNER`/`MEMBER`/`COLLABORATOR` once and never launches them, because launching builds the PR's code
  on your machine. Start one by hand with `/android-review N`.
- At most 5 reviews run at once (`review.inbox.max_parallel`). Others queue until a slot frees up.
  A session that only watches its PR after the post does not count.
- A PR that asks for your review again after you reviewed it is launched again only when its old
  session has ended (a live session already follows the PR).
- The listener stops when you close its session or say stop. Tabs it launched keep running.

The `review.inbox.*` keys in `.ai/android-workflow.json` change what counts and how tabs open
(`terminal`, `iterm`, or your own `command`). Set `review.inbox.board_tasks` to `false` in the main
checkout to open review and PR Watcher sessions without task board entries. See the
[CLI reference](tools/android-workflow/README.md).

### Were my comments addressed?

Ask "were my comments addressed on PR 123?" (or "tudo foi addressado?"). The review skill runs
`android-workflow review status`, a read-only check that needs no worktree and works after the
reviewing session is gone. For each thread you opened it reports `addressed`, `open`, `resolved`,
or `resolved_without_change_or_reply` (flagged), plus the commits since your last reviewed head.
With new commits it offers `/android-review 123` for a delta round. It posts and resolves nothing.

### How precise is the review?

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

Details: [`skills/android-review/SKILL.md`](skills/android-review/SKILL.md) and the decisions in
[`docs/cli-decisions.md`](docs/cli-decisions.md) → android-review.

## Triaging a bug

```text
/android-bug-triage APP-123          # a key, any link (Slack thread, Sentry, GitHub…), a stack trace, a description, or a mix
```

Before anyone fixes a bug, the triage tells you whether it is real and where it comes from. It reads every
source the input names (a Jira or Linear ticket, a Slack thread, a GitHub issue, a Sentry or Crashlytics
link, a doc; one level of the tickets and threads they name), builds the base branch in its own checkout and
tries the reported steps on an emulator with a Maestro flow, with a video and the app's filtered logcat.
Then the Planner traces the cause through the code (`file:line`, ranked hypotheses) and plans the fix.
The result goes to `.ai/workflow/<ID>/triage-report.md`, and a comment for the ticket (or a new ticket,
with the `create-ticket` skill) is shown to you and posted only after your OK. When the bug came from a
Slack thread, a reply for that thread follows, under the same rule.

It never writes code. When it found the cause, it offers `/android-workflow <ID>`, which continues the
same run: the plan is ready and the reproduction flow becomes the device proof of the fix. A bug that
does not reproduce ends with what was tried and the questions to ask the reporter. Emails and tokens
are redacted from the report and the draft; reproduce with test accounts only.

## Improving the workflows from their runs

```text
/android-workflow-improve            # the last 30 days; --since N, --min N, --workflow W, --plan-only
```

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

`/android-workflow-improve` reads them (`CLI retro report`), keeps the signals seen in 3 runs or more,
explains each from the records, and writes a plan (`retro/plans/<day>.md`) with the kit file to change,
the change (a CLI check when the run's own files can show the failure, else the rule to add) and the
tests or eval cases that prove it. It changes the kit only for the items you approve,
runs their evals, and refuses a change that names an app the workflow has run on (`CLI retro guard`).
It never pushes or opens a PR: you review the diff and commit.

## Picking the next tickets

```text
/next-work                           # --target PATH, --max N (default 2), --sources board,linear,jira,slack, --since 7d
```

It reads what you were doing (the workflow's runs, your open PRs and recent branches), then the sources
this host connects: its task board, Linear, Jira, Slack mentions and the requests in the project's
channels listed in `.ai/android-workflow.json` → `next_work.slack_channels`. The unstarted sub-tickets of the
epics you are working on come first. A ticket that already has a run, a PR or a branch is left out,
also when it moved to another tracker under the same title. It answers with at most 5 tickets, each with
its `/android-workflow` command, and the batch that can run in parallel now (different screens, no
link between them). It only lists: it never starts a run or changes a ticket. The autopilot below
calls it with `--auto --json --running …` to get the same answer as JSON.

## Running everything on autopilot

```text
/android-autopilot                   # start (default) | status | pause | resume | stop
```

Run it once at the start of the day, from Claude Code or Codex, in the app's checkout. It starts a
supervisor in the background (`CLI autopilot start`) and returns; the supervisor keeps going after the
chat closes and, every two minutes:

- keeps every open PR of yours watched in its own session: the ticket session that opened it keeps
  watching until it is merged or closed, and a PR with no live session gets a watch tab. The supervisor
  only opens sessions (`autopilot.follow: supervisor` makes it follow PRs itself instead);
- opens a review tab for each PR that asks for your review, at most `autopilot.max_reviews` (2) at once;
- while fewer than `autopilot.max_in_progress` (3) tickets are being built, asks `/next-work` (headless)
  which tickets can start beside them (again every `autopilot.next_work_minutes`, 15, while a slot is free)
  and opens `/android-workflow <ID> "<title>" --worktree` for each.
  A ticket stops counting when its PR opens, so PRs waiting for review never hold up the next ticket.
  A ticket whose session ended with no PR (tab closed, run crashed) is offered to `/next-work` again an hour
  later and continues where it stopped, up to `autopilot.max_launches_per_ticket` (3) launches in all.

Every tab runs the agent that started the autopilot: start it in Codex and the reviews, watches and
tickets run in Codex. Only tickets assigned to you start by themselves; each tab still stops for the
questions and approvals it would ask when you start it by hand. The limits and the brakes (8 new
tickets a day, a pause after three failed launches) are in `.ai/android-workflow.json` → `autopilot`.

## Tests

```bash
cd ~/.ai/tools/android-workflow && python3 tests/run_parallel.py
cd ~/.ai/bin && python3 -m unittest discover -p '*_test.py'
```

Unit tests cover the CLI, not what the agents do with their instructions. After changing an agent's
`.md` or a workflow `SKILL.md`, ask Claude Code in `~/.ai` to "run the evals" (`/eval-playbook`): it runs
each case whose agent reads a changed file (`python3 ~/.ai/bin/skill_eval.py affected`) on a synthetic
app, headless and off the chat (`skill_eval.py run --affected`), scores it with Codex as the judge and
prints the delta against the last run. A case whose input has not changed keeps its last score.

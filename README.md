# Android Workflow Kit

A tool-agnostic kit for running Android tickets end to end with coding agents
(Claude Code, Codex, Cursor, Gemini CLI, GitHub Copilot, and any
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

In Claude Code and Codex no model runs this loop: `android-workflow run` (the driver) takes the ticket from the workspace to its PR's merge
in code, starts each agent headless, and brings you only the questions that are yours. To follow it at no token
cost, run `android-workflow watch` in any terminal; in Claude Code a pane beside the chat shows the same view. Tell
the session anything about the ticket while it runs and the agents get it as a note. Closing the session cancels the
run (`android-workflow run --target T` resumes it). How it works, and the `orchestrator.*` options: the
[CLI reference](tools/android-workflow/README.md).

The workflow is described in one place: [`skills/android-workflow/`](skills/android-workflow/SKILL.md).
Every host reads the kit as `~/.ai`: the folder you cloned, or a link to it when the kit lives somewhere else.

## Layout

| Path | What it is |
| --- | --- |
| `.claude/`, `.codex/`, `.cursor/`, `.gemini/`, `.agents/`, `.copilot/` | Ready-made folders for each tool. They hold only pointers: links to the skills and small agent files that say "read `~/.ai/skills/android-workflow/agents/aw-…md`". |
| `link.sh` | One-time setup: links those folders into your home so every tool finds them, and makes `~/.ai` a link to the kit when it lives in another folder. |
| `skills/android-workflow/` | The workflow (single source of truth): `SKILL.md` (starting a run, the driver, stops and delivery rules), `execute.md` (the loop step by step, for a run without the driver) and `orchestrator.md` (the rules and agents all three workflows share). |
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

`~/.ai` is a suggestion. Clone the kit to any folder and run the `link.sh` in it: it makes `~/.ai` a link to
that folder, because the instructions and permission rules call the kit `~/.ai`. The commands below work
the same either way. If you already have a `~/.ai` that is not this kit, `link.sh` changes nothing and says
how to free the name.

**On macOS**, keep the kit outside Documents, Desktop and Downloads (`~/dev`, for example). macOS lets an app read
those folders only with your permission, and without it the app that runs your agents finds no workflow there.

`link.sh` links `~/.claude`, `~/.codex`, `~/.cursor`, `~/.gemini` and `~/.agents` to the matching folder in
this kit, enables `multi_agent_v2` in `~/.codex/config.toml` (Codex needs it to spawn agents) and
allows the workflow's commands in `~/.claude/settings.json`, where it also installs a Bash guard
(`bin/aw_bash_guard.py`, a PreToolUse hook) that refuses the `aw-*` agents a background wait loop or
`pgrep -f`/`pkill -f`: those never end, and the host holds an agent's report while one of its
background jobs runs.
For GitHub Copilot it copies the agents to `~/.copilot/agents`; the skills reach it through `~/.agents/skills`.
Anything already there with the same name is moved to `~/.ai-backup/`, never deleted.

Everything points at one source of truth, so edits to the workflow apply at once in every tool. Run
`link.sh` again only when the kit adds or removes an agent or skill, or when you move its folder. If you use
GitHub Copilot, also run it when the kit changes the model of an agent: its agent files are copies.

**Moving the kit:** move the folder, then run `link.sh` from the new place. Until you do, no tool finds the
workflow; everything else keeps working.

**Two copies:** one is in use at a time, the last one whose `link.sh` you ran. A copy that is the `~/.ai` folder
itself is never replaced: move it away first. Your own review rules (`~/.ai/review-rules/`) live inside the
copy, so take that folder along when you switch.

**Claude Code read rules:** if you wrote a rule such as `Read(~/.ai/**)` yourself and the kit lives in another
folder, add the same rule for that folder. Claude Code checks both the link and the folder it points to.

**Uninstalling:** first delete, in `~/.claude/settings.json`, the two `Bash(python3 ~/.ai/bin/…)` rules, the
`aw_bash_guard.py` hook and the `aw-live` folder in `env.CLAUDE_CODE_PLUGIN_DIRS`. Then remove the links with the
commands below, and last the kit's folder.

```bash
for tool in .claude .codex .cursor .gemini .agents; do
  find "$HOME/$tool/skills" "$HOME/$tool/agents" -type l 2>/dev/null | while read -r link; do
    case "$(readlink "$link")" in "$HOME/.ai/"*) rm "$link" ;; esac
  done
done
grep -lF 'Read `~/.ai/skills/android-workflow/agents/' "$HOME"/.copilot/agents/aw-*.md 2>/dev/null |
  while read -r copy; do rm "$copy"; done
if [ -L "$HOME/.ai" ]; then rm "$HOME/.ai"; fi
```

`multi_agent_v2` stays on in `~/.codex/config.toml`, and what `link.sh` moved or changed is in `~/.ai-backup/`.

### Hosts

Each agent has a tier. On Claude Code: strong is opus, standard is sonnet, fast is haiku. Codex uses the
model and reasoning effort in `.codex/agents/aw-*.toml`. More in the CLI reference →
[Hosts and models](tools/android-workflow/README.md#hosts-and-models).

**Cursor and Gemini:** the ticket runs in the chat, on the chat's model. To have its agents run on Claude Code or
Codex instead, set `"orchestrator": {"host": "claude"}` (or `"codex"`) in the project's `.ai/android-workflow.json`.

**From a terminal, with no chat open:** say where the agents run, with `android-workflow run --host claude` or
`--host codex`.

#### GitHub Copilot

In Copilot CLI, VS Code and Android Studio, the chat runs tickets through checks and opens PRs, reviews PRs and
triages bugs, one agent at a time.
[What was verified in each host](docs/cli-decisions.md#github-copilot-the-chat-drives-and-nothing-depends-on-it-staying-open).

- **Start** in the agent mode of a Copilot chat: `/android-workflow <ID> <title>`, or `/android-workflow` and the
  ticket's text pasted after it.
- **The chat or the editor closed halfway?** Open the project again and send "continue" with the ticket's ID.
  Never let two chats work on one ticket.
- **After the PR opens** the chat checks for work and ends the turn when there is nothing to do. Send
  `/android-workflow <ID> --watch` to check again and act on new comments or failing checks. With automatic
  merge enabled, the watch can merge once the required checks and reviews are satisfied.
  [PR Watcher settings](tools/android-workflow/README.md#autonomy).
- **Review a PR:** `/android-review <PR>`. The same command goes on with a review whose chat was closed. After the
  review is posted it reads the PR again: new commits get a new round, and replies to your comments an answer.
- **Triage a bug:** `/android-bug-triage <link, stack trace or description>`. If the chat was closed, send
  `/android-bug-triage continue`.
- **Models:** every agent, the code reviewer included, runs on the model you selected in the chat, or on the one
  `Auto` picked.
- **Reviewers:** one by default. For a second one on another model of Copilot, set
  `"review": {"second_model": "<model>"}` in the project's `.ai/android-workflow.json`, with the name your editor
  uses. For one in another tool you have installed, set `"review": {"second_engine": "codex"}` (or `"claude"`). If
  that model or tool cannot run, the chat says so and who reviewed instead.
- **Approvals in VS Code:** to stop it asking about every command of the kit, add this to your user settings. It
  covers only the kit's commands; Gradle, git and file edits keep asking as you configured.

```json
"chat.tools.terminal.autoApprove": {
  "/^python3 ~\\/\\.ai\\/bin\\/(android-workflow|feature_workspace\\.py)\\b/": true
}
```

- **Subagents in Android Studio:** the workflow needs them. In the settings of GitHub Copilot, under **Chat**, check
  that [**Enable Subagent**](https://docs.github.com/en/copilot/how-tos/copilot-in-your-ide/use-copilot-agents/use-subagents?tool=jetbrains)
  is on.
- **If the chat in Android Studio answers that a driver was started**, set `"orchestrator": {"mode": "llm"}` in the
  project's `.ai/android-workflow.json` and `ANDROID_WORKFLOW_HOST=copilot` in the environment that opens Android
  Studio.
- **The listeners and the autopilot need Claude Code or Codex.** The listeners (`/android-workflow` or
  `/android-review` with nothing after it) open Claude Code tabs, or Codex ones if you set `review.inbox.agent`.
  Start the autopilot with `--agent claude` or `--agent codex`. In Copilot, `/android-review` with nothing after it
  lists the PRs that ask for your review.

## Use

### 1. Requirements on your machine

| Needed for | What |
| --- | --- |
| Always | Python 3.9+ (macOS already has it), `git`, and an Android project that builds with Gradle |
| Opening the PR | `gh` (GitHub, also a GitHub Enterprise Server on your company's own host: `gh auth login --hostname HOST`) or `glab` (GitLab), logged in. Without it the change is still committed and pushed, and the run ends by saying what is missing or gives a link to open the PR by hand. With several GitHub accounts logged in, the one that can see the repository is used (no `gh auth switch`) |
| PR Watcher | `gh`, logged in to the repository's host (GitHub only, GitHub Enterprise Server included) |
| Device check | An emulator created once in Android Studio (Device Manager): the workflow opens it by itself. It does not use your phone or an emulator you opened, unless you set `"device": {"dedicated": false}` in `.ai/android-workflow.json`. Maestro is installed automatically on first use |
| Jira tickets | A Jira connector (MCP) in your coding tool, so the ticket text is fetched for you |
| An app behind a login | Test accounts by kind (e.g. `free`, `pro`) and the app's login flow, `.ai/flows/_login.yaml`: `android-workflow accounts init --target .` adds an empty entry per kind for you to fill, in a local file outside the repo. Agents never see the credentials |
| A state no account reaches | Nothing: the Device tries other data and accounts, then forces the state with a small patch that never enters the PR and that the PR discloses |

**Claude Code in auto mode:** `link.sh` also allows the workflow's own commands in
`~/.claude/settings.json` (`Bash(python3 ~/.ai/bin/android-workflow:*)` and
`feature_workspace.py`), so its git steps (commit, push, PR, all done by `CLI deliver`) never wait on a
safety check. It only adds those two rules and keeps a backup of the file.

### 2. Run it

Open the **Android app's folder** in your coding tool and type:

```text
/android-workflow APP-123 Show empty state on the profile screen
```

On Codex use `$android-workflow`. Give it a ticket key or paste the whole task after the command.
Without a ticket number the workflow assigns a local id and starts. The Planner follows behavior
already defined in the ticket or its references and asks about unresolved decisions that affect the change.
The workflow checks the change, opens the PR, and watches until merge or closure. A driver already
watching the PR continues after the chat closes and removes the worktree when the PR ends.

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
2. Setup, first run only: learns the project's patterns and quality tools and saves them in `.ai/project-profile.md`, plus a map of the app's screens with their deep links and selectors in `.ai/feature-map.md`. Later tickets reuse both; when the build changes, only what changed is learned again. When the kit gains an option the project has not set (a team of reviewers, how reviews post), the next run asks once: set it now, later, or never.
3. Depth: `express`, `standard` or `full`, from the ticket (see the table above).
4. Planner: reads the code and writes verifiable acceptance criteria. The unchanged app builds in the background in its own checkout, so the device can capture the before state.
5. Implementer: writes the change and the unit tests that prove it, following the Android skills the ticket needs (your app's own first). When the plan has independent parts, a Tech Lead splits it and up to 3 Implementers build the slices at once.
6. Quality gate: formatter, compile, unit tests, detekt and lint for the touched modules. Failures go back to the Implementer, up to 2 times.
7. Code reviewer: an independent review of the diff (bugs, side effects, callers, duplication, project conventions), in parallel with the gate. A risky diff gets two reviewers that never see each other's work (`review.panel`), on two providers if you set `review.second_engine: other`; in GitHub Copilot one reviews, unless you set `review.second_model` or `review.second_engine`. Blocking findings go back once.
8. Device check: installs the app, reaches the change with Maestro flows and captures the evidence, paired with the before: a video for anything that happens over time, a screenshot for the look of one state, the filtered logcat for an analytics event or a sound, and a system check for what the app leaves behind (a notification, a database row). A check that left a criterion unverified is PARTIAL: the CLI decides whether the PR is ready or a draft, and asks you only when the change is critical or `autonomy` says so. Static UI can be proved by a [JVM render](tools/android-workflow/README.md#jvm-renders) in 1 to 3 minutes instead.
   Performance is measured only when it matters: nothing for a ticket with no Compose change, cheap recomposition checks for an ordinary one, frames measured base against change when the ticket or the diff is about jank, scrolling or lists. A regression is reported in the PR and never blocks it. Details: [The device check and the reviewers](tools/android-workflow/README.md#the-device-check-and-the-reviewers).
9. PR: commits only app code, pushes and opens the PR.
10. PR Watcher: follows the PR until it is merged (below).

The chat gets one line per stage, e.g. `Reviewer: approved, 0 blocking → review.json`.

Two tickets at once work too: run each with `--worktree` in its own session. The CLI shares the build slots and gives
each run its own emulator, never the one you opened or your phone (`device.dedicated: false` lets them). With 3 or more
runs on one laptop, keep 2 build slots or fewer (`execution.max_parallel_builds`) and close Android Studio. Details:
[Two runs at once](tools/android-workflow/README.md#two-runs-at-once).

### 4. What you get

- A PR every time code was written: ready for review when every check passed, or a draft listing what is
  still open. It follows the repo's PR template, with the checklist items the Reviewer proved ticked. It carries
  no tool or AI attribution unless you set `{"attribution": {"enabled": true}}` in `.ai/android-workflow.json`.
- Your team on it once it is ready for review: `{"pr": {"reviewers": ["login", "org/team"]}}`. A draft gets
  nobody until it is ready.
- Before/after evidence in `.ai/workflow/<TICKET>/media/`, with the PR template's Before/After table
  filled in. `gh` 2.99 or later uploads them into the PR (`upload_media: false` keeps them off GitHub); with an
  older one, drag the files in.
- A log in `.ai/workflow/<TICKET>/stage-log.md`, with time and tokens per stage in `stage-metrics.json`. Cost snapshots update through PR follow-up. The dashboard shows each run, totals per ticket and shared Codex coordination.
- `android-workflow dashboard` draws every run of the period on one local page: runs and outcomes, US$
  per workflow, outcome, stage and model, the most expensive runs, tokens, time per stage, fix rounds and a weekly
  trend. Compare estimated dollars for Claude and Codex, and Codex Standard credits, by workflow, stage and run.
  The attempt view shows the model, commit, requests and token breakdown when the driver recorded them.
  Open with `dashboard --live` to reload the latest captures from a local HTML file in the browser.
  Filter the run table by provider, workflow or ticket. Use `--format md` for a report or `--share` to omit
  ticket and app names.

Everything under `.ai/workflow/` stays on your machine and is git-ignored.

### 5. After the PR: the PR Watcher

Once the PR is open the workflow keeps following it:

- Review comments, from people and bots: a question gets an answer on the PR; a valid point becomes a
  fix round (Implementer, gate, delta review, device only when something visible changed), pushed as
  a new commit, and the thread gets a reply saying what changed. It answers threads but never resolves
  them. A product decision or a disagreement the code cannot settle comes to you in the chat, unless
  an AI wrote the comment (a bot, or a person's account with a line such as `🤖 Generated with …`): the
  Watcher decides those itself and answers on the thread.
- CI: a failing check is classified as ours (fixed), flaky (re-run once) or unrelated.
- Base branch: when the base moves or conflicts, it merges the base in, never a rebase or force-push. A
  conflict is resolved at once, before any open comment, and pushed only when the gate passes on it.
- Description: when a round changes the UI, the old captures leave the PR and the text that described the
  old UI is rewritten; images and rows you added stay.
- Merge: once approved, nobody still asking for changes and the required checks green, it merges with
  the repository's method, inside branch protection. A draft or a stacked PR never merges. With
  `watch.auto_merge: false`, the workflow announces when the PR is ready and keeps watching through the
  manual merge. After a merge or closure, it removes the worktree when there are no local tracked edits.

To watch a PR that is already open: `/android-workflow APP-123 --watch` (add `--pr 123` when the
branch is not checked out). The `watch` keys in `.ai/android-workflow.json` (`auto_merge`,
`require_review`, `merge_method`, `max_hours`, `bots`) are in the [CLI reference](tools/android-workflow/README.md).

To watch **all** your open PRs, run `/android-workflow` (or `/android-workflow --watch`) with nothing else in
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

When a run waits for you, the Orchestrator raises its hand, the tab title counts the runs waiting and the page
rings once; on a Mac you also get a notification. The office dresses for the season and the holidays. How to mute
it or change the decor: [The office page](tools/android-workflow/README.md#the-office-page).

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

If you installed with `git clone`, run `git -C ~/.ai pull` to get the newest version (it works
through the link too). Every tool uses it at once; nothing else to do.

More: the full workflow rules are in [`skills/android-workflow/SKILL.md`](skills/android-workflow/SKILL.md)
and the CLI reference in [`tools/android-workflow/README.md`](tools/android-workflow/README.md).

## Reviewing someone else's PR

```text
/android-review 123 [--no-watch]  # or the PR URL, from the app's folder
```

Checks the PR out in its own worktree, derives what it claims (PR body, Jira, the PR template's
checked items), reviews the code (architecture, side effects; as many reviewers as above), reads the attached screenshots and
videos, shows the PR's CI status (read once; it never changes the verdict) and, when the PR changes UI,
runs the device on the base APK and on the PR head. Then it shows the review it would post
(verdict, at most 10 inline comments, `nit:` for non-blocking ones) and posts it by itself when it
is an APPROVE or COMMENT with every check done (CI, device, each acceptance criterion). A
REQUEST_CHANGES, or anything left unchecked, waits for **your OK**
(`"review": {"allow_request_changes": false}` never requests changes: that review goes out as a COMMENT
worded as advice, its blockers marked "Before merging:", and still waits for your OK)
(`"review": {"post_mode": "manual"}` always asks; `"full"` posts every review and every proposed
reply by itself, a possible security finding included, holding only a draft you edited after it asked you).
Right before the post it reads the PR again: a comment a person wrote meanwhile sends the reviewer back to read
it, and someone else's open change request turns an approval into a COMMENT. A problem the reviewer could not
prove on the code is posted as a question to the author, and by itself never requests changes.
When the device or a render shows the problem, the review shows it too: the screenshot, or the clip for a behavior,
next to the base's, under the comment it proves (`"review": {"attach_evidence": false}` posts text only).
With `attribution` on for the project, the review body ends with the host's `Generated with` line.

To try the review driver, run `python3 ~/.ai/bin/android-workflow review run --target . --pr 123 --agent codex`
from the app's checkout. The driver dispatches the checks and ends at a local draft or at a step that needs the
session, such as fetching a missing ticket. Use `review run --target WT` to continue the prepared review worktree.

After the post it keeps following the PR until it is merged or closed (`--no-watch` stops right after the post,
or say stop at any time): new commits get a review of only those commits, and replies or @mentions get drafted
answers that wait for your OK. It never resolves another reviewer's thread and never merges. Details:
[After a review is posted](tools/android-workflow/README.md#after-a-review-is-posted).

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

When a PR closes, the CLI compares the comments people wrote on it with what the review found.
`android-workflow review stats` prints, per repository, the findings by severity, how many you dropped, what was
caught and missed, and tokens per run. How it is counted: [After a review is posted](tools/android-workflow/README.md#after-a-review-is-posted).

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

Each run of the three workflows leaves one record on your machine when it ends: counts and fixed categories (fix
rounds, verdicts, CI failures, time, cost), plus what each agent says got in its way. It never holds the ticket, code,
a path or a person. `AW_RETRO=0` or `"retro": {"enabled": false}` turns it off. Details:
[What a retro record holds](tools/android-workflow/README.md#what-a-retro-record-holds).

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

Run it once at the start of the day, from Claude Code or Codex, in the app's checkout. A supervisor in the
background, which keeps going after the chat closes:

- keeps every open PR of yours watched until it is merged or closed;
- opens a review tab for each PR that asks for your review, at most `autopilot.max_reviews` (2) at once;
- while fewer than `autopilot.max_in_progress` (3) tickets are being built, asks `/next-work` which can start
  beside them and opens `/android-workflow` for each. A ticket stops counting when its PR opens.

Every tab runs the agent that started the autopilot. Only tickets assigned to you start by themselves, and each
tab still stops for the questions and approvals it would ask when you start it by hand. The limits are in
`.ai/android-workflow.json` → `autopilot`; how it works:
[`skills/android-autopilot/SKILL.md`](skills/android-autopilot/SKILL.md).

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

---
name: android-workflow
description: >-
  Host-driven Android ticket pipeline: plan, implement with tests, gate,
  independent review, device verification with before/after evidence, PR, and a
  PR Watcher that answers review comments, fixes CI and merges when approved.
  Use when the user types /android-workflow, /Android Workflow, or asks to run
  this workflow on an Android ticket (a Jira or Linear id, or its pasted text with
  no id), or to watch or answer the
  comments of a PR this workflow opened ("Use o Android Workflow", "PR Watcher").
  With no ticket and no text it listens for the developer's own open PRs and watches each
  one in its own session until merged ("watch my PRs", "fica ouvindo meus PRs").
---

# Android Workflow

This file and the ones it names next to it are the single source of truth for the workflow. Each
agent's own rules live in `agents/aw-*.md`.

**Goal:** a precise PR, fast and cheap. Every rule below serves one of the three: precision
(project patterns, verifiable AC, tests, gate, independent review, device proof), speed
(parallel work, scoped builds, skipped stages on simple tickets) and cost (small orchestrator
context, the cheapest model tier that does each job).

A ticket run goes to the **driver** first (*The driver*, below): the CLI runs the whole loop and you only
relay its questions; this file is all you need for it. When there is no driver (`CLI run` answers
`status: llm`, a run that ended `crashed`, or a `--watch` invocation), you are the **orchestrator**: the
Python CLI detects, locates, gates and records, the agents do the work. **Then read, next to this file,
`orchestrator.md` first** (the rules every orchestrator follows: your job, the CLI and its loop, how to
delegate, logging completion, untrusted input, outward actions, tickets, retro notes) **and `execute.md`**
(the loop itself, step by step, and the commands you type).

## Invocation

```text
/android-workflow <ticket-id> <title or description> [--target PATH] [--ticket FILE]
    [--level express|standard|full] [--worktree] [--no-device]
    [--no-commit] [--no-push] [--no-pr] [--no-watch] [--base BRANCH]
/android-workflow <the ticket's text, pasted> [the same flags]      (no id needed, see *A ticket given as text*)
/android-workflow <ticket-id> --watch [--pr NUMBER]      (only the PR Watcher, for a PR already open)
/android-workflow [--watch] [--target PATH]            (nothing else typed: listener of your own PRs, see *Listener*)
/android-workflow dashboard [--since DAYS]              (opens the cost and outcome dashboard, see below)
/android-workflow office [--target PATH]                (opens the office: the agents of every app and run)
```

`dashboard` and `office` are commands, never a ticket id: run `CLI dashboard [--since DAYS]` or
`CLI office [--target T]` (each opens its HTML page in the browser) and answer with one line: the page's
`url` from the output as a link, plus for the dashboard its `runs` and `usd`. When the output says
`opened: false` (a sandboxed host cannot start a browser), open the URL in the
browser once (`open` on macOS, `xdg-open` on Linux) with the host's
permission to leave the sandbox; if that is refused too, the link is the answer. Nothing else runs.

Codex: `$android-workflow` (`$android-workflow dashboard`, `$android-workflow office`). With no ticket id **and
no text** it is the listener, never a question; text with no id is a ticket, never the listener. If the user
omitted other fields of a ticket run, ask once. Do not invent acceptance
criteria or business rules. Delivery (commit, push, PR) is **on by default**: invoking the
workflow authorizes it, and **every run that produced code ends in a PR** — ready for review when
every check passed, a draft listing what is still open when it did not. The `--no-*` flags stop
earlier. Once the PR is open, the **PR Watcher** follows it until it is merged (`execute.md`, step 5) unless
`--no-watch`, `--no-pr`, `--no-push` or `--no-commit` was given.

**A ticket request is never replaced by a direct change.** The developer typed `/android-workflow` to get these
stages: they apply also when the chat has another workflow's instructions or a custom agent active. When something
is missing or in the way (no id, no tracker, a host or tool that is not supported, a refused command, instructions
that allow no terminal or no subagents), say what in one line and stop or ask. Never edit the app's code
outside the stages, not even for a small ticket. The company's and the repository's rules on code, security and
approvals still apply.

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

`CLI` is shorthand for `python3 ~/.ai/bin/android-workflow`; in Bash always write the full command.

Record `TARGET`, `RUN` and `CLI` in the first chat message, and end that message with the office
the user opens to watch the agents: `office_message` from the `start` output, copied as is, on its
own line (a bold `Office:` label and a `file://` link that one click, Cmd+click in a terminal, opens
at this run; `status` prints it too). Never reword it, build that link yourself or read that page. Fetch the ticket (`orchestrator.md` →
Tickets) and pass it to the Planner.
A tracker with no GitHub autolink (Linear) gets a clickable ticket in the PR body when the project's
`.ai/android-workflow.json` has `tickets.links`, a URL per tracker with `{key}`
(`{"linear": "https://linear.app/<workspace>/issue/{key}", "jira": "https://<site>.atlassian.net/browse/{key}"}`):
`CLI deliver` turns the bare key into that link. The main checkout's value also counts for its worktrees.

## A ticket given as text

The developer pasted the ticket, or it is in no tracker. No MCP or tracker is needed:

1. Write the whole text, word for word, to `TARGET/.ai/workflow/pasted-ticket.md` with the file tool, never through
   the shell (it changes `$` and backticks).
2. `CLI run --target T --description-file TARGET/.ai/workflow/pasted-ticket.md`, plus the developer's flags and
   `--id` when they gave one.
3. `status: ask_ticket_number`: ask its `question` once, then run the same command again with `--id <number>`, or
   with `--no-id` when there is none. The developer already said there is no number, or nobody can answer
   here → `--no-id` at once.

The ticket then has an id (a `LOCAL-…` one when it has no number) and goes on as any other.

## The driver: the CLI runs the loop

A ticket run starts with one command, before anything below:

```text
CLI run --target T --id ID --title "…" [--description-file FILE] [--type bug --reproduction "…"] [--level L]
    [--autonomy L] [--worktree] [--no-device] [--no-watch] [--no-commit|--no-push|--no-pr] [--host codex]
```

Pass the developer's flags as given (`--host codex` on Codex; on any other host, `--host` only when the developer
asked for it). When the developer gave the ticket's text, follow *A ticket given as text* above;
otherwise the driver reads the tracker itself. Its answer:

- `status: llm` (default in any chat but Claude Code and Codex, configured `llm`, or an automatic driver's command
  is missing): follow `execute.md` and do what the `note` says first if present. On Copilot, "continue" in a new or
  reopened chat also starts there.
- Otherwise the driver (a script, `driver.py`) runs everything in `execute.md` by itself, from the workspace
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
  - `question`: ask the developer its `question.question` once, word for word, as *Asking the developer* below says, with its
    `question.choices` as the choices. Then run `CLI run --target T --answer "<reply>"` in the background the same way:
    the `answer` of the choice they picked in the question tool; anything they typed goes verbatim, never
    turned into a choice's `answer`. Never answer for the developer.
  - `ended`: say its `ended` and `why` in one line (`merged`, `closed`, `done`, `needs_user`,
    `blocked`, `stopped`) with the office link; a `blocked` or `needs_user` says what the developer does.
  - `ended: crashed` (a bug in the driver; `why` names the error and its line): record it with `CLI retro note
    --target T --stage orchestrator --cause tool_gap --text "<why>"`, tell the developer in one line, and drive
    the rest of the run yourself from `execute.md`, step 4 (`CLI next`, `pr wait`) without asking: a resume would hit the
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

## Asking the developer

Every question to the developer goes through the host's question tool, so they pick instead of typing: on
Claude Code, call `AskUserQuestion`. Plain text is only for a host with no such tool, then with the choices
numbered.

- Each choice given (`choices`, or `options`) is one option: a short label that says what happens (never a bare
  key such as `again`, or a CLI command) and one line on its effect. The default or recommended one goes first,
  marked as recommended. Keep which `answer` or command each label stands for.
- Fewer than two choices given: add the alternatives the question itself states or implies (yes / no, the other
  behavior it names) until there are 2 to 4. Never one that adds scope. The tool adds the free-text answer
  itself. A question with nothing to choose from (a link, a number, a reproduction) is plain text.
- The question keeps its own words, whole: never shortened or reworded. A draft to show is printed in the chat first.

## Listener (no ticket id and no text)

`/android-workflow` or `/android-workflow --watch` with nothing else listens for the developer's own open
PRs and launches one watch session per PR: read `listener.md` (next to this file) and follow it.

## Review rules (the developer's, local)

When the developer asks for review patterns or a local rule ("review patterns", "vira regra", "cria
uma regra local"), read `review-rules.md` (next to this file) and follow it.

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

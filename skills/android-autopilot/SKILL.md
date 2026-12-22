---
name: android-autopilot
description: >-
  Start the day's Android work with one command: a supervisor in the background
  keeps every open PR of the developer watched, starts a review tab for each PR
  that asks for their review (at most autopilot.max_reviews at once) and, while
  fewer than autopilot.max_in_progress tickets are being built, asks next-work
  for the next ticket and starts /android-workflow for it in its own tab. Every
  tab runs the agent that started the autopilot (Claude Code or Codex). Use when
  the user types /android-autopilot, or asks to start, check, pause or stop the
  autopilot ("start the autopilot", "inicia o autopilot", "liga o piloto
  automático", "autopilot status", "para o autopilot").
---

# Android Autopilot

`CLI` is `python3 ~/.ai/bin/android-workflow`. `MAIN` is the app's main checkout: `--target PATH`, else
the current workspace when it has `settings.gradle(.kts)`, else ask for the path (the only question).

The supervisor does the work, not this session: it is plain Python running in the background, and each
review and ticket gets its own agent session in a new tab, exactly as when the developer starts it by hand.
Open PRs (ours and the ones we reviewed) are followed by the supervisor itself (`autopilot.follow:
supervisor`): it reads each one every pass, merges, syncs or finishes by code, and opens a tab only when an
agent has work (replies, new commits, review comments, a failing check, a conflict); that tab hands the PR
back when it is done. This session starts it, reports, and ends.

## Actions

`$ARGUMENTS` (or the user's words): `start` (default), `status`, `pause`, `resume`, `stop`.

### start

1. `CLI autopilot start --target MAIN` (never pass `--agent`: the CLI records the agent running this
   session, so every tab runs the same agent).
2. Act on `status`:
   - `started`: tell the developer, in at most five lines: the agent (`agent`), the limits (`settings`:
     tickets in progress, reviews at once, every PR watched), any `notes`, and that
     `/android-autopilot status` shows what it is doing.
   - `running`: it already runs. Relay `next` as is (the other agent's autopilot must be stopped first).
   - `blocked`: list each of `problems` with its fix. Fix nothing yourself except what the problem names
     as a command the developer already runs for this kit (`~/.ai/link.sh`); start again after.
3. End the turn. Never loop, poll or wait here: the supervisor goes on after this session closes.

### status

`CLI autopilot status --target MAIN`, then at most eight lines: running or not (and the agent), tickets
in progress (`in_progress`, with `status`), what waits for the developer (`waiting_for_you`: name the
tab, `workflow <ID>`), reviews running, the PRs being followed (`following`: number, ours or reviewed, and
`action`, where `wait` means nothing to do yet; the supervisor follows them without a tab, so an empty
`watch_tabs` never means no PR is watched) and any PR watch tabs, the next tickets (`next_work.tickets`; an `error`
there in one line; `next_work.not_started`: each suggested ticket it did not start, with the reason), and `errors` or `tickets_paused` when present. The log is `log`.

### pause / resume / stop

`CLI autopilot pause|resume|stop --target MAIN` and relay the result in one line. `pause` stops new
launches; `resume` also lifts the brake that paused tickets after failed launches; `stop` ends the
supervisor. None of them closes a tab: running sessions finish on their own.

## Limits (`.ai/android-workflow.json` → `autopilot`)

`max_in_progress` (3): tickets being built at once; a ticket stops counting when its PR opens, so PRs
waiting for review never block the next ticket. `max_reviews` (2): review sessions still reviewing.
`watch_all_prs` (true): every open PR of the developer is followed. `follow` (`tabs`): every PR is watched in
its own session and the supervisor only opens sessions; `supervisor` makes the supervisor follow PRs itself. `max_new_per_day` (8),
`max_launches_per_ticket` (3: a ticket whose session ended with no PR starts again by itself, an hour later
at the earliest, up to this many launches; 1 never starts one again),
`poll_seconds` (120), `next_work_minutes` (15), `agent` (`auto`). Change one only when the developer asks:
edit that key in the app's `.ai/android-workflow.json` and say so (the supervisor rereads it every pass).

## What it never does

- Start a ticket that is not assigned to the developer, or one with a run or a branch the autopilot did not
  start. One it started that ended with no PR may start again; one with an open, merged or closed PR never does.
- Post, approve or merge anything itself: each tab follows its own workflow's rules (review posting per
  `review.inbox.post_mode`, merges per the PR Watcher).
- Close a tab or stop a session it did not start.

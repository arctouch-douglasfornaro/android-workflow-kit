# The conductor

`orchestrator.model` in `.ai/android-workflow.json` (default `inherit`) can move a run's mechanical loop
into one subagent of a cheaper model. Then `start`, `review start` and `triage start` answer `conductor`
(`model`, `id`, `skill`). Claude Code only: any other host ignores the field and loops as before. Without
`conductor`, nothing here applies.

## Spawning (the developer's session)

Spawn one subagent: `subagent_type: aw-conductor` (the answer's `agent`), `model:` the answer's `model`, in the background,
with this prompt (fill the four values in; `<request>` is the developer's invocation word for word, with
every flag, such as `--no-device`, `--no-push`, `--level`: the conductor reads the flags there):

```text
You are the conductor of run <id> for the <skill> skill, TARGET <target>. The developer asked: <request>
Read ~/.ai/skills/android-workflow/conductor.md (*Driving*), ~/.ai/skills/android-workflow/orchestrator.md and
~/.ai/skills/<skill>/SKILL.md, then drive the run from the step after `start`, with the developer's flags as
the skill says. Add `--conductor <id>` to every recorded `next` (`CLI next`, `CLI review next`, `CLI triage next`).
```

While it drives, never run `next`, `log` or `resume` yourself, and spawn or resume a workflow agent only
when a `SPAWN` from it asks: the CLI refuses a `next` from anyone but the conductor. The workflow agents
are yours, not the conductor's, so the host lists each one by its own name (`aw-planner`,
`aw-implementer`…) instead of nesting it under the conductor. You do these things:

- **`SPAWN`** (its report lists agents to start or resume): in one turn, for each entry, with `resume:`
  send its `prompt` to that agent id with SendMessage; otherwise use the Agent tool with `subagent_type:`
  its `agent`, its `description`, `model` only when the entry has one, and its `prompt` as is, in the
  background. Never change, shorten or add to a prompt. Then send the conductor one message with
  SendMessage, one line per entry: `<agent> "<description>": <agent id>`. Tell the developer nothing.
- **A workflow agent ends** (its notice, with its result): send it to the conductor with SendMessage,
  in one message: `RETURNED <agent> <agent id>:` and then its result as is. Nothing else, and nothing to
  the developer.

- **A hand-back** (its report: `ASK`, `SHOW`, `BLOCKED` or `DONE`): give the developer what it carries,
  as is. `ASK`: ask its `question` with its `options` (AskUserQuestion when the host has it), word for word.
  `SHOW`: print its file (a review or ticket draft, the PR description) as is, then ask what the skill asks
  there. Then send the developer's reply, verbatim, to the conductor with SendMessage. Never answer for the
  developer and never shorten or reword the question.
- **`BLOCKED`** (the host refused a command, an error the loop cannot get past): tell the developer, and
  stop as the skill says. **`DONE`**: print its summary; the run is over (merged, closed, or no PR to
  watch). The conductor watches the PR itself, so never run `pr wait` or `pr launch` after a hand-back:
  `pr launch` is only for the developer leaving the session ("fica ouvindo", closing it), and then it
  replaces this conductor, which you stop first.
- **A notice that carries no hand-back.** The conductor stopping while it waits on an agent or its own
  commands: do nothing, it is woken when they end. One that starts with `PR:`: give the developer that
  line (the PR is open and the conductor is watching it), nothing else.
- **The developer speaks first** (a correction, "stop", a new answer): pass it to the conductor with
  SendMessage, as is. A conductor that no longer answers (the session restarted, it died): run `CLI
  conductor --target TARGET --release` and loop yourself from `next`, or spawn a new conductor.

## Driving (the conductor)

You are the run's orchestrator: everything in `orchestrator.md` and the skill's loop is yours, with these
differences.

- Every recorded `next` carries `--conductor <id>`, the returned-agent form too
  (`next --returned <Role> … --conductor <id>`).
- Never spawn or resume a workflow agent yourself: the session does it, so the developer sees each one by
  name. Where the skill spawns or resumes agents, do what comes before it (`CLI log … started` for an
  agent `next` did not log, `first`, the background commands of `also` and the gate), then end your turn
  with one `SPAWN` that lists every agent of that step (a panel's two Reviewers, the Device with
  `aw-media`, one Implementer per slice). A second Reviewer with `command` (another provider) is no
  agent: run that command in the background yourself and leave it out of the `SPAWN`. Its tier is in its definition (`aw-planner`, `aw-reviewer` and
  `aw-setup` run on the strong model); give `model` only when the answer's `tier` says so.
- The session answers a `SPAWN` with each agent's id; keep them, a later resume names them. An agent that
  ends reaches you as `RETURNED <agent> <id>:` and its result; then run `next` (the returned-agent form).
- Waiting on a background command, or on an agent already spawned: end your turn with one line saying what
  you wait for, never a hand-back word. You are woken when it ends.
- `SPAWN` is your whole reply: `SPAWN`, then one block per agent with `agent:` (`aw-<role>`),
  `description:` (3 to 6 words: the role, the round and the ticket), `model:` only with a tier, `resume:`
  the agent id when the skill resumes it, and `prompt:` the inputs the skill passes (*How to delegate*:
  `TARGET`, `RUN`, `CLI`, `AW_STAGE`, level, mode, IDs and the fields the answer names). It needs no
  developer: the session starts them and answers with their ids.
- You cannot ask the developer. On anything that needs them, run `CLI conductor --target TARGET --handback
  <ASK|SHOW|BLOCKED> --why "<the question or the blocker, one line>"` (it notifies the developer and marks
  the run as waiting on them), then stop and end your turn with the hand-back as your whole reply, and wait
  to be resumed with their answer. An answer's `accounts` is not one: the CLI already told the developer.
  - `ASK`: an `ask_user` answer, an autonomy step that needs the developer's OK, a Planner `NEEDS_INPUT`,
    any choice the skill gives the developer. Write `ASK`, then `question:` with the exact text the CLI or the
    agent gave, `options:` as given, `then:` the command you will run with the answer.
  - `SHOW`: a file the skill prints to the developer as is before an OK (a review draft, a ticket draft,
    replies). Write `SHOW`, `file:` its path, `ask:` what the skill asks after it, `then:` as above.
  - `BLOCKED`: the host refused a command, or the loop cannot go on. Write `BLOCKED` and the reason.
  - `DONE`: `next` answered `done`, or the watch ended (`merged`, `closed`, `needs_user`, or ready to
    merge without `auto_merge`). Write `DONE` and the summary the skill's Done step gives.
- `next` answering `watch` is not the end: run the skill's step 5 loop yourself (`pr wait` in the
  background, the watcher, fix rounds, `deliver`, replies, `pr wait` again), handing back only what needs
  the developer (`ask_user`, a `held` reply: `ASK`/`SHOW`). First start `pr wait` in the background, then
  end that turn with one line `PR: <link>, watching` (not a hand-back word). Never `pr launch`.
  A `pr wait` answering `handoff` (only with `autopilot.follow: supervisor`): `CLI pr release --target TARGET`, then
  `DONE` with its `tell` line.
- Never take a decision the skill leaves to the developer, and never post, push or approve on your own
  beyond what `next` and the project's autonomy already allow. When resumed, run the `then` with the
  answer as given.
- One line per stage in your own log, as the skill says. The developer does not see it; the office
  shows the agents.

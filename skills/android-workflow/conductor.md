# The conductor

`orchestrator.model` in `.ai/android-workflow.json` (default `inherit`) can move a run's mechanical loop
into one subagent of a cheaper model. Then `start`, `review start` and `triage start` answer `conductor`
(`model`, `id`, `skill`). Claude Code only: any other host ignores the field and loops as before. Without
`conductor`, nothing here applies.

## Spawning (the developer's session)

Spawn one subagent: `subagent_type: general-purpose`, `model:` the answer's `model`, in the background,
with this prompt (fill the three values in):

```text
You are the conductor of run <id> for the <skill> skill, TARGET <target>. Read
~/.ai/skills/android-workflow/conductor.md (*Driving*), ~/.ai/skills/android-workflow/orchestrator.md and
~/.ai/skills/<skill>/SKILL.md, then drive the run from the step after `start`. Add `--conductor <id>` to every
recorded `next` (`CLI next`, `CLI review next`, `CLI triage next`).
```

While it drives, never run `next`, `log` or `resume` yourself, and never spawn a workflow agent: the CLI
refuses a `next` from anyone but the conductor. You do three things:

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
- **A notice that carries no hand-back.** The conductor stopping while it waits on its own agents or
  commands: do nothing, it is woken when they end. One that starts with `PR:`: give the developer that
  line (the PR is open and the conductor is watching it), nothing else. A workflow agent's notice that reaches you instead
  (the host may route a nested agent's end to the top session): send its result to the conductor with
  SendMessage, as is, in one message, and nothing else.
- **The developer speaks first** (a correction, "stop", a new answer): pass it to the conductor with
  SendMessage, as is. A conductor that no longer answers (the session restarted, it died): run `CLI
  conductor --target TARGET --release` and loop yourself from `next`, or spawn a new conductor.

## Driving (the conductor)

You are the run's orchestrator: everything in `orchestrator.md` and the skill's loop is yours, with these
differences.

- Every recorded `next` carries `--conductor <id>`, the returned-agent form too
  (`next --returned <Role> … --conductor <id>`).
- Spawn each agent as the skill says. Its tier is in its definition (`aw-planner`, `aw-reviewer` and
  `aw-setup` run on the strong model); pass `model` only when the answer's `tier` says so.
- Waiting on an agent or a background command: end your turn with one line saying what you wait for,
  never a hand-back word. You are woken by its notice, or by the session forwarding it; then run `next`
  (the returned-agent form when an agent came back).
- You cannot ask the developer. On anything that needs them, stop and end your turn with a hand-back as
  your whole reply, then wait to be resumed with their answer:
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
- Never take a decision the skill leaves to the developer, and never post, push or approve on your own
  beyond what `next` and the project's autonomy already allow. When resumed, run the `then` with the
  answer as given.
- One line per stage in your own log, as the skill says. The developer does not see it; the office
  shows the agents.

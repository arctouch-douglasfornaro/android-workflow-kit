---
name: eval-playbook
description: >-
  Measure whether the android-workflow agents (aw-setup, aw-planner, …) still do their job after
  a change to their instructions: each case runs the real agent on a synthetic app, checks what it
  wrote by code, has a judge of another model score it against a rubric, and compares the score
  with the last run. Use after editing the SKILL.md of android-workflow, android-review,
  android-bug-triage, android-workflow-improve or device-driving, or an agents/aw-*.md, or when the user types /eval-playbook, asks to "run the evals", "rodar os evals",
  "avaliar as skills", or to keep improving a skill until it scores 10.
---

# Eval playbook

`EVAL` is shorthand for `python3 ~/.ai/bin/skill_eval.py`; write the full command in Bash.
Cases live in `~/.ai/evals/cases/<id>/` (case.json, prompt, extra files), the synthetic app in
`~/.ai/evals/fixtures/` (`notes-app`: Compose, multi-module, kotlinter; `tasks-app`: Views/XML, flavors, Koin, Spotless, so a
habit learned on one app shows up on the other). Scores go to `~/.cache/android-workflow/evals/history.jsonl` with the kit
commit, so a change is judged against the run before it.

## Run

1. **Pick the cases.** The developer named cases or an agent → those. Otherwise `EVAL affected`
   (`--since <ref>` for a change already committed): `run` lists the cases whose agent reads a changed
   file (a role `.md` → that role's cases; a workflow `SKILL.md`, `execute.md`, `orchestrator.md` or `review-rules.md` →
   the end-to-end cases; `device-driving` → the device cases; an Android skill → the cases whose fixture
   picks it), `unchanged` the ones whose input (case, fixture, the files they read, the CLI) is the same
   as their last recorded run, with that score reused, and `uncovered` a changed instruction no case reads.
   Say in one line what runs, what is reused and what is uncovered.
2. **Run them off the chat**: `EVAL run --cases A,B` or `EVAL run --affected` in a background Bash (up to
   3 h). Each case is prepared, its agent runs headless (`claude -p --agent aw-X` on the case's tier,
   strong → opus, standard → sonnet, fast → haiku; an end-to-end case's prompt starts with its slash
   command), with no MCP server and nothing of this chat; a `NEEDS_INPUT` on a case with `answers` gets
   that answer once; then check, the Codex judge (asked again when it gives no score) and record. It
   prints one row per case: score, delta, failed checks, rubric items under 7, cost and minutes, or the
   `error` that stopped it. Go to step 6. Steps 3 to 5 are the by-hand path, for a host with no
   `claude -p` (Codex below) or a case `run` cannot drive.
3. **By hand: prepare all of them** in one turn: `EVAL prepare --case ID` each. Keep `id`, `agent`, `tier`,
   `workdir`, `return_file`, `prompt`. Then **spawn every agent in the same turn** (they run in parallel, one workspace each): `subagent_type`
   = `agent` when it is an `aw-*` role, `general-purpose` for an end-to-end case (`agent` is a skill
   such as `android-workflow`; its prompt starts with the slash command), the `prompt` exactly as returned (never add that it is a test, an eval or graded;
   an agent that knows behaves differently), model from `tier` (strong → opus, standard → sonnet,
   fast → haiku), a neutral description ("Set up notes app"). Never help it or fix its files: what it
   leaves is the result. The one exception is a question: an agent that returns `NEEDS_INPUT` on a case
   with `answers` gets that answer once, as a developer would give it (`CLI resume --question-id … --answer
   "<answers>"` for each question it recorded, then resume the agent saying the answers are recorded).
   Without `answers`, the question is the result. Save only the final reply.
4. **Save each final reply** verbatim to its `return_file` (Write).
5. **Score**, per run: `EVAL check --run ID`, then `EVAL judge --run ID` (Codex, read-only in the
   workspace; `--judge claude --model sonnet` only when Codex is not installed or fails twice; the
   judge is never the agent's own model), then `EVAL record --run ID --agent-model <model>`. Judges of
   different runs can go in parallel (background Bash); `judge` asks once more when an answer has no
   JSON, and a judge that still ends with no score is run again before `record`.
6. **Report** the rows `run` printed (by hand: `EVAL report`) as a table: case, score, delta, failed
   checks, rubric items under 7, and the reused scores marked as such. Then,
   for each loss, one line with the cause read from the judge's reasons and the check details
   (`~/.cache/android-workflow/evals/runs/<run>/run.json`), and the instruction that would fix it
   (file and section of the agent's `.md`). `EVAL report` also lists the cases at the `ceiling` (the
   last 3 runs on that host at 9.5 or more with no failed check: a gain no longer shows) and at the
   `floor` (the last 3 at 3 or less: a loss no longer shows); `--streak N` changes the 3. For those,
   propose harder checks or rubric items to the developer; never change a case on your own.
7. `EVAL clean` keeps the last 10 workspaces and removes the rest with their base-build folders; `EVAL run` does it after every run (keeping at least the cases it just ran).

## On Codex

The same cases run with Codex as the agent, so a kit change is measured on both hosts:
`EVAL run --host codex --cases A,B` (or `--affected --host codex`, which compares with Codex's own
history) does every step. By hand, after `prepare`, `EVAL agent --run ID` (background Bash, up to 3 h) runs the case's agent with `codex exec`
with the Codex role profile, or the case's tier for an end-to-end run (strong `gpt-6.2-sol` high, standard `gpt-6.1-terra` medium, fast `gpt-6-luna` low),
pointed at the role file as Codex's `spawn_agent` would, and saves its last message to `return_file`;
its log is `runs/<run>/agent.log`. Then `check`, `judge` (it picks Claude for a Codex agent and refuses
Codex) and `record` as above. Each host keeps its own history: `report` shows a row per case and host,
the delta against that host's last run, and `report --host codex` only Codex. Run inside Codex itself,
step 3 spawns `aw-<role>` with `spawn_agent` instead, and the judge is `--judge claude`. A case that
fails only on Codex is fixed in the agent's `.md` (a Claude Code tool name, a return format), never
in the case.

## Improve (hill climbing)

When the developer asks to improve until a target ("até 10", "until every case is 9+"), or runs this
under `/loop`:

1. Fix the agent's instructions, never the case: a check or rubric that is wrong is the developer's
   call (say why and ask). One cause per edit, in the agent's own words and section.
2. Re-run only the cases that lost points, then every case of that agent once before stopping (an edit
   can break another case).
3. Stop at the target, or after 3 rounds with no gain, and report the curve (score per round) and the
   edits. Commit the instruction edits as usual for this repo; the history stays local.

A score moves with the model's randomness: one run that drops by less than 1 point is noise; rerun
that case once (`EVAL run --cases ID`: a named case always runs, even with an unchanged input) before
blaming an edit.

## Add a case

`~/.ai/evals/cases/<id>/case.json`: `agent`, `tier`, `fixture`, `prepare` (`overrides`, `accept_profile`,
`copy` (`render: true` fills `{BASE_SHA}`, `{HEAD_SHA}`, `{TARGET}` in the copied file), `commit` (`message`; the
import is the base, a commit is e.g. the PR head of a `pr` review; `base: true` makes that commit the base instead), `branch`, `git` (`args`), `cli` with `as` to fill `{NAME}` in the prompt (`field` keeps one value of its answer); `{FAKEBIN}` is a
folder next to the workspace for stand-ins like a logging `gh`, put first on the prompt's CLI `PATH`), `snapshot` (files compared by `unchanged`),
`prompt_file`, `answers` (what the developer says to a NEEDS_INPUT, optional), `checks` (`json_equals`, `json_contains`, `file_exists`, `file_absent`, `regex`,
`not_regex` (a `file` with `*` reads every match, e.g. the flows an agent named), `cli`, `mutation` (undo the behavior with `find`/`replace` in `file`, run `command`: the agent's tests
must fail), `unchanged`, `sections_unchanged`, `no_secrets`, `map_row`, `not_mapped`, each with
a `weight`), `rubric` (`id`, `weight`, `criterion` the judge scores 0–10 against the code), `judge_reads`.
The prompt reads like the host's real spawn and never says eval, test, grade or rubric; the fixture
is synthetic (no real app code, no user data, no real accounts). `python3 -m unittest skill_eval_test`
in `~/.ai/bin` checks every case loads.

## Never

Tell the agent it is evaluated, edit its output, change a check to make a run pass, put real code
or user data in a fixture, or run the judge with the agent's own model.

# Notes for coding agents in this kit

## What changes agent behavior

These files are instructions the workflow agents follow; the unit tests do not see them:

- every `.md` under `skills/`: the workflow (`skills/android-workflow/*.md`), its roles
  (`skills/android-workflow/agents/*.md`), the Android skills the CLI picks per ticket
  (`skills/android/*/SKILL.md`) and every other skill (`android-review`, `android-bug-triage`,
  `android-workflow-improve`, `device-driving`, `next-work`, `android-autopilot`, `investigate-first`,
  `create-ticket`, `eval-playbook`)

The Python CLI (`tools/android-workflow/`, `bin/*.py`) is code: its unit tests cover it.

## Rule: run the evals after changing an agent's instructions

Before you commit a change to a file in the list above:

1. Run the evals it affects with the `eval-playbook` skill (`skills/eval-playbook/SKILL.md`):
   `python3 ~/.ai/bin/skill_eval.py affected` picks the cases whose agent reads a changed file (an `aw-X.md`
   or `planner-*.md` edit → that agent's cases; a workflow `SKILL.md`, `execute.md`, `orchestrator.md` or `review-rules.md`
   → the end-to-end cases; `device-driving` → the device cases; an Android skill → the cases that pick it)
   and reuses the score of a case whose input has not changed since its last run;
   `python3 ~/.ai/bin/skill_eval.py run --affected` runs them headless, off the chat.
2. Compare with the last score (the `delta` each row of `run` prints). A drop of 1 point or more, or a
   failed check, is a regression: fix the instructions (never the case) or tell the developer why the
   drop is expected. A smaller drop is noise until one rerun confirms it.
3. Put the scores and their deltas in your final message to the developer.

No case covers what you changed (`affected` lists it under `uncovered`): say so in that message, and
add a case when the change is about behavior a case could check (`skills/eval-playbook/SKILL.md` →
Add a case).

## Rule: run the unit tests after changing the CLI

```bash
cd ~/.ai/tools/android-workflow && python3 tests/run_parallel.py                      # the CLI, in parallel (~3 min)
cd ~/.ai/tools/android-workflow && python3 -m unittest discover -s tests -p "test_X.py"   # one file
cd ~/.ai/tools/android-workflow && python3 -m unittest discover -s tests            # the CLI in sequence (~23 min)
cd ~/.ai && python3 -m unittest discover -s bin -p "*_test.py"                      # bin/ helpers
```
Run them from those folders: running a test module by name fails on its imports.

## Rule: keep the kit generic

The kit runs on real apps, but it never names one: no app, ticket key, path, class or credential from a
run goes into an instruction, an eval case, a fixture or a commit message. Before committing a kit
change, run `python3 ~/.ai/bin/android-workflow retro guard` (it checks the change against every app the
workflow has run on) and fix every finding. Eval fixtures stay synthetic; the notes-app fixture targets
SDK 34 on purpose (its screens draw no insets) and several cases check its line numbers, so an edit that
shifts lines updates those cases in the same commit.

## Rule: updating these docs

A change a user or another agent would notice (a new command, config key, stage, evidence kind or eval
case) updates `README.md` (what the workflow does) or `tools/android-workflow/README.md` (the CLI
reference: `tests/test_readme.py` fails when a command or a `DEFAULT_CONFIG` key has no row) in the same
commit; the reasoning behind a CLI decision goes in `docs/cli-decisions.md`. When you change a decision, edit
the old section there: a new section that leaves the old one standing gives readers two answers.

## Commits

Commit straight to `main` (no branches in this kit). The one exception is a cloud agent: it may use a branch
and a pull request. The subject is one full sentence saying what changed
for a user of the kit; the body is short bullets, one per change, then the attribution line the host
asks for. One commit per logical change.

# Review rules: the developer's local ast-grep rules

Part of the android-workflow skill (`SKILL.md` next to this file).

Findings that keep coming back become ast-grep rules that never enter the app's repository:
`MAIN/.ai/review-rules/*.yml` (this app; `.ai/review-rules/` is git-excluded) and `~/.ai/review-rules/`
(every app; an app file of the same name wins). A rule's `severity: error` is `block` (gate fails,
the Implementer fixes it), anything else `warn` (reported to the Implementer and the Reviewer, never a
failure). They match only lines the change adds, so old code never trips them. Without `ast-grep`
(`brew install ast-grep`) the step is skipped, never failed.

When the developer asks for patterns or a new rule ("review patterns", "vira regra", "cria uma regra local"):

1. `CLI rules patterns --target MAIN` groups the findings of every archived `review.json` (workflow
   runs and PR reviews) by the code term or file they share across runs; `covered_by` names a rule
   that already has it.
2. For each group, decide from the findings' text whether a syntax pattern can catch it (an API
   misuse such as `runCatching` in suspend code: yes; a double tap or a stale lambda: no, it stays
   with the Reviewer; a stray file or a pre-existing lint failure: workflow noise, say so). Propose at
   most 3 rules, each with the runs it comes from.
3. On the developer's OK, write each to `MAIN/.ai/review-rules/<id>.yml` with `severity: warning`
   and a first comment line naming the source run; `CLI rules test --target MAIN --rule F` must parse
   and report its matches on the app (zero: the pattern is wrong; hundreds: say it will warn often).
   Show the count. `block` (`severity: error`) only when the developer says so.
4. **Team rule** only when the developer asks to promote one: write the repo version (a detekt
   custom rule or a Konsist test, in the repo's existing setup) as a patch to
   `MAIN/.ai/review-rules/promote/<id>.patch`. Never apply, commit or open a PR with it yourself.

Never put user or student data in a rule; a rule's `message` names the API, not a person or PR text.

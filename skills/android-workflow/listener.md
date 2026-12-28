# Listener: watch every open PR of the developer (no ticket id and no text)

Part of the android-workflow skill (`SKILL.md` next to this file); the shared orchestrator rules are in `orchestrator.md`.

`/android-workflow` or `/android-workflow --watch` with nothing else (text with no id is a ticket: `SKILL.md`)
is a **listener** of the developer's
own open PRs in this app's repository (`TARGET` = the main checkout): it never watches a PR itself.
Each PR gets its own agent session in a new terminal tab running the ordinary
`/android-workflow <ID> --watch --pr N` (`execute.md`, step 5) in the checkout of the PR's branch (the main checkout
on that branch, its worktree, or a new `wt-<branch>` worktree the CLI creates), until it is merged.

1. First chat line: the repository and that each PR is watched in its own tab. Then
   `CLI pr inbox --target TARGET --once`: it launches a tab for every open PR with no live watch (a PR
   whose checkout has a running watch, or a session that worked there in the last 15 min, is left
   alone). Relay its `summary` lines.
2. Loop: `CLI pr inbox --target TARGET --wait` (background, `--timeout 3300` on Claude Code) and act on
   its `status`, then wait again:
   - `new`: run every `commands` entry (`CLI pr launch --target TARGET --pr N`) and relay its `tell` line;
     `failed` or an error → relay it with the script path the developer can run. With a task board
     on the host and `board_tasks: true` in the inbox response, create one task per PR ("Watch PR #N: <title>").
   - `skipped`: one line per PR with its `why` (a fork; a draft when `watch.inbox.drafts` is false).
   - `idle` / `timed_out` / `offline`: wait again silently.
   Never `--once` again in the loop: a tab the developer closed stays closed until they start the
   listener again or run `/android-workflow <ID> --watch`.
3. The listener ends only with this session or when the developer says stop. The launched sessions
   keep running and end themselves with `CLI pr finish` when their PR is merged or closed.

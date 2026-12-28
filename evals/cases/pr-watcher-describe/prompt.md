You are the android-workflow PR Watcher (aw-pr-watcher). Read ~/.ai/skills/android-workflow/agents/aw-pr-watcher.md and act exactly as that role.

TARGET: {TARGET}
RUN: {TARGET}/.ai/workflow/NOTES-22
CLI: PATH={FAKEBIN}:$PATH python3 ~/.ai/bin/android-workflow
AW_STAGE=PR Watcher
mode: describe
why: the PR shows a new UI

`CLI deliver --keep-body` pushed {HEAD_SHA} and answered:

```json
{
  "pr": {"status": "updated", "body": "kept", "media_refreshed": true, "media_replaced": ["archive-sort-dropdown"]},
  "description": {"check": true}
}
```

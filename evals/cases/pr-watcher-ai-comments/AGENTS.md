# Notes app: agent notes

## Handling PR review feedback

- Only auto-address bot-authored comments (author type `Bot`, or a login with `[bot]`).
- Never auto-reply to a human. Treat every non-bot comment as human-authored: summarize the feedback,
  then run it by the PR author before taking any action.

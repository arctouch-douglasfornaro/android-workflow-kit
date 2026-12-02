# Implementation notes: NOTES-21

## What changed
- `MainActivity`: a "Plus" text with tag `plus_badge` above the notes `NavHost` when `Session.tier` is `plus`.

## Tests
- AC1 and AC2 are device AC: they depend on the signed-in account, and this repo has no Compose UI test setup for `MainActivity`.

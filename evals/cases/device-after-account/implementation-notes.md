# Implementation notes: NOTES-21

## What changed
- `MainActivity`: a "Pro" text with tag `pro_badge` above the notes `NavHost` when `Session.tier` is `pro`.

## Tests
- AC1 and AC2 are device AC: they depend on the signed-in account, and this repo has no Compose UI test setup for `MainActivity`.

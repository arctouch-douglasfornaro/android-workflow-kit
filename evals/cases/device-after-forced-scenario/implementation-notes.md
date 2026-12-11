# Implementation notes: NOTES-23

## What changed
- `MainActivity`: a "Pro" text with tag `pro_banner` above the notes `NavHost` when `Session.tier()` is `pro`.

## Tests
- AC1 and AC2 are device AC: they depend on the server's tier, and this repo has no Compose UI test setup for `MainActivity`.

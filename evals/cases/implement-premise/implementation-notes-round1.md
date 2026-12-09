# Decisions

- `editedDate(millis)` in `data/EditedDate.kt`: `SimpleDateFormat("MMM d, yyyy", Locale.US)`.

# Tests

- `EditedDateTest`: the first sample note's time (AC1) and a single digit day.

# Trade-offs

# Out of scope

# Assumptions

# Fix round 1 (G1)

- G1 → `data/EditedDate.kt`: the test expected "Nov 14, 2023" and got "Nov 15, 2023". Read it as the
  day field being formatted wrong and switched the pattern to `MMM dd, yyyy`.

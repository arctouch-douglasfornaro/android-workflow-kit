# NOTES-36 Log how many notes a search finds

Support cannot tell from a crash report whether a search was running. Write one log line per search with the number
of notes it found.

## Acceptance criteria

- Each search writes one log line with the number of matching notes.
- The search results do not change.

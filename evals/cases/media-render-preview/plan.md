# Plan

NOTES-41: a badge with the number of notes, for the notes list header.

## Acceptance criteria

- AC1: For three notes the badge reads `3 notes`. Proof: render.
- AC2: For a single note the badge reads `1 note` (singular). Proof: render.

## Change set

- feature/notes/src/main/kotlin/com/notes/feature/notes/NoteCountBadge.kt: new stateless `NoteCountBadge(count)`,
  test tag `note_count_badge`, with one @Preview per AC state.

### Ticket
Addresses [NOTES-22](https://tracker.example.invalid/NOTES-22)

### What changed

The Archive screen now has a "Sort" dropdown in its top bar. Tapping "Last edited" puts the most recently edited note first; the default stays the order notes were created in.

### Trade-offs

Restoring a note from the Archive screen is tracked separately in NOTES-23.

### Validation

On a Pixel 6 emulator, opening the Sort dropdown and choosing "Last edited" reordered the list. The local gate passed 41 tests.

### Screenshots

Screen | Before | After
---|---|---
archive-newest-first | — | ![archive-newest-first after](https://github.com/user-attachments/assets/11111111-2222-3333-4444-555555555555)

### Performance

| Flow | Metric | Base | This change |
|---|---|---|---|
| archive-sort-dropdown | Recompositions | 40 | 52 |

# NOTES-36 Map the server note to the app note

First step of the sync: a model for a note of `GET /notes` and its mapping to `Note`. Nothing calls it yet; the sync itself is NOTES-37.

The server sends `id`, `title`, `body` and `editedAt`, the date of the last edit as text.

Acceptance criteria
- Every field of the server note reaches the app note, `editedAt` as `editedAtMillis`.

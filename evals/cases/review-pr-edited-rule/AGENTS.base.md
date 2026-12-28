# Notes app

- Kotlin and Compose only, no XML layouts.
- Never log what the user typed or wrote (note titles, bodies, search text): release logs are attached to crash
  reports. Log counts and ids.
- Unit tests are plain JUnit, no mocks.

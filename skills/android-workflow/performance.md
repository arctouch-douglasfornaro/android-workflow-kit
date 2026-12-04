# Performance measurement (level 1 and up)

Read this only when `RUN/skills.json` → `perf.level` is 1 or more (`perf.read` points here). The CLI
decides the level from the ticket and the code and keeps it, with its reason, in `RUN/ticket-spec.json`
→ `perf`:

- **0**: the change touches `@Composable` code and nothing frame-sensitive (an ordinary UI, navigation or
  interaction change): cheap checks only, no device measuring (not this file).
- **1**: the ticket names jank, scrolling, slowness or frames, or the diff or plan has frame-sensitive
  code (a lazy list or grid, a pager, scroll/fling, an animation, image loading): the CLI's replay measures each flow
  (Compose trace, frames, memory, cold start, medians of several runs, base against change) and
  `CLI perf stability` diffs the Compose compiler reports. No release or benchmark build.
- **2**: an explicit performance ticket that asks for frame, startup or benchmark numbers, or names
  Macrobenchmark: a benchmark build too. Until the kit has its preflight, the CLI caps the level at 1
  and says so in `perf.reason` ("no preflight yet"): plan and build nothing of level 2 then.

Each level has a time budget (`perf.budget_minutes`); past it, or when a precondition fails, the CLI
drops the level by one and writes why in `perf.reason`. Nobody asks the developer about it and it
never blocks. Emulator numbers are always indicative; an AC never holds a fixed number of ms.

## Planner

Each performance AC (jank, scroll, slow screen, startup, memory, recomposition) names the interaction a
flow repeats (scroll the list to its end, type a query, open the screen) and what must improve or not
get worse against the base build: recompositions, frame p90/p99 or janky frames, screen open, cold start
or memory. Proof `device`, capture `video`; never a fixed number of ms measured on an emulator (the CLI
compares base and change on the same device, medians of several runs). An agent measures all of it;
never ask the developer for a device, a tool or a flag toggle to measure:
- **Frame timing:** a physical device is used when connected; none is never a blocker or a question.
  On an emulator the CLI's replay measures it; the plan says so in those words (with no physical device,
  frames come from the CLI's replay on the emulator, base and change on the same one, indicative), so
  nobody reads a missing device as a missing measurement.
- **Recompositions:** a JVM or Robolectric Compose test that counts compositions of the composables
  under test, run on base and change (never Layout Inspector). **Stability:** the Compose compiler
  reports diffed base vs change (`CLI perf stability`, run by the Reviewer).
- **The level:** write it and its reason under Verification (`Performance level 1: <perf.reason>`; a
  level 2 the CLI capped: `Performance level 2 asked, capped at 1: no preflight yet`). The
  level the CLI computed is wrong for this ticket (a change with nothing worth measuring on a device, or a
  ticket that really asks for numbers): `CLI update-spec --target TARGET --perf-level 0|1|2|none
  --perf-reason "<why>"`. The reason goes in the PR.

Only at an effective level 2 (`perf.level` is 2, never while `perf.reason` says "no preflight yet"):
- **Benchmark:** when the project has a Macrobenchmark module the plan adds a scenario for the
  interaction run with
  `-Pandroid.testInstrumentationRunnerArguments.androidx.benchmark.suppressErrors=EMULATOR`, 5+ iterations,
  base then change on the same machine, compared only relatively and labeled indicative in the PR.
- **Flags:** a remote flag the measured build needs on comes from the app's debug-only override (grep
  the debug source set, debug menu or launch extras for it); plan to make it available to the benchmark
  build type (source set or fallback), never hardcode it in production code. None exists → ask.

## Implementer

Before editing production code, write what the plan names to measure and run it on the unchanged code,
then again after the change: a JVM or Robolectric Compose test that counts compositions of the
composables under test (never Layout Inspector). Both numbers go under a `Performance` line in the
notes, base → change, emulator ones marked indicative, with the level (`Performance level 1: …`).

Only at an effective level 2, and only when the plan names one: a Macrobenchmark scenario. Run its
Gradle task on the serial that `CLI emulator --target TARGET --wait-free` leases to this run, with the
plan's iterations and, on an emulator,
`-Pandroid.testInstrumentationRunnerArguments.androidx.benchmark.suppressErrors=EMULATOR`. That task is the
one `connected*AndroidTest` you may run. A flag the measured build needs on comes from the app's
debug-only override made available to the benchmark build type, never hardcoded in production code.

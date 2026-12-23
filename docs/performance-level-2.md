# Performance level 2: benchmark builds (not in use yet)

The CLI caps every run at level 1 (`PREFLIGHT_CAP` in `perf_level.py`), because level 2 needs a preflight
that does not exist yet: a login that works in the benchmark build and a device that meets the benchmark
module's minSdk. No agent reads this file. When the preflight exists, raise the cap and move this text
back to `skills/android-workflow/performance.md`, the last line to `agents/aw-implementer.md`.

## The level

- **2**: an explicit performance ticket that asks for frame, startup or benchmark numbers, or names
  Macrobenchmark: a benchmark build too. Until the kit has its preflight, the CLI caps the level at 1
  and says so in `perf.reason` ("no preflight yet"): plan and build nothing of level 2 then.

## Planner

Only at an effective level 2 (`perf.level` is 2, never while `perf.reason` says "no preflight yet"):
- **Benchmark:** when the project has a Macrobenchmark module the plan adds a scenario for the
  interaction run with
  `-Pandroid.testInstrumentationRunnerArguments.androidx.benchmark.suppressErrors=EMULATOR`, 5+ iterations,
  base then change on the same machine, compared only relatively and labeled indicative in the PR.
- **Flags:** a remote flag the measured build needs on comes from the app's debug-only override (grep
  the debug source set, debug menu or launch extras for it); plan to make it available to the benchmark
  build type (source set or fallback), never hardcode it in production code. None exists → ask.

## Implementer

Only at an effective level 2, and only when the plan names one: a Macrobenchmark scenario. Run its
Gradle task on the serial that `CLI emulator --target TARGET --wait-free` leases to this run, with the
plan's iterations and, on an emulator,
`-Pandroid.testInstrumentationRunnerArguments.androidx.benchmark.suppressErrors=EMULATOR`. That task is the
one `connected*AndroidTest` you may run. A flag the measured build needs on comes from the app's
debug-only override made available to the benchmark build type, never hardcoded in production code.

`connected*AndroidTest` is otherwise forbidden to the Implementer (its *Never* section); the plan's
Macrobenchmark task at performance level 2 is the exception.

---
name: android-cli
description: "The official Android CLI (`android`: docs, screen capture, layout, emulator) when it is on PATH. Use for current Jetpack docs or a layout dump. Never installs Google skills into a repo."
---

# Android CLI — universal

How agents use the official `android` binary when it is installed. This is **not** a substitute for Gradle, Maestro, or this kit's workflow commands.

Load when you need official docs, a device screenshot/layout dump, emulator control, or to **discover** Google's task skills. Setup (`aw-setup`) must **never** install CLI skills into the repo.

Sources: [Android CLI](https://developer.android.com/tools/agents/android-cli), [Android skills](https://developer.android.com/tools/agents/android-skills), catalog [android/skills](https://github.com/android/skills).

---

## Presence

```bash
CLI android-cli          # installed, version, and each command with its subcommands (cached per binary)
```

`installed: false`: continue with `./gradlew`, `adb`, Maestro. Do **not** fail the run. Do **not** install the CLI unless the human asked.
A command or subcommand missing from `commands` does not exist in this version: do not call it.

Flags come from the [command reference](https://developer.android.com/tools/agents/android-cli/commands/llms.txt), not from memory. On 1.1 `android <cmd> <sub> -h` prints the top-level help instead of the subcommand's; `android <cmd> --help` works.

## Prefer the CLI for

| Need | Command (from official docs) |
|---|---|
| Search / fetch Android Knowledge Base | `android docs search '…'` then `android docs fetch kb://…` |
| Screenshot | `android screen capture --output=<file>` |
| UI tree | `android layout --pretty [--flat] [--full] [--output=…]` (`--full` adds hidden and non-interactive nodes) |
| Emulator | `android emulator list` / `start` / `stop` |
| List official skills | `android skills list` |

Measured against the workflow's own tools:

- `android preview render`: adopted. `CLI render` draws a `preview: <FQN>` state with it (it **compiles the module with Gradle**; no device or IDE). Call it yourself only through `CLI render`.
- `android profiler systemtrace start|stop`: not used by the workflow. It needs API 31+, writes 3-27 MB Perfetto traces that need trace_processor to read, and per-composable slices need `runtime-tracing` in the app, which the workflow never adds; `CLI perf` keeps `atrace` and gfxinfo. To investigate a regression by hand on API 31+, a trace opens in ui.perfetto.dev.
- `android profiler leakcanary`: only when the app already ships `com.android.tools.studio.leakcanary` in the variant you install; it refuses an app without it. Never add the library for a run.
- `android install --use-delta-install`: slower than `adb install -r` on an emulator (about 1-2.5 s against 0.2-0.8 s, small and 120 MB APKs); keep the profile's install task.
- `android layout --flat --full`: answers in about 2 s with Compose test tags as `resource-id`, also when the Maestro driver does not start; use it to read the screen tree.
- `android analyze`: about R8 and dex size, which a debug build does not show; not used per ticket.

Use Knowledge Base fetch when the ticket depends on a **current** Jetpack API (Navigation 3, AGP 9, insets). Do not paste stale API from training data.

## Official skills vs this kit

Google's skills are **task playbooks** (migrate to Nav3, AGP 9, XML→Compose, R8 analyzer, CameraX, Play Billing, Wear, TV, XR). They are not defaults for every ticket.

- This kit's Android skills live in `~/.ai/skills/android/` (`compose-android`, `compose-performance`, `edge-to-edge`, `android-navigation`, `android-screenshots`, `android-performance`, `ktlint-fixer`) plus `device-driving`. `CLI skills` picks them per ticket into `RUN/skills.json`. Testing conventions come from the repo's own skill, not from this kit.
- Setup records Gradle **facts**. It does not copy the kit's skills into the repo and does not run `android skills add`.
- `android skills add --skill=…` only when the **ticket** is that migration **and** the human wants Google's playbook. Never `--all` as a side effect of a feature run.

## Do not

- `android create` inside an existing app repo.
- Use `android run`, `android build` or `android install <reference>` instead of the profile's Gradle tasks: the gate and the Device build with the variant and flags the profile recorded.
- Replace Maestro UI driving with `android screen resolve` coordinate taps. Coordinates are last resort (`device-driving` fallback).

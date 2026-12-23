---
name: android-screenshots
description: "Universal Android screenshots and Compose previews. Use for @Preview of a changed screen, or when the Device stage needs a still. Never adds a screenshot library."
---

# Screenshots and previews — universal

How to **prove a UI change** with a picture. Capture tooling is not a new test framework.

Load when the diff is user-visible, when writing `@Preview`, or when the Device stage needs a still.

Sources: [Compose tooling / Preview](https://developer.android.com/develop/ui/compose/tooling/previews), [Compose preview screenshot testing](https://developer.android.com/studio/preview/compose-screenshot-testing). Device capture: Android CLI `android screen capture` when `android` is on PATH ([Android CLI](https://developer.android.com/tools/agents/android-cli)); otherwise Maestro via `device-driving`.

---

## Static UI (no motion)

1. New or changed screens: a `@Preview` (or this repo's preview annotation) with representative state. No network, no real DB, no activity lookup.
2. If the profile **Preview screenshots** / **Screenshot** row names a task (`compose preview screenshot`, Roborazzi, Paparazzi, …): run **that** task. Do not add another screenshot library.
3. If the row is empty / `none`: Preview is enough for the still. The Device stage may grab a frame. Do not introduce Compose screenshot testing, Roborazzi, or Paparazzi "while here".

## JVM renders (android-workflow `CLI render`)

When `.ai/android-workflow.json` → `render.modules` has a passing probe, a still of a composable comes
from `CLI render run` (Robolectric native graphics, no emulator, nothing written to the repository),
not from a hand-written test. Render the stateless composable with sample data; one state per AC state.

## Motion / interaction

What happens within one screen (a tap expands a card, typing enables Save, a swipe reveals Delete) is
the `interaction` proof: `CLI render` runs the steps through the Compose test rule on the JVM and keeps
a frame per step, when the module's render probe passed. Navigation, permissions, rotation, the network
and the IME stay on the Device stage + `device-driving` (Maestro). A Preview is proof of neither.

## Device stills (when a device is connected)

Preference order:

1. A Maestro flow's `takeScreenshot` step (`device-driving`).
2. `CLI evidence capture` only for a state no flow captures, said under Anomalies in the report.
3. `adb exec-out screencap -p` only under the device-driving fallback rule.

Inspect hierarchy with `android layout` (JSON) when the CLI is present, instead of dumping the entire `uiautomator` XML.

Write files under `RUN/media/` through `CLI evidence ingest`. Do not commit device PNGs to `src/` unless the repo already stores goldens there.

## Goldens and scaffolding

- Update goldens only when the profile has a screenshot pipeline **and** the ticket's visual change is intentional.
- Delete `src/screenshotTest/**` (or equivalent) scaffolding added only to grab a bitmap before the Device stage returns.

## Do not

- Assert `assertExists` on a zero-size node and call it visual proof — assert real geometry.
- Check in annotated / debug overlays (`android screen capture --annotate`) as product evidence.

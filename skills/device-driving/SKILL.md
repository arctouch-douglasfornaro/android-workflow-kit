---
name: device-driving
description: >-
  Maestro-first playbook for driving a connected Android device or emulator: install and run
  flows to navigate, interact, assert and capture screenshots/video; adb for logcat and as a
  fallback. Used by the android-workflow Device agent (aw-device).
---

# Device driving: Maestro first

Maestro drives the device: reaching a screen, tapping, typing, asserting and capturing all happen in a
Maestro flow, with selectors by text or id and never coordinates. `adb` does the rest: picking the
device, reading state and the UI tree (§1, §2), and `logcat` (§4), which Maestro cannot read. Driving the
UI with adb (`input tap`, `screencap`, `screenrecord`, `am start`) is the fallback in
[`adb-fallback.md`](./adb-fallback.md), used only under the rule in §3.

In an android-workflow run, the Device agent's *Flow contract* (`skills/android-workflow/agents/aw-device.md`)
says how flows are named, saved and replayed; this file is the driving underneath it.

`adb` is on PATH or at `$ANDROID_HOME/platform-tools/adb` (without the variable, the SDK is usually at
`~/Library/Android/sdk` on macOS and `~/Android/Sdk` on Linux), Maestro at `~/.maestro/bin/maestro`. When
`android` (Android CLI) is on PATH it can take stills and layout dumps (`android-cli`,
`android-screenshots`); it does not replace Maestro as the driver.

## 1. The device

**In an android-workflow run the serial is given:** `CLI next` leases one device to the run and passes
its `serial`. Use that one and never another (another run may be installing on it), and install only
through `CLI device install` / `CLI device replay`, never `gradlew install…`.

Otherwise resolve a serial once and pass it on every call:
`SERIAL=$(adb devices | awk '/device$/{print $1}' | head -1)`, then `adb -s "$SERIAL" …`. With a phone and
an emulator attached, a bare `adb` fails with `more than one device/emulator`, and behind `2>/dev/null`
that looks like an empty screen. No device: follow your agent's rule (`aw-device`: `BLOCKED`).

```bash
adb -s "$SERIAL" shell dumpsys activity activities | grep -iE "topResumedActivity|mResumedActivity"  # current screen
adb -s "$SERIAL" shell dumpsys package <pkg> | grep -iE "versionName|lastUpdateTime"                  # which build
```
After an install, confirm `lastUpdateTime` is now: a build piped into `tail` hides its exit code.

## 2. Inspect the UI (when a selector does not match)

The dump is one line of XML, so `grep`, `head` and `tail` return the whole tree (tens of thousands of
tokens). Split it into one node per line first, then keep only the node you need:

```bash
adb -s "$SERIAL" exec-out uiautomator dump /dev/tty 2>/dev/null \
  | tr '<' '\n' \
  | grep -iE '<text or id you expect>' \
  | grep -oE '(text|resource-id|content-desc)="[^"]*"|bounds="[^"]*"'
```
An empty dump means the wrong device (§1) or a screen that is off or locked
(`adb -s "$SERIAL" shell input keyevent KEYCODE_WAKEUP`), never "nothing on screen".

**Compose test tags are ids only when the app sets `testTagsAsResourceId = true`** in a semantics block
(grep for it). Without it, select by the visible text or content description and say so in the flow's
comment.

## 3. Maestro

**Install once per run when missing**, at the version the kit pins (a version change is a kit commit,
never an agent's choice):
```bash
command -v maestro || ls ~/.maestro/bin/maestro 2>/dev/null
export MAESTRO_VERSION=2.8.0
curl -Ls "https://get.maestro.mobile.dev" | bash      # installs to ~/.maestro/bin
~/.maestro/bin/maestro --version
```
**Fallback rule.** A connected device with Maestro "not tried" is never a reason to use adb. Only when
Maestro truly cannot run (the install fails: no network, sandbox, permissions) write the line
`Maestro: unavailable — <the specific failure>` in `device-report.md` (the CLI accepts no other wording,
and the PR discloses it), then drive with [`adb-fallback.md`](./adb-fallback.md). `logcat` on adb (§4)
is not a fallback.

**Run, always naming the device** (Maestro ignores `ANDROID_SERIAL`; with a phone attached it was seen
driving the phone). Read the first output line, `Running on …`, before trusting a result:
```bash
~/.maestro/bin/maestro --device "$SERIAL" test <flow>.yaml
~/.maestro/bin/maestro --device "$SERIAL" test -e NOTE_ID=1 <flow>.yaml                    # ${NOTE_ID} in the flow
~/.maestro/bin/maestro --device "$SERIAL" test --format junit --output result.xml <flow>.yaml
```

**Flow vocabulary:**
```yaml
appId: <debug-package>          # from the project profile
---
- launchApp
- tapOn: "Archive"              # by text / id / index, never coordinates
- assertVisible: "First note"   # waits implicitly; fails the flow when absent
- takeScreenshot: archive_start
- startRecording: archive_flow  # always paired with stopRecording
- stopRecording
- runFlow: common/login.yaml    # reusable subflows
```
Wait on a visible string, never a timer: Maestro waits by itself.

**Where the files land** (verified on 2.8.0): never next to the flow. One run writes everything under
`~/.maestro/tests/<timestamp>/<flow>/` (`takeScreenshot/<name>.png`, `startRecording/<name>.mp4`,
`logs/`, `commands.json`), or under `--test-output-dir <dir>` when given. **Never add
`--flatten-debug-output`:** with `--test-output-dir` it writes no artifacts anywhere while every step
prints `COMPLETED`. In a workflow run, bring captures into `RUN/media/{before,after}/` with
`CLI evidence ingest`.

**Caveats:**
- `openLink` with the app's own scheme (`<app-scheme>://…`) opens the app; `openLink: "https://…"` may
  open the browser (App Links are not verified on a debug build): use `launchApp` and taps, or the adb
  deep link with the package forced (`adb-fallback.md` §1).
- After `openLink` never `launchApp`: it restarts the app to home.
- Start each flow from a known state: undo the progress it leaves. `clearState` wipes the login and the
  test data: outside the login subflow, only where your agent's rules allow (`aw-device`: never).
- `assertVisible` and `scrollUntilVisible` on an id do not prove an element is on screen: they match a
  node laid out mostly below the window, or behind a system bar, with bounds clipped to the window. For
  an AC about an element being visible, reachable or on screen, also prove it is whole and inside the
  window: its dump bounds (§2) against the window and the element's real size, or a capture that shows
  it whole. A tap proves nothing here: Maestro taps the center of the clipped bounds, inside the sliver
  that shows. On the base build of an "element unreachable" bug, that proof is expected to fail.
- A failing `assertVisible` aborts the flow before a later `stopRecording`, so Maestro's clip is lost:
  assert what may fail after `stopRecording`.
- `startRecording` uses the device's encoder, which many emulator images lack (`Encoder failed
  (err=-38)`, `UNASSIGNED_LAYER_STACK`). A workflow replay on an emulator records through the emulator
  console and cuts each clip between those steps, so keep them. Outside a replay or on a phone:
  `CLI evidence capture --kind video --seconds N` (emulator) or `adb-fallback.md` §3; a still only as
  the last resort, said under Anomalies.

## 4. Logs

`logcat` always runs on adb. Never clear it (`adb logcat -c`): a workflow replay reads logcat while its
flows run, and another run may share the device. Read from a time mark, filtered and capped:
```bash
since=$(adb -s "$SERIAL" shell date '+%m-%d %H:%M:%S.000')     # before the action
# … the action …
adb -s "$SERIAL" logcat -d -T "$since" | grep -iE "exception|fatal|<feature-keyword>" | tail -60
adb -s "$SERIAL" logcat -d -T "$since" --pid $(adb -s "$SERIAL" shell pidof -s <pkg>) | tail -80
```
Keep only the lines a check needs: the full log carries user ids and tokens.

What the app leaves in the system (a notification posted, an alarm or a WorkManager job scheduled, a
row in its database) is read with `CLI device probe --target TARGET --serial "$SERIAL" --check <check>`
(`notification:<text>`, `alarm[:<text>]`, `job[:<text>]`, `db:<file>:<select …>`; `--run-jobs` forces
the app's jobs to run now, `--wait N` polls). It answers pass or fail with one line per check, so no
full `dumpsys` or database copy enters the conversation; in a flow it is `# aw-probe: <check>`.

## 5. Project specifics

Package, entry activity, deep-link scheme, a developer console and test data are project data: read
them from the project profile, or from the manifest (`LAUNCHER` and `VIEW` filters) and the Gradle
`applicationId`. Ask for test data; never invent credentials. A `.debug` build is a separate install
with its own login and state.

**Logging in (android-workflow).** A flow names the account kind it needs (`# aw-account: <kind>`, from
`device.accounts`) and the CLI logs it in through the app's `.ai/flows/_login.yaml`, which types
`${MAESTRO_AW_USER}` / `${MAESTRO_AW_PASSWORD}` from the environment. By hand:
`CLI device login --account <kind>`. Credentials never appear in a flow or a command line.

## 6. Cheap checks

Everything you read lands in context. For "did I get where I expected", cheapest first:
`assertVisible` in the flow → the filtered text dump (§2, reduced to `text="…"`) → `dumpsys` (only for a
hop between activities: it is blind to Compose destinations, sheets and dialogs) → a screenshot, kept
for evidence. Batch related adb calls into one Bash command. A flow written once and replayed by
`CLI device replay` costs no tokens; hand-driving costs a model round trip per tap. A clip, not two
stills, is the evidence of anything that happens over time.

## 7. Hard-to-reach conditions

Most AC past runs left "not verified" were reachable with one of these. Look the condition up here
before writing an AC off; a Not verified line says which rows you tried and what each hit (`tried:`).
Each row: Maestro first, adb when Maestro has no command for it. Undo every device setting you change
before the round ends (the emulator is shared with the next run).

| Condition | How |
|---|---|
| Background, then back to the same screen | `pressKey: Home`, then `launchApp: {appId: <pkg>, stopApp: false}` (brings the existing task back). When the return lands on another screen, the deep link opened the screen in another task: reach it by taps inside the app and keep them with `# aw-taps: return from background needs the app's own task` (the replay otherwise rewrites taps to the deep link). Or Recents: `adb shell input keyevent KEYCODE_APP_SWITCH`, then tap the app's card from a UI dump |
| Process death | `pressKey: Home`, `killApp` (on Android it kills the process the way the system does), then back as above |
| Rotation | `setOrientation: LANDSCAPE_LEFT`, later `setOrientation: PORTRAIT` |
| Dark/light theme change at runtime | `adb shell cmd uimode night yes` (`no` to undo); check `adb shell dumpsys uimode`. Locked (`mNightModeLocked=true`, or nothing changes): the system Settings toggle (`adb shell am start -a android.settings.DISPLAY_SETTINGS`, then the dark theme switch from a UI dump); still locked: a forced scenario that calls the app's night-mode setter at its seam (aw-device, the state ladder). How a screen *looks* in dark is a render's job, not this |
| Font scale at runtime | `adb shell settings put system font_scale 1.3`, undo with `1.0` |
| Phone (compact) width on a tablet, or another window size | `adb shell wm size 1080x2340` and `adb shell wm density 420`; undo with `wm size reset` and `wm density reset`. A wide layout on a phone: the tablet device (`CLI emulator --for tablet`) |
| Split screen | Recents (`KEYCODE_APP_SWITCH`), the app's icon menu → split screen, from a UI dump. When the launcher offers none, a `wm size` change is the window-size proxy: say so in Scenarios |
| Offline, connection lost or back mid-flow | `setAirplaneMode: enabled` / `disabled` (or `toggleAirplaneMode`); adb: `adb shell svc wifi disable` and `svc data disable` (`enable` to undo) |
| A server error or a rare server answer | A forced scenario at the repository or API seam (aw-device, the state ladder) |
| Event payload fields beyond the event name | The profile's `## Device recipes` line for event payloads. None: find in code where the event logger prints or sends the payload (a debug-only log of the full event, a log tag it checks with `Log.isLoggable` → `adb shell setprop log.tag.<TAG> VERBOSE`, the app's debug network log of the request the event sends), use it, and add the line to the profile for the next run |
| An off-screen section | `scrollUntilVisible`; when Maestro's swipe fails with a driver error, one `adb shell input swipe` (adb-fallback.md) |
| Recomposition or frame numbers | Not a device step: the CLI traces base and change (`CLI perf report`); with no base build, say that |

A condition that none of these and no step of the state ladder reaches is the one that stays Not
verified: `ACn: <what stays unseen>; tried: <row: what it hit>; …`.

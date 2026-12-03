# adb fallback: driving the UI by hand

Use this file only in the two cases [`SKILL.md`](./SKILL.md) §3 allows:

1. Maestro truly cannot run here (the install fails: no network, sandbox, permissions). Write the line
   `Maestro: unavailable — <the failure>` in the report (the CLI accepts no other wording), then drive
   with what follows.
2. A capability with no working Maestro equivalent right now, in practice a video on a phone or outside
   a replay (§3 below).

Detecting the device, inspecting the UI tree and `logcat` stay in `SKILL.md` (§1, §2, §4). Pass
`adb -s "$SERIAL"` on every command below.

## 1. Launch

```bash
adb shell am start -n <debug-package>/<entry-activity>                  # both from the project profile
adb shell am start -W -a android.intent.action.VIEW -d "<deep-link>" <pkg>   # package forced: not the browser
```
A debug build may ship extra launchers (LeakCanary and others), so a generic LAUNCHER intent can open
the wrong one: start the entry activity by name. `am start -n` on a non-exported activity fails with a
`SecurityException`; use the deep link with the package forced, which goes through the exported router.
A screen with no route at all: launch the app and navigate in it, and record the gap.

## 2. Input and screenshots

Tap the center of a node's `bounds="[x1,y1][x2,y2]"` from the filtered dump (`SKILL.md` §2), matched by
`resource-id`, `text` or `content-desc`; reuse bounds you already found until the screen changes.
```bash
adb shell input tap <x> <y>
adb shell input text "hello%sworld"                 # %s = space
adb shell input swipe <x1> <y1> <x2> <y2> <ms>
adb shell input keyevent KEYCODE_BACK               # also KEYCODE_ENTER, KEYCODE_TAB
adb exec-out screencap -p > shot.png
```
Confirm each step with the filtered dump, never a fixed `sleep`. Tap from dump bounds (real pixels),
never from a scaled screenshot.

## 3. Video

`screenrecord` blocks: start it in the background on the starting screen, drive, then stop it so the
file finalizes.
```bash
adb shell screenrecord --time-limit 50 --bit-rate 8000000 /sdcard/demo.mp4 &   # 180 s at most
# … drive the flow …
adb shell pkill -INT screenrecord
sleep 2                                  # the file finalizes after the stop (not a UI wait)
adb pull /sdcard/demo.mp4 demo.mp4 && ls -la demo.mp4
```

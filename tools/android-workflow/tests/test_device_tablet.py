"""An AC only a tablet screen shows: the Planner's `--device-kind tablet` (or the Device's `CLI emulator
--wait-free --for tablet`) makes the run's device steps take a tablet AVD: one starts when the pool may
grow, an idle phone of a full pool makes room for it, and with no tablet AVD `next` asks before one is
created."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import decide, emulator, locks
from android_workflow.paths import run_dir
from test_live_team_emulator import FakeSdk, emulator_args, start

PHONE = "hw.lcd.width=1080\nhw.lcd.height=2400\nhw.lcd.density=420\ntag.id=google_apis\ntarget=android-34\n"
TABLET = "hw.lcd.width=2560\nhw.lcd.height=1600\nhw.lcd.density=320\ntag.id=google_apis\ntarget=android-34\n"


def avds(home: Path, configs: dict[str, str]) -> None:
    root = home / ".android" / "avd"
    root.mkdir(parents=True, exist_ok=True)
    for name, config in configs.items():
        (root / f"{name}.avd").mkdir()
        (root / f"{name}.avd" / "config.ini").write_text(config, encoding="utf-8")
        (root / f"{name}.ini").write_text(f"path={root / (name + '.avd')}\n", encoding="utf-8")


class KindTests(unittest.TestCase):
    def test_tablet_fits_only_a_tablet_avd(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"ANDROID_AVD_HOME": folder}):
            root = Path(folder)
            for name, config in {"Phone": PHONE, "Tab": TABLET}.items():
                (root / f"{name}.avd").mkdir()
                (root / f"{name}.avd" / "config.ini").write_text(config, encoding="utf-8")
            self.assertEqual(emulator.fitting_avds(["Phone", "Tab"], [], {"kind": "tablet"}), ["Tab"])
            self.assertEqual(emulator._fits({"kind": "phone"}, {"kind": "tablet"}), "a phone screen, not a tablet")
            self.assertIsNone(emulator._fits({"kind": "tablet"}, {"kind": "tablet"}))

    def test_the_tablet_avd_to_create_is_a_tablet_without_gpu_flags(self) -> None:
        offer = emulator.avd_to_create({"kind": "tablet"}, ["Phone"])
        self.assertEqual((offer["name"], offer["kind"], offer["config"]), ("Tablet_API_34", "tablet", {}))
        self.assertIn("-d pixel_tablet", offer["commands"][1])
        self.assertIn("a tablet screen (smallest width >= 600 dp)", offer["why"])
        self.assertEqual(len(offer["commands"]), 2)

    def test_the_screen_kind_of_a_device_comes_from_wm(self) -> None:
        def run(command: list[str], timeout: float = 0):
            out = "Physical size: 1600x2560\n" if command[-1] == "size" else "Physical density: 320\n"
            return mock.Mock(returncode=0, stdout=out)
        with mock.patch.object(emulator, "_run", side_effect=run):
            self.assertEqual(emulator.screen_kind("adb", "emulator-5554"), "tablet")

    def test_the_planner_kind_joins_the_run_need(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "ticket-spec.json").write_text(json.dumps({"device_kind": "tablet"}), encoding="utf-8")
            self.assertEqual(emulator.run_need(run), {"kind": "tablet"})
            (run / emulator.NEED_FILE).write_text(json.dumps({"perf": True}), encoding="utf-8")
            self.assertEqual(emulator.run_need(run), {"perf": True, "kind": "tablet"})
            (run / "ticket-spec.json").write_text(json.dumps({}), encoding="utf-8")
            (run / "review-spec.json").write_text(json.dumps({"device_kind": "tablet"}), encoding="utf-8")
            self.assertEqual(emulator.run_need(run), {"perf": True, "kind": "tablet"})


class ClaimTabletTests(unittest.TestCase):
    def launched(self, state_dir: Path, avd: str) -> bool:
        deadline = time.time() + 10
        while time.time() < deadline:
            for path in state_dir.glob("launch-*.json"):
                if json.loads(path.read_text(encoding="utf-8"))[:2] == ["-avd", avd]:
                    return True
            time.sleep(0.05)
        return False

    def app(self, base: Path, ticket: str) -> Path:
        app = base / f"app-{ticket}"
        app.mkdir()
        (app / "settings.gradle.kts").write_text("", encoding="utf-8")
        start(app, ticket)
        return app

    def test_a_tablet_need_starts_the_tablet_avd_next_to_a_free_phone(self) -> None:
        with FakeSdk(avds="Phone,Tab") as (target, state_dir), \
                mock.patch.object(emulator, "_memory_gb", return_value=24):
            avds(Path(os.environ["HOME"]), {"Phone": PHONE, "Tab": TABLET})
            other, tablet_run = self.app(target.parent, "A-1"), self.app(target.parent, "T-1")
            emulator.claim(other)
            self.assertTrue(self.launched(state_dir, "Phone"))
            (state_dir / "booted").touch()
            locks.release(run_dir(other))  # the phone is free: it does not fit, the tablet starts
            result, _ = emulator.dispatch_emulator(tablet_run, emulator_args(wait_free=True, timeout=0.5, need="tablet"))
            started = self.launched(state_dir, "Tab")
            saved = json.loads((run_dir(tablet_run) / emulator.NEED_FILE).read_text())
            emulator.stop(other, grace=5)
            emulator.stop(tablet_run, grace=5)
        self.assertTrue(started)
        self.assertEqual(saved, {"kind": "tablet"})
        self.assertNotEqual(result.get("serial"), "emulator-5554")

    def test_a_full_pool_closes_an_idle_phone_for_the_tablet(self) -> None:
        with FakeSdk(avds="Phone,Tab") as (target, state_dir), \
                mock.patch.object(emulator, "_memory_gb", return_value=12), \
                mock.patch.object(emulator, "_overrides", return_value={"max_emulators": 1}):
            avds(Path(os.environ["HOME"]), {"Phone": PHONE, "Tab": TABLET})
            other, tablet_run = self.app(target.parent, "A-1"), self.app(target.parent, "T-1")
            emulator.claim(other)
            self.assertTrue(self.launched(state_dir, "Phone"))
            (state_dir / "booted").touch()
            locks.release(run_dir(other))
            got = emulator.claim(tablet_run, need={"kind": "tablet"})
            pool = [item["avd"] for item in emulator._read_pool()]
            emulator.stop(tablet_run, grace=5)
        self.assertEqual((got["status"], got.get("avd")), ("booting", "Tab"))
        # The phone left the pool. (The fake SDK's kill marker for its port may also stop the tablet that
        # reuses that port, so the pool is checked for the phone only.)
        self.assertNotIn("Phone", pool)

    def test_a_tablet_held_by_another_run_is_waited_for(self) -> None:
        with FakeSdk(avds="Tab,Phone") as (target, state_dir), \
                mock.patch.object(emulator, "_memory_gb", return_value=12), \
                mock.patch.object(emulator, "_overrides", return_value={"max_emulators": 2}):
            avds(Path(os.environ["HOME"]), {"Phone": PHONE, "Tab": TABLET})
            holder, phone_run, tablet_run = (self.app(target.parent, name) for name in ("A-1", "B-1", "T-1"))
            emulator.claim(holder, need={"kind": "tablet"})
            self.assertTrue(self.launched(state_dir, "Tab"))
            emulator.claim(phone_run)
            self.assertTrue(self.launched(state_dir, "Phone"))
            (state_dir / "booted").touch()
            got = emulator.claim(tablet_run, need={"kind": "tablet"})
            emulator.stop(holder, grace=5)
            emulator.stop(phone_run, grace=5)
        self.assertEqual(got["status"], "busy")
        self.assertIn("a tablet screen", got["reason"])

    def test_no_tablet_avd_asks_before_creating_one(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / "app"
            app.mkdir()
            start(app, "T-2")
            offer = emulator.avd_to_create({"kind": "tablet"}, ["Phone"])
            current = {"status": "ready", "serial": "emulator-5554",
                       "fit": {"misfit": "a phone screen, not a tablet", "reason": "x", "create_avd": offer}}
            answer = decide._avd_offer(app, run_dir(app), current, True)
        self.assertEqual((answer["next"], answer["default"]), ("ask_user", "no"))
        self.assertIn("tablet AVD Tablet_API_34", answer["question"])
        self.assertIn("check the rest on the phone", answer["options"]["no"])


if __name__ == "__main__":
    unittest.main()

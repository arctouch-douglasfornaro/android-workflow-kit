"""The device a performance measurement needs: an AVD that renders on the GPU with the API asked for,
and, when the machine has none, the AVD to create, created only after the developer's yes."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import decide, emulator, locks
from android_workflow.paths import run_dir
from test_live_team_emulator import FakeSdk, emulator_args, start

DATA = Path(__file__).resolve().parent / "data" / "renderer"


def avd_home(home: Path, avds: dict[str, str]) -> None:
    """AVDs under the fake HOME, each from a config.ini fixture (real ones of this machine, filtered)."""
    root = home / ".android" / "avd"
    root.mkdir(parents=True, exist_ok=True)
    for name, fixture in avds.items():
        (root / f"{name}.avd").mkdir()
        shutil.copy(DATA / fixture, root / f"{name}.avd" / "config.ini")
        (root / f"{name}.ini").write_text(f"path={root / (name + '.avd')}\n", encoding="utf-8")


def fake_fit(renderer: str, api: int):
    def fit(_adb: str, serial: str, need: dict) -> dict:
        found = {"renderer": renderer, "api": api}
        return {"serial": serial, **found, "why": "test", "misfit": emulator._fits(found, need)}
    return fit


class AvdChoiceTests(unittest.TestCase):
    def test_api_and_renderer_come_from_config_ini(self) -> None:
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {"ANDROID_AVD_HOME": folder}):
            root = Path(folder)
            for name, fixture in {"Old": "config-gpu-auto-api29.ini", "New": "config-gpu-auto-api37.ini",
                                  "Soft": "config-synthetic-software-api29.ini"}.items():
                (root / f"{name}.avd").mkdir()
                shutil.copy(DATA / fixture, root / f"{name}.avd" / "config.ini")
            self.assertEqual({name: emulator.avd_api(name) for name in ("Old", "New", "Soft")},
                             {"Old": 29, "New": 37, "Soft": 29})
            self.assertEqual(emulator.avd_renderer("Soft"), "software")
            self.assertEqual(emulator.avd_renderer("New"), "unknown")  # auto: the host decides at boot
            self.assertEqual(emulator.fitting_avds(["Soft", "Old", "New"], [], {"perf": True}), ["Old", "New"])
            self.assertEqual(emulator.fitting_avds(["Soft", "Old", "New"], [], {"perf": True, "min_api": 34}), ["New"])
            self.assertEqual(emulator.fitting_avds(["Soft", "Old"], [], {"perf": True, "min_api": 34}), [])

    def test_the_avd_to_create_is_only_described(self) -> None:
        with mock.patch("subprocess.run") as run, mock.patch("subprocess.Popen") as popen:
            offer = emulator.avd_to_create({"perf": True, "min_api": 34}, ["Old"])
        run.assert_not_called()
        popen.assert_not_called()
        self.assertIn("system-images;android-34;google_apis;", offer["system_image"])
        self.assertEqual(offer["config"], {"hw.gpu.enabled": "yes", "hw.gpu.mode": "host"})
        self.assertTrue(offer["commands"][0].startswith("sdkmanager"))
        self.assertIn("avdmanager create avd", offer["commands"][1])
        self.assertIn("API >= 34", offer["why"])


class ClaimForPerfTests(unittest.TestCase):
    def launched(self, state_dir: Path, port: int) -> list[str]:
        path = state_dir / f"launch-{port}.json"
        deadline = time.time() + 10
        while time.time() < deadline and not path.exists():
            time.sleep(0.05)
        return json.loads(path.read_text(encoding="utf-8"))

    def app(self, base: Path, ticket: str) -> Path:
        app = base / f"app-{ticket}"
        app.mkdir()
        (app / "settings.gradle.kts").write_text("", encoding="utf-8")
        start(app, ticket)
        return app

    def test_a_perf_need_starts_the_gpu_avd_with_the_api_not_the_first_one(self) -> None:
        with FakeSdk(avds="Soft_Phone,Old_Phone,New_Phone") as (target, state_dir), \
                mock.patch.object(emulator, "_memory_gb", return_value=24):
            avd_home(Path(os.environ["HOME"]), {"Soft_Phone": "config-synthetic-software-api29.ini",
                                                "Old_Phone": "config-gpu-auto-api29.ini",
                                                "New_Phone": "config-gpu-auto-api37.ini"})
            plain, perf_run = self.app(target.parent, "A-1"), self.app(target.parent, "P-1")
            emulator.claim(plain)  # no need: the first AVD, as before
            plain_args = self.launched(state_dir, 5554)
            result, code = emulator.dispatch_emulator(perf_run, emulator_args(wait_free=True, timeout=0.5,
                                                                              need="perf", min_api=34))
            perf_args = self.launched(state_dir, 5556)
            saved = json.loads((run_dir(perf_run) / emulator.NEED_FILE).read_text())
            emulator.stop(plain, grace=5)
            emulator.stop(perf_run, grace=5)
        self.assertEqual(plain_args[:2], ["-avd", "Soft_Phone"])
        self.assertEqual(perf_args[:2], ["-avd", "New_Phone"])
        self.assertEqual(saved, {"perf": True, "min_api": 34})
        self.assertNotEqual(code, 0)  # still booting when the short timeout ran out

    def test_no_avd_that_fits_takes_the_free_device_and_only_says_what_to_create(self) -> None:
        with FakeSdk(avds="Soft_Phone") as (target, state_dir), \
                mock.patch.object(emulator, "_memory_gb", return_value=12), \
                mock.patch.object(emulator, "device_fit", side_effect=fake_fit("software", 29)), \
                mock.patch.object(emulator, "_overrides", return_value={"max_emulators": 1}):
            avd_home(Path(os.environ["HOME"]), {"Soft_Phone": "config-synthetic-software-api29.ini"})
            other, perf_run = self.app(target.parent, "A-1"), self.app(target.parent, "P-1")
            emulator.claim(other)
            self.launched(state_dir, 5554)
            (state_dir / "booted").touch()
            locks.release(run_dir(other))  # the other run gives the emulator back
            got = emulator.claim(perf_run, need={"perf": True})
            started_more = (state_dir / "launch-5556.json").exists()
            fit_file = json.loads((run_dir(perf_run) / emulator.FIT_FILE).read_text())
            offer = decide._avd_offer(perf_run, run_dir(perf_run), got, True)
            emulator.dispatch_emulator(perf_run, emulator_args(new_avd="no"))
            after_no = decide._avd_offer(perf_run, run_dir(perf_run), got, True)
            avds_after = sorted(path.name for path in (Path(os.environ["HOME"]) / ".android" / "avd").iterdir())
            emulator.stop(perf_run, grace=5)
        self.assertEqual((got["status"], got["serial"]), ("ready", "emulator-5554"))
        self.assertEqual(got["fit"]["misfit"], "software rendering")
        self.assertIn("create_avd", got["fit"])
        self.assertFalse(started_more)
        self.assertIn("no AVD on this machine fits", fit_file["reason"])
        # `next` asks first, default no; a no is kept and never asked again; nothing was created
        self.assertEqual((offer["next"], offer["default"]), ("ask_user", "no"))
        self.assertIn("--new-avd no", offer["options"]["no"])
        self.assertIn("explicit yes", offer["options"]["yes"])
        self.assertIsNone(after_no)
        self.assertEqual(avds_after, ["Soft_Phone.avd", "Soft_Phone.ini"])

    def test_autonomous_questions_take_the_default_no_without_asking(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / "app"
            app.mkdir()
            start(app, "P-2")
            current = {"status": "ready", "serial": "emulator-5554",
                       "fit": {"misfit": "software rendering", "reason": "x", "create_avd": {"name": "Perf_API_34"}}}
            with mock.patch.object(decide.autonomy, "get", return_value="default"):
                self.assertIsNone(decide._avd_offer(app, run_dir(app), current, True))
            self.assertEqual(emulator.run_need(run_dir(app))["new_avd"], "declined")


if __name__ == "__main__":
    unittest.main()

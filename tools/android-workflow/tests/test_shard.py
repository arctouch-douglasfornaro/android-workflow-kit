from __future__ import annotations

import os

os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import emulator, locks, replay, shard
from test_parallel_runs import StateHome

RO = ["emulator", "-read-only"]
POOL = [
    {"avd": "Phone_api29", "serial": "emulator-5554", "command": RO},
    {"avd": "Phone_api29", "serial": "emulator-5556", "command": RO},
    {"avd": "Tablet_api34", "serial": "emulator-5558", "command": RO},
    {"avd": "Old_api30", "serial": "emulator-5560", "command": ["emulator"]},
]


def a_run(root: Path, name: str) -> Path:
    run = root / name
    run.mkdir(parents=True)
    (run / "run-state.json").write_text(json.dumps({"status": "in_progress", "updated_at": time.time()}), encoding="utf-8")
    return run


class ShardDeviceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = StateHome()
        self.state = self.home.__enter__()
        self.addCleanup(self.home.__exit__)
        self.env = mock.patch.dict(os.environ, {emulator.NO_DEVICE_CHECK_ENV: ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.target = Path(tempfile.mkdtemp(prefix="aw-shard-"))
        self.run = a_run(self.target, "mine")
        (self.state / emulator.POOL_NAME).write_text(json.dumps(POOL), encoding="utf-8")
        ready = [{"serial": item["serial"], "state": "device"} for item in POOL]
        for name, value in (("adb_path", lambda _target: "adb"), ("devices", lambda _adb: ready),
                            ("_booted", lambda _adb, _serial: True), ("_read_pool", lambda: list(POOL))):
            patcher = mock.patch.object(emulator, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_twin_is_a_free_emulator_of_the_same_avd_leased_to_this_process(self) -> None:
        twin = shard.take(self.target, "emulator-5554", self.run)
        self.assertEqual(twin, "emulator-5556")  # never the tablet: before and after keep one screen
        lease = locks.lease_of("emulator-5556")
        self.assertEqual((lease["run"], lease["mode"], lease["pids"]), (str(self.run), "command", [os.getpid()]))
        shard.give_back(self.run, "emulator-5556")
        self.assertIsNone(locks.lease_of("emulator-5556"))

    def test_another_runs_device_is_never_taken(self) -> None:
        other = a_run(self.target, "other")
        locks.acquire("emulator-5556", other)
        self.assertIsNone(shard.take(self.target, "emulator-5554", self.run))
        self.assertEqual(locks.lease_of("emulator-5556")["run"], str(other))

    def test_a_device_the_developer_opened_has_no_twin(self) -> None:
        self.assertIsNone(shard.take(self.target, "emulator-5599", self.run))

    def test_warm_starts_a_read_only_copy_only_when_none_is_up_and_the_pool_has_room(self) -> None:
        launched = []
        started = {"status": "booting", "serial": "emulator-5560"}
        with mock.patch.object(emulator, "_launch", lambda _t, _r, avd=None: launched.append(avd) or started), \
                mock.patch.object(emulator, "_max_emulators", lambda _t: 5):
            self.assertIsNone(shard.warm(self.target, "emulator-5554", self.run, 8, {}))  # 5556 is its twin
            self.assertEqual(shard.warm(self.target, "emulator-5558", self.run, 8, {}), started)
            self.assertEqual(launched, ["Tablet_api34"])
            self.assertIsNone(shard.warm(self.target, "emulator-5558", self.run, 5, {}))  # too short to split
            self.assertIsNone(shard.warm(self.target, "emulator-5558", self.run, 8, {"shard": False}))
            self.assertIsNone(shard.warm(self.target, "emulator-5560", self.run, 8, {}))  # writable: no copy
        with mock.patch.object(emulator, "_launch", lambda *_a, **_k: self.fail("no room")), \
                mock.patch.object(emulator, "_max_emulators", lambda _t: 4):
            self.assertIsNone(shard.warm(self.target, "emulator-5558", self.run, 8, {}))


class SplitTests(unittest.TestCase):
    def test_halves_balance_the_last_times_and_keep_name_order(self) -> None:
        flows = [Path(f"{name}.yaml") for name in "abcdef"]
        seconds = {"a.yaml": 100, "b.yaml": 10, "c.yaml": 10, "d.yaml": 40, "e.yaml": 30, "f.yaml": 30}
        first, second = shard.split(flows, seconds)
        totals = sorted(sum(seconds[flow.name] for flow in half) for half in (first, second))
        self.assertEqual(totals, [110, 110])
        self.assertEqual(sorted(flow.name for flow in first + second), [flow.name for flow in flows])
        self.assertEqual(first, sorted(first))

    def test_without_times_the_flows_split_evenly(self) -> None:
        first, second = shard.split([Path(f"{index}.yaml") for index in range(7)], {})
        self.assertEqual(sorted([len(first), len(second)]), [3, 4])

    def test_the_minimum_is_configurable_but_never_below_two(self) -> None:
        self.assertEqual(shard.min_flows({}), 6)
        self.assertEqual(shard.min_flows({"shard_min_flows": 4}), 4)
        self.assertEqual(shard.min_flows({"shard_min_flows": 1}), 2)


class ShardedBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.target = Path(tempfile.mkdtemp(prefix="aw-shard-run-"))
        self.out = self.target / "out"
        self.out.mkdir()
        self.flows = [self.target / f"flow-{index}.yaml" for index in range(6)]
        self.calls: list[tuple[str, list[str], str]] = []

    def batch(self, batch, _maestro, serial, *_args, work_name="", **_kwargs):
        self.calls.append((serial, [flow.name for flow in batch], work_name))
        return {flow.name: (0, f"{serial}.log", 1.0, None, False) for flow in batch}

    def sharded(self, twin, installed=(True, "ok"), count=6, built=None):
        built = {"apk": str(self.target / "app.apk")} if built is None else built
        given_back = []
        with mock.patch.object(replay, "_run_batch", self.batch), \
                mock.patch.object(shard, "take", lambda *_a: twin), \
                mock.patch.object(shard, "give_back", lambda _run, serial: given_back.append(serial)), \
                mock.patch.object(replay, "install_apk", lambda *_a: installed), \
                mock.patch.object(replay, "_adb", lambda _t: "adb"), \
                mock.patch.object(replay, "run_dir", lambda _t: self.target / "run"), \
                mock.patch("android_workflow.video.DeviceLook.__enter__", lambda self: self), \
                mock.patch("android_workflow.video.DeviceLook.__exit__", lambda *_a: None), \
                mock.patch("android_workflow.video.host_recording", lambda *_a: False), \
                mock.patch.dict(os.environ, {emulator.NO_DEVICE_CHECK_ENV: ""}):
            result = replay._run_sharded(self.flows[:count], "maestro", "emulator-5554", self.out, self.target, 60,
                                         "after", False, {}, None, built, {})
        return result, given_back

    def test_both_halves_run_at_once_and_the_twin_is_given_back(self) -> None:
        (decided, info), given_back = self.sharded("emulator-5556")
        self.assertEqual(sorted(decided), [flow.name for flow in self.flows])
        by_serial = {serial: names for serial, names, _ in self.calls}
        self.assertEqual(sorted(by_serial), ["emulator-5554", "emulator-5556"])
        self.assertEqual(len(by_serial["emulator-5556"]), 3)
        self.assertEqual(info["flows"], by_serial["emulator-5556"])
        self.assertIn("emulator-5556", dict((s, w) for s, _, w in self.calls)["emulator-5556"])  # its own folder
        self.assertEqual(given_back, ["emulator-5556"])

    def test_a_failed_install_leaves_the_twins_half_to_run_alone(self) -> None:
        (decided, info), given_back = self.sharded("emulator-5556", installed=(False, "INSTALL_FAILED"))
        self.assertEqual(len(decided), 3)
        self.assertEqual(info["install_failed"], "INSTALL_FAILED")
        self.assertEqual(given_back, ["emulator-5556"])

    def test_no_twin_short_batch_or_no_apk_runs_on_one_device(self) -> None:
        for twin, count, built in (("emulator-5556", 5, None), (None, 6, None), ("emulator-5556", 6, {})):
            with self.subTest(twin=twin, count=count, built=built):
                self.calls.clear()
                (decided, info), given_back = self.sharded(twin, count=count, built=built)
                self.assertIsNone(info)
                self.assertEqual([serial for serial, _, _ in self.calls], ["emulator-5554"])
                self.assertEqual(given_back, [])


if __name__ == "__main__":
    unittest.main()

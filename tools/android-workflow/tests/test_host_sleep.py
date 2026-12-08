from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from android_workflow import host_sleep, retro  # noqa: E402

LOG = """PM ASL data store: /var/log/powermanagement
2026-12-08 08:20:52 -0300 Notification        \tDisplay is turned on
2026-12-08 08:20:59 -0300 Sleep               \tEntering Sleep state due to 'Clamshell Sleep'
2026-12-08 08:21:01 -0300 Wake Requests       \t[*process=dasd request=SleepService]
2026-12-08 08:35:10 -0300 DarkWake            \tDarkWake from Deep Idle [CDNP]
2026-12-08 08:35:19 -0300 Sleep               \tEntering Sleep state due to 'Maintenance Sleep'
2026-12-08 08:57:52 -0300 Wake                \tWake from Deep Idle [CDNVA] : due to lid
2026-12-08 09:30:00 -0300 Sleep               \tEntering Sleep state due to 'Idle Sleep'
""".splitlines()


def at(clock: str) -> float:
    from datetime import datetime

    return datetime.strptime(f"2026-12-08 {clock} -0300", "%Y-%m-%d %H:%M:%S %z").timestamp()


class HostSleepTest(unittest.TestCase):
    def test_sleep_periods_end_at_any_wake_and_skip_wake_requests(self) -> None:
        self.assertEqual(host_sleep.sleeps(LOG), [(at("08:20:59"), at("08:35:10")), (at("08:35:19"), at("08:57:52"))])

    def test_only_the_part_inside_the_window_counts(self) -> None:
        periods = host_sleep.sleeps(LOG)
        self.assertEqual(host_sleep.overlap(periods, at("08:30:00"), at("08:40:00")), 310 + 281)
        self.assertEqual(host_sleep.overlap(periods, at("09:00:00"), at("09:20:00")), 0)

    def test_switched_off_by_env(self) -> None:
        with mock.patch.dict(os.environ, {"AW_HOST_SLEEP": "0"}):
            self.assertIsNone(host_sleep.slept_seconds(at("08:00:00"), at("09:00:00")))

    def test_the_record_and_its_signal_carry_the_sleep(self) -> None:
        self.assertIn("host.slept", retro.signals({"host_slept_seconds": 2151}))
        self.assertIn("host.slept", retro.signals({"replay": {"after": {"host_slept_seconds": 900}}}))
        self.assertNotIn("host.slept", retro.signals({"replay": {"after": {"status": "replayed"}}}))

    def test_the_replay_sees_the_wall_clock_run_past_its_own(self) -> None:
        from android_workflow.replay import host_slept

        self.assertEqual(host_slept(1000.0, 120.0, now=1000.0 + 120 + 2151), 2151)
        self.assertIsNone(host_slept(1000.0, 120.0, now=1000.0 + 125))


if __name__ == "__main__":
    unittest.main()

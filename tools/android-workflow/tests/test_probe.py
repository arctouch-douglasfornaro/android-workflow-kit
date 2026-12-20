from __future__ import annotations

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from android_workflow import probe

APP = "com.example.notes"

NOTIFICATIONS = """Current Notification Manager state:
  Notification List:
    NotificationRecord(0x0a1: pkg=com.other.app user=UserHandle{0} id=3 tag=null importance=3 key=0|com.other.app|3|null|10150: Notification(channel=c))
      android.title=String (Water the plants)
    NotificationRecord(0x0b2: pkg=com.example.notes user=UserHandle{0} id=7 tag=null importance=4 key=0|com.example.notes|7|null|10190: Notification(channel=reminders))
      uid=10190 userId=0
      android.title=String (Water the plants)
      android.text=String (Tap to open the note)
"""

ALARMS = """Pending alarm batches: 2
Batch{4f1 num=1 start=123 end=456 flgs=0x9}:
    RTC_WAKEUP #0: Alarm{7c2 type 0 origWhen 1797700000000 window 0 exactAllowReason=policy_permission com.example.notes}
      tag=*walarm*:com.example.notes.REMINDER
      type=RTC_WAKEUP origWhen=2026-12-20 09:00:00.000 window=0 repeatInterval=0 count=0 flags=0x9
    ELAPSED_WAKEUP #0: Alarm{8d3 type 2 origWhen 99 window 0 com.other.app}
      tag=*walarm*:com.other.app.SYNC
"""

JOBS = """Registered 3 jobs:
  JOB #u0a190/12: 5a3f com.example.notes/androidx.work.impl.background.systemjob.SystemJobService
    u0a190 tag=*job*/com.example.notes/androidx.work.impl.background.systemjob.SystemJobService
    Source: uid=u0a190 user=0 pkg=com.example.notes
    Required constraints: CONNECTIVITY
    extras: {EXTRA_WORK_SPEC_ID=sync-notes}
  JOB #u0a150/4: 9e1 com.other.app/com.other.app.Job
    Source: uid=u0a150 user=0 pkg=com.other.app
"""


class FakeAdb:
    def __init__(self, dumps: dict[str, str], db: Path | None = None) -> None:
        self.dumps, self.db, self.calls = dumps, db, []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(argv[3:])
        if argv[3] == "exec-out":
            name = argv[-1].split("/")[-1]
            path = self.db.parent / name if self.db else None
            data = path.read_bytes() if path and path.is_file() else b"run-as: no such file"
            return subprocess.CompletedProcess(argv, 0 if path and path.is_file() else 1, data, b"")
        if argv[4] == "dumpsys":
            return subprocess.CompletedProcess(argv, 0, self.dumps.get(argv[5], ""), "")
        return subprocess.CompletedProcess(argv, 0, "", "")


class ProbeTests(unittest.TestCase):
    def device(self, db: Path | None = None) -> tuple[probe.Device, FakeAdb]:
        adb = FakeAdb({"notification": NOTIFICATIONS, "alarm": ALARMS, "jobscheduler": JOBS}, db)
        return probe.Device("adb", "emulator-5580", APP, run=adb), adb

    def test_each_kind_passes_only_for_the_apps_own_record(self) -> None:
        device, _ = self.device()
        result = probe.probe(device, ["notification:Water the plants", "alarm:REMINDER", "job:sync-notes"])
        self.assertEqual(result["status"], "passed")
        self.assertIn("Water the plants", result["checks"][0]["detail"])
        failed = probe.probe(device, ["alarm:SYNC", "notification:Buy milk", "job:CHARGING"])
        debug = probe.Device("adb", "emulator-5580", "com.example", run=device.run)  # a prefix of the app id
        self.assertEqual(probe.probe(debug, ["alarm", "notification:Water the plants"])["status"], "failed")
        self.assertEqual([item["passed"] for item in failed["checks"]], [False, False, False])

    def test_run_jobs_forces_only_the_apps_jobs(self) -> None:
        device, adb = self.device()
        result = probe.probe(device, ["job"], run_jobs=True)
        self.assertEqual(result["jobs_run"], ["12"])
        self.assertIn(["shell", "cmd", "jobscheduler", "run", "-f", APP, "12"], adb.calls)
        self.assertFalse(any(call[-1] == "4" for call in adb.calls))

    def test_db_reads_the_pulled_database_and_its_wal(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "notes.db"
            with sqlite3.connect(path) as db:
                db.execute("create table note (id integer, title text)")
                db.execute("insert into note values (1, 'Water the plants')")
            device, _ = self.device(path)
            hit = probe.probe(device, ["db:notes.db:select title from note where id = 1"])
            miss = probe.probe(device, ["db:notes.db:select title from note where id = 2"])
            absent = probe.probe(device, ["db:other.db:select 1"])
        self.assertEqual(hit["status"], "passed")
        self.assertIn("Water the plants", hit["checks"][0]["detail"])
        self.assertEqual(miss["checks"][0]["detail"], "the query returned no row")
        self.assertIn("run-as", absent["checks"][0]["detail"])

    def test_wait_polls_until_the_check_passes(self) -> None:
        device, adb = self.device()
        adb.dumps["notification"] = ""
        ticks = iter(range(100))

        def later(_: float) -> None:
            adb.dumps["notification"] = NOTIFICATIONS

        result = probe.probe(device, ["notification:Water the plants"], wait=10, sleep=later, clock=lambda: next(ticks))
        self.assertEqual(result["status"], "passed")

    def test_a_bad_check_is_refused_before_touching_the_device(self) -> None:
        for text in ("screen:x", "notification:", "db:notes.db", "db:notes.db:delete from note", "db:../x.db:select 1"):
            with self.assertRaises(ValueError, msg=text):
                probe.parse(text)

    def test_save_appends_each_probe_to_the_phase_folder(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = probe.save(Path(temp) / "after", {"status": "passed"})
            probe.save(Path(temp) / "after", {"status": "failed"})
            import json

            kept = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([item["status"] for item in kept], ["passed", "failed"])


class ReplayProbeTests(unittest.TestCase):
    def flow(self, folder: Path, body: str) -> Path:
        path = folder / "reminder.yaml"
        path.write_text("appId: com.example.notes\n" + body + "---\n- launchApp\n", encoding="utf-8")
        return path

    def test_a_flow_declares_its_checks_wait_and_forced_jobs(self) -> None:
        from android_workflow.replay import probe_plan

        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            plan = probe_plan(self.flow(folder, "# aw-probe: alarm:REMINDER\n# aw-probe: notification:Water the plants\n"
                                               "# aw-probe-wait: 30\n# aw-probe-run-jobs\n"))
            bad = probe_plan(self.flow(folder, "# aw-probe: db:notes.db:delete from note\n"))
            none = probe_plan(self.flow(folder, "# aw-events: Reminder\n"))
        self.assertEqual(plan, {"checks": ["alarm:REMINDER", "notification:Water the plants"], "wait": 30.0,
                                "run_jobs": True})
        self.assertIn("SELECT or WITH", bad["error"])
        self.assertIsNone(none)

    def test_the_probe_runs_only_after_a_passed_flow_on_the_new_build(self) -> None:
        from unittest import mock

        from android_workflow import replay

        plan = {"checks": ["alarm"], "wait": 0, "run_jobs": False}
        with tempfile.TemporaryDirectory() as temp:
            folder, log = Path(temp) / "flow", str(Path(temp) / "flow.log")
            with mock.patch.object(probe, "probe", return_value={"status": "failed", "checks": []}) as called:
                self.assertEqual(replay._run_probe(plan, "adb", "s", APP, folder, "before", 0, log), (0, None))
                self.assertEqual(replay._run_probe(plan, "adb", "s", APP, folder, "after", 1, log), (1, None))
                code, probes = replay._run_probe(plan, "adb", "s", APP, folder, "after", 0, log)
                self.assertEqual(called.call_count, 1)
            self.assertEqual((code, probes["status"]), (6, "failed"))
            self.assertTrue((folder / "probes.json").is_file())
            code, probes = replay._run_probe({**plan, "error": "bad check"}, "adb", "s", APP, folder, "after", 0, log)
        self.assertEqual((code, probes["status"]), (6, "error"))


if __name__ == "__main__":
    unittest.main()

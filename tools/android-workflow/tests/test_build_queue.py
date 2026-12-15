"""The machine's build queue: a free build slot goes to the build closest to the PR (the Device build
before a fix round's gate and the base build, before a first gate), first come first served within one
priority, and a long wait moves a build up; `next` and the office say a run waits for a build slot."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import decide, locks


class BuildQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_STATE_HOME": self.temp.name,
                                                locks.SLOTS_ENV: "1"})
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.temp.cleanup()

    def queued(self, count: int) -> None:
        deadline = time.time() + 10
        while time.time() < deadline and len(locks.slot_queue()) < count:
            time.sleep(0.02)
        self.assertEqual(len(locks.slot_queue()), count)

    def test_the_device_build_takes_the_free_slot_before_an_earlier_first_gate(self) -> None:
        order: list[str] = []
        release = threading.Event()

        def build(label: str, priority: int, hold: threading.Event | None = None) -> None:
            with locks.build_slot(label, priority=priority, poll=0.05):
                order.append(label)
                if hold:
                    hold.wait(10)

        holder = threading.Thread(target=build, args=("gate A", locks.PRIORITY_GATE, release))
        holder.start()
        while not order:
            time.sleep(0.02)
        first_gate = threading.Thread(target=build, args=("gate B", locks.PRIORITY_GATE))
        first_gate.start()
        self.queued(1)
        device = threading.Thread(target=build, args=("device build C", locks.PRIORITY_DEVICE))
        device.start()
        self.queued(2)
        self.assertEqual([entry["label"] for entry in locks.slot_queue()], ["device build C", "gate B"])
        release.set()
        for thread in (holder, first_gate, device):
            thread.join(10)
        self.assertEqual(order, ["gate A", "device build C", "gate B"])
        self.assertEqual(locks.slot_queue(), [])

    def test_a_long_wait_moves_a_build_up_one_priority(self) -> None:
        now = time.time()
        old = {"priority": locks.PRIORITY_GATE, "since": now - locks.PRIORITY_AGING_SECONDS * 2 - 1}
        new = {"priority": locks.PRIORITY_DEVICE, "since": now}
        self.assertLess(locks._effective(old, now), locks._effective(new, now))

    def test_build_wait_names_the_owner_position_and_the_holders(self) -> None:
        release = threading.Event()
        owner = Path(self.temp.name) / "wt-one"
        owner.mkdir()

        def hold() -> None:
            with locks.build_slot("gate other", priority=locks.PRIORITY_GATE, poll=0.05):
                release.wait(10)

        def wait() -> None:
            with locks.build_slot("device build (wt-one)", priority=locks.PRIORITY_DEVICE, owner=owner, poll=0.05):
                pass

        holder = threading.Thread(target=hold)
        holder.start()
        while not locks.slot_holders():
            time.sleep(0.02)
        waiter = threading.Thread(target=wait)
        waiter.start()
        self.queued(1)
        found = locks.build_wait(str(owner) + "/")  # the same checkout however it is spelled
        text = locks.wait_text(found)
        release.set()
        holder.join(10)
        waiter.join(10)
        self.assertEqual((found["position"], found["label"], found["holders"]), (1, "device build (wt-one)", ["gate other"]))
        self.assertIn("waits for a build slot", text)
        self.assertIn("held by gate other", text)
        self.assertIsNone(locks.build_wait(owner))

    def test_a_waiter_whose_process_is_gone_leaves_the_queue(self) -> None:
        with locks._queue() as live:
            live["gone"] = {"pid": 999999, "label": "gate dead", "priority": 0, "since": time.time()}
        self.assertEqual(locks.slot_queue(), [])


class NextSaysBuildWaitTests(unittest.TestCase):
    def test_a_wait_answer_names_the_build_queue(self) -> None:
        wait = {"position": 2, "label": "device build (wt)", "waited_seconds": 95.0, "ahead": ["gate x"],
                "holders": ["gate y"]}
        answer = {"next": "wait", "why": "the Device agent is working"}
        with mock.patch.object(locks, "build_wait", return_value=wait):
            decide.note_build_wait(Path("/tmp/wt"), answer)
        self.assertEqual(answer["build_wait"], wait)
        self.assertIn("the Device agent is working; device build (wt) waits for a build slot (95s so far", answer["why"])
        self.assertIn("1 build(s) ahead", answer["why"])

    def test_other_answers_and_runs_with_nothing_queued_are_unchanged(self) -> None:
        spawn = {"next": "spawn", "why": "x"}
        idle = {"next": "wait", "why": "y"}
        with mock.patch.object(locks, "build_wait", return_value=None), \
                mock.patch.object(locks, "slot_queue", return_value=[]):
            decide.note_build_wait(Path("/tmp/wt"), spawn)
            decide.note_build_wait(Path("/tmp/wt"), idle)
        self.assertEqual((spawn, idle), ({"next": "spawn", "why": "x"}, {"next": "wait", "why": "y"}))

    def test_a_prebuild_wait_names_the_queued_base_build(self) -> None:
        queue = [{"label": "gate z", "position": 1, "waited_seconds": 10.0},
                 {"label": "base build repo-1", "position": 2, "waited_seconds": 40.0}]
        answer = {"next": "wait_prebuild", "why": "the base build is running"}
        with mock.patch.object(locks, "build_wait", return_value=None), \
                mock.patch.object(locks, "slot_queue", return_value=queue), \
                mock.patch.object(locks, "slot_holders", return_value=[{"label": "gate w"}]):
            decide.note_build_wait(Path("/tmp/wt"), answer)
        self.assertEqual(answer["build_wait"]["ahead"], ["gate z"])
        self.assertIn("base build repo-1 waits for a build slot", answer["why"])


if __name__ == "__main__":
    unittest.main()

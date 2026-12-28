"""Host commands of a sandboxed Codex agent: what is served, what is refused, and that links are not followed."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import cli, driver, host_bridge

ECHO = "import json,os,sys; print(json.dumps({'argv': sys.argv[1:], 'served': os.environ['AW_HOST_BRIDGE_SERVED'], " \
       "'bridge': os.environ.get('AW_HOST_BRIDGE')})); sys.stderr.write('note'); sys.exit(3)"


class Agent:
    """The agent's process: alive until the test ends it."""

    def __init__(self) -> None:
        self.code: int | None = None

    def poll(self) -> int | None:
        return self.code


class BridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.target = Path(temp.name).resolve() / "app"
        self.target.mkdir()
        self.agent = Agent()

    def bridge(self, script: str = ECHO) -> host_bridge.Bridge:
        made = host_bridge.Bridge(self.target, cli=[sys.executable, "-c", script])
        thread = made.serve(self.agent)
        self.addCleanup(thread.join, 15)
        self.addCleanup(setattr, self.agent, "code", 0)
        return made

    def forward(self, bridge: host_bridge.Bridge, *argv: str) -> tuple[int | None, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {host_bridge.ENV: str(bridge.folder)}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = host_bridge.forward(cli.parse_args(list(argv)), list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_a_build_command_runs_on_the_host_with_its_output_and_exit_code(self) -> None:
        argv = ["perf", "stability", "--target", str(self.target)]
        code, out, err = self.forward(self.bridge(), *argv)
        seen = json.loads(out)
        self.assertEqual((code, err, seen["argv"], seen["bridge"]), (3, "note", argv, None))
        self.assertEqual(json.loads(seen["served"])["target"], str(self.target))

    def test_a_command_off_the_list_stays_in_the_sandbox(self) -> None:
        bridge = self.bridge()
        for argv in (["deliver", "--target", str(self.target)], ["approve", "deliver", "--target", str(self.target)],
                     ["pr", "merge", "--target", str(self.target)], ["finish", "--target", str(self.target)],
                     ["device", "again", "--target", str(self.target)]):
            self.assertIsNone(self.forward(bridge, *argv)[0], argv)

    def test_without_a_live_server_the_command_runs_here(self) -> None:
        bridge = self.bridge()
        self.agent.code = 0
        bridge.stop.wait(5)
        deadline = time.time() + 10
        while bridge.folder.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(bridge.folder.exists())
        self.assertIsNone(self.forward(bridge, "delta", "--target", str(self.target))[0])

    def test_what_the_agent_left_running_ends_with_it(self) -> None:
        bridge = self.bridge("import time; time.sleep(60)")
        name = "a" * 32
        (bridge.folder / f"{name}.tmp").write_text(json.dumps({"argv": ["delta"]}), encoding="utf-8")
        (bridge.folder / f"{name}.tmp").rename(bridge.folder / f"{name}.request")
        deadline = time.time() + 10
        while name not in bridge.running and time.time() < deadline:
            time.sleep(0.05)
        process = bridge.running[name]
        self.agent.code = 0
        self.assertLess(process.wait(timeout=10), 0)

    def test_a_process_that_ends_with_its_agent_leaves_no_folder(self) -> None:
        script = ("import subprocess, sys; from pathlib import Path; from android_workflow.host_bridge import Bridge; "
                  "b = Bridge(Path(sys.argv[1])); b.serve(subprocess.Popen(['sleep', '5'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)); print(b.folder)")
        done = subprocess.run([sys.executable, "-c", script, str(self.target)], text=True, capture_output=True,
                              cwd=Path(__file__).resolve().parents[1], timeout=20, check=True)
        self.assertFalse(Path(done.stdout.strip()).exists())

    def test_the_folder_is_deleted_only_after_the_last_heartbeat(self) -> None:
        bridge = host_bridge.Bridge(self.target)
        write, delete, beating, during = bridge._write, host_bridge.shutil.rmtree, threading.Event(), []

        def slow_write(name: str, text: str) -> None:
            beating.set()
            time.sleep(0.5)
            try:
                write(name, text)
            finally:
                beating.clear()

        def spy(folder: Path, **kwargs: object) -> None:
            during.append(beating.is_set())
            delete(folder, **kwargs)

        with mock.patch.object(bridge, "_write", slow_write), mock.patch.object(host_bridge.shutil, "rmtree", spy):
            thread = bridge.serve(self.agent)
            self.assertTrue(beating.wait(10))
            bridge.close()
            thread.join(15)
        self.assertEqual(during, [False])
        self.assertFalse(bridge.folder.exists())

    def test_a_stuck_server_does_not_hold_the_close(self) -> None:
        bridge = host_bridge.Bridge(self.target)
        polled, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def poll() -> None:
            polled.set()
            release.wait(60)

        with mock.patch.object(self.agent, "poll", poll), mock.patch.object(host_bridge, "CLOSE_SECONDS", 0.2):
            thread = bridge.serve(self.agent)
            self.assertTrue(polled.wait(10))
            started = time.monotonic()
            bridge.close()
            self.assertLess(time.monotonic() - started, 10)
            self.assertTrue(thread.is_alive())
            self.assertFalse(bridge.folder.exists())
            release.set()
            thread.join(15)
        self.assertFalse(thread.is_alive())

    def test_a_link_is_never_read_or_written_through(self) -> None:
        secret = self.target.parent / "secret"
        secret.write_text(json.dumps({"argv": ["delta"]}), encoding="utf-8")
        bridge = self.bridge()
        name = "b" * 32
        (bridge.folder / f"{name}.answer").symlink_to(secret)
        (bridge.folder / f"{name}.request").symlink_to(secret)
        deadline = time.time() + 10
        while (bridge.folder / f"{name}.answer").is_symlink() and time.time() < deadline:
            time.sleep(0.05)
        answer = json.loads((bridge.folder / f"{name}.answer").read_text(encoding="utf-8"))
        self.assertIn("not a valid host request", answer["stderr"])
        self.assertEqual(json.loads(secret.read_text(encoding="utf-8")), {"argv": ["delta"]})


class CheckTests(unittest.TestCase):
    def refused(self, *argv: str, review: bool = False) -> str:
        served = json.dumps({"target": "/work/app", "review": review})
        with mock.patch.dict(os.environ, {host_bridge.SERVED: served}):
            with self.assertRaises(ValueError) as caught:
                host_bridge.check(cli.parse_args(list(argv)))
        return str(caught.exception)

    def test_the_host_refuses_what_an_agent_may_not_ask(self) -> None:
        self.assertIn("not a host command", self.refused("deliver", "--target", "/work/app"))
        self.assertIn("own target", self.refused("delta", "--target", "/work/other"))
        self.assertIn("outside the worktree", self.refused(
            "evidence", "ingest", "--target", "/work/app", "--file", "/Users/someone/.ssh/id"))
        self.assertIn("developer's", self.refused("emulator", "--target", "/work/app", "--new-avd", "yes"))
        self.assertIn("developer's", self.refused("retro", "gripe", "--target", "/work/app", "--store", "/work/app/x"))
        self.assertIn("review", self.refused("gradle", "--target", "/work/app", "--", ":app:test", review=True))

    def test_the_host_command_itself_runs_the_check(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, {host_bridge.SERVED: json.dumps({"target": "/work/app"})}), \
                contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["finish", "--target", "/work/app"]), 2)
        self.assertIn("not a host command", err.getvalue())

    def test_an_allowed_command_passes(self) -> None:
        with mock.patch.dict(os.environ, {host_bridge.SERVED: json.dumps({"target": "/work/app"})}):
            host_bridge.check(cli.parse_args(["device", "replay", "--target", "/work/app", "--flow", "one"]))


class GradleTests(unittest.TestCase):
    def test_only_local_tasks_and_filters(self) -> None:
        good = [":app:testDebugUnitTest", "--tests", "*Foo*", "--tests=a.B", "-q"]
        self.assertEqual(host_bridge.gradle_words(good), good)
        self.assertTrue(host_bridge.gradle_words(["-q", "help", "--task", "lintKotlin"]))
        for bad in (["--init-script", "x.gradle", "test"], ["-I", "x"], ["-Pkey=v", "test"], ["-p", "/other", "test"],
                    [":app:publish"], [":app:installDebug"], [":app:connectedDebugAndroidTest"], ["--tests"], [],
                    ["--tests", "--init-script", "x", "test"]):
            with self.assertRaises(ValueError, msg=bad):
                host_bridge.gradle_words(bad)

    def test_the_result_carries_the_end_of_the_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp).resolve()
            script = target / "gradlew"
            script.write_text("#!/bin/sh\necho \"ran $@\"\nexit 1\n", encoding="utf-8")
            script.chmod(0o755)
            result, code = host_bridge.gradle(target, [":app:test"])
            self.assertEqual((code, result["status"], result["exit_code"]), (1, "failed", 1))
            self.assertIn(":app:test", result["output"][-1])
            self.assertTrue(Path(result["log"]).is_file())


class SpawnTests(unittest.TestCase):
    def test_only_a_sandboxed_codex_agent_gets_a_bridge(self) -> None:
        host = driver.CodexHost(Path("/app"))
        for argv in (host.agent_command("aw-reviewer", "hi", "strong", None),
                     host.agent_command("aw-reviewer", "hi", "strong", "s1"), host.step_command("hi", "x")):
            self.assertTrue(host_bridge.sandboxed(argv))
        self.assertIn(host_bridge.NOTE, host.agent_command("aw-implementer", "go", "standard", "s1")[-1])
        with tempfile.TemporaryDirectory() as temp:
            cwd = Path(temp).resolve()
            process = driver._popen([sys.executable, "-c", "import os; print(os.environ.get('AW_HOST_BRIDGE'))"],
                                    cwd / "out", cwd / "err", cwd, dict(os.environ))
            process.wait(timeout=20)
            self.assertEqual((cwd / "out").read_text(encoding="utf-8").strip(), "None")


if __name__ == "__main__":
    unittest.main()

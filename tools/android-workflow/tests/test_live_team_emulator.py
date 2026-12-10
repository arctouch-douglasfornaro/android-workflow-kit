"""Live office (clocks, file changes, watcher), the engineering team and the emulator helper."""

from __future__ import annotations

import os

# Commands start the office watcher for a live run; tests never leave background processes behind.
os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
# The one office every app publishes to: a throwaway folder, never the developer's own.
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
# The developer's own emulator may be connected; tests never ask adb.
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
# Machine-wide state (build slots, device leases, base checkouts): a throwaway folder, never the developer's.
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import argparse
import fcntl
import json
import re
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import emulator, hub, live, office, team
from android_workflow.cli import main, read_json, run
from android_workflow.paths import cache_dir, current_ticket_id, run_dir, workflow_root


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


class GitProject:
    """A small Android-shaped app in its own git repository (outside any other repository)."""

    def __enter__(self) -> Path:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name).resolve()
        (root / "settings.gradle.kts").write_text('include(":app", ":core:domain")\n', encoding="utf-8")
        (root / "app/src/main/java/com/example").mkdir(parents=True)
        (root / "app/build.gradle.kts").write_text('plugins { id("com.android.application") }\n', encoding="utf-8")
        (root / "core/domain").mkdir(parents=True)
        (root / "core/domain/build.gradle.kts").write_text("", encoding="utf-8")
        (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text("package com.example\nclass ProfileScreen\n", encoding="utf-8")
        (root / "app/src/main/java/com/example/Old.kt").write_text("package com.example\nclass Old\n", encoding="utf-8")
        git(root, "init", "-q")
        git(root, "add", "-A")
        git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
        return root

    def __exit__(self, *_: object) -> None:
        self.temp.cleanup()


def start(root: Path, ticket: str = "L-1") -> None:
    run(root, {"id": ticket, "title": "Change ProfileScreen", "type": "chore"})


def office_script(root: Path, ticket: str | None = None) -> Path:
    """Where the one office keeps a run's page data (the app's current run by default)."""
    return hub.hub_dir() / hub.run_src(hub.run_key(root, ticket or current_ticket_id(root)))


def office_run(root: Path, ticket: str | None = None) -> dict:
    text = office_script(root, ticket).read_text(encoding="utf-8")
    return json.loads(re.search(r"window\.officeData\((.*)\);\n$", text, re.S).group(1))


def metrics(root: Path) -> dict:
    return read_json(run_dir(root) / "stage-metrics.json")


def state(root: Path) -> dict:
    return read_json(run_dir(root) / "run-state.json")


def log(root: Path, *args: str) -> int:
    return main(["log", "--target", str(root), *args])


class LiveClockTests(unittest.TestCase):
    def test_started_opens_a_clock_and_completed_measures_from_it(self) -> None:
        with GitProject() as root:
            start(root)
            log(root, "--stage", "Reviewer", "--status", "started", "--note", "reading")
            opened = metrics(root)["stages"]["T6"]
            data = office.collect(root)
            reviewer = {desk["role"]: desk for desk in data["desks"]}["Reviewer"]
            entry = metrics(root)["stages"]["T6"]
            entry["running_since"] -= 42  # the review took 42 seconds
            path = run_dir(root) / "stage-metrics.json"
            path.write_text(json.dumps({**metrics(root), "stages": {**metrics(root)["stages"], "T6": entry}}), encoding="utf-8")
            (run_dir(root) / "review.json").write_text(json.dumps(
                {"schema_version": 1, "status": "approved", "blocking": [], "concerns": [], "suggestions": []}), encoding="utf-8")
            log(root, "--stage", "Reviewer", "--status", "completed", "--note", "approved", "--tokens", "10")
            closed = metrics(root)["stages"]["T6"]
            after = {desk["role"]: desk for desk in office.collect(root)["desks"]}["Reviewer"]
        self.assertIsInstance(opened["running_since"], float)
        self.assertIsNone(opened["wall_time_seconds"])
        self.assertEqual(reviewer["state"], "working")
        self.assertEqual(reviewer["running_since"], opened["running_since"])
        self.assertNotIn("running_since", closed)
        self.assertGreaterEqual(closed["wall_time_seconds"], 42)
        self.assertLess(closed["wall_time_seconds"], 60)
        self.assertIsNone(after["running_since"])
        self.assertEqual(after["state"], "done")

    def test_a_second_round_adds_to_the_first(self) -> None:
        with GitProject() as root:
            start(root)
            (run_dir(root) / "implementation-notes.md").write_text("# Decisions\n\nDone.\n", encoding="utf-8")
            log(root, "--stage", "Implementer", "--status", "completed", "--seconds", "30")
            log(root, "--stage", "Implementer", "--status", "started")
            (run_dir(root) / "implementation-notes.md").write_text("# Decisions\n\nDone, round 2.\n", encoding="utf-8")
            log(root, "--stage", "Implementer", "--status", "completed", "--tokens", "5")
            entry = metrics(root)["stages"]["T4"]
        self.assertGreaterEqual(entry["wall_time_seconds"], 30)
        self.assertLess(entry["wall_time_seconds"], 40)
        self.assertNotIn("running_since", entry)

    def test_the_gate_shows_it_is_running_and_never_stays_running_after_a_crash(self) -> None:
        from android_workflow import cli

        with GitProject() as root:
            start(root)
            seen = {}

            def fake_gate(target: Path) -> dict:
                seen["state"] = state(target)["stages"]["T5"]["status"]
                seen["since"] = metrics(target)["stages"]["T5"].get("running_since")
                seen["page"] = office.collect(target)
                raise RuntimeError("gradle died")

            with mock.patch.object(cli, "run_quality_gate", fake_gate):
                with self.assertRaises(RuntimeError):
                    main(["gate", "--target", str(root)])
            after = state(root)["stages"]["T5"]
            log_text = (run_dir(root) / "stage-log.md").read_text(encoding="utf-8")
            gate_after = metrics(root)["stages"]["T5"]
        self.assertEqual(seen["state"], "running")
        self.assertIsInstance(seen["since"], float)
        gate_desk = {desk["role"]: desk for desk in seen["page"]["desks"]}["Quality gate"]
        self.assertEqual(gate_desk["state"], "working")
        self.assertEqual(after["status"], "failed")
        self.assertNotIn("running_since", gate_after)
        self.assertIn("| Quality gate | started | cli | running the checks |", log_text)
        self.assertIn("| Quality gate | failed | cli | the gate did not finish |", log_text)

    def test_a_clock_left_open_by_a_crashed_round_starts_over(self) -> None:
        with GitProject() as root:
            start(root)
            log(root, "--stage", "Device", "--status", "started")
            path = run_dir(root) / "stage-metrics.json"
            value = metrics(root)
            value["stages"]["T7"]["running_since"] -= 3600
            path.write_text(json.dumps(value), encoding="utf-8")
            log(root, "--stage", "Device", "--status", "started")  # still open: the same stretch continues
            kept = metrics(root)["stages"]["T7"]["running_since"]
            spath = run_dir(root) / "run-state.json"
            st = state(root)
            st["stages"]["T7"]["status"] = "failed"  # the round died; a new one starts
            spath.write_text(json.dumps(st), encoding="utf-8")
            log(root, "--stage", "Device", "--status", "started")
            fresh = metrics(root)["stages"]["T7"]["running_since"]
        self.assertLess(kept, time.time() - 3000)
        self.assertGreater(fresh, time.time() - 60)

    def test_a_gate_killed_by_a_signal_is_not_shown_running(self) -> None:
        with GitProject() as root:
            start(root)
            dead = subprocess.Popen([sys.executable, "-c", "pass"])
            dead.wait()
            st = state(root)
            st["stages"]["T5"] = {"status": "running", "pid": dead.pid}
            (run_dir(root) / "run-state.json").write_text(json.dumps(st), encoding="utf-8")
            gate = {desk["role"]: desk for desk in office.collect(root)["desks"]}["Quality gate"]
            st["stages"]["T5"]["pid"] = os.getpid()
            (run_dir(root) / "run-state.json").write_text(json.dumps(st), encoding="utf-8")
            alive = {desk["role"]: desk for desk in office.collect(root)["desks"]}["Quality gate"]
        self.assertEqual(gate["state"], "failed")
        self.assertEqual(alive["state"], "working")

    def test_run_files_are_written_atomically(self) -> None:
        from android_workflow.cli import write_json

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "x.json"
            stop = threading.Event()
            bad = []

            def reader() -> None:
                while not stop.is_set():
                    try:
                        text = path.read_text(encoding="utf-8")
                    except OSError:
                        continue
                    if text:
                        try:
                            json.loads(text)
                        except ValueError:
                            bad.append(text)

            thread = threading.Thread(target=reader)
            thread.start()
            for i in range(300):
                write_json(path, {"i": i, "pad": "x" * 5000})
            stop.set()
            thread.join()
            leftovers = [item.name for item in Path(folder).iterdir() if item.name != "x.json"]
        self.assertEqual(bad, [])
        self.assertEqual(leftovers, [])


class LiveChangesTests(unittest.TestCase):
    def test_changes_list_modified_new_and_deleted_files_newest_first(self) -> None:
        with GitProject() as root:
            start(root)
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text(screen.read_text(encoding="utf-8") + "fun a() = 1\nfun b() = 2\n", encoding="utf-8")
            os.utime(screen, (time.time() - 100, time.time() - 100))
            (root / "app/src/main/java/com/example/Old.kt").unlink()
            fresh = root / "core/domain/src/main/java/com/example/New.kt"
            fresh.parent.mkdir(parents=True)
            fresh.write_text("package com.example\nclass New\n", encoding="utf-8")
            changes = live.live_changes(root, full=True)
        by_path = {item["path"]: item for item in changes}
        self.assertEqual(by_path["app/src/main/java/com/example/ProfileScreen.kt"]["status"], "M")
        self.assertEqual((by_path["app/src/main/java/com/example/ProfileScreen.kt"]["added"],
                          by_path["app/src/main/java/com/example/ProfileScreen.kt"]["removed"]), (2, 0))
        self.assertEqual(by_path["app/src/main/java/com/example/Old.kt"]["status"], "D")
        self.assertIsNone(by_path["app/src/main/java/com/example/Old.kt"]["mtime"])
        self.assertEqual(by_path["core/domain/src/main/java/com/example/New.kt"]["status"], "??")
        self.assertEqual(by_path["core/domain/src/main/java/com/example/New.kt"]["added"], 2)
        self.assertEqual(changes[0]["path"], "core/domain/src/main/java/com/example/New.kt")  # newest edit first
        self.assertFalse(any(".ai" in item["path"].split("/") for item in changes))

    def test_new_files_are_found_cheaply_where_the_change_works_and_everywhere_now_and_then(self) -> None:
        with GitProject() as root:
            start(root)
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text("package com.example\nclass P\n", encoding="utf-8")
            near = root / "app/src/main/java/com/example/EmptyState.kt"
            near.write_text("package com.example\nobject EmptyState\n", encoding="utf-8")
            far = root / "core/domain/src/main/java/com/example/Far.kt"
            far.parent.mkdir(parents=True)
            far.write_text("package com.example\n", encoding="utf-8")
            scoped = {item["path"] for item in live.live_changes(root)}
            live.live_changes(root, full=True)  # the watcher's occasional whole-repository scan
            after_full = {item["path"] for item in live.live_changes(root)}
            far.unlink()
            gone = {item["path"] for item in live.live_changes(root)}
        self.assertIn("app/src/main/java/com/example/EmptyState.kt", scoped)
        self.assertNotIn("core/domain/src/main/java/com/example/Far.kt", scoped)
        self.assertIn("core/domain/src/main/java/com/example/Far.kt", after_full)
        self.assertNotIn("core/domain/src/main/java/com/example/Far.kt", gone)

    def test_patches_show_each_changed_file_like_a_pull_request(self) -> None:
        with GitProject() as root:
            start(root)
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text("package com.example\nclass ProfileScreen { val a = 1 }\n", encoding="utf-8")
            (root / "app/src/main/java/com/example/Fresh.kt").write_text("package com.example\nobject Fresh\n", encoding="utf-8")
            (root / "app/src/main/java/com/example/Old.kt").unlink()
            changes = live.live_changes(root, full=True)
            patches = live.live_patches(root, changes)
            page = office.collect(root)
        modified = patches["app/src/main/java/com/example/ProfileScreen.kt"]["lines"]
        self.assertTrue(modified[0].startswith("@@ "))
        self.assertIn("-class ProfileScreen", modified)
        self.assertIn("+class ProfileScreen { val a = 1 }", modified)
        self.assertEqual(patches["app/src/main/java/com/example/Fresh.kt"]["lines"],
                         ["@@ -0,0 +1,2 @@", "+package com.example", "+object Fresh"])
        self.assertIn("-class Old", patches["app/src/main/java/com/example/Old.kt"]["lines"])
        self.assertEqual(set(page["patches"]), {item["path"] for item in page["changes"]})

    def test_a_huge_change_is_capped(self) -> None:
        with GitProject() as root:
            start(root)
            (root / "app/src/main/java/com/example/Big.kt").write_text("".join(f"val v{i} = {i}\n" for i in range(5000)), encoding="utf-8")
            patches = live.live_patches(root, live.live_changes(root, full=True))
        big = patches["app/src/main/java/com/example/Big.kt"]
        self.assertTrue(big["truncated"])
        self.assertLessEqual(len(big["lines"]), live.MAX_PATCH_LINES)

    def test_git_is_read_without_taking_the_index_lock(self) -> None:
        calls = []
        real = subprocess.run

        def spy(command, *args, **kwargs):
            calls.append(command)
            return real(command, *args, **kwargs)

        with GitProject() as root:
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text("x\n", encoding="utf-8")
            with mock.patch.object(live.subprocess, "run", spy):
                live.live_changes(root)
                live.live_changes(root, full=True)
        git_calls = [command for command in calls if command[0] == "git"]
        self.assertTrue(git_calls)
        self.assertTrue(all("--no-optional-locks" in command for command in git_calls))

    def test_outside_a_git_repository_there_are_no_changes(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(live.live_changes(Path(folder)), [])

    def test_the_page_gets_the_changes_and_a_data_script_while_the_run_is_live(self) -> None:
        with GitProject() as root:
            start(root)
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text("package com.example\nclass P\n", encoding="utf-8")
            main(["office", "--target", str(root), "--no-open"])
            script = office_script(root).read_text(encoding="utf-8")
            page = hub.page_path().read_text(encoding="utf-8")
            app_page = (workflow_root(root) / office.OFFICE_NAME).read_text(encoding="utf-8")
            old_data_script = (workflow_root(root) / office.DATA_NAME).exists()
        self.assertTrue(script.startswith("window.officeData && window.officeData({"))
        data = json.loads(re.search(r"window\.officeData\((.*)\);\n$", script, re.S).group(1))
        embedded = json.loads(re.search(r"let DATA = (.*);\n", page).group(1))
        self.assertTrue(data["live"])
        self.assertEqual(data["run_key"], hub.run_key(root, "L-1"))
        self.assertEqual(data["live_src"], hub.run_src(data["run_key"]))  # the page reloads the run's own script
        self.assertEqual(embedded["index_src"], "index.js")
        self.assertIn(f"#run={data['run_key']}", app_page)  # the app's page opens the office at its run
        self.assertFalse(old_data_script)
        self.assertEqual([item["path"] for item in data["changes"]], ["app/src/main/java/com/example/ProfileScreen.kt"])
        self.assertIn("mtime", data["artifacts"]["Planner"][0])
        self.assertIsNotNone(data["created_at"])
        self.assertFalse(data["totals_final"])

    def test_after_finish_the_run_stays_live_only_while_delivery_works(self) -> None:
        with GitProject() as root:
            start(root)
            path = run_dir(root) / "run-state.json"
            value = state(root)
            value["status"] = "completed"
            path.write_text(json.dumps(value), encoding="utf-8")
            done = office.run_is_live(run_dir(root))
            log(root, "--stage", "Delivery", "--status", "started", "--note", "opening the PR")
            delivering = office.run_is_live(run_dir(root))
            (run_dir(root) / "pr-description.md").write_text("### What changed\n\nThe title.\n", encoding="utf-8")
            log(root, "--stage", "Delivery", "--status", "completed", "--tokens", "3")
            delivered = office.run_is_live(run_dir(root))
        self.assertFalse(done)
        self.assertTrue(delivering)
        self.assertFalse(delivered)


class WatcherTests(unittest.TestCase):
    def test_tests_and_opted_out_hosts_never_start_a_watcher(self) -> None:
        with GitProject() as root:
            start(root)
            with mock.patch.object(live.subprocess, "Popen") as popen:
                self.assertIsNone(live.ensure_watcher(root))
        popen.assert_not_called()

    def test_no_watcher_for_a_finished_run(self) -> None:
        with GitProject() as root:
            start(root)
            path = run_dir(root) / "run-state.json"
            path.write_text(json.dumps({**state(root), "status": "completed"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {live.DISABLE_ENV: ""}), mock.patch.object(live.subprocess, "Popen") as popen:
                self.assertIsNone(live.ensure_watcher(root))
        popen.assert_not_called()

    def test_watch_writes_the_data_script_and_stops_when_the_run_ends(self) -> None:
        with GitProject() as root:
            start(root)
            data_path = office_script(root)
            thread = threading.Thread(target=live.watch, args=(str(root), 0.05), daemon=True)
            thread.start()
            deadline = time.time() + 10
            while time.time() < deadline and not data_path.exists():
                time.sleep(0.05)
            changes = lambda: json.loads(re.search(r"officeData\((.*)\);\n$", data_path.read_text(encoding="utf-8"), re.S).group(1))["changes"]
            first = changes()
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text("package com.example\nclass Q\n", encoding="utf-8")
            while time.time() < deadline and not changes():
                time.sleep(0.05)
            second = changes()
            record = json.loads((cache_dir(root) / "office-watch.json").read_text(encoding="utf-8"))
            path = run_dir(root) / "run-state.json"
            path.write_text(json.dumps({**state(root), "status": "completed"}), encoding="utf-8")
            thread.join(10)
            alive = thread.is_alive()
            record_left = (cache_dir(root) / "office-watch.json").exists()
        self.assertEqual(first, [])
        self.assertEqual([item["path"] for item in second], ["app/src/main/java/com/example/ProfileScreen.kt"])
        self.assertEqual(record["pid"], os.getpid())
        self.assertFalse(alive)
        self.assertFalse(record_left)

    def test_only_one_watcher_per_app(self) -> None:
        with GitProject() as root:
            start(root)
            lock = cache_dir(root) / "office-watch.lock"
            lock.parent.mkdir(parents=True, exist_ok=True)
            with lock.open("a+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                began = time.time()
                live.watch(str(root), 0.05)  # another watcher holds the lock: returns at once
                took = time.time() - began
            wrote = office_script(root).exists()
        self.assertLess(took, 2)
        self.assertFalse(wrote)

    def test_watch_stops_when_clean_removes_the_folder(self) -> None:
        with GitProject() as root:
            start(root)
            thread = threading.Thread(target=live.watch, args=(str(root), 0.05), daemon=True)
            thread.start()
            time.sleep(0.4)
            main(["clean", "--target", str(root)])
            thread.join(10)
            alive = thread.is_alive()
        self.assertFalse(alive)


PLAN = {
    "schema_version": 1,
    "reason": "data and UI are independent",
    "contracts": ["ProfileRepository.load(): List<Profile>"],
    "slices": [
        {"id": "S1", "goal": "UI", "files": ["app/src/main/java/com/example/ProfileScreen.kt"]},
        {"id": "S2", "goal": "Data", "files": ["core/domain/src/main/java/com/example/Repo.kt"]},
    ],
}


def write_plan(root: Path, plan: dict) -> None:
    (run_dir(root) / "team-plan.json").write_text(json.dumps(plan), encoding="utf-8")


def cli_json(*args: str) -> tuple[dict, int]:
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(list(args))
    return json.loads(out.getvalue()), code


class TeamPlanTests(unittest.TestCase):
    def test_a_valid_plan_is_ready_with_one_desk_per_slice(self) -> None:
        with GitProject() as root:
            start(root)
            write_plan(root, PLAN)
            result, code = cli_json("team", "--target", str(root))
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "ready")
        self.assertEqual([item["role"] for item in result["slices"]], ["Implementer", "Implementer 2"])

    def test_one_slice_means_one_implementer(self) -> None:
        with GitProject() as root:
            start(root)
            write_plan(root, {**PLAN, "slices": PLAN["slices"][:1]})
            result, code = cli_json("team", "--target", str(root))
        self.assertEqual((result["status"], code), ("single", 0))

    def test_invalid_plans_are_refused_with_the_reason(self) -> None:
        cases = {
            "one owner": [{"id": "S1", "goal": "a", "files": ["a/A.kt"]}, {"id": "S2", "goal": "b", "files": ["./a/A.kt"]}],
            "id 'S2'": [{"id": "S1", "goal": "a", "files": ["a/A.kt"]}, {"id": "S3", "goal": "b", "files": ["b/B.kt"]}],
            "at most 3": [{"id": f"S{i}", "goal": "x", "files": [f"m{i}/X.kt"]} for i in range(1, 5)],
            "relative to the app": [{"id": "S1", "goal": "a", "files": ["/etc/passwd"]}],
            "inside the app": [{"id": "S1", "goal": "a", "files": ["../other/A.kt"]}],
            "workflow files": [{"id": "S1", "goal": "a", "files": [".ai/workflow/x.kt"]}],
            "`goal`": [{"id": "S1", "files": ["a/A.kt"]}],
            "`files`": [{"id": "S1", "goal": "a", "files": []}],
        }
        with GitProject() as root:
            start(root)
            for expected, slices in cases.items():
                write_plan(root, {"schema_version": 1, "slices": slices})
                result, code = cli_json("team", "--target", str(root))
                self.assertEqual((result["status"], code), ("invalid", 1), expected)
                self.assertTrue(any(expected in error for error in result["errors"]), (expected, result["errors"]))
            (run_dir(root) / "team-plan.json").unlink()
            result, code = cli_json("team", "--target", str(root))
        self.assertEqual((result["status"], code), ("invalid", 1))

    def test_slice_ids_and_roles(self) -> None:
        self.assertEqual(team.normalize_slice("2"), "S2")
        self.assertEqual(team.normalize_slice("s3"), "S3")
        self.assertEqual(team.slice_role("S1"), "Implementer")
        self.assertEqual(team.slice_role("S3"), "Implementer 3")
        with self.assertRaises(ValueError):
            team.normalize_slice("S0")
        with self.assertRaises(ValueError):
            team.normalize_slice("lead")


class TeamRunTests(unittest.TestCase):
    def test_parallel_slices_keep_their_own_time_and_tokens_and_the_tech_lead_hands_off_to_the_gate(self) -> None:
        with GitProject() as root:
            start(root)
            log(root, "--stage", "Tech Lead", "--status", "started", "--note", "splitting")
            write_plan(root, PLAN)
            log(root, "--stage", "Tech Lead", "--status", "completed", "--tokens", "100")
            split_done = state(root)["current_stage"]
            log(root, "--stage", "Implementer", "--slice", "S1", "--status", "started")
            log(root, "--stage", "Implementer", "--slice", "S2", "--status", "started")
            log(root, "--stage", "Implementer", "--slice", "S1", "--status", "completed", "--tokens", "40",
                "--file", "app/src/main/java/com/example/ProfileScreen.kt")
            one_left = state(root)["stages"]["T4"]["status"]
            log(root, "--stage", "Implementer", "--slice", "S2", "--status", "completed", "--tokens", "60",
                "--file", "core/domain/src/main/java/com/example/Repo.kt")
            both_done = (state(root)["stages"]["T4"]["status"], state(root)["current_stage"])
            files = read_json(run_dir(root) / "t4-files.json")["files"]
            log(root, "--stage", "Tech Lead", "--status", "started", "--note", "integrating")
            # The integration writes its notes: without a fresh artifact `completed` is refused, and the
            # plan written above only passes while it is under ARTIFACT_CLOCK_SLACK_SECONDS old (flaky under load).
            (run_dir(root) / "implementation-notes.md").write_text("# Implementation notes\n\nS1 and S2 integrated.\n",
                                                                   encoding="utf-8")
            log(root, "--stage", "Tech Lead", "--status", "completed", "--tokens", "50")
            final = state(root)
            stage = metrics(root)["stages"]
            desks = {desk["role"]: desk for desk in office.collect(root)["desks"]}
            log_text = (run_dir(root) / "stage-log.md").read_text(encoding="utf-8")
        self.assertEqual(split_done, "T4")  # splitting is not the end of the implementation
        self.assertEqual(one_left, "started")
        self.assertEqual(both_done, ("integrating", "T4"))
        self.assertEqual(files, ["app/src/main/java/com/example/ProfileScreen.kt", "core/domain/src/main/java/com/example/Repo.kt"])
        self.assertEqual((final["stages"]["T4"]["status"], final["current_stage"], final["status"]), ("completed", "T5", "running"))
        self.assertEqual(stage["T4"]["tokens"], 100)
        self.assertEqual(stage["T4"]["slices"]["S1"]["tokens"], 40)
        self.assertEqual(stage["T4"]["slices"]["S2"]["attempts"], 1)
        self.assertEqual(stage["T4"]["attempts"], 1)  # one parallel window
        self.assertNotIn("running_since", stage["T4"])
        self.assertEqual(stage["T4L"]["tokens"], 150)
        self.assertEqual(set(desks) >= {"Tech Lead", "Implementer", "Implementer 2"}, True)
        self.assertNotIn("Implementer 3", desks)
        self.assertEqual(desks["Implementer 2"]["state"], "done")
        self.assertIn("| Implementer 2 | completed |", log_text)

    def test_parallel_logs_never_lose_an_update(self) -> None:
        tools = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": str(tools), "ANDROID_WORKFLOW_NO_WATCH": "1"}
        with GitProject() as root:
            start(root)
            write_plan(root, {**PLAN, "slices": PLAN["slices"] + [{"id": "S3", "goal": "x", "files": ["app/X.kt"]}]})
            for round_ in range(3):
                procs = [subprocess.Popen([sys.executable, "-m", "android_workflow.cli", "log", "--target", str(root),
                                           "--stage", "Implementer", "--slice", f"S{n}", "--status", "completed",
                                           "--tokens", "10", "--file", f"m{n}/F{round_}.kt"],
                                          env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for n in (1, 2, 3)]
                for proc in procs:
                    proc.wait(60)
            slices = state(root)["stages"]["T4"]["slices"]
            stage = metrics(root)["stages"]["T4"]
            files = read_json(run_dir(root) / "t4-files.json")["files"]
        self.assertEqual({name: item["status"] for name, item in slices.items()}, {"S1": "completed", "S2": "completed", "S3": "completed"})
        self.assertEqual(stage["tokens"], 90)
        self.assertEqual({name: item["attempts"] for name, item in stage["slices"].items()}, {"S1": 3, "S2": 3, "S3": 3})
        self.assertEqual(len(files), 9)

    def test_a_fix_round_after_integration_goes_back_to_the_gate(self) -> None:
        with GitProject() as root:
            start(root)
            write_plan(root, PLAN)
            for slice_id in ("S1", "S2"):
                log(root, "--stage", "Implementer", "--slice", slice_id, "--status", "completed", "--tokens", "1")
            log(root, "--stage", "Tech Lead", "--status", "completed", "--tokens", "1")
            value = state(root)
            value.update({"status": "escalated", "current_stage": "T5"})  # the gate failed in S2's file
            (run_dir(root) / "run-state.json").write_text(json.dumps(value), encoding="utf-8")
            log(root, "--stage", "Implementer", "--slice", "S2", "--status", "started", "--note", "fix G1")
            log(root, "--stage", "Implementer", "--slice", "S2", "--status", "completed", "--tokens", "1")
            after = state(root)
        self.assertEqual((after["stages"]["T4"]["status"], after["status"], after["current_stage"]), ("completed", "running", "T5"))

    def test_the_developers_earlier_work_is_never_called_unowned(self) -> None:
        with GitProject() as root:
            mine = root / "app/src/main/java/com/example/Old.kt"
            mine.write_text("package com.example\nclass Old // my work in progress\n", encoding="utf-8")
            (root / "notes.txt").write_text("scratch\n", encoding="utf-8")
            start(root)
            write_plan(root, PLAN)
            cli_json("team", "--target", str(root))  # accepting the plan records what was already changed
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text("package com.example\nclass A\n", encoding="utf-8")
            report, _ = cli_json("team", "--target", str(root), "--check")
        self.assertEqual(report["preexisting"], ["app/src/main/java/com/example/Old.kt", "notes.txt"])
        self.assertEqual(report["unowned"], [])

    def test_slices_are_only_for_the_implementer(self) -> None:
        with GitProject() as root:
            start(root)
            code = log(root, "--stage", "Reviewer", "--slice", "S2", "--status", "started")
        self.assertEqual(code, 2)

    def test_no_team_desks_without_a_team(self) -> None:
        with GitProject() as root:
            start(root)
            roles = [desk["role"] for desk in office.collect(root)["desks"]]
        self.assertNotIn("Tech Lead", roles)
        self.assertNotIn("Implementer 2", roles)
        self.assertIn("Implementer", roles)

    def test_team_check_reports_who_touched_what(self) -> None:
        with GitProject() as root:
            start(root)
            write_plan(root, PLAN)
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text("package com.example\nclass A\n", encoding="utf-8")
            repo = root / "core/domain/src/main/java/com/example/Repo.kt"
            repo.parent.mkdir(parents=True)
            repo.write_text("package com.example\nclass Repo\n", encoding="utf-8")
            (root / "app/src/main/java/com/example/Stray.kt").write_text("package com.example\n", encoding="utf-8")
            log(root, "--stage", "Implementer", "--slice", "S1", "--status", "completed", "--tokens", "1",
                "--file", "app/src/main/java/com/example/ProfileScreen.kt", "--file", "core/domain/src/main/java/com/example/Repo.kt")
            report, code = cli_json("team", "--target", str(root), "--check")
            saved = read_json(run_dir(root) / "team-report.json")
        self.assertEqual(code, 0)
        self.assertEqual(report, saved)
        self.assertEqual(report["status"], "slices_pending")
        self.assertEqual(report["pending"], ["S2"])
        self.assertEqual(report["unowned"], ["app/src/main/java/com/example/Stray.kt"])
        self.assertEqual(report["out_of_slice"], {"S1": ["core/domain/src/main/java/com/example/Repo.kt"]})
        self.assertEqual({item["id"]: item["changed"] for item in report["slices"]},
                         {"S1": ["app/src/main/java/com/example/ProfileScreen.kt"], "S2": ["core/domain/src/main/java/com/example/Repo.kt"]})


FAKE_EMULATOR = r'''#!{python}
import json, os, sys, time
state = os.environ["FAKE_SDK_STATE"]
avds = os.environ.get("FAKE_AVDS", "")
if sys.argv[1:] == ["-list-avds"]:
    print("INFO    | Storing crashdata in: /tmp/x")
    for name in filter(None, avds.split(",")):
        print(name)
    raise SystemExit(0)
args = sys.argv[1:]
port = args[args.index("-port") + 1]
for name in ("launch.json", f"launch-{port}.json"):
    with open(os.path.join(state, name), "w") as handle:
        json.dump(args, handle)
with open(os.path.join(state, "devices"), "a") as handle:
    handle.write(f"emulator-{port}\tdevice\n")
while not any(os.path.exists(os.path.join(state, name)) for name in ("kill", f"kill-{port}")):
    time.sleep(0.05)
path = os.path.join(state, "devices")
lines = open(path).read().splitlines(True) if os.path.exists(path) else []
with open(path, "w") as handle:
    handle.writelines(line for line in lines if not line.startswith(f"emulator-{port}\t"))
'''

FAKE_ADB = r'''#!{python}
import os, sys
state = os.environ["FAKE_SDK_STATE"]
args = sys.argv[1:]
if args == ["devices"]:
    print("List of devices attached")
    path = os.path.join(state, "devices")
    if os.path.exists(path):
        print(open(path).read(), end="")
    raise SystemExit(0)
if args[:1] == ["-s"] and args[2:] == ["shell", "getprop", "sys.boot_completed"]:
    print("1" if os.path.exists(os.path.join(state, "booted")) else "")
    raise SystemExit(0)
if args[:1] == ["-s"] and args[2:] == ["emu", "kill"]:
    open(os.path.join(state, "kill-" + args[1].rsplit("-", 1)[-1]), "w").close()
    raise SystemExit(0)
raise SystemExit(1)
'''


class FakeSdk:
    def __init__(self, avds: str = "Pixel_9,Small_Phone", emulator_tool: bool = True) -> None:
        self.avds, self.emulator_tool = avds, emulator_tool

    def __enter__(self) -> tuple[Path, Path]:
        self.temp = tempfile.TemporaryDirectory()
        base = Path(self.temp.name)
        sdk, home, target, self.state = base / "sdk", base / "home", base / "app", base / "state"
        for folder in (sdk / "platform-tools", sdk / "emulator", home, target, self.state):
            folder.mkdir(parents=True)
        tools = [("platform-tools/adb", FAKE_ADB)] + ([("emulator/emulator", FAKE_EMULATOR)] if self.emulator_tool else [])
        for name, body in tools:
            path = sdk / name
            path.write_text(body.replace("{python}", sys.executable), encoding="utf-8")
            path.chmod(0o755)
        self.env = mock.patch.dict(os.environ, {
            "ANDROID_HOME": str(sdk), "ANDROID_SDK_ROOT": "", "HOME": str(home), "PATH": "/usr/bin:/bin",
            "FAKE_SDK_STATE": str(self.state), "FAKE_AVDS": self.avds,
            "ANDROID_WORKFLOW_STATE_HOME": str(home / ".cache" / "android-workflow"),
            "ANDROID_WORKFLOW_NO_DEVICE_CHECK": "",  # this fake SDK is the device world
        })
        self.env.start()
        return target, self.state

    def __exit__(self, *_: object) -> None:
        (self.state / "kill").touch()  # never leave a fake emulator behind
        time.sleep(0.2)
        self.env.stop()
        self.temp.cleanup()


def emulator_args(**values: object) -> argparse.Namespace:
    base = {"stop": False, "status": False, "wait": False, "avd": None, "headless": False, "timeout": None}
    return argparse.Namespace(**{**base, **values})


class EmulatorTests(unittest.TestCase):
    @mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_DEDICATED_DEVICE": "0"})  # device.dedicated off
    def test_a_connected_device_is_used_and_never_closed(self) -> None:
        with FakeSdk() as (target, state_dir):
            (state_dir / "devices").write_text("R5CT123\tdevice\n", encoding="utf-8")
            started, code = emulator.dispatch_emulator(target, emulator_args())
            stopped = emulator.stop(target)
            launched = (state_dir / "launch.json").exists()
        self.assertEqual((started["status"], code, started["serial"]), ("connected", 0, "R5CT123"))
        self.assertFalse(started["started_by_workflow"])
        self.assertFalse(launched)
        self.assertEqual(stopped["status"], "left_running")

    def test_no_device_starts_the_first_avd_waits_for_boot_and_stops_only_its_own(self) -> None:
        with FakeSdk() as (target, state_dir):
            booting, code = emulator.dispatch_emulator(target, emulator_args())
            deadline = time.time() + 10
            while time.time() < deadline and not (state_dir / "launch.json").exists():
                time.sleep(0.05)
            args = json.loads((state_dir / "launch.json").read_text(encoding="utf-8"))
            not_yet = emulator.status(target)["status"]
            (state_dir / "booted").touch()
            ready = emulator.wait(target, timeout=10, poll=0.05)
            again, _ = emulator.dispatch_emulator(target, emulator_args())
            stopped = emulator.stop(target, grace=10)
            record_left = emulator._record_path(target).exists()
            alive = emulator._pid_alive(booting["pid"])
        self.assertEqual((booting["status"], code), ("booting", 0))
        self.assertTrue(booting["started_by_workflow"])
        self.assertEqual(booting["avd"], "Pixel_9")
        self.assertEqual(booting["serial"], "emulator-5554")
        self.assertEqual(args[:4], ["-avd", "Pixel_9", "-port", "5554"])
        self.assertIn("-no-snapshot-save", args)
        self.assertNotIn("-no-window", args)
        self.assertEqual(not_yet, "booting")
        self.assertEqual((ready["status"], ready["serial"]), ("ready", "emulator-5554"))
        self.assertEqual(again["status"], "ready")  # a second call never starts another one
        self.assertEqual(stopped["status"], "stopped")
        self.assertFalse(record_left)
        self.assertFalse(alive)

    def test_the_configured_avd_and_headless_mode_win(self) -> None:
        with FakeSdk() as (target, state_dir):
            (target / ".ai").mkdir()
            (target / ".ai/android-workflow.json").write_text(
                json.dumps({"device": {"avd": "Small_Phone", "emulator_headless": True}}), encoding="utf-8")
            started = emulator.start(target)
            deadline = time.time() + 10
            while time.time() < deadline and not (state_dir / "launch.json").exists():
                time.sleep(0.05)
            args = json.loads((state_dir / "launch.json").read_text(encoding="utf-8"))
            emulator.stop(target, grace=10)
        self.assertEqual(started["avd"], "Small_Phone")
        self.assertIn("-no-window", args)

    def test_without_an_avd_or_the_emulator_it_says_why_and_starts_nothing(self) -> None:
        with FakeSdk(avds="") as (target, state_dir):
            no_avd, code = emulator.dispatch_emulator(target, emulator_args())
        with FakeSdk(emulator_tool=False) as (target, state_dir):
            no_tool = emulator.start(target)
        self.assertEqual((no_avd["status"], code), ("unavailable", 1))
        self.assertIn("no Android Virtual Device", no_avd["reason"])
        self.assertEqual(no_tool["status"], "unavailable")
        self.assertIn("emulator was not found", no_tool["reason"])

    @mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_DEDICATED_DEVICE": "0"})  # device.dedicated off
    def test_a_device_that_is_not_ready_is_waited_for_never_doubled(self) -> None:
        with FakeSdk() as (target, state_dir):
            (state_dir / "devices").write_text("emulator-5554\toffline\n", encoding="utf-8")
            result = emulator.start(target)
            launched = (state_dir / "launch.json").exists()
            timed_out = emulator.wait(target, timeout=0.3, poll=0.05)
        self.assertEqual(result["status"], "booting")
        self.assertFalse(result["started_by_workflow"])
        self.assertFalse(launched)
        self.assertEqual(timed_out["status"], "timed_out")

    def launched(self, state_dir: Path, port: int) -> list[str]:
        path = state_dir / f"launch-{port}.json"
        deadline = time.time() + 10
        while time.time() < deadline and not path.exists():
            time.sleep(0.05)
        return json.loads(path.read_text(encoding="utf-8"))

    def apps(self, base: Path, *tickets: str) -> list[Path]:
        folders = []
        for index, ticket in enumerate(tickets):
            app = base / f"app-{index}"
            app.mkdir(exist_ok=True)
            (app / "settings.gradle.kts").write_text("", encoding="utf-8")
            start(app, ticket)
            folders.append(app)
        return folders

    def test_each_run_gets_its_own_emulator_up_to_the_limit_and_a_freed_one_is_reused(self) -> None:
        with FakeSdk() as (target, state_dir), mock.patch.object(emulator, "_memory_gb", return_value=24):
            first, second, third = self.apps(target.parent, "A-1", "B-1", "C-1")
            mine = emulator.claim(first)
            first_args = self.launched(state_dir, 5554)
            (state_dir / "booted").touch()
            mine_ready = emulator.claim(first)
            other = emulator.claim(second)
            second_args = self.launched(state_dir, 5556)
            other_ready = emulator.claim(second)
            waiting = emulator.claim(third)  # two emulators run: device.max_emulators (2) is reached
            first_stop = emulator.stop(first, grace=10)  # the third run still needs one: it stays open
            reused = emulator.claim(third)
            second_stop = emulator.stop(second, grace=10)  # nobody is left waiting: closed
            last = emulator.stop(third, grace=10)
            pool_left = emulator._read_pool()
        self.assertEqual((mine["status"], mine["serial"]), ("booting", "emulator-5554"))
        self.assertEqual(first_args[:2], ["-avd", "Pixel_9"])
        self.assertEqual((mine_ready["status"], mine_ready["serial"]), ("ready", "emulator-5554"))
        self.assertEqual((other["status"], other["serial"]), ("booting", "emulator-5556"))
        self.assertEqual(second_args[:2], ["-avd", "Small_Phone"])  # an AVD that is not running yet
        self.assertEqual((other_ready["status"], other_ready["serial"]), ("ready", "emulator-5556"))
        self.assertEqual(waiting["status"], "busy")
        self.assertEqual(set(waiting["holders"]), {"emulator-5554", "emulator-5556"})
        self.assertIn("A-1", waiting["holders"]["emulator-5554"])
        self.assertEqual(first_stop["status"], "left_running")
        self.assertIn("C-1", first_stop["reason"])
        self.assertEqual((reused["status"], reused["serial"]), ("ready", "emulator-5554"))
        self.assertEqual(second_stop["stopped"], ["emulator-5556"])
        self.assertEqual(last["stopped"], ["emulator-5554"])
        self.assertEqual(pool_left, [])

    def test_the_same_avd_starts_again_read_only_only_once_its_first_copy_booted(self) -> None:
        with FakeSdk(avds="Pixel_9") as (target, state_dir):
            first, second = self.apps(target.parent, "A-1", "B-1")
            emulator.claim(first)
            self.launched(state_dir, 5554)
            waiting = emulator.claim(second)  # two copies of one AVD booting at once kill the second
            started_too_early = (state_dir / "launch-5556.json").exists()
            (state_dir / "booted").touch()
            emulator.claim(second)
            args = self.launched(state_dir, 5556)
            emulator.stop(first, grace=10)
            emulator.stop(second, grace=10)
        self.assertEqual(waiting["status"], "busy")
        self.assertIn("still booting", waiting["reason"])
        self.assertFalse(started_too_early)
        self.assertEqual(args[:2], ["-avd", "Pixel_9"])
        self.assertIn("-read-only", args)

    def test_a_busy_configured_avd_falls_back_to_a_free_one(self) -> None:
        with FakeSdk() as (target, state_dir):
            first, second = self.apps(target.parent, "A-1", "B-1")
            for app in (first, second):
                (app / ".ai").mkdir(exist_ok=True)
                (app / ".ai/android-workflow.json").write_text(json.dumps({"device": {"avd": "Pixel_9"}}), encoding="utf-8")
            emulator.claim(first)
            self.launched(state_dir, 5554)
            (state_dir / "booted").touch()
            other = emulator.claim(second)
            args = self.launched(state_dir, 5556)
            emulator.stop(first, grace=10)
            emulator.stop(second, grace=10)
        self.assertEqual(args[:2], ["-avd", "Small_Phone"])
        self.assertIn("-read-only", args)  # every workflow emulator: a copy of it may start later
        self.assertTrue(any("Pixel_9" in item and "Small_Phone" in item for item in other["warnings"]))

    def test_an_emulator_stuck_booting_fails_is_closed_and_another_avd_starts(self) -> None:
        from android_workflow import decide

        with FakeSdk() as (target, state_dir):
            (app,) = self.apps(target.parent, "A-1")
            first = emulator.claim(app)
            self.launched(state_dir, 5554)
            (state_dir / "launch-5554.json").unlink()
            time.sleep(0.6)
            with mock.patch.object(emulator, "_stall_limit", return_value=0.5):
                seen = emulator.status(app)  # adb lists it, its process runs, it never boots
                serial, waiting, _ = decide._device_for(app, run_dir(app), record=True)
            killed = (state_dir / "kill-5554").exists()
            relaunched = self.launched(state_dir, 5554)
            emulator.stop(app, grace=10)
        self.assertEqual((first["status"], first["avd"]), ("booting", "Pixel_9"))
        self.assertEqual(seen["status"], "failed")
        self.assertIn("has not finished booting", seen["reason"])
        self.assertTrue(killed)
        self.assertIsNone(serial)
        self.assertTrue(waiting["why"].startswith(decide.BOOTING))  # a new lease, not hours of "booting"
        self.assertEqual(relaunched[:2], ["-avd", "Small_Phone"])  # the AVD that failed is avoided

    def test_stop_never_closes_an_emulator_another_run_holds_or_started(self) -> None:
        with FakeSdk() as (target, state_dir):
            first, second, third = self.apps(target.parent, "A-1", "B-1", "C-1")
            emulator.claim(first)
            self.launched(state_dir, 5554)
            emulator.claim(second)
            self.launched(state_dir, 5556)
            (state_dir / "booted").touch()
            from android_workflow.locks import release, unwant

            release(run_dir(second))  # B-1 gave its lease back but is not stopping
            unwant(run_dir(second))
            stopped_first = emulator.stop(first, grace=10)
            stopped_third = emulator.stop(third, grace=10)  # holds nothing: closes nothing
            alive = (state_dir / "kill-5556").exists()
            emulator.stop(second, grace=10)
        self.assertEqual(stopped_first["stopped"], ["emulator-5554"])
        self.assertEqual(stopped_third["status"], "left_running")
        self.assertIn("not this run's device", stopped_third["reason"])
        self.assertFalse(alive)

    def test_stop_refuses_an_emulator_another_run_holds(self) -> None:
        with FakeSdk() as (target, state_dir):
            first, second = self.apps(target.parent, "A-1", "B-1")
            emulator.claim(first)
            self.launched(state_dir, 5554)
            emulator.claim(second)
            self.launched(state_dir, 5556)
            result = emulator.stop(first, grace=10)
            killed_other = (state_dir / "kill-5556").exists()
            emulator.stop(second, grace=10)
        self.assertEqual(result["stopped"], ["emulator-5554"])
        self.assertIn("B-1", result["refused"]["emulator-5556"])
        self.assertFalse(killed_other)

    @mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_DEDICATED_DEVICE": "0"})  # device.dedicated off
    def test_an_open_emulator_nobody_uses_is_reused_and_never_closed(self) -> None:
        with FakeSdk() as (target, state_dir):
            (state_dir / "devices").write_text("emulator-5560\tdevice\n", encoding="utf-8")
            (state_dir / "booted").touch()
            (app,) = self.apps(target.parent, "A-1")
            claimed = emulator.claim(app)
            stopped = emulator.stop(app, grace=10)
            launched = (state_dir / "launch.json").exists()
            killed = (state_dir / "kill-5560").exists()
        self.assertEqual((claimed["status"], claimed["serial"], claimed["leased"]), ("connected", "emulator-5560", True))
        self.assertFalse(launched)
        self.assertEqual(stopped["status"], "left_running")
        self.assertFalse(killed)

    def dedicate(self, *apps: Path, value: bool = True) -> None:
        for app in apps:
            (app / ".ai").mkdir(exist_ok=True)
            (app / ".ai/android-workflow.json").write_text(json.dumps({"device": {"dedicated": value}}), encoding="utf-8")

    def test_dedicated_never_uses_the_developers_emulator_or_phone_and_starts_its_own(self) -> None:
        with FakeSdk() as (target, state_dir):
            (state_dir / "devices").write_text("emulator-5560\tdevice\nR5CT123\tdevice\n", encoding="utf-8")
            (state_dir / "booted").touch()
            (app,) = self.apps(target.parent, "A-1")
            self.dedicate(app)
            claimed = emulator.claim(app)
            args = self.launched(state_dir, 5554)
            ready = emulator.claim(app)
            seen = emulator.status(app)
            stopped = emulator.stop(app, grace=10)
            killed_mine = (state_dir / "kill-5560").exists()
        self.assertEqual((claimed["status"], claimed["serial"], claimed["started_by_workflow"]),
                         ("booting", "emulator-5554", True))
        self.assertEqual(args[:2], ["-avd", "Pixel_9"])
        self.assertEqual((ready["status"], ready["serial"]), ("ready", "emulator-5554"))
        self.assertEqual(seen["serial"], "emulator-5554")
        self.assertEqual(stopped["stopped"], ["emulator-5554"])
        self.assertFalse(killed_mine)  # the developer's emulator stays open, untouched

    def test_dedicated_reuses_a_workflow_emulator_another_run_gave_back(self) -> None:
        with FakeSdk() as (target, state_dir):
            (state_dir / "devices").write_text("emulator-5560\tdevice\n", encoding="utf-8")
            first, second = self.apps(target.parent, "A-1", "B-1")
            self.dedicate(first, second)
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_DEDICATED_DEVICE": ""}):
                emulator.claim(first)
                self.launched(state_dir, 5554)
                (state_dir / "booted").touch()
                emulator.claim(first)
                with mock.patch.object(emulator, "_max_emulators", return_value=1):
                    busy = emulator.claim(second)  # the developer's 5560 is free, but never ours
                    emulator.stop(first, grace=10)  # B-1 still wants a device: 5554 stays open for it
                    reused = emulator.claim(second)
                emulator.stop(second, grace=10)
        self.assertEqual(busy["status"], "busy")
        self.assertTrue(busy["dedicated"])
        self.assertEqual((reused["status"], reused["serial"]), ("ready", "emulator-5554"))

    def test_the_environment_switches_dedicated_on_and_off(self) -> None:
        with FakeSdk() as (target, _):
            (app,) = self.apps(target.parent, "A-1")
            self.assertTrue(emulator.dedicated(app))  # on by default
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_DEDICATED_DEVICE": "0"}):
                self.assertFalse(emulator.dedicated(app))
            self.dedicate(app, value=False)
            self.assertFalse(emulator.dedicated(app))
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_DEDICATED_DEVICE": "1"}):
                self.assertTrue(emulator.dedicated(app))

    def test_a_leased_emulator_that_died_is_replaced(self) -> None:
        with FakeSdk() as (target, state_dir):
            (app,) = self.apps(target.parent, "A-1")
            first = emulator.claim(app)
            self.launched(state_dir, 5554)
            (state_dir / "launch-5554.json").unlink()
            (state_dir / "kill-5554").touch()
            deadline = time.time() + 10
            while time.time() < deadline and emulator._pid_alive(first["pid"]):
                time.sleep(0.05)
            (state_dir / "kill-5554").unlink()
            again = emulator.claim(app)
            relaunched = self.launched(state_dir, 5554)
            emulator.stop(app, grace=10)
        self.assertNotEqual(first["pid"], again["pid"])
        self.assertEqual((again["status"], again["serial"]), ("booting", "emulator-5554"))
        self.assertEqual(relaunched[:2], ["-avd", "Pixel_9"])

    def test_next_starts_an_emulator_instead_of_skipping_the_device(self) -> None:
        from android_workflow import decide

        with FakeSdk() as (target, state_dir):
            (app,) = self.apps(target.parent, "A-1")
            serial, waiting, reason = decide._device_for(app, run_dir(app), record=True)
            self.launched(state_dir, 5554)
            (state_dir / "booted").touch()
            ready, none, _ = decide._device_for(app, run_dir(app), record=True)
            emulator.stop(app, grace=10)
        self.assertIsNone(serial)
        self.assertEqual((waiting["next"], waiting["command"]), ("wait_device", "CLI emulator --target TARGET --wait"))
        self.assertTrue(waiting["why"].startswith(decide.BOOTING))
        self.assertEqual((ready, none), ("emulator-5554", None))

    @mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_DEDICATED_DEVICE": "0"})  # device.dedicated off
    def test_an_unauthorized_phone_is_reported_at_once(self) -> None:
        with FakeSdk() as (target, state_dir):
            (state_dir / "devices").write_text("R5CT123\tunauthorized\n", encoding="utf-8")
            began = time.time()
            result, code = emulator.dispatch_emulator(target, emulator_args(wait=True))
            took = time.time() - began
            launched = (state_dir / "launch.json").exists()
        self.assertEqual((result["status"], code), ("unauthorized", 1))
        self.assertIn("USB debugging", result["reason"])
        self.assertLess(took, 5)
        self.assertFalse(launched)

    def test_an_emulator_that_dies_while_booting_is_reported(self) -> None:
        with FakeSdk() as (target, state_dir):
            started = emulator.start(target)
            deadline = time.time() + 10
            while time.time() < deadline and not (state_dir / "launch.json").exists():
                time.sleep(0.05)
            (state_dir / "kill").touch()
            result = emulator.wait(target, timeout=10, poll=0.05)
        self.assertEqual(started["status"], "booting")
        self.assertEqual(result["status"], "failed")
        self.assertIn("exited while booting", result["reason"])


if __name__ == "__main__":
    unittest.main()


class ExplicitAvdTests(unittest.TestCase):
    def pick(self, avd, running=(), booting=()):
        from unittest import mock

        from android_workflow import emulator

        pool = [{"avd": name, "serial": f"emulator-{index}", "command": ["emulator", "-read-only"]}
                for index, name in enumerate(running)]
        with mock.patch.object(emulator, "list_avds", return_value=["Pixel_Tablet", "MF2380_api29"]), \
                mock.patch.object(emulator, "_read_pool", return_value=pool), \
                mock.patch.object(emulator, "devices", return_value=[]), \
                mock.patch.object(emulator, "_running_avds", return_value=set()), \
                mock.patch.object(emulator, "_failures", return_value={}), \
                mock.patch.object(emulator, "_overrides", return_value={}), \
                mock.patch.object(emulator, "_booted", side_effect=lambda _adb, serial: serial not in {
                    f"emulator-{running.index(name)}" for name in booting}):
            return emulator._pick_avd(Path("/app"), "adb", "emulator", avd)

    def test_an_avd_asked_for_by_name_is_never_swapped(self) -> None:
        self.assertEqual(self.pick("Pixel_Tablet")[:2], ("Pixel_Tablet", False))
        self.assertEqual(self.pick("Pixel_Tablet", running=("Pixel_Tablet",))[:2], ("Pixel_Tablet", True))
        self.assertIsNone(self.pick("Pixel_Tablet", running=("Pixel_Tablet",), booting=("Pixel_Tablet",))[0])

    def test_no_copy_of_an_avd_that_runs_writable(self) -> None:
        from unittest import mock

        from android_workflow import emulator

        with mock.patch.object(emulator, "list_avds", return_value=["Pixel_Tablet", "MF2380_api29"]), \
                mock.patch.object(emulator, "_read_pool", return_value=[
                    {"avd": "MF2380_api29", "serial": "emulator-5556", "command": ["emulator"]}]), \
                mock.patch.object(emulator, "devices", return_value=[{"serial": "emulator-5554", "state": "device"},
                                                                     {"serial": "emulator-5556", "state": "device"}]), \
                mock.patch.object(emulator, "_running_avds",
                                  side_effect=lambda _adb, serials: {"Pixel_Tablet"} if "emulator-5554" in serials else set()), \
                mock.patch.object(emulator, "_failures", return_value={}), \
                mock.patch.object(emulator, "_overrides", return_value={}), \
                mock.patch.object(emulator, "_booted", return_value=True):
            named = emulator._pick_avd(Path("/app"), "adb", "emulator", "Pixel_Tablet")  # opened by the developer
            pooled = emulator._pick_avd(Path("/app"), "adb", "emulator", "MF2380_api29")  # a pool one from before
            either = emulator._pick_avd(Path("/app"), "adb", "emulator", None)
        for chosen, _, warnings in (named, pooled, either):
            self.assertIsNone(chosen)
            self.assertIn("writable", warnings[0])


class AvdRankTests(unittest.TestCase):
    """Phones before tablets, `device.avd` (a name or a list) first, a new AVD found with no config."""

    def home(self, folder, avds):
        root = Path(folder)
        for name, (width, height, density, tag) in avds.items():
            (root / f"{name}.avd").mkdir()
            (root / f"{name}.avd" / "config.ini").write_text(
                f"hw.lcd.width={width}\nhw.lcd.height={height}\nhw.lcd.density={density}\ntag.id={tag}\n", encoding="utf-8")
            (root / f"{name}.ini").write_text(f"path={root / (name + '.avd')}\n", encoding="utf-8")
        return root

    AVDS = {"A_Tablet": (2560, 1600, 320, "google_apis"), "B_Phone": (1080, 2280, 440, "google_apis"),
            "C_Tv": (1920, 1080, 320, "android-tv"), "D_Phone": (720, 1280, 320, "google_apis"),
            "E_Phone_Play": (1280, 2856, 480, "google_apis_playstore")}

    def pick(self, folder, preferred=None, running=(), failed=()):
        from unittest import mock

        from android_workflow import emulator

        overrides = {} if preferred is None else {"avd": preferred}
        with mock.patch.dict("os.environ", {"ANDROID_AVD_HOME": str(self.home(folder, self.AVDS))}), \
                mock.patch.object(emulator, "list_avds", return_value=list(self.AVDS)), \
                mock.patch.object(emulator, "_read_pool", return_value=[
                    {"avd": name, "serial": f"emulator-{5554 + 2 * index}", "command": ["emulator", "-read-only"]}
                    for index, name in enumerate(running)]), \
                mock.patch.object(emulator, "devices", return_value=[]), \
                mock.patch.object(emulator, "_running_avds", return_value=set()), \
                mock.patch.object(emulator, "_booted", return_value=True), \
                mock.patch.object(emulator, "_failures", return_value={name: 1.0 for name in failed}), \
                mock.patch.object(emulator, "_overrides", return_value=overrides):
            return emulator._pick_avd(Path("/app"), "adb", "emulator", None)

    def test_kind_comes_from_the_avd_config(self) -> None:
        import tempfile
        from unittest import mock

        from android_workflow import emulator

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict("os.environ", {"ANDROID_AVD_HOME": str(self.home(folder, self.AVDS))}):
            kinds = {name: emulator.avd_kind(name) for name in [*self.AVDS, "Missing"]}
        self.assertEqual(kinds, {"A_Tablet": "tablet", "B_Phone": "phone", "C_Tv": "other", "D_Phone": "phone",
                                 "E_Phone_Play": "phone", "Missing": "phone"})

    def test_with_no_config_a_phone_opens_before_a_tablet(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.pick(folder), ("B_Phone", False, []))
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.pick(folder, running=("B_Phone", "D_Phone", "E_Phone_Play"))[:2], ("A_Tablet", False))

    def test_a_preference_list_comes_first_then_phones_before_tablets(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.pick(folder, preferred=["D_Phone", "A_Tablet"])[:2], ("D_Phone", False))
        with tempfile.TemporaryDirectory() as folder:
            chosen, read_only, warnings = self.pick(folder, preferred=["D_Phone", "A_Tablet"], running=("D_Phone",))
        self.assertEqual((chosen, read_only), ("A_Tablet", False))
        self.assertIn("'D_Phone' is already running", warnings[0])
        with tempfile.TemporaryDirectory() as folder:  # a single name, failed lately: the next phone, not the tablet
            self.assertEqual(self.pick(folder, preferred="A_Tablet", failed=("A_Tablet",))[0], "B_Phone")

    def test_a_play_store_phone_comes_after_the_other_phones(self) -> None:
        import tempfile
        from unittest import mock

        from android_workflow import emulator

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.dict("os.environ", {"ANDROID_AVD_HOME": str(self.home(folder, self.AVDS))}):
            ranked = emulator.rank_avds(["E_Phone_Play", "A_Tablet", "B_Phone", "C_Tv", "D_Phone"], [])
        self.assertEqual(ranked, ["B_Phone", "D_Phone", "E_Phone_Play", "A_Tablet", "C_Tv"])

    def test_an_emulator_adb_keeps_calling_unauthorized_is_given_up_after_a_minute(self) -> None:
        import time
        from unittest import mock

        from android_workflow import emulator

        record = {"serial": "emulator-5554", "avd": "E_Phone_Play"}
        with mock.patch.object(emulator, "_stall_limit", return_value=360.0):
            self.assertIsNone(emulator._stalled(Path("/app"), {**record, "started_at": time.time() - 30}, None,
                                                "unauthorized"))
            stuck = emulator._stalled(Path("/app"), {**record, "started_at": time.time() - 90}, None, "unauthorized")
            self.assertIn("unauthorized", stuck)
            self.assertIsNone(emulator._stalled(Path("/app"), {**record, "started_at": time.time() - 90}, None,
                                                "offline"))  # still booting: the stall limit applies

    def test_every_avd_running_starts_a_read_only_copy_of_the_first(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(self.pick(folder, preferred="D_Phone", running=tuple(self.AVDS))[:2], ("D_Phone", True))


class DeviceLaunchTests(unittest.TestCase):
    def test_pins_launch_cold_then_open_the_link(self) -> None:
        import json
        import subprocess
        import tempfile
        from unittest import mock

        from android_workflow import replay

        calls = []

        def fake(args, **_):
            calls.append(args[3:])
            out = "Applied pins: flag=true" if args[3:5] == ["logcat", "-d"] else "Status: ok"
            return subprocess.CompletedProcess(args, 0, out, "")

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)
            (target / ".ai").mkdir()
            (target / ".ai/android-workflow.json").write_text(json.dumps({"device": {
                "application_id": "com.app", "launch_activity": "com.app.Root", "pins_extra": "featureFlagPins",
                "pins_log_tag": "FeatureFlagPins"}}), encoding="utf-8")
            with mock.patch.object(replay, "device_budget_stop", return_value=None), \
                    mock.patch("android_workflow.emulator.adb_path", return_value="adb"), \
                    mock.patch.object(replay.subprocess, "run", side_effect=fake), \
                    mock.patch.object(replay.time, "sleep"):
                result = replay.launch_app(target, "emu-1", pins='{"android":{"flag":true}}', link="app://set/1")
        self.assertEqual(result["status"], "launched")
        self.assertEqual(calls[0], ["shell", "am", "force-stop", "com.app"])
        self.assertIn("--es featureFlagPins", calls[2][1])
        self.assertIn("-d app://set/1 com.app", calls[-1][1])
        self.assertEqual(result["pins"], "Applied pins: flag=true")

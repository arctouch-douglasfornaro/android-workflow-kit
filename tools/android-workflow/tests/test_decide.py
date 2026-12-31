"""Decisions the run's files answer: the level and the next action, made by code, not the model."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
# Machine-wide state (build slots, device leases, base checkouts): a throwaway folder, never the developer's.
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import contextlib
import io
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import decide
from android_workflow.cli import load_state, main, read_json, source_fingerprint
from android_workflow.decide import choose_level
from android_workflow.paths import run_dir
from test_workflow import AndroidProject, fake_gradle_project, gradle_calls

SCREEN = "app/src/main/java/com/example/ProfileScreen.kt"
NO_DEVICE = {"status": "no_device", "reason": "no device connected"}


def cli(*args: str) -> dict:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        main(list(args))
    text = out.getvalue()
    return json.loads(text[text.index("{"):]) if "{" in text else {}


def spec(**fields: object) -> dict:
    base = {"ticket": {"title": "Change ProfileScreen title", "description": ""}, "type": "chore", "surfaces": ["ui"],
            "risk": "low", "complexity": "low", "business_questions": [], "acceptance_criteria": []}
    return {**base, **fields}


CHANGE_SET = {"candidate_files": [{"path": SCREEN}, {"path": "app/src/test/java/com/example/ProfileScreenTest.kt"}]}


class DeviceReportStatusTests(unittest.TestCase):
    def test_the_verdict_is_read_from_the_status_heading_or_a_bare_first_line(self) -> None:
        from android_workflow.cli import device_report_status

        self.assertEqual(device_report_status("## Status: BLOCKED\n\nlogin wall\n## Device\nx"), "blocked")
        self.assertEqual(device_report_status("# Status\n\nPASS (flaky once)\n"), "pass")
        self.assertEqual(device_report_status("PASS\n\n## Device\nemulator"), "pass")
        self.assertEqual(device_report_status("\n**BLOCKED**: no device\n"), "blocked")
        self.assertEqual(device_report_status("Status: FAIL\n"), "fail")
        self.assertEqual(device_report_status("Device notes: a login wall?\n"), "")

    def test_anomalies_end_at_the_next_heading_and_never_include_the_timing_line(self) -> None:
        from android_workflow.cli import device_report_anomalies

        self.assertEqual(device_report_anomalies("## Status: PASS\n## Anomalies\nNone.\n## Evidence\nx.png\n"), [])
        self.assertEqual(device_report_anomalies("# Status\nPASS\n# Anomalies\nNone.\n\nTiming: install 3s\n"), [])
        self.assertEqual(device_report_anomalies("## Anomalies\n- a toast flashed\n### detail\nseen once\n## Evidence\n"),
                         ["- a toast flashed", "### detail", "seen once"])


class SurfaceTests(unittest.TestCase):
    def test_surfaces_split_on_any_separator_and_lowercase(self) -> None:
        from android_workflow.cli import parse_surfaces

        self.assertEqual(parse_surfaces("ui|Navigation; analytics ui"), ["ui", "navigation", "analytics"])
        self.assertEqual(parse_surfaces(["ui|domain"]), ["ui", "domain"])
        self.assertEqual(parse_surfaces(""), [])
        with self.assertRaisesRegex(ValueError, "unknown surface data"):
            parse_surfaces("data")

    def test_only_main_source_set_resources_manifest_and_composables_count_as_visible(self) -> None:
        from android_workflow.cli import device_visible_changes

        with __import__("tempfile").TemporaryDirectory() as temp:
            root = Path(temp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            files = {
                "app/src/main/res/values/strings.xml": "<resources/>",
                "app/src/free/AndroidManifest.xml": "<manifest/>",
                "app/src/main/java/com/example/Card.kt": "@Composable\nfun Card() {}\n",
                "app/src/main/java/com/example/Repo.kt": "class Repo\n",
                "app/src/test/java/com/example/CardTest.kt": "@Composable\nfun Fake() {}\n",
                "app/src/androidTest/res/values/strings.xml": "<resources/>",
            }
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text, encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "app/src/main/res"], check=True)  # the rest stays untracked
            self.assertEqual(sorted(device_visible_changes(root)), [
                "app/src/free/AndroidManifest.xml", "app/src/main/java/com/example/Card.kt",
                "app/src/main/res/values/strings.xml"])


class ReturnedTests(unittest.TestCase):
    def test_a_wait_tells_the_host_how_to_log_the_returned_agent(self):
        # Agents never log their own `completed`: the host runs this once the agent is back.
        # One call: `next --returned` logs the `completed` and answers the next step.
        self.assertEqual(decide._returned("Device", "<verdict>"),
                         'CLI next --target TARGET --returned Device --note "<verdict>" --tokens N')
        self.assertIn('--returned "Tech Lead"', decide._returned("Tech Lead", "<summary>"))
        self.assertTrue(decide._returned("Reviewer", "x", "CLI review next --target TARGET")
                        .startswith("CLI review next --target TARGET --returned Reviewer"))
        # Any other follow-up keeps the separate `log`.
        self.assertTrue(decide._returned("Device", "v", "CLI render verdict --target TARGET")
                        .startswith("CLI log --target TARGET --stage Device --status completed"))


class LevelTests(unittest.TestCase):
    def test_a_look_only_change_on_two_files_or_fewer_picks_express_by_itself(self) -> None:
        chosen = choose_level(spec(ticket={"title": "Change the save button color on ProfileScreen"}), CHANGE_SET)
        self.assertEqual((chosen["level"], chosen.get("express_auto")), ("express", True))
        self.assertIn("color", chosen["reasons"][0])

    def test_express_builds_no_base_unless_its_apk_is_cached(self) -> None:
        visible = {"route": ["T7"], "surfaces": ["ui"]}
        self.assertIn("CLI prebuild --target TARGET", decide._background(visible, False, target=Path("/nowhere")))
        express = {**visible, "level": "express"}
        with mock.patch.object(decide, "base_cached", return_value=False):
            self.assertNotIn("CLI prebuild --target TARGET", decide._background(express, False, target=Path("/x")))
        with mock.patch.object(decide, "base_cached", return_value=True):
            self.assertIn("CLI prebuild --target TARGET", decide._background(express, False, target=Path("/x")))

    def test_express_stays_allowed_but_unpicked_for_behavior_many_files_or_no_look_words(self) -> None:
        behavior = choose_level(spec(ticket={"title": "Show the save button color only when loading"}), CHANGE_SET)
        many = choose_level(spec(ticket={"title": "Change the button color"}), {"candidate_files": [
            {"path": f"app/src/main/java/com/example/Screen{i}.kt"} for i in range(3)]})
        plain = choose_level(spec(ticket={"title": "Add sharing to ProfileScreen"}), CHANGE_SET)
        for chosen in (behavior, many, plain):
            self.assertEqual((chosen["level"], chosen["express_allowed"], chosen.get("express_auto")),
                             ("standard", True, None))
        self.assertEqual(choose_level(spec(type="bug", ticket={"title": "Wrong button color"}), CHANGE_SET)["level"],
                         "standard")

    def test_a_bug_never_allows_express(self) -> None:
        self.assertFalse(choose_level(spec(type="bug"), CHANGE_SET)["express_allowed"])

    def test_an_open_business_question_never_allows_express(self) -> None:
        self.assertFalse(choose_level(spec(business_questions=[{"id": "q"}]), CHANGE_SET)["express_allowed"])

    def test_medium_risk_never_allows_express(self) -> None:
        self.assertFalse(choose_level(spec(risk="medium"), CHANGE_SET)["express_allowed"])

    def test_risky_surfaces_and_words_are_full(self) -> None:
        self.assertEqual(choose_level(spec(surfaces=["room_migration"]), CHANGE_SET)["level"], "full")
        self.assertEqual(choose_level(spec(ticket={"title": "ProfileScreen subscription banner"}), CHANGE_SET)["level"], "full")
        self.assertEqual(choose_level(spec(risk="high"), CHANGE_SET)["level"], "full")

    def test_a_planner_cannot_set_a_level_below_the_rules(self) -> None:
        with self.assertRaises(ValueError):
            decide.apply_level(spec(surfaces=["lifecycle"]), explicit="standard", planner=True)
        with self.assertRaises(ValueError):
            decide.apply_level(spec(type="bug"), explicit="express", planner=True)
        self.assertEqual(decide.apply_level(spec(), explicit="express", planner=True)["level"], "express")

    def test_a_risky_finding_raises_a_chosen_level_and_a_bug_leaves_express(self) -> None:
        current = {**spec(), "level": "standard", "level_source": "orchestrator"}
        current["surfaces"] = ["room_migration"]
        self.assertEqual(decide.apply_level(current)["level"], "full")
        current = {**spec(), "level": "express", "level_source": "orchestrator", "type": "bug"}
        self.assertEqual(decide.apply_level(current)["level"], "standard")

    def test_the_developer_flag_is_never_overridden(self) -> None:
        current = {**spec(surfaces=["lifecycle"]), "level": "express", "level_source": "flag"}
        self.assertEqual(decide.apply_level(current)["level"], "express")

    def test_a_level_from_the_rules_is_raised_but_never_lowered(self) -> None:
        current = {**spec(surfaces=["lifecycle"])}
        decide.apply_level(current)
        self.assertEqual(current["level"], "full")
        current["surfaces"] = ["ui"]
        decide.apply_level(current)
        self.assertEqual(current["level"], "full")


class RunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.project = AndroidProject()
        self.root = self.project.__enter__()
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen\n", encoding="utf-8")
        fake_gradle_project(self.root, {})
        self.target = str(self.root)
        self.device = mock.patch("android_workflow.emulator.status", return_value=NO_DEVICE)
        self.device.start()

    def tearDown(self) -> None:
        self.device.stop()
        self.project.__exit__(None, None, None)

    @property
    def rundir(self) -> Path:
        return run_dir(self.root)

    def start(self, *extra: str, title: str = "Change ProfileScreen title") -> dict:
        cli("start", "--target", self.target, "--id", "D-1", "--title", title, "--type", "chore", *extra)
        return read_json(self.rundir / "ticket-spec.json")

    def next(self, *extra: str) -> dict:
        return cli("next", "--target", self.target, *extra)

    def implement(self, body: str = "", premise: bool = False) -> None:
        """`premise`: the round also writes the `## Premise` a check red two rounds in a row asks for."""
        (self.root / SCREEN).write_text(f"package com.example\nclass ProfileScreen {{ {body} }}\n", encoding="utf-8")
        tested = "\n## Premise\n- Assumption: a\n- Would refute it: b\n- Result: c\n" if premise else ""
        (self.rundir / "implementation-notes.md").write_text("# Decisions\n\nDone.\n" + tested, encoding="utf-8")
        cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")

    def gate(self, status: str, steps: list | None = None) -> None:
        report = read_json(self.rundir / "gate-report.json")
        prior = list(report.get("prior_runs") or [])
        if report.get("status") == "failed":
            prior.append({"status": "failed", "steps": report.get("steps") or []})
        streak = (int(report.get("red_streak") or 0) + 1) if status == "failed" else 0
        report.update({"status": status, "fingerprint": source_fingerprint(self.root), "prior_runs": prior,
                       "red_streak": streak,
                       "steps": steps if steps is not None else [{"command": "./gradlew test", "outcome": status}]})
        (self.rundir / "gate-report.json").write_text(json.dumps(report), encoding="utf-8")

    def review(self, status: str, blocking: list | None = None) -> None:
        (self.rundir / "review.json").write_text(json.dumps({"schema_version": 1, "status": status, "blocking": blocking or [],
                                                         "concerns": [], "suggestions": []}), encoding="utf-8")
        cli("log", "--target", self.target, "--stage", "Reviewer", "--status", "completed", "--tokens", "1", "--note", status)

    def device_report(self, verdict: str, replayed: bool = True) -> None:
        (self.rundir / "device-report.md").write_text(f"# Status\n\n{verdict}\n\n# Device\n\nemulator\n" + "x" * 420,
                                                  encoding="utf-8")
        if replayed:  # what `CLI device replay` writes: a PASS stands on flows that replayed on this source
            (self.rundir / "replay.json").write_text(json.dumps({
                "status": "replayed", "fingerprint": source_fingerprint(self.root),
                "flows": [{"flow": "screen.yaml", "status": "passed"}]}), encoding="utf-8")
        cli("log", "--target", self.target, "--stage", "Device", "--status", "completed", "--tokens", "1", "--note", verdict)

    def bug(self, *extra: str) -> dict:
        return cli("start", "--target", self.target, "--id", "D-1", "--title", "ProfileScreen loses its title",
                   "--type", "bug", *extra)

    def planned_next(self) -> None:
        """The Planner is next, before any code, and its first round is no rework of the stop."""
        self.assertEqual(self.next("--dry-run")["agent"], "aw-planner")
        self.assertEqual(self.next()["agent"], "aw-planner")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "1 AC")
        self.assertNotIn("rework", read_json(self.rundir / "stage-metrics.json")["stages"]["T3"]["attempt_reasons"])

    def test_a_bug_with_no_reproduction_says_what_is_missing_and_how_to_save_it(self) -> None:
        for extra in ((), ("--reproduction", "  ")):
            self.bug(*extra)
            answer = self.next()
            self.assertEqual(answer["next"], "ask_user")
            self.assertIn("`reproduction` in RUN/ticket-spec.json", answer["why"])
            self.assertIn('CLI update-spec --target TARGET --reproduction "…"', answer["then"])
        with contextlib.redirect_stderr(io.StringIO()) as said:
            self.assertEqual(main(["update-spec", "--target", self.target, "--reproduction", " "]), 2)
        self.assertIn("--reproduction is empty", said.getvalue())
        cli("update-spec", "--target", self.target, "--risk", "low")  # another field is no reproduction
        self.assertEqual(self.next()["next"], "ask_user")

    def test_a_reproduction_saved_by_update_spec_goes_on_to_the_plan(self) -> None:
        self.bug()
        self.assertEqual(self.next()["next"], "ask_user")
        cli("update-spec", "--target", self.target, "--reproduction", "Open the profile: no title")
        self.assertEqual(load_state(self.root)["status"], "awaiting_host")
        cli("update-spec", "--target", self.target, "--reproduction", "Open the profile from Settings: no title")
        spec = read_json(self.rundir / "ticket-spec.json")
        self.assertEqual(spec["reproduction"], "Open the profile from Settings: no title")
        self.assertFalse(spec.get("planner_updated"))
        self.planned_next()

    def test_an_invalid_spec_cannot_release_the_reproduction_gate(self) -> None:
        self.bug()
        path = self.rundir / "ticket-spec.json"
        state = (self.rundir / "run-state.json").read_bytes()
        for contents in (None, path.read_bytes().rstrip()[:-1], b"{}"):
            with self.subTest(contents=contents):
                if contents is None:
                    path.unlink()
                else:
                    path.write_bytes(contents)
                with contextlib.redirect_stderr(io.StringIO()) as said:
                    self.assertEqual(main(["next", "--target", self.target]), 2)
                self.assertIn("ticket-spec.json", said.getvalue())
                self.assertEqual(path.read_bytes() if path.exists() else None, contents)
                self.assertEqual((self.rundir / "run-state.json").read_bytes(), state)

    def test_a_reproduction_saved_by_a_second_start_goes_on_to_the_plan(self) -> None:
        self.bug()
        again = self.bug("--reproduction", "Open the profile: no title")
        self.assertEqual((again["resumed"], again["status"]), (True, "awaiting_host"))
        self.assertEqual(self.bug("--reproduction", " ")["status"], "awaiting_host")  # a blank one replaces nothing
        self.assertEqual(read_json(self.rundir / "ticket-spec.json")["reproduction"], "Open the profile: no title")
        self.planned_next()

    def test_a_run_already_stuck_with_its_reproduction_saved_goes_on(self) -> None:
        self.bug()
        path = self.rundir / "ticket-spec.json"  # what `update-spec` used to leave
        path.write_text(json.dumps({**read_json(path), "reproduction": "Open it", "planner_updated": True}), encoding="utf-8")
        before = (self.rundir / "run-state.json").read_text()
        self.assertEqual(self.next("--dry-run")["agent"], "aw-planner")
        self.assertEqual((self.rundir / "run-state.json").read_text(), before)
        self.planned_next()

    def test_a_plan_written_before_the_reproduction_was_saved_is_kept(self) -> None:
        self.bug()
        cli("update-spec", "--target", self.target, "--acceptance", "the title shows")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "1 AC")
        self.assertEqual(self.next()["next"], "ask_user")
        cli("update-spec", "--target", self.target, "--reproduction", "Open the profile: no title")
        self.assertEqual(self.next()["agent"], "aw-implementer")

    def test_the_level_is_written_at_start_and_a_flag_wins(self) -> None:
        self.assertEqual(self.start()["level"], "express")  # "Change ProfileScreen title": look-only, one file
        self.assertEqual(self.start("--level", "standard")["level_source"], "flag")
        self.assertEqual(self.start("--level", "standard")["level"], "standard")


    def test_the_cli_picks_express_itself_and_refuses_it_for_a_bug(self) -> None:
        self.start()
        answer = self.next()
        self.assertEqual(answer["next"], "update_spec")  # express, picked by code: no question to the orchestrator
        self.assertIn("--proofs", answer["command"])
        cli("start", "--target", self.target, "--id", "D-1", "--title", "Fix ProfileScreen", "--type", "bug",
            "--reproduction", "open it")
        with self.assertRaises(SystemExit):
            main(["next", "--target", self.target, "--level", "nope"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["next", "--target", self.target, "--level", "express"])
        self.assertNotEqual(code, 0)
        self.assertIn("not allowed", out.getvalue())

    def test_standard_chosen_spawns_the_planner(self) -> None:
        self.start()
        self.assertEqual(self.next("--level", "standard")["agent"], "aw-planner")

    def test_express_records_the_ac_first_then_spawns_the_implementer(self) -> None:
        self.start("--level", "express")
        self.assertEqual(self.next()["next"], "update_spec")
        cli("update-spec", "--target", self.target, "--acceptance", "title is bigger", "--surfaces", "domain")
        answer = self.next()
        self.assertEqual((answer["next"], answer["agent"], answer["logged"]), ("spawn", "aw-implementer", "Implementer started"))
        self.assertEqual(self.next()["next"], "wait")

    def test_standard_spawns_the_planner_first(self) -> None:
        self.start("--risk", "medium", title="Make the profile title bigger")
        answer = self.next()
        self.assertEqual((answer["next"], answer["agent"]), ("spawn", "aw-planner"))
        self.assertEqual(self.next()["next"], "wait")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "ready", "--tokens", "1")
        self.assertEqual(self.next()["agent"], "aw-implementer")

    def test_the_planner_level_survives_a_restart(self) -> None:
        self.start(title="Make the profile title bigger")
        cli("update-spec", "--target", self.target, "--level", "full", "--surfaces", "domain")
        self.assertEqual(self.start(title="Make the profile title bigger")["level"], "full")

    def test_update_spec_refuses_express_for_a_bug(self) -> None:
        self.start("--type", "bug", "--reproduction", "tap it")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["update-spec", "--target", self.target, "--level", "express"])
        self.assertNotEqual(code, 0)

    def checked(self) -> None:
        self.start("--level", "express")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
        self.next()
        self.implement("val a = 1")

    def test_gate_and_reviewer_run_together_then_finish(self) -> None:
        self.checked()
        answer = self.next()
        self.assertEqual((answer["next"], answer["run"], answer["mode"]), ("checks", ["gate", "reviewer"], "full"))
        self.gate("passed")
        self.assertEqual(self.next()["next"], "wait")  # the Reviewer was logged as started
        self.review("approved")
        answer = self.next()
        self.assertEqual((answer["next"], answer["command"]), ("finish", "CLI finish --target TARGET"))

    def test_a_composable_change_on_a_route_without_device_puts_the_device_back(self) -> None:
        self.start("--level", "express")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
        self.assertNotIn("T7", read_json(self.rundir / "ticket-spec.json")["route"])
        self.next()
        (self.root / SCREEN).write_text("package com.example\n@Composable\nfun ProfileScreen() {}\n", encoding="utf-8")
        (self.rundir / "implementation-notes.md").write_text("# Decisions\n\nDone.\n", encoding="utf-8")
        cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")
        self.next()
        spec = read_json(self.rundir / "ticket-spec.json")
        self.assertIn("T7", spec["route"])
        self.assertEqual((spec["surfaces"], spec["device_from_diff"]), (["ui"], [SCREEN]))
        self.assertIn("diff changes what a user sees", (self.rundir / "stage-log.md").read_text())

    def test_a_logic_only_change_keeps_a_route_without_device(self) -> None:
        self.checked()
        self.next()
        self.assertNotIn("T7", read_json(self.rundir / "ticket-spec.json")["route"])

    def test_no_device_keeps_a_composable_change_off_the_device(self) -> None:
        self.start("--level", "express", "--no-device")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
        self.next()
        (self.root / SCREEN).write_text("package com.example\n@Composable\nfun ProfileScreen() {}\n", encoding="utf-8")
        self.next()
        self.assertNotIn("T7", read_json(self.rundir / "ticket-spec.json")["route"])

    def test_update_spec_reads_piped_surfaces_and_refuses_unknown_ones(self) -> None:
        self.start()
        cli("update-spec", "--target", self.target, "--surfaces", "UI|analytics")
        spec = read_json(self.rundir / "ticket-spec.json")
        self.assertEqual(spec["surfaces"], ["ui", "analytics"])
        self.assertIn("T7", spec["route"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["update-spec", "--target", self.target, "--surfaces", "ui,data"])
        self.assertNotEqual(code, 0)
        self.assertIn("unknown surface data", out.getvalue())
        self.assertEqual(read_json(self.rundir / "ticket-spec.json")["surfaces"], ["ui", "analytics"])

    def test_one_fix_round_carries_gate_and_review_findings(self) -> None:
        self.checked()
        self.next()
        self.gate("failed")
        self.review("changes_requested", [{"id": "R1", "file": SCREEN}])
        answer = self.next()
        self.assertEqual((answer["next"], answer["agent"], answer["ids"]), ("spawn", "aw-implementer", ["G1", "R1"]))
        self.assertEqual(sorted(answer["read"]), ["gate-report.json", "review.json"])

    def test_a_new_untracked_non_code_file_under_src_is_the_change(self) -> None:
        # A journey or other resource the Implementer adds in a new folder: git shows only `?? folder/`.
        self.start("--level", "express")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
        self.next()
        journey = self.root / "app/src/journeys/flow/new_flow.journey.xml"
        journey.parent.mkdir(parents=True)
        journey.write_text("<journey/>\n", encoding="utf-8")
        (self.rundir / "implementation-notes.md").write_text("# Decisions\n\nDone.\n", encoding="utf-8")
        answer = cli("next", "--target", self.target, "--returned", "Implementer", "--note", "done")
        self.assertNotIn("no diff", json.dumps(answer))
        self.assertNotEqual((answer.get("next"), answer.get("agent")), ("spawn", "aw-implementer"))

    def test_a_partial_device_check_runs_again_when_the_developer_says_so(self) -> None:
        from android_workflow.decide import device_again_asked, mark_device_again

        self.start()
        report = self.rundir / "device-report.md"
        report.write_text("## Verdict\nPARTIAL\n", encoding="utf-8")
        with mock.patch("android_workflow.cli.recorded_verdict", return_value="partial"), \
                mock.patch("android_workflow.decide._mark_state") as marked:
            result = mark_device_again(self.root, self.rundir)
        self.assertEqual(result["status"], "again")
        sig = marked.call_args.args[2]
        self.assertTrue(device_again_asked(self.rundir, {"device_again": sig}))
        report.write_text("## Verdict\nPARTIAL\nround 2\n", encoding="utf-8")  # the Device's next round
        self.assertFalse(device_again_asked(self.rundir, {"device_again": sig}))
        options = decide._partial_options()
        self.assertTrue(options["again"].startswith("CLI device again --target TARGET"))

    def test_a_reviewer_that_returns_without_review_json_is_resumed(self) -> None:
        self.checked()
        self.assertIn("reviewer", self.next()["run"])  # logs the Reviewer started
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["log", "--target", self.target, "--stage", "Reviewer", "--status", "completed", "--note", "ok"])
        self.assertNotEqual(code, 0)
        self.assertIn("resume aw-reviewer", out.getvalue())
        answer = self.next()
        self.assertEqual((answer["next"], answer["agent"], answer["resume"]), ("spawn", "aw-reviewer", True))
        self.review("approved")  # written now: accepted, and `next` moves on
        self.assertNotIn("missing_artifact", read_json(self.rundir / "run-state.json")["stages"]["T6"])

    def test_a_review_of_an_older_tree_is_refused(self) -> None:
        self.checked()
        answer = self.next()
        self.assertTrue(answer["tree"])  # the Reviewer copies it into review.json as `reviewed_tree`
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen { val b = 2 }\n", encoding="utf-8")
        (self.rundir / "review.json").write_text(json.dumps({"schema_version": 1, "status": "approved",
                                                             "reviewed_tree": answer["tree"]}), encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["log", "--target", self.target, "--stage", "Reviewer", "--status", "completed"])
        self.assertNotEqual(code, 0)
        self.assertIn("review.json is stale", out.getvalue())
        self.assertIn(SCREEN, out.getvalue())
        resumed = self.next()
        self.assertEqual((resumed["agent"], resumed["resume"]), ("aw-reviewer", True))
        # Whitespace only (the formatter) since the tree it names: accepted.
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen {  val a = 1  }\n", encoding="utf-8")
        (self.rundir / "review.json").write_text(json.dumps({"schema_version": 1, "status": "approved",
                                                             "reviewed_tree": answer["tree"]}), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["log", "--target", self.target, "--stage", "Reviewer", "--status", "completed"]), 0)

    def test_without_its_own_tree_the_review_is_checked_against_the_round_start(self) -> None:
        self.checked()
        self.next()  # the Reviewer starts on this tree
        self.implement("val c = 3")  # the code moves while it reads
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            self.review("approved")
        self.assertEqual(read_json(self.rundir / "run-state.json")["stages"]["T6"]["status"], "started")

    def test_an_artifact_from_before_the_round_started_is_refused(self) -> None:
        self.checked()
        self.gate("failed")
        self.review("approved")
        self.assertEqual(self.next()["mode"], "fix")
        notes = self.rundir / "implementation-notes.md"
        os.utime(notes, (notes.stat().st_mtime - 60,) * 2)  # written by the first round, not this one
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["log", "--target", self.target, "--stage", "Implementer", "--status", "completed"])
        self.assertNotEqual(code, 0)
        self.assertIn("not written in this round", out.getvalue())

    def test_a_stub_or_template_only_pr_description_cannot_complete_delivery(self) -> None:
        from android_workflow.cli import is_stub_pr_body, short_pr_body

        ticket = {"ticket": {"title": "Change ProfileScreen title", "description": "Bigger."}}
        template = "## What\n\n<!-- describe the change -->\n\n## Checklist\n\n- [ ] Tests\n"
        self.assertTrue(is_stub_pr_body(short_pr_body(ticket), ticket))
        self.assertTrue(is_stub_pr_body("## What\n\n## Checklist\n\n- [x] Tests\n", ticket, template))
        self.assertFalse(is_stub_pr_body("## What\n\nThe title is 24sp now.\n\n- [ ] Tests\n", ticket, template))
        self.checked()
        (self.rundir / "pr-description.md").write_text(short_pr_body(read_json(self.rundir / "ticket-spec.json")),
                                                     encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["log", "--target", self.target, "--stage", "Delivery", "--status", "completed"])
        self.assertNotEqual(code, 0)
        self.assertIn("resume aw-delivery", out.getvalue())

    def test_a_fix_round_that_changes_nothing_opens_a_draft_instead_of_looping(self) -> None:
        self.checked()
        self.gate("failed")
        self.review("approved")
        self.assertEqual(self.next()["mode"], "fix")
        with (self.rundir / "implementation-notes.md").open("a", encoding="utf-8") as notes:
            notes.write("\nG1 → nothing changed\n")  # the round's notes, but no code change
        cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")
        answer = self.next()  # nothing to change: the gate runs once more on the same source first
        self.assertEqual((answer["next"], answer.get("run")), ("checks", ["gate"]))
        self.assertEqual(self.next()["run"], ["gate"])  # asked again until it runs, never a fix round
        self.gate("failed")  # red again
        answer = self.next()
        self.assertIn("without changing the code", answer.get("draft", ""))

    def test_a_gate_red_for_a_stale_build_goes_on_when_its_rerun_passes(self) -> None:
        self.checked()
        self.gate("failed")
        self.review("approved")
        self.assertEqual(self.next()["mode"], "fix")
        with (self.rundir / "implementation-notes.md").open("a", encoding="utf-8") as notes:
            notes.write("\nG1 → stale build dir, lint passes after recompiling: nothing changed\n")
        cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")
        self.assertEqual(self.next()["run"], ["gate"])
        self.gate("passed")
        answer = self.next()
        self.assertNotIn("draft", answer)
        self.assertNotEqual(answer.get("mode"), "fix")

    def test_a_review_fix_round_that_changes_nothing_still_drafts_at_once(self) -> None:
        self.checked()
        self.gate("passed")
        self.review("changes_requested")
        self.assertEqual(self.next()["mode"], "fix")
        with (self.rundir / "implementation-notes.md").open("a", encoding="utf-8") as notes:
            notes.write("\nR1 → nothing changed\n")
        cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")
        self.assertIn("without changing the code", self.next().get("draft", ""))

    def test_a_fix_round_that_edits_only_a_doc_goes_back_to_review(self) -> None:
        readme = self.root / "app/README.md"
        readme.write_text("# App\n\nPaging rule.\n", encoding="utf-8")
        for args in (("init", "-q"), ("add", "-A"), ("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")):
            subprocess.run(["git", "-C", self.target, *args], check=True, capture_output=True)
        self.checked()
        readme.write_text("# App\n", encoding="utf-8")
        self.next()
        self.gate("passed")
        self.review("changes_requested", [{"id": "R1", "file": "app/README.md"}])
        self.assertEqual(self.next()["mode"], "fix")
        readme.write_text("# App\n\nPaging rule.\n", encoding="utf-8")
        with (self.rundir / "implementation-notes.md").open("a", encoding="utf-8") as notes:
            notes.write("\nR1 → app/README.md\n")
        cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")
        answer = self.next()
        self.assertNotIn("draft", answer)
        self.assertEqual((answer["next"], answer["mode"]), ("checks", "delta"))

    def test_the_same_check_red_two_rounds_in_a_row_asks_for_the_premise_first(self) -> None:
        tests_red = [{"command": "./gradlew test", "outcome": "failed", "failed_tasks": [":app:testDebugUnitTest"]}]
        lint_red = [{"command": "./gradlew lint", "outcome": "failed", "failed_tasks": [":app:lintDebug"]}]
        self.checked()
        self.next()
        self.gate("failed", tests_red)
        self.review("approved")
        first = self.next()
        self.assertEqual((first["mode"], first["checks"]), ("fix", ["gate::app:testDebugUnitTest"]))
        self.assertNotIn("premise", first)  # the change failed once: an ordinary fix round
        self.implement("val a = 2")
        self.review("approved")
        self.gate("failed", tests_red)
        second = self.next()
        self.assertEqual(second["premise"]["checks"], ["gate::app:testDebugUnitTest"])
        self.assertIn("test the premise first", second["why"])
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen { val a = 3 }\n", encoding="utf-8")
        (self.rundir / "implementation-notes.md").write_text("# Decisions\n\nTried again.\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1"])
        self.assertNotEqual(code, 0)
        self.assertIn("`Would refute it:`", out.getvalue())
        (self.rundir / "implementation-notes.md").write_text(
            "# Decisions\n\nTried again.\n\n## Premise\n- Assumption: the clock is UTC in tests\n"
            "- Would refute it: print TimeZone.getDefault() in the failing test\n- Result: it is America/Sao_Paulo\n",
            encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = main(["log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(read_json(self.rundir / "run-state.json")["stages"]["T4"]["status"], "completed")

    def test_a_different_red_check_is_an_ordinary_fix_round(self) -> None:
        self.checked()
        self.next()
        self.gate("failed", [{"command": "./gradlew test", "outcome": "failed", "failed_tasks": [":app:testDebugUnitTest"]}])
        self.review("approved")
        self.next()
        self.implement("val a = 2")
        self.review("approved")
        self.gate("failed", [{"command": "./gradlew lint", "outcome": "failed", "failed_tasks": [":app:lintDebug"]}])
        answer = self.next()
        self.assertEqual((answer["mode"], answer["checks"]), ("fix", ["gate::app:lintDebug"]))
        self.assertNotIn("premise", answer)

    def test_a_green_gate_resets_the_red_count(self) -> None:
        self.checked()
        self.review("approved")
        for value in range(2):
            self.gate("failed")
            self.next()
            self.implement(f"val a = {value + 2}", premise=True)
            self.review("approved")
        self.gate("passed")
        self.implement("val a = 9")
        self.review("approved")
        self.gate("failed")
        self.assertEqual(self.next()["mode"], "fix")  # one red after a green: a fix round, not a draft

    def test_a_pr_round_never_turns_into_a_draft(self) -> None:
        self.checked()
        self.gate("passed")
        self.review("approved")
        cli("finish", "--target", self.target)
        self.implement("val a = 5")  # a PR feedback round
        self.review("changes_requested", [{"id": "R1"}])
        self.gate("passed")
        self.next()
        self.implement("val a = 6")
        self.review("changes_requested", [{"id": "R1"}])
        self.gate("passed")
        answer = self.next()
        self.assertEqual(answer["next"], "ask_user")
        self.assertIn("push nothing", answer["question"])

    def test_a_third_red_gate_opens_a_draft(self) -> None:
        self.checked()
        self.review("approved")
        for round_number in range(3):
            self.gate("failed")
            if round_number < 2:
                self.assertEqual(self.next()["next"], "spawn")
                self.implement(f"val a = {round_number + 2}", premise=True)
                self.review("approved")
        answer = self.next()
        self.assertEqual(answer["next"], "finish")
        self.assertIn("--draft", answer["command"])

    def test_a_review_that_still_blocks_after_one_fix_opens_a_draft(self) -> None:
        self.checked()
        self.gate("passed")
        self.review("changes_requested", [{"id": "R1"}])
        self.assertEqual(self.next()["ids"], ["R1"])
        self.implement("val a = 2")
        answer = self.next()
        self.assertEqual((answer["mode"], answer["tier"], answer["fixed"]), ("delta", "standard", ["R1"]))
        self.gate("passed")
        self.review("changes_requested", [{"id": "R1"}])
        self.assertIn("--draft", self.next()["command"])

    def test_a_fix_that_adds_app_code_gets_a_strong_delta_review(self) -> None:
        self.checked()
        self.gate("passed")
        self.review("changes_requested", [{"id": "R1"}])
        self.assertEqual(self.next()["ids"], ["R1"])
        helper = self.root / SCREEN.replace("ProfileScreen.kt", "ProfileModal.kt")
        helper.write_text("package com.example\nobject ProfileModal\n", encoding="utf-8")
        test = self.root / "app/src/test/java/com/example/ProfileModalTest.kt"
        test.parent.mkdir(parents=True, exist_ok=True)
        test.write_text("package com.example\nclass ProfileModalTest\n", encoding="utf-8")
        self.implement("val a = 2")
        answer = self.next()
        self.assertEqual((answer["mode"], answer["tier"]), ("delta", "strong"))
        self.assertIn("ProfileModal.kt", answer["note"])
        self.assertNotIn("ProfileModalTest.kt", answer["note"])

    def test_a_fix_that_only_adds_a_test_keeps_the_standard_delta_review(self) -> None:
        self.checked()
        self.gate("passed")
        self.review("changes_requested", [{"id": "R1"}])
        self.next()
        test = self.root / "app/src/test/java/com/example/ProfileScreenTest.kt"
        test.parent.mkdir(parents=True, exist_ok=True)
        test.write_text("package com.example\nclass ProfileScreenTest\n" + "// line\n" * 60, encoding="utf-8")
        self.implement("val a = 2")
        answer = self.next()
        self.assertEqual((answer["mode"], answer["tier"]), ("delta", "standard"))

    def test_app_code_paths(self) -> None:
        self.assertTrue(decide._is_app_code("features/x/src/main/java/A.kt"))
        self.assertTrue(decide._is_app_code("app/src/debug/java/A.java"))
        self.assertFalse(decide._is_app_code("features/x/src/test/java/ATest.kt"))
        self.assertFalse(decide._is_app_code("features/x/src/androidTest/java/ATest.kt"))
        self.assertFalse(decide._is_app_code("features/x/src/testDebug/java/ATest.kt"))
        self.assertFalse(decide._is_app_code("features/x/src/main/res/values/strings.xml"))

    def test_a_new_blocker_found_by_the_delta_review_gets_one_more_round(self) -> None:
        self.checked()
        self.gate("passed")
        self.review("changes_requested", [{"id": "R1"}])
        self.assertEqual(self.next()["ids"], ["R1"])
        self.implement("val a = 2")
        self.next()
        self.gate("passed")
        self.review("changes_requested", [{"id": "R2"}])  # R1 is fixed; the delta found something else
        self.assertEqual(self.next()["ids"], ["R2"])
        self.implement("val a = 3")
        self.next()
        self.gate("passed")
        self.review("changes_requested", [{"id": "R3"}])  # never more than two fix rounds
        self.assertIn("--draft", self.next()["command"])

    def test_the_planner_questions_pause_the_run_and_the_answers_rerun_the_planner(self) -> None:
        self.start("--risk", "medium", title="Make the profile title bigger")
        self.assertEqual(self.next()["agent"], "aw-planner")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain",
            "--question", "Which label?|Which set?")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "questions", "--tokens", "1")
        answer = self.next()
        self.assertEqual((answer["next"], answer["question"]["question"]), ("ask_user", "Which label?"))
        cli("resume", "--target", self.target, "--question-id", answer["question"]["id"], "--answer", "Star")
        second = self.next()["question"]
        self.assertEqual(second["question"], "Which set?")
        state = cli("resume", "--target", self.target, "--question-id", second["id"], "--answer", "415")
        self.assertEqual(state["status"], "awaiting_host")
        answer = self.next()
        self.assertEqual((answer["agent"], [item["answer"] for item in answer["answers"]]), ("aw-planner", ["Star", "415"]))
        cli("update-spec", "--target", self.target, "--acceptance", "Show the Star label for set 415")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "ready", "--tokens", "1")
        self.assertEqual(self.next()["agent"], "aw-implementer")

    def test_a_device_report_older_than_the_last_replay_is_refused(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            report = self.rundir / "device-report.md"
            report.write_text("# Status\n\nPARTIAL\n\n# Device\n\nemulator\n" + "x" * 420, encoding="utf-8")
            (self.rundir / "replay.json").write_text(json.dumps({
                "status": "replayed", "fingerprint": source_fingerprint(self.root),
                "flows": [{"flow": "screen.yaml", "status": "passed"}]}), encoding="utf-8")
            os.utime(report, (report.stat().st_mtime - 120,) * 2)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = main(["log", "--target", self.target, "--stage", "Device", "--status", "completed", "--note", "PARTIAL"])
            self.assertNotEqual(code, 0)
            self.assertIn("newer than device-report.md", out.getvalue())

    def test_a_formatting_only_change_keeps_the_approved_review(self) -> None:
        self.checked()
        self.review("approved")
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen {  val a = 1  }\n", encoding="utf-8")
        self.gate("passed")
        answer = self.next()
        self.assertEqual(answer["next"], "finish")
        self.assertEqual(read_json(self.rundir / "run-state.json")["stages"]["T6"]["kept"], "formatting-only change")

    def test_a_real_change_after_approval_needs_a_delta_review(self) -> None:
        self.checked()
        self.review("approved")
        self.implement("val a = 2")
        self.gate("passed")
        answer = self.next()
        self.assertEqual((answer["next"], answer["run"], answer["mode"]), ("checks", ["reviewer"], "delta"))

    def visual_run(self) -> None:
        self.start("--level", "express")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "ui")
        self.next()
        self.implement("val a = 1")
        self.gate("passed")
        self.review("approved")

    def test_no_device_finishes_with_the_reason(self) -> None:
        self.visual_run()
        answer = self.next()
        self.assertEqual(answer["next"], "finish")
        self.assertIn('--skip-device "no device: no device connected"', answer["command"])
        self.assertIn("--no-device", self.next("--no-device")["command"])

    def test_finish_no_device_needs_the_developer_flag_or_their_words(self) -> None:
        self.visual_run()
        self.assertIn("--developer-said", self.next("--no-device")["command"])  # not on record: their words
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            refused = main(["finish", "--target", self.target, "--no-device"])
            claimed = main(["finish", "--target", self.target, "--skip-device", "the developer asked to skip it"])
        self.assertNotEqual(refused, 0)
        self.assertNotEqual(claimed, 0)
        self.assertIn("--developer-said", out.getvalue())
        self.assertEqual(read_json(self.rundir / "run-state.json")["status"], "running")
        cli("finish", "--target", self.target, "--no-device", "--developer-said", "skip the  device, I tested it")
        state = read_json(self.rundir / "run-state.json")
        self.assertEqual(state["stages"]["T7"]["reason"], 'the developer said: "skip the device, I tested it"')
        self.assertIn('the developer said: "skip the device, I tested it"',
                      (self.rundir / "stage-log.md").read_text(encoding="utf-8"))

    def test_the_developer_said_may_be_the_flag_itself(self) -> None:
        # The developer typed `--no-device`: their verbatim words start with a dash, and stay a value.
        self.visual_run()
        cli("finish", "--target", self.target, "--no-device", "--developer-said", "--no-device")
        state = read_json(self.rundir / "run-state.json")
        self.assertEqual(state["stages"]["T7"]["reason"], 'the developer said: "--no-device"')

    def test_start_no_device_is_recorded_and_lets_finish_skip(self) -> None:
        self.start("--level", "express", "--no-device")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "ui")
        self.next()
        self.implement("val a = 1")
        self.gate("passed")
        self.review("approved")
        self.assertEqual(self.next()["command"], "CLI finish --target TARGET --no-device")
        cli("finish", "--target", self.target, "--no-device")
        self.assertEqual(read_json(self.rundir / "run-state.json")["stages"]["T7"]["reason"],
                         "the developer asked for --no-device (start --no-device)")

    def test_a_long_wait_for_a_booting_device_asks_the_developer(self) -> None:
        self.visual_run()
        booting = {"status": "booting", "serial": "emulator-5558", "avd": "a", "started_by_workflow": True}
        with mock.patch("android_workflow.emulator.claim", return_value=booting):
            first = self.next()
            self.assertEqual(first["next"], "wait_device")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = main(["finish", "--target", self.target, "--skip-device", "no device: booting"])
            self.assertNotEqual(code, 0)  # the run is waiting for its emulator: not a skip
            lines = (self.rundir / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
            old = [dict(json.loads(line), at=json.loads(line)["at"] - 20 * 60) for line in lines]
            (self.rundir / "decisions.jsonl").write_text("".join(json.dumps(item) + "\n" for item in old), encoding="utf-8")
            asked = self.next()
            self.assertEqual(asked["next"], "ask_user")
            self.assertEqual(set(asked["options"]), {"wait", "skip"})
            self.assertIn("--developer-said", asked["options"]["skip"])
            self.assertEqual(self.next()["next"], "wait_device")  # the developer said wait: a new stretch

    def autonomy(self, **policy: object) -> None:
        path = self.root / ".ai" / "android-workflow.json"
        data = read_json(path) if path.is_file() else {}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**data, "autonomy": policy}), encoding="utf-8")

    def test_autonomous_waits_no_longer_than_the_limit_then_opens_a_draft_without_renders(self) -> None:
        self.visual_run()
        self.autonomy(level="autonomous")
        booting = {"status": "booting", "serial": "emulator-5558", "avd": "a", "started_by_workflow": True}
        with mock.patch("android_workflow.emulator.claim", return_value=booting):
            self.assertEqual(self.next()["next"], "wait_device")
            lines = (self.rundir / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
            old = [dict(json.loads(line), at=json.loads(line)["at"] - 20 * 60) for line in lines]
            (self.rundir / "decisions.jsonl").write_text("".join(json.dumps(item) + "\n" for item in old), encoding="utf-8")
            answer = self.next()
        self.assertEqual(answer["next"], "finish")
        self.assertIn("--draft", answer["command"])
        self.assertIn("no device became ready", answer["command"])

    def test_questions_default_takes_every_named_default_and_refuses_a_question_without_one(self) -> None:
        self.start("--risk", "medium", title="Make the profile title bigger")
        self.autonomy(questions="default")
        self.assertEqual(self.next()["agent"], "aw-planner")
        errors = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(errors):
            code = main(["update-spec", "--target", str(self.target), "--acceptance", "a", "--surfaces", "domain",
                         "--question", "Which label? (default: Star)|Which set?"])
        self.assertNotEqual(code, 0)
        self.assertIn("missing in: Which set?", errors.getvalue())
        self.assertNotEqual(read_json(self.rundir / "run-state.json").get("status"), "paused")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain",
            "--question", "Which label? (default: Star)|Which set? (default: 415)")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "questions", "--tokens", "1")
        answer = self.next()
        self.assertEqual((answer["agent"], [item["answer"] for item in answer["answers"]]), ("aw-planner", ["Star", "415"]))
        state = read_json(self.rundir / "run-state.json")
        self.assertEqual([item["answer"] for item in state["assumed"]], ["Star", "415"])

    def test_a_question_recorded_twice_is_kept_once_and_ids_never_skip(self) -> None:
        self.start("--risk", "medium", title="Make the profile title bigger")
        self.assertEqual(self.next()["agent"], "aw-planner")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain",
            "--question", "Which label?|Which set?|Which tab?")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain",
            "--question", "which  label?|Which color?")
        known = read_json(self.rundir / "ticket-spec.json")["business_questions"]
        self.assertEqual([(item["id"], item["question"]) for item in known],
                         [("business-1", "Which label?"), ("business-2", "Which set?"), ("business-3", "Which tab?"),
                          ("business-4", "Which color?")])

    def test_questions_ask_still_accepts_a_question_without_a_default(self) -> None:
        self.start("--risk", "medium", title="Make the profile title bigger")
        self.assertEqual(self.next()["agent"], "aw-planner")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain", "--question", "Which set?")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "questions", "--tokens", "1")
        answer = self.next()
        self.assertEqual((answer["next"], answer["question"]["question"]), ("ask_user", "Which set?"))

    def test_open_pr_ask_waits_for_the_developers_approval(self) -> None:
        self.visual_run()
        self.autonomy(open_pr="ask")
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            self.device_report("PASS")
            (self.rundir / "media/after").mkdir(parents=True, exist_ok=True)
            (self.rundir / "media/after/screen.png").write_bytes(b"png")
            self.next()
        cli("finish", "--target", self.target)
        asked = self.next()
        self.assertEqual((asked["next"], set(asked["options"])), ("ask_user", {"open", "hold"}))
        self.assertEqual(self.next()["next"], "ask_user")
        cli("approve", "--target", self.target, "deliver")
        self.assertEqual(self.next()["agent"], "aw-delivery")

    def test_start_autonomy_wins_over_the_project_file(self) -> None:
        self.start("--autonomy", "careful")
        self.autonomy(level="autonomous", merge="auto")
        policy = cli("autonomy", "--target", self.target)
        self.assertEqual((policy["level"], policy["sources"]["level"]), ("careful", "run"))
        self.assertEqual((policy["merge"], policy["sources"]["merge"]), ("ask", "run"))

    def test_a_connected_device_runs_the_device_agent_and_two_fails_open_a_draft(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            answer = self.next()
            self.assertEqual((answer["agent"], answer["mode"], answer["serial"]), ("aw-device", "after", "emu-1"))
            self.device_report("FAIL")
            self.assertEqual(self.next()["ids"], ["D1"])
            self.implement("val a = 2")
            self.gate("passed")
            self.review("approved")
            self.assertEqual(self.next()["agent"], "aw-device")
            self.device_report("FAIL")
            self.assertIn("--draft", self.next()["command"])

    def test_a_fail_on_device_errors_alone_replays_again_instead_of_a_fix_round(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()

            def device_errors() -> None:
                self.device_report("FAIL")
                (self.rundir / "replay.json").write_text(json.dumps({
                    "status": "failed", "phase": "after", "fingerprint": source_fingerprint(self.root),
                    "flows": [{"flow": "a.yaml", "status": "failed", "cause": "device"},
                              {"flow": "b.yaml", "status": "not_run"}]}), encoding="utf-8")

            device_errors()
            again = self.next()
            self.assertEqual((again["agent"], again["mode"]), ("aw-device", "after"))
            self.assertIn("device errors", again["note"])
            cli("log", "--target", self.target, "--stage", "Device", "--status", "started")
            self.assertEqual(self.next()["next"], "wait")
            device_errors()
            self.assertIn("--draft", self.next()["command"])

    def test_a_pass_on_byte_identical_variant_captures_is_refused(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            report = "# Status\n\nPASS\n\n# Device\n\nemulator\n" + "x" * 420
            (self.rundir / "device-report.md").write_text(report, encoding="utf-8")
            (self.rundir / "replay.json").write_text(json.dumps({
                "status": "replayed", "phase": "after", "fingerprint": source_fingerprint(self.root),
                "flows": [{"flow": "home.yaml", "status": "passed"}],
                "duplicate_captures": [["home-dark", "home-light"]]}), encoding="utf-8")
            os.utime(self.rundir / "replay.json", (time.time() - 60, time.time() - 60))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                refused = main(["log", "--target", self.target, "--stage", "Device", "--status", "completed",
                                "--tokens", "1", "--note", "PASS"])
            self.assertNotEqual(refused, 0)
            self.assertIn("home-dark, home-light", out.getvalue())
            (self.rundir / "device-report.md").write_text(
                report + "\nSame capture on purpose: home-dark, home-light — the screen has no themed colors\n",
                encoding="utf-8")
            cli("log", "--target", self.target, "--stage", "Device", "--status", "completed", "--tokens", "1",
                "--note", "PASS")

    def test_duplicate_captures_group_stills_by_their_bytes(self) -> None:
        from android_workflow.cli import unexplained_duplicates
        from android_workflow.replay import duplicate_captures

        folder = self.root / "after-shots"
        folder.mkdir()
        for name, data in {"home-light": b"A", "home-dark": b"A", "tablet": b"B", "phone": b"B", "detail": b"C"}.items():
            (folder / f"{name}.png").write_bytes(data)
        groups = duplicate_captures(folder)
        self.assertEqual(groups, [["home-dark", "home-light"], ["phone", "tablet"]])
        explained = "- Same capture on purpose: `phone`, `tablet` -- the layout has no large-screen variant\n"
        self.assertEqual(unexplained_duplicates({"duplicate_captures": groups}, explained), [["home-dark", "home-light"]])

    def test_a_fail_with_a_real_flow_failure_still_gets_its_fix_round(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            self.device_report("FAIL")
            (self.rundir / "replay.json").write_text(json.dumps({
                "status": "partial", "phase": "after", "fingerprint": source_fingerprint(self.root),
                "flows": [{"flow": "a.yaml", "status": "failed", "cause": "device"},
                          {"flow": "b.yaml", "status": "failed", "cause": "step"}]}), encoding="utf-8")
            self.assertEqual(self.next()["ids"], ["D1"])

    def spend_device(self, minutes: float) -> None:
        metrics = read_json(self.rundir / "stage-metrics.json")
        metrics["stages"].setdefault("T7", {})["wall_time_seconds"] = minutes * 60
        (self.rundir / "stage-metrics.json").write_text(json.dumps(metrics), encoding="utf-8")

    def set_device_budget(self, minutes: float) -> None:
        (self.root / ".ai").mkdir(exist_ok=True)
        (self.root / ".ai/android-workflow.json").write_text(json.dumps({"device": {"budget_minutes": minutes}}),
                                                             encoding="utf-8")

    def test_past_the_device_budget_a_fail_opens_a_draft_instead_of_a_fix_round(self) -> None:
        self.visual_run()
        self.set_device_budget(20)
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            self.device_report("FAIL")
            self.spend_device(21)
            answer = self.next()
        self.assertIn("--draft", answer["command"])
        self.assertIn("device budget is spent", answer["why"])

    def test_with_no_device_budget_a_long_device_run_still_gets_its_fix_round(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            self.device_report("FAIL")
            self.spend_device(120)
            self.assertIsNone(decide.device_stop(self.root, self.rundir))
            self.assertEqual(self.next()["ids"], ["D1"])

    def test_a_round_past_the_budget_keeps_the_device_through_the_grace(self) -> None:
        from android_workflow import replay

        self.visual_run()
        self.set_device_budget(20)
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
        self.spend_device(22)
        self.assertIsNone(replay.device_budget_stop(self.root))
        self.spend_device(20 + decide.DEVICE_BUDGET_GRACE_SECONDS / 60 + 1)
        self.assertEqual(replay.device_budget_stop(self.root)["status"], "budget_spent")

    def test_past_the_device_budget_no_device_round_starts_and_blocked_is_recorded(self) -> None:
        self.visual_run()
        self.set_device_budget(5)
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.assertEqual(self.next()["agent"], "aw-device")
            # The agent spent its time and came back with notes, no verdict.
            (self.rundir / "device-report.md").write_text("Stuck behind a login wall.\n", encoding="utf-8")
            # No verdict: `completed` is refused and the agent would be resumed, but the budget is spent.
            cli("log", "--target", self.target, "--stage", "Device", "--status", "completed", "--tokens", "1")
            self.assertTrue(read_json(self.rundir / "run-state.json")["stages"]["T7"].get("missing_artifact"))
            self.spend_device(6)
            answer = self.next()
        report = (self.rundir / "device-report.md").read_text(encoding="utf-8")
        self.assertIn("--draft", answer["command"])
        self.assertTrue(report.startswith("## Status: BLOCKED"))
        self.assertIn("5 min", report)
        self.assertEqual(read_json(self.rundir / "run-state.json")["stages"]["T7"]["verdict"], "blocked")
        self.assertIn("login wall", (self.rundir / "device-report.previous.md").read_text(encoding="utf-8"))

    def test_a_device_pass_finishes_and_delivery_follows(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            self.device_report("PASS")
            (self.rundir / "media/after").mkdir(parents=True, exist_ok=True)  # the after spawn made it
            (self.rundir / "media/after/screen.png").write_bytes(b"png")
            self.assertEqual(self.next()["command"], "CLI finish --target TARGET")
        cli("finish", "--target", self.target)
        self.assertEqual(self.next()["agent"], "aw-delivery")
        self.assertEqual(self.next()["next"], "wait")
        (self.rundir / "delivery.json").write_text(json.dumps({"pr": {"url": "u"}}), encoding="utf-8")
        self.assertEqual(self.next()["next"], "watch")
        self.assertEqual(self.next("--no-watch")["next"], "done")
        watch_path = self.rundir / "pr-watch.json"
        watch_path.write_text(json.dumps({"ended": "merged"}), encoding="utf-8")
        self.assertEqual(self.next()["next"], "watch")  # a restarted driver still needs to clean up
        watch_path.write_text(json.dumps({"ended": "merged", "cleanup_done": True}), encoding="utf-8")
        self.assertEqual(self.next()["next"], "done")
        missing = "`gh` is not logged in there: run `gh auth login --hostname scm.example.test`"
        (self.rundir / "delivery.json").write_text(json.dumps({"pr": {"status": "manual", "missing": missing}}), encoding="utf-8")
        answer = self.next()
        self.assertEqual(answer["next"], "done")  # nothing to watch
        self.assertIn(missing, answer["why"])
        self.assertIn("CLI deliver --target TARGET", answer["then"])

    def test_a_dry_run_never_writes_the_run_state(self) -> None:
        self.checked()
        self.review("approved")
        (self.root / SCREEN).write_text("package com.example\nclass ProfileScreen {  val a = 1  }\n", encoding="utf-8")
        self.gate("passed")
        before = (self.rundir / "run-state.json").read_text()
        self.assertEqual(self.next("--dry-run")["next"], "finish")
        self.assertEqual((self.rundir / "run-state.json").read_text(), before)

    def test_keep_device_closes_a_device_stage_next_had_started(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            self.device_report("PASS")
            (self.rundir / "media/after").mkdir(parents=True, exist_ok=True)  # the after spawn made it
            (self.rundir / "media/after/screen.png").write_bytes(b"png")
            cli("finish", "--target", self.target)
            self.implement("val a = 7")
            self.gate("passed")
            self.review("approved")
            self.assertEqual(self.next()["agent"], "aw-device")  # logged as started
            cli("finish", "--target", self.target, "--keep-device", "copy only")
            self.assertEqual(read_json(self.rundir / "run-state.json")["stages"]["T7"]["status"], "completed")

    def test_a_pr_round_without_a_device_change_finishes_keeping_the_device(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            cli("finish", "--target", self.target, "--draft", "no device PASS yet")
            self.implement("val a = 8")
            self.gate("passed")
            self.review("approved")
            (self.rundir / "pr-feedback.json").write_text(json.dumps(
                {"changes": [{"id": "PR-1", "what": "rename", "items": ["t1"], "device": False}]}), encoding="utf-8")
            answer = self.next()
            (self.rundir / "pr-feedback.json").write_text(json.dumps(
                {"changes": [{"id": "PR-1", "what": "copy", "items": ["t1"], "device": True}]}), encoding="utf-8")
            visible = self.next("--dry-run")
        self.assertEqual(answer["next"], "finish")
        self.assertIn("--keep-device", answer["command"])
        self.assertEqual(visible.get("agent"), "aw-device")

    def deliver(self) -> None:
        git = ["git", "-C", self.target]
        subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
        subprocess.run([*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "round"], check=True,
                       capture_output=True)
        sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        (self.rundir / "delivery.json").write_text(json.dumps({"committed": True, "sha": sha, "pr": {"url": "u"}}),
                                                   encoding="utf-8")

    def test_a_round_that_changes_only_tests_keeps_the_device(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            self.device_report("PASS")
            (self.rundir / "media/after").mkdir(parents=True, exist_ok=True)
            (self.rundir / "media/after/screen.png").write_bytes(b"png")
            cli("finish", "--target", self.target)
            self.deliver()
            test = self.root / "app/src/test/java/com/example/ProfileScreenTest.kt"
            test.write_text("package com.example\nclass ProfileScreenTest { val b = 2 }\n", encoding="utf-8")
            (self.root / "NOTES.md").write_text("a doc outside the app\n", encoding="utf-8")
            cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")
            checks = self.next("--dry-run")
            self.gate("passed")
            self.review("approved")
            answer = self.next()
            cli("finish", "--target", self.target, "--keep-device", "the round changes only tests (1 file(s))")
            kept = read_json(self.rundir / "run-state.json")["stages"]["T7"]
            self.deliver()
            self.implement("val a = 9")  # app code again: the device checks it
            self.gate("passed")
            self.review("approved")
            again = self.next("--dry-run")
        self.assertIsNone(checks.get("also"))  # no background device build for a test-only round
        self.assertEqual(answer["next"], "finish")
        self.assertIn('--keep-device "the round changes only tests (1 file(s))"', answer["command"])
        self.assertEqual(kept["kept"], "the round changes only tests (1 file(s))")
        self.assertEqual(again.get("agent"), "aw-device")

    def test_a_round_on_an_undelivered_head_still_runs_the_device(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            self.next()
            self.device_report("PASS")
            (self.rundir / "media/after").mkdir(parents=True, exist_ok=True)
            (self.rundir / "media/after/screen.png").write_bytes(b"png")
            cli("finish", "--target", self.target)  # not delivered: HEAD is still the base
            test = self.root / "app/src/test/java/com/example/ProfileScreenTest.kt"
            test.write_text("package com.example\nclass ProfileScreenTest { val b = 2 }\n", encoding="utf-8")
            cli("log", "--target", self.target, "--stage", "Implementer", "--status", "completed", "--tokens", "1")
            self.gate("passed")
            self.review("approved")
            answer = self.next("--dry-run")
        self.assertEqual(answer.get("agent"), "aw-device")

    def test_an_older_pr_feedback_does_not_describe_a_later_round(self) -> None:
        self.visual_run()
        with mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            cli("finish", "--target", self.target, "--draft", "no device PASS yet")
            self.implement("val a = 8")
            self.gate("passed")
            self.review("approved")
            feedback = self.rundir / "pr-feedback.json"
            feedback.write_text(json.dumps(
                {"changes": [{"id": "PR-1", "what": "rename", "items": ["t1"], "device": False}]}), encoding="utf-8")
            during = self.next("--dry-run")
            (self.rundir / "delivery.json").write_text(json.dumps({"pr": {"url": "u"}}), encoding="utf-8")
            past = time.time() - 60
            os.utime(feedback, (past, past))  # the PR round was pushed; this is the developer's next round
            after = self.next("--dry-run")
        self.assertIn("--keep-device", during["command"])
        self.assertEqual(after.get("agent"), "aw-device")

    def test_a_dry_run_records_and_logs_nothing(self) -> None:
        self.start("--level", "express")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain")
        self.assertEqual(self.next("--dry-run")["next"], "spawn")
        self.assertFalse((self.rundir / decide.DECISIONS_FILE).exists())
        self.assertEqual(self.next("--dry-run")["next"], "spawn")  # nothing was logged as started
        self.next()
        self.assertEqual(len((self.rundir / decide.DECISIONS_FILE).read_text().splitlines()), 1)

    def test_parallel_work_from_the_planner_spawns_the_tech_lead(self) -> None:
        self.start("--risk", "medium", title="Make the profile title bigger")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain",
            "--parallel-parts", "2", "--parallel-files", "5")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "ready", "--tokens", "1")
        answer = self.next()
        self.assertEqual((answer["agent"], answer["mode"]), ("aw-tech-lead", "split"))

    def test_a_small_parallel_plan_stays_with_one_implementer(self) -> None:
        self.start("--risk", "medium", title="Make the profile title bigger")
        cli("update-spec", "--target", self.target, "--acceptance", "a", "--surfaces", "domain",
            "--parallel-parts", "2", "--parallel-files", "3")
        cli("log", "--target", self.target, "--stage", "Planner", "--status", "completed", "--note", "ready", "--tokens", "1")
        self.assertEqual(self.next()["agent"], "aw-implementer")


if __name__ == "__main__":
    unittest.main()


FAKE_MAESTRO = r"""#!/usr/bin/env python3
# fake maestro: --device S test --test-output-dir DIR [--format junit --output FILE] FLOW...
import os, re, sys
from pathlib import Path
here = Path(sys.argv[0]).resolve().parent
args, out, report, flows = sys.argv[1:], "", "", []
i = 0
while i < len(args):
    if args[i] in ("--test-output-dir", "--output", "--format", "--device"):
        if args[i] == "--test-output-dir": out = args[i + 1]
        if args[i] == "--output": report = args[i + 1]
        i += 2; continue
    if args[i].endswith(".yaml"): flows.append(Path(args[i]))
    i += 1
if len(flows) > 1:
    (here / "maestro-batches.log").open("a").write(" ".join(f.stem for f in flows) + "\n")
def run(flow):
    text, name = flow.read_text(), flow.stem
    if "FAILME" in text: return "Assertion is false"
    seen = Path(str(flow) + ".seen")
    if "FLAKY" in text and not seen.exists(): seen.touch(); return "flaky"
    if "FAILWHILE" in text and (here / "fail-now").exists(): return "Element not found: Save"
    if "DRIVERDIED" in text:
        (here / "maestro-tests/1").mkdir(parents=True, exist_ok=True)
        (here / "maestro-tests/1/maestro.log").write_text("DeviceServerDiedException: Device server died during 'deviceInfo' on emu-1: UNAVAILABLE")
        return " > Flow x"
    if "DEVICEDOWN" in text: return "io.grpc.StatusRuntimeException: UNAVAILABLE: io exception"
    with (here / "maestro-runs.log").open("a") as log: log.write(name + "\n")
    shots = Path(out) / "2026" / name / "takeScreenshot"
    shots.mkdir(parents=True, exist_ok=True)
    declared = re.findall(r"^ *- *(?:takeScreenshot|startRecording): *(\S+)", text, re.M)
    for d in declared: (shots / (os.path.basename(d) + ".png")).write_text("shot-" + os.path.basename(d))
    if declared: (shots / "not-declared.png").write_text("junk")
    else: (shots / (name + ".png")).write_text("after-" + name)
    return None
import time
from datetime import datetime
cases, failed = [], False
base = int(time.time()) - 1000
for index, flow in enumerate(flows):
    # One flow: it runs now. Several: each gets a 20 s slot in the past, with its JUnit start, and logs
    # its `# EMIT <tag> <message>` lines 3 s into its slot (the fake adb's logcat streams them).
    start = time.time() if len(flows) == 1 else base + 20 * index
    with (here / "logcat.txt").open("a") as logcat:
        for tag, message in re.findall(r"^# EMIT (\S+) (.*)$", flow.read_text(), re.M):
            logcat.write(f"  {start + (0 if len(flows) == 1 else 3):.3f}  1234  1250 I {tag}: {message}\n")
    stamp = datetime.fromtimestamp(int(start)).isoformat()
    error = run(flow)
    failed |= error is not None
    print(f"[{'Failed' if error else 'Passed'}] {flow.stem} (1s)" + (f" ({error})" if error else ""))
    if error and len(flows) == 1: print(error)
    body = f"<failure>{error}</failure>" if error else ""
    if "NOREPORT" in flow.read_text() and len(flows) > 1: continue
    cases.append(f'<testcase id="{flow.stem}" name="{flow.stem}" file="{flow}" time="1.0" timestamp="{stamp}" status="{"ERROR" if error else "SUCCESS"}">{body}</testcase>')
if report: Path(report).write_text("<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>")
sys.exit(1 if failed else 0)
"""


FAKE_ADB = r"""#!/usr/bin/env python3
# fake adb: `shell date` answers the host clock, `logcat` streams the lines the fake maestro logs.
import sys, time
from pathlib import Path
here = Path(sys.argv[0]).resolve().parent
args = sys.argv[1:]
(here / "adb-calls.log").open("a").write(" ".join(args) + "\n")
if "date +%s.%N" in args:
    print(f"{time.time():.9f}")
elif "logcat" in args:
    path = here / "logcat.txt"
    path.touch()
    with path.open() as handle:
        while True:
            line = handle.readline()
            if line:
                sys.stdout.write(line); sys.stdout.flush()
            else:
                time.sleep(0.02)
else:
    print("Success")
"""


class ReplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.project = AndroidProject()
        self.root = self.project.__enter__()
        fake_gradle_project(self.root, {})
        cli("start", "--target", str(self.root), "--id", "R-1", "--title", "Change ProfileScreen", "--level", "express")
        self.bin = self.root / "fakebin"
        self.bin.mkdir()
        (self.bin / "maestro").write_text(FAKE_MAESTRO, encoding="utf-8")
        os.chmod(self.bin / "maestro", 0o755)
        self.path = mock.patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"})
        self.path.start()
        self.flows = run_dir(self.root) / "media/flows"
        self.flows.mkdir(parents=True)
        (run_dir(self.root) / "media/before").mkdir(parents=True)

    def tearDown(self) -> None:
        self.path.stop()
        self.project.__exit__(None, None, None)

    def replay(self, *extra: str) -> tuple[dict, int]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["device", "replay", "--target", str(self.root), "--serial", "emu-1", *extra])
        text = out.getvalue()
        return json.loads(text[text.index("{"):]), code

    def test_no_saved_flow_sends_the_agent_to_drive_by_hand(self) -> None:
        result, code = self.replay()
        self.assertEqual((result["status"], code), ("no_flows", 1))

    def test_every_flow_is_replayed_and_filed_under_after_with_its_before_name(self) -> None:
        (self.flows / "profile.yaml").write_text("appId: x\n---\n- launchApp\n", encoding="utf-8")
        (run_dir(self.root) / "media/before/profile.png").write_bytes(b"before")
        result, code = self.replay()
        self.assertEqual((result["status"], code), ("replayed", 0))
        self.assertEqual(result["flows"][0]["captured"], ["profile"])
        self.assertEqual((run_dir(self.root) / "media/after/profile.png").read_bytes(), b"after-profile")
        self.assertEqual(result["missing_from_after"], [])
        self.assertIn("profile", (run_dir(self.root) / "media/compare.md").read_text())
        self.assertTrue(any("installDebug" in call for call in gradle_calls(self.root)))

    def test_a_failed_flow_ingests_nothing_and_an_old_after_capture_is_not_kept(self) -> None:
        (run_dir(self.root) / "media/before/b.png").write_bytes(b"before")
        (run_dir(self.root) / "media/after").mkdir(parents=True)
        (run_dir(self.root) / "media/after/b.png").write_bytes(b"stale")
        (self.flows / "b.yaml").write_text("- FAILME\n", encoding="utf-8")
        result, _ = self.replay()
        self.assertEqual(result["status"], "failed")
        self.assertFalse((run_dir(self.root) / "media/after/b.png").exists())
        self.assertEqual(result["missing_from_after"], ["b"])

    def test_a_flow_that_captures_no_before_name_is_not_a_pass(self) -> None:
        (run_dir(self.root) / "media/before/other.png").write_bytes(b"before")
        (self.flows / "profile.yaml").write_text("- launchApp\n", encoding="utf-8")
        result, _ = self.replay()
        self.assertEqual(result["flows"][0]["status"], "failed")
        self.assertFalse((run_dir(self.root) / "media/after/profile.png").exists())

    def test_an_unchanged_flow_that_failed_twice_is_skipped_until_it_is_edited(self) -> None:
        (self.flows / "_open.yaml").write_text("- openLink: https://x/1\n- launchApp\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- runFlow: _open.yaml\n- FAILME\n", encoding="utf-8")
        first, _ = self.replay()
        self.assertIn("launchApp after openLink", first["flows"][0]["hints"][0])
        second, _ = self.replay()
        third, _ = self.replay()
        self.assertEqual([r["flows"][0].get("failed_streak") for r in (first, second, third)], [1, 2, 2])
        self.assertTrue(third["flows"][0]["skipped"])
        (self.flows / "_open.yaml").write_text("- openLink: https://x/1\n", encoding="utf-8")  # a helper edit reruns it
        fourth, _ = self.replay()
        self.assertNotIn("skipped", fourth["flows"][0])

    def test_a_flow_that_passed_on_this_build_is_not_run_again(self) -> None:
        (self.flows / "a.yaml").write_text("- takeScreenshot: a-shot\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- takeScreenshot: b-shot\n", encoding="utf-8")
        self.replay()
        (self.flows / "b.yaml").write_text("- launchApp\n- takeScreenshot: b-shot\n", encoding="utf-8")
        second, code = self.replay()
        self.assertEqual((second["status"], code), ("replayed", 0))
        self.assertEqual([item.get("reused", False) for item in second["flows"]], [True, False])
        self.assertTrue((run_dir(self.root) / "media/after/a-shot.png").is_file())
        (run_dir(self.root) / "media/after/a-shot.png").unlink()  # a capture that is gone runs again
        third, _ = self.replay()
        self.assertEqual([item.get("reused", False) for item in third["flows"]], [False, True])
        fresh, _ = self.replay("--fresh")
        self.assertFalse(any(item.get("reused") for item in fresh["flows"]))

    def test_only_the_named_flow_runs_and_the_others_keep_their_result(self) -> None:
        (self.flows / "a.yaml").write_text("- takeScreenshot: a-shot\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- FAILME\n", encoding="utf-8")
        self.replay()
        (self.flows / "b.yaml").write_text("- takeScreenshot: b-shot\n", encoding="utf-8")
        result, code = self.replay("--flow", "b")
        self.assertEqual((result["status"], code), ("replayed", 0))
        self.assertEqual([(item["flow"], item.get("reused", False)) for item in result["flows"]],
                         [("a.yaml", True), ("b.yaml", False)])
        self.assertTrue((run_dir(self.root) / "media/after/a-shot.png").is_file())
        unknown, code = self.replay("--flow", "nope")
        self.assertEqual((unknown["status"], code), ("failed", 1))
        self.assertIn("nope", unknown["reason"])

    def test_a_first_selective_replay_skips_flows_without_a_previous_result(self) -> None:
        (self.flows / "a.yaml").write_text("- takeScreenshot: a-shot\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- FAILME\n", encoding="utf-8")
        result, code = self.replay("--flow", "a", "--fresh")
        self.assertEqual((result["status"], code), ("replayed", 0))
        self.assertEqual([item["flow"] for item in result["flows"]], ["a.yaml"])

    def test_a_scenario_replay_excludes_an_unrequested_result_left_by_an_earlier_run(self) -> None:
        from android_workflow.replay import flow_digest

        (self.flows / "a.yaml").write_text("- takeScreenshot: a-shot\n", encoding="utf-8")
        other = self.flows / "b.yaml"
        other.write_text("- FAILME\n", encoding="utf-8")
        existing = run_dir(self.root) / "replay-scenario-forced.json"
        existing.write_text(json.dumps({"fingerprint": source_fingerprint(self.root), "sha256": "forced-apk",
                                        "flows": [{"flow": "b.yaml", "status": "failed", "digest": flow_digest(other)}]}))
        with mock.patch("android_workflow.scenario.apk_for",
                        return_value={"status": "ok", "apk": "forced.apk", "sha256": "forced-apk"}), \
                mock.patch("android_workflow.replay.install_apk", return_value=(True, "installed")):
            result, code = self.replay("--scenario", "forced", "--flow", "a", "--fresh")
        self.assertEqual((result["status"], code), ("replayed", 0))
        self.assertEqual([item["flow"] for item in result["flows"]], ["a.yaml"])

    def test_a_flow_failing_on_the_base_build_is_not_retried(self) -> None:
        (self.flows / "a.yaml").write_text("- FLAKY\n- takeScreenshot: a-shot\n", encoding="utf-8")
        result, _ = self.replay("--phase", "before")
        self.assertEqual((result["flows"][0]["attempts"], result["flows"][0]["status"]), (1, "failed"))

    def test_a_failing_flow_is_reported_with_its_log(self) -> None:
        (self.flows / "a.yaml").write_text("- launchApp\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- FAILME\n", encoding="utf-8")
        result, _ = self.replay()
        self.assertEqual(result["status"], "partial")
        failed = next(item for item in result["flows"] if item["flow"] == "b.yaml")
        self.assertIn("Assertion is false", failed["log_tail"])

    def test_a_flow_naming_a_missing_helper_is_refused_before_it_runs(self) -> None:
        (self.flows / "_nav.yaml").write_text("- launchApp\n", encoding="utf-8")
        (self.flows / "a.yaml").write_text("- runFlow: _nav.yaml\n- runFlow:\n    file: _gone.yaml\n"
                                           "- takeScreenshot: a-shot\n", encoding="utf-8")
        result, _ = self.replay()
        [item] = result["flows"]
        self.assertEqual((item["status"], item["cause"], item["attempts"]), ("failed", "flow", 0))
        self.assertIn("_gone.yaml", item["reason"])
        self.assertNotIn("_nav.yaml,", item["reason"])

    def test_a_capture_name_two_flows_declare_is_refused_in_the_later_flow(self) -> None:
        (self.flows / "a.yaml").write_text("- takeScreenshot: shared\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- takeScreenshot: media/flows/shared\n", encoding="utf-8")
        result, _ = self.replay()
        by_flow = {item["flow"]: item for item in result["flows"]}
        self.assertEqual(by_flow["a.yaml"]["status"], "passed")
        self.assertEqual((by_flow["b.yaml"]["status"], by_flow["b.yaml"]["cause"]), ("failed", "flow"))
        self.assertIn("a.yaml also captures", by_flow["b.yaml"]["reason"])

    def test_a_flow_that_files_nothing_says_what_it_declares_and_wrote(self) -> None:
        from android_workflow.replay import nothing_captured

        folder = self.root / "out-a"
        (folder / "2026/a/takeScreenshot").mkdir(parents=True)
        (folder / "2026/a/takeScreenshot/home-dark.png").write_bytes(b"x")
        (folder / "2026/a/takeScreenshot/failure-a.png").write_bytes(b"x")
        reason = nothing_captured(["home_dark"], folder)
        self.assertIn("declares home_dark; wrote home-dark", reason)
        self.assertNotIn("failure-a", reason)
        self.assertIn("wrote no capture", nothing_captured(["x"], self.root / "empty"))

    def test_next_offers_the_replay_when_flows_exist(self) -> None:
        (self.flows / "a.yaml").write_text("- launchApp\n", encoding="utf-8")
        self.assertIn("device replay", decide._replay_hint(run_dir(self.root)))

    def test_helpers_are_not_flows_and_a_script_replaces_the_flow_it_drives(self) -> None:
        from android_workflow.replay import declared_names, flows

        (self.flows / "_nav.yaml").write_text("- launchApp\n", encoding="utf-8")
        (self.flows / "happy.yaml").write_text("- takeScreenshot: media/flows/x-happy\n- startRecording: x-clip\n", encoding="utf-8")
        (self.flows / "error.yaml").write_text("- takeScreenshot: x-error\n", encoding="utf-8")
        (self.flows / "error.sh").write_text("exit 0\n", encoding="utf-8")
        self.assertEqual([path.name for path in flows(self.root)], ["error.sh", "happy.yaml"])
        self.assertEqual(declared_names(self.flows / "happy.yaml"), ["x-clip", "x-happy"])
        self.assertEqual(declared_names(self.flows / "error.sh"), ["x-error"])

    def test_a_flow_files_what_it_declares_under_that_name_with_no_before_capture(self) -> None:
        (self.flows / "happy.yaml").write_text("- launchApp\n- takeScreenshot: media/flows/x-happy\n", encoding="utf-8")
        result, code = self.replay()
        self.assertEqual((result["status"], code), ("replayed", 0))
        self.assertEqual(result["flows"][0]["captured"], ["x-happy"])
        self.assertEqual((run_dir(self.root) / "media/after/x-happy.png").read_bytes(), b"shot-x-happy")
        self.assertFalse((run_dir(self.root) / "media/after/not-declared.png").exists())
        self.assertIn("seconds", result["flows"][0])
        self.assertIn("install_seconds", result)
        self.assertFalse(result["over_budget"])

    def event_flows(self) -> None:
        (self.bin / "adb").write_text(FAKE_ADB, encoding="utf-8")
        os.chmod(self.bin / "adb", 0o755)
        drain = mock.patch("android_workflow.replay.EVENT_DRAIN_SECONDS", 0.3)
        drain.start()
        self.addCleanup(drain.stop)

    def test_event_flows_run_in_one_call_and_each_counts_only_its_own_lines(self) -> None:
        self.event_flows()
        tap = '"eventName":"step_clicked","note_id":7,"email":"x@y.z"'
        (self.flows / "a-taps.yaml").write_text(
            "- launchApp\n# aw-events: \"eventName\":\"step_clicked\"\n# aw-events-tag: APP_EVENTLOG\n"
            "# aw-events-count: 1\n# aw-events-fields: eventName note_id\n"
            f"# EMIT APP_EVENTLOG {{{tap}}}\n# EMIT Other {{{tap}}}\n", encoding="utf-8")
        (self.flows / "b-order.yaml").write_text(
            "- launchApp\n# aw-events: APP_EVENTLOG: .*\"eventName\":\"shown\"\n# aw-events-count: 2..\n"
            '# EMIT APP_EVENTLOG {"eventName":"shown"}\n# EMIT APP_EVENTLOG {"eventName":"shown"}\n'
            '# EMIT APP_EVENTLOG {"eventName":"noise"}\n', encoding="utf-8")
        result, code = self.replay()
        self.assertEqual((result["status"], code), ("replayed", 0))
        self.assertEqual(result["batch"]["flows"], ["a-taps.yaml", "b-order.yaml"])
        self.assertEqual(result["batch"]["alone"], [])
        taps, order = result["flows"]
        self.assertEqual((taps["events"]["matches"], taps["events"]["expected"]), (1, "1..1"))
        self.assertEqual((order["events"]["matches"], order["events"]["expected"]), (2, "2.."))
        kept = Path(taps["events"]["file"]).read_text(encoding="utf-8")
        self.assertEqual(kept, 'eventName="step_clicked" note_id=7\n')  # only the named fields, never the email
        self.assertEqual((self.bin / "maestro-batches.log").read_text(), "a-taps b-order\n")
        calls = (self.bin / "adb-calls.log").read_text()
        self.assertEqual(calls.count("logcat -v epoch"), 1)  # one read for the whole call
        self.assertNotIn("logcat -c", calls)  # never cleared between flows

    def test_an_event_count_off_fails_the_flow_with_cause_events_without_a_retry(self) -> None:
        self.event_flows()
        (self.flows / "a.yaml").write_text(
            '- launchApp\n# aw-events: "eventName":"clicked"\n# aw-events-count: 1\n'
            '# EMIT APP_EVENTLOG {"eventName":"clicked"}\n# EMIT APP_EVENTLOG {"eventName":"clicked"}\n', encoding="utf-8")
        before, _ = self.replay("--phase", "before")  # the base build lacks the event by design: not checked
        self.assertNotEqual(before["flows"][0]["status"], "failed")
        result, _ = self.replay()
        flow = result["flows"][0]
        self.assertEqual((flow["status"], flow["cause"], flow["attempts"]), ("failed", "events", 1))
        self.assertEqual(flow["events"]["matches"], 2)  # the flow's own lines
        self.assertIn("expected 1..1", flow["log_tail"])

    def test_an_unfilled_event_pattern_fails_instead_of_matching_everything(self) -> None:
        self.event_flows()
        (self.flows / "a.yaml").write_text("- launchApp\n# aw-events: TODO_log_source.*TODO_event_name\n", encoding="utf-8")
        result, _ = self.replay()
        flow = result["flows"][0]
        self.assertEqual((flow["status"], flow["cause"]), ("failed", "events"))
        self.assertIn("fill `# aw-events:`", flow["events"]["error"])

    def test_a_deep_link_right_after_launch_is_refused_before_it_takes_the_device(self) -> None:
        (self.flows / "_nav.yaml").write_text("appId: x\n---\n- launchApp:\n    stopApp: true\n", encoding="utf-8")
        (self.flows / "detail.yaml").write_text(
            "appId: x\n---\n- runFlow: _nav.yaml\n- openLink: notes://note/1\n- takeScreenshot: detail\n", encoding="utf-8")
        (self.flows / "list.yaml").write_text("appId: x\n---\n- runFlow: _nav.yaml\n- takeScreenshot: list\n", encoding="utf-8")
        result, _ = self.replay()
        detail = next(item for item in result["flows"] if item["flow"] == "detail.yaml")
        self.assertEqual((detail["status"], detail["cause"], detail["attempts"]), ("failed", "flow", 0))
        self.assertIn("openLink right after launchApp", detail["reason"])
        self.assertNotIn("detail", (self.bin / "maestro-runs.log").read_text())  # no device time spent on it
        (self.flows / "_nav.yaml").write_text(
            "appId: x\n---\n- launchApp:\n    stopApp: true\n- extendedWaitUntil:\n    visible:\n      id: notes_list\n",
            encoding="utf-8")
        fixed, code = self.replay()
        self.assertEqual((fixed["status"], code), ("replayed", 0))

    def passed_once(self, *names: str) -> None:
        """Each flow `- FLAKY` passes one replay (its `.seen` marker set), then fails its next first attempt
        on a new source: a flow that passed before, so a step failure is worth one retry."""
        for name in names:
            (self.flows / name).write_text(f"- FLAKY\n- takeScreenshot: {Path(name).stem}-shot\n", encoding="utf-8")
            (self.flows / f"{name}.seen").touch()
        first, _ = self.replay()
        self.assertTrue(all(item["status"] == "passed" for item in first["flows"] if item["flow"] in names))
        for name in names:
            (self.flows / f"{name}.seen").unlink()
        self.change_source(f"val passed = {len(names)}\n")

    def test_a_flaky_flow_is_rerun_once(self) -> None:
        self.passed_once("a.yaml")
        result, _ = self.replay()
        self.assertEqual((result["status"], result["flows"][0]["attempts"]), ("replayed", 2))

    def test_a_step_failure_of_a_flow_that_never_passed_is_not_rerun(self) -> None:
        (self.flows / "a.yaml").write_text("- FAILME\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- DEVICEDOWN\n- takeScreenshot: b-shot\n", encoding="utf-8")
        result, _ = self.replay()
        by_flow = {item["flow"]: item for item in result["flows"]}
        self.assertEqual((by_flow["a.yaml"]["status"], by_flow["a.yaml"]["cause"], by_flow["a.yaml"]["attempts"]),
                         ("failed", "step", 1))
        self.assertIn("never passed", by_flow["a.yaml"]["retry_skipped"])
        self.assertEqual((by_flow["b.yaml"]["cause"], by_flow["b.yaml"]["attempts"]), ("device", 2))  # Maestro or adb
        self.assertNotIn("retry_skipped", by_flow["b.yaml"])

    def runs(self) -> list[str]:
        log = self.bin / "maestro-runs.log"
        names = log.read_text(encoding="utf-8").split() if log.is_file() else []
        log.unlink(missing_ok=True)
        return names

    def change_source(self, text: str) -> None:
        (self.root / SCREEN).write_text(f"package com.example\nclass ProfileScreen {{ {text} }}\n", encoding="utf-8")

    def stage_log(self) -> str:
        return (run_dir(self.root) / "stage-log.md").read_text(encoding="utf-8")

    def test_a_flow_that_fails_then_passes_on_the_retry_is_flaky_not_failed(self) -> None:
        self.passed_once("a.yaml")
        result, _ = self.replay()
        flow = result["flows"][0]
        self.assertEqual((result["status"], flow["status"], flow["flaky"]), ("replayed", "passed", True))
        self.assertEqual(flow["first_failure"]["cause"], "step")
        self.assertEqual(result["flaky"], ["a.yaml"])
        self.assertIn("1 flaky", self.stage_log())
        health = read_json(run_dir(self.root) / "flow-health.json")["flows"]["a.yaml"]
        self.assertEqual(health["flaky"], 1)

    def test_a_flow_that_failed_and_passes_next_replay_on_the_same_build_is_flaky(self) -> None:
        (self.flows / "a.yaml").write_text("- FAILWHILE\n- takeScreenshot: a-shot\n", encoding="utf-8")
        (self.bin / "fail-now").touch()
        first, _ = self.replay()
        self.assertEqual((first["flows"][0]["status"], first["flows"][0]["cause"]), ("failed", "step"))
        (self.bin / "fail-now").unlink()  # nothing changed in the code or the flow
        second, _ = self.replay()
        self.assertEqual((second["flows"][0]["status"], second["flows"][0].get("flaky")), ("passed", True))

    def test_a_flow_flaky_in_two_replays_is_no_longer_run_until_it_is_edited(self) -> None:
        self.passed_once("a.yaml")
        self.replay()
        (self.flows / "a.yaml.seen").unlink()
        self.change_source("val x = 1\n")  # a new source: the flow runs again, and is flaky again
        self.replay()
        (self.flows / "a.yaml.seen").unlink()
        self.change_source("val x = 2\n")
        self.runs()
        third, _ = self.replay()
        flow = third["flows"][0]
        self.assertEqual((flow["status"], flow["flaky_count"], third["status"]), ("unstable", 2, "failed"))
        self.assertIn("verify its AC by hand", flow["reason"])
        self.assertEqual(self.runs(), [])
        (self.flows / "a.yaml").write_text("- launchApp\n- takeScreenshot: a-shot\n", encoding="utf-8")
        fourth, _ = self.replay()
        self.assertEqual(fourth["flows"][0]["status"], "passed")

    def test_device_errors_are_told_apart_and_two_in_a_row_stop_the_replay(self) -> None:
        for name in ("a", "b", "c"):
            (self.flows / f"{name}.yaml").write_text(f"- DEVICEDOWN\n- takeScreenshot: {name}-shot\n", encoding="utf-8")
        result, _ = self.replay()
        self.assertEqual([item["status"] for item in result["flows"]], ["failed", "failed", "not_run"])
        self.assertEqual(result["flows"][0]["cause"], "device")
        self.assertEqual(result["device_errors"], ["a.yaml", "b.yaml"])
        self.assertIn("not on the change", result["next"])
        self.assertIn("2 device error", self.stage_log())

    def batches(self) -> list[list[str]]:
        log = self.bin / "maestro-batches.log"
        return [line.split() for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []

    def test_the_maestro_flows_run_in_one_call_and_each_files_its_own_captures(self) -> None:
        self.passed_once("b.yaml")  # alone: no batch yet
        (self.flows / "a.yaml").write_text("- takeScreenshot: a-shot\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- FLAKY\n- takeScreenshot: b-shot\n", encoding="utf-8")
        (self.flows / "c.yaml").write_text("- takeScreenshot: c-shot\n", encoding="utf-8")
        (self.flows / "d.yaml").write_text("- FAILME\n", encoding="utf-8")
        (self.flows / "e.yaml").write_text("- takeScreenshot: e-shot\n", encoding="utf-8")
        (self.flows / "e.sh").write_text('#!/bin/sh\n"$AW_MAESTRO" --device "$AW_SERIAL" test --test-output-dir "$AW_OUT" "$AW_FLOW"\n',
                                         encoding="utf-8")
        os.chmod(self.flows / "e.sh", 0o755)
        result, _ = self.replay("--all")  # after the earlier replay: every flow, not a fix round
        self.assertEqual(self.batches(), [["a", "b", "c", "d"]])  # the script still runs on its own
        self.assertEqual(result["batch"]["flows"], ["a.yaml", "b.yaml", "c.yaml", "d.yaml"])
        by_flow = {item["flow"]: item for item in result["flows"]}
        self.assertEqual({name: by_flow[name]["captured"] for name in ("a.yaml", "c.yaml", "e.sh")},
                         {"a.yaml": ["a-shot"], "c.yaml": ["c-shot"], "e.sh": ["e-shot"]})
        self.assertTrue(by_flow["a.yaml"]["batched"])
        self.assertNotIn("batched", by_flow["e.sh"])
        # a failure in the call of a flow that passed before is retried alone (flaky when the retry passes);
        # one that never passed fails at once with its own log
        self.assertEqual((by_flow["b.yaml"]["status"], by_flow["b.yaml"]["attempts"], by_flow["b.yaml"]["flaky"]),
                         ("passed", 2, True))
        self.assertEqual((by_flow["d.yaml"]["status"], by_flow["d.yaml"]["attempts"]), ("failed", 1))
        self.assertIn("Assertion is false", by_flow["d.yaml"]["log_tail"])
        self.assertTrue((run_dir(self.root) / "media/replay-after/a/maestro.out").is_file())
        self.assertFalse((run_dir(self.root) / "media/replay-after/_batch").exists())
        self.assertIn("4 in one maestro call", self.stage_log())

    def test_a_flow_the_call_did_not_report_runs_alone(self) -> None:
        (self.flows / "a.yaml").write_text("- takeScreenshot: a-shot\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- NOREPORT\n- takeScreenshot: b-shot\n", encoding="utf-8")
        result, _ = self.replay()
        self.assertEqual(result["status"], "replayed")
        self.assertEqual(result["batch"]["alone"], ["b.yaml"])
        self.assertEqual([item.get("batched", False) for item in result["flows"]], [True, False])

    def test_a_fix_round_runs_its_flows_one_call_each(self) -> None:
        for name in ("a", "b"):
            (self.flows / f"{name}.yaml").write_text(f"- FAILWHILE\n- takeScreenshot: {name}-shot\n", encoding="utf-8")
        (self.bin / "fail-now").touch()
        self.replay()
        (self.bin / "maestro-batches.log").unlink()
        (self.bin / "fail-now").unlink()
        self.change_source("val x = 1\n")
        second, _ = self.replay()
        self.assertIn("subset", second)
        self.assertEqual((second["status"], self.batches()), ("replayed", []))

    def test_a_driver_error_only_in_maestros_own_log_is_a_device_error(self) -> None:
        (self.flows / "a.yaml").write_text("- DRIVERDIED\n- takeScreenshot: a-shot\n", encoding="utf-8")
        with mock.patch("android_workflow.replay.MAESTRO_LOGS", self.bin / "maestro-tests"):
            result, _ = self.replay()
        self.assertEqual(result["flows"][0]["cause"], "device")

    def test_a_fix_round_runs_the_failed_and_changed_flows_first_and_stops_at_a_real_failure(self) -> None:
        (self.flows / "a.yaml").write_text("- takeScreenshot: a-shot\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- FAILWHILE\n- takeScreenshot: b-shot\n", encoding="utf-8")
        (self.flows / "c.yaml").write_text('- tapOn: "EditedOnLabel"\n- takeScreenshot: c-shot\n', encoding="utf-8")
        (self.flows / "d.yaml").write_text("- takeScreenshot: d-shot\n", encoding="utf-8")
        (self.bin / "fail-now").touch()
        first, _ = self.replay()
        self.assertEqual([item["status"] for item in first["flows"]], ["passed", "failed", "passed", "passed"])
        self.assertNotIn("subset", first)  # the first replay of the run runs them all
        self.runs()
        self.change_source('val label = "EditedOnLabel"\n')  # the fix round: b still fails
        second, _ = self.replay()
        self.assertEqual(second["subset"]["first"], ["b.yaml", "c.yaml"])
        self.assertEqual(self.runs(), [])  # b failed (twice) before any other flow ran
        self.assertEqual([item["status"] for item in second["flows"]], ["not_run", "failed", "not_run", "not_run"])
        self.assertIn("stopped the replay", second["next"])
        self.assertIn("subset: 2 first", self.stage_log())
        (self.bin / "fail-now").unlink()
        self.change_source('val label = "EditedOnLabel" // fixed\n')
        third, _ = self.replay()
        self.assertEqual(third["status"], "replayed")  # the round that passes runs every flow, for the PR
        self.assertEqual(self.runs(), ["b", "c", "a", "d"])  # failed or touched first, then the rest
        full, _ = self.replay("--all")
        self.assertNotIn("subset", full)

    def test_an_edit_to_a_helper_reruns_only_the_flows_that_use_it(self) -> None:
        (self.flows / "_nav.yaml").write_text("- launchApp\n", encoding="utf-8")
        (self.flows / "_other.yaml").write_text("- launchApp\n", encoding="utf-8")
        (self.flows / "a.yaml").write_text("- runFlow: _nav.yaml\n- takeScreenshot: a-shot\n", encoding="utf-8")
        (self.flows / "b.yaml").write_text("- runFlow:\n    file: _other.yaml\n- takeScreenshot: b-shot\n", encoding="utf-8")
        self.replay()
        (self.flows / "_other.yaml").write_text("- launchApp\n- back\n", encoding="utf-8")
        second, _ = self.replay()
        self.assertEqual([item.get("reused", False) for item in second["flows"]], [True, False])

    def test_the_before_phase_runs_on_the_installed_build_and_files_under_before(self) -> None:
        (self.flows / "happy.yaml").write_text("- takeScreenshot: x-happy\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["device", "replay", "--target", str(self.root), "--serial", "emu-1", "--phase", "before"])
        text = out.getvalue()
        result = json.loads(text[text.index("{"):])
        self.assertEqual((result["status"], result["phase"], code), ("replayed", "before", 0))
        self.assertTrue((run_dir(self.root) / "media/before/x-happy.png").is_file())
        self.assertFalse((run_dir(self.root) / "media/after").exists())
        self.assertFalse(any("installDebug" in call for call in gradle_calls(self.root)))
        self.assertTrue((run_dir(self.root) / "replay-before.json").is_file())

    def test_a_script_can_skip_setup_an_earlier_flow_of_the_same_replay_did(self) -> None:
        script = ('#!/bin/sh\nmark="$AW_REPLAY_STATE/flag"\n'
                  'if [ -f "$mark" ]; then echo reused >> "$AW_TARGET/setup.log"; else echo set >> "$AW_TARGET/setup.log"; '
                  'touch "$mark"; fi\n"$AW_MAESTRO" --device "$AW_SERIAL" test --test-output-dir "$AW_OUT" "$AW_FLOW"\n')
        for name in ("a", "b"):
            (self.flows / f"{name}.yaml").write_text(f"- takeScreenshot: {name}-shot\n", encoding="utf-8")
            (self.flows / f"{name}.sh").write_text(script, encoding="utf-8")
            os.chmod(self.flows / f"{name}.sh", 0o755)
        self.replay()
        self.replay("--fresh")  # a new replay starts with no marks
        self.assertEqual((self.root / "setup.log").read_text().split(), ["set", "reused", "set", "reused"])

    def test_a_script_runs_with_the_device_and_the_flow_in_its_environment(self) -> None:
        (self.flows / "err.yaml").write_text("- takeScreenshot: x-err\n", encoding="utf-8")
        (self.flows / "err.sh").write_text(
            '#!/bin/sh\n"$AW_MAESTRO" --device "$AW_SERIAL" test --test-output-dir "$AW_OUT" "$AW_FLOW"\n', encoding="utf-8")
        os.chmod(self.flows / "err.sh", 0o755)
        result, _ = self.replay()
        self.assertEqual((result["status"], result["flows"][0]["flow"], result["flows"][0]["captured"]),
                         ("replayed", "err.sh", ["x-err"]))

    def before(self, **fields: object) -> dict | None:
        agent_dir = run_dir(self.root)
        with mock.patch("android_workflow.prebuild.current_status", return_value={"status": "passed"}), \
                mock.patch("android_workflow.emulator.status", return_value={"status": "connected", "serial": "emu-1"}):
            return decide._device_before(self.root, agent_dir, {"route": ["T7"], "surfaces": ["navigation"], **fields}, {},
                                         False, record=False)

    def test_the_before_run_writes_flows_even_when_nothing_is_visual(self) -> None:
        answer = self.before(visual=False)
        self.assertEqual((answer["agent"], answer["mode"], answer["capture"]), ("aw-device", "before", False))
        self.assertEqual(answer["budget_seconds"], decide.BEFORE_BUDGET_SECONDS)
        self.assertTrue(self.before(visual=True)["capture"])

    def test_the_before_run_is_skipped_once_flows_are_saved(self) -> None:
        (self.flows / "a.yaml").write_text("- launchApp\n", encoding="utf-8")
        self.assertIsNone(self.before(visual=True))


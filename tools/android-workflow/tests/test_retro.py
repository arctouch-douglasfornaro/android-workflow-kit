"""Retro: local records of what each run says about the workflow, the shared redactor and the kit guard."""

from __future__ import annotations

import os
import tempfile

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", tempfile.mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", tempfile.mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
# The developer's own transcripts never reach a test (test_run_cost measures a run's cost on its own).
os.environ["ANDROID_WORKFLOW_NO_USAGE"] = "1"

import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import redaction, retro
from android_workflow.paths import KIT_ROOT

TICKET_TITLE = "Zebra checkout shows the wrong price for jane.doe@example.com"
AC_TEXT = "The ZebraCheckoutScreen shows the plan price from PricingRepository"


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


def write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


class App:
    """An app checkout with one run of each workflow under .ai/workflow/, named so a leak is easy to see."""

    def __init__(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="zebra-notes-")
        self.root = Path(self.temp.name) / "zebra-notes"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "remote", "add", "origin", "git@github.com:acmecorp/zebra-notes.git")
        write(self.root / ".ai/android-workflow.json", {"device": {"application_id": "com.acmecorp.zebra.debug"}})
        write(self.root / "app/src/main/res/values/strings.xml",
              '<resources><string name="app_name">Zebrapp</string></resources>')

    def run(self, ticket: str) -> Path:
        folder = self.root / ".ai/workflow" / ticket
        folder.mkdir(parents=True, exist_ok=True)
        write(self.root / ".ai/workflow/current.json", {"ticket_id": ticket})
        return folder

    def development(self, ticket: str = "ZN-42") -> Path:
        folder = self.run(ticket)
        write(folder / "ticket-spec.json", {
            "ticket": {"id": ticket, "title": TICKET_TITLE, "description": "see https://acme.atlassian.net/ZN-42"},
            "type": "bug", "level": "standard", "risk": "high", "surfaces": ["ui", "payments-zebra"],
            "acceptance_criteria": [AC_TEXT, "Second AC"], "route": ["T3", "T4", "T5", "T6", "T7"]})
        write(folder / "run-state.json", {
            "status": "completed", "created_at": 1_790_000_000,
            "stages": {"T3": {"status": "completed"}, "T4": {"status": "completed", "note": AC_TEXT},
                       "T6": {"status": "completed", "history": [{"verdict": "changes_requested"}, {"verdict": "approved"}]},
                       "T7": {"status": "completed", "history": [{"verdict": "partial"}]}}})
        write(folder / "stage-metrics.json", {"stages": {
            "T3": {"status": "completed", "wall_time_seconds": 120.4, "attempts": 2, "tokens": 50_000,
                   "attempt_reasons": {"first": 1, "rework": 1}},
            "T4": {"status": "completed", "wall_time_seconds": 900.0, "attempts": 3, "tokens": 300_000}}})
        write(folder / "gate-report.json", {"status": "passed", "prior_runs": [{"status": "failed"}]})
        write(folder / "review.json", {"status": "approved", "blocking": [], "concerns": [{"problem": AC_TEXT}],
                                       "suggestions": []})
        write(folder / "device-report.md", "# Device\n\n## Status: PARTIAL\n\nZebraCheckoutScreen unreachable\n")
        write(folder / "decisions.jsonl", "\n".join(json.dumps(item) for item in [
            {"next": "ask_user", "why": "a business question is open"},
            {"next": "ask_user", "why": "a business question is open"},  # asked again while waiting: one
            {"next": "spawn", "why": "the gate or the review found problems"},
            {"next": "finish", "why": "the device check is partial: emulator-5554 Zebra_AVD"},
        ]) + "\n")
        write(folder / "pr-watch.json", {"rounds": 2, "pr": {"number": 7, "title": TICKET_TITLE, "author": "jdoe"},
                                         "handled": {"c1": {"how": "replied"}, "c2": {"how": "skipped"}},
                                         "ci": {"ci:abc:unit": "ours"}})
        retro.record_event(folder, "pr_feedback", retro.feedback_counts(
            {"changes": [{"id": "PR-1", "items": ["c1", "c3"], "what": AC_TEXT, "device": True}], "answered": ["c2"]}),
            fingerprint="round1")
        retro.record_event(folder, "pr_feedback", {"changes": 9}, fingerprint="round1")  # the same round again
        return folder

    def close(self) -> None:
        self.temp.cleanup()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Path(tempfile.mkdtemp(prefix="aw-retro-"))
        patcher = mock.patch.dict(os.environ, {retro.STORE_ENV: str(self.store)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = App()
        self.addCleanup(self.app.close)

    def stored(self) -> list[dict]:
        return [json.loads(path.read_text(encoding="utf-8")) for path in sorted((self.store / "runs").glob("*.json"))]


class RedactionTests(unittest.TestCase):
    def test_scrub_keeps_the_workflow_and_drops_the_app(self) -> None:
        text = ("aw-device.md asked jane.doe@example.com via @jdoe for ZN-42: tap ZebraCheckoutScreen in "
                "feature/zebra/src/main/kotlin/Checkout.kt:42 of :feature:zebra, see https://x.io/a?b=1, token=abcd1234efgh, "
                "user 123456789, Bearer abcdefghijklmnop1234, ghp_abcdefghijklmnopqrstuvwx1234. Zebrapp before/after "
                "captures; launchApp then openLink in a ViewModel; skills/device-driving/SKILL.md")
        clean, count = redaction.scrub(text, ["Zebrapp", "acmecorp"])
        for leaked in ("jane.doe", "@jdoe", "ZN-42", "ZebraCheckoutScreen", "feature/zebra", "Checkout.kt", ":feature:zebra",
                       "https://", "abcd1234efgh", "123456789", "abcdefghijklmnop1234", "ghp_", "Zebrapp"):
            self.assertNotIn(leaked, clean)
        for kept in ("aw-device.md", "before/after", "launchApp", "openLink", "ViewModel", "skills/device-driving/SKILL.md"):
            self.assertIn(kept, clean)
        self.assertGreaterEqual(count, 12)
        self.assertEqual(redaction.leftovers(clean, ["Zebrapp"]), [])

    def test_leftovers_name_kinds_never_the_value(self) -> None:
        kinds = redaction.leftovers("mail jane@example.com from Zebrapp", ["Zebrapp"])
        self.assertIn("app_identifier", kinds)
        self.assertFalse(any("jane" in kind for kind in kinds))

    def test_strict_detector_ignores_code_and_placeholders(self) -> None:
        for line in ('best = max(items, key=lambda kv: kv[1])', 'url.insteadOf=git@github.com:',
                     'Co-Authored-By: Claude <noreply@anthropic.com>', 'token: <redacted>', 'mail dev@example.com'):
            self.assertEqual(redaction.secret_findings(line), [], line)
        self.assertEqual(redaction.secret_findings('API_KEY = "abcdEFGH1234ijkl"'), ["quoted_secret"])
        self.assertEqual(redaction.secret_findings("ping jane.doe@company.io"), ["email"])

    def test_redact_adds_provider_keys_and_keeps_code_references(self) -> None:
        text, count = redaction.redact("xoxb-1234567890-abcdefghij AKIAABCDEFGHIJKLMNOP at NoteViewModel.kt:42")
        self.assertEqual(count, 2)
        self.assertIn("NoteViewModel.kt:42", text)


class CaptureTests(Base):
    def test_development_record_holds_counts_and_enums_only(self) -> None:
        self.app.development()
        result = retro.capture(self.app.root)
        self.assertEqual((result["status"], result["workflow"], result["outcome"]), ("captured", "development", "pr_open"))
        [record] = self.stored()
        dumped = json.dumps(record)
        for leaked in ("Zebra", "zebra", "acmecorp", "ZN-42", "jane", "jdoe", "Pricing", "atlassian", "Second AC",
                       "emulator-5554", str(self.app.root)):
            self.assertNotIn(leaked, dumped)
        self.assertEqual((record["ticket_type"], record["level"], record["risk"], record["surfaces"]),
                         ("bug", "standard", "high", ["ui"]))
        self.assertEqual(record["invalid_surfaces"], 1)  # counted, never named
        self.assertIn("spec.invalid_surface", record["signals"])
        self.assertEqual(record["acceptance_criteria"], 2)
        self.assertEqual(record["decisions"], {"ask.business_question": 1, "fix.gate_or_review": 1, "device.partial": 1})
        self.assertEqual(record["rounds"], {"gate_failures": 1, "review_changes_requested": 1, "device_not_passed": 1})
        self.assertEqual(record["pr"]["feedback_rounds"], 1)
        self.assertEqual((record["pr"]["changes"], record["pr"]["change_items"], record["pr"]["device_changes"]), (1, 2, 1))
        self.assertEqual(record["stages"]["planner"], {"status": "completed", "attempts": 2, "seconds": 120, "tokens": 50000,
                                                     "reasons": {"first": 1, "rework": 1}})
        for signal in ("ask.business_question", "fix.gate_or_review", "device.partial", "gate.failed",
                       "review.changes_requested", "review.escape", "ci.ours", "stage.planner.retried"):
            self.assertIn(signal, record["signals"])
        self.assertNotIn("stage.implementer.retried", record["signals"])  # fix rounds count elsewhere

    def test_a_resumed_or_repeated_stage_is_not_rework(self) -> None:
        self.app.development()
        path = self.app.root / ".ai/workflow/ZN-42/stage-metrics.json"
        metrics = json.loads(path.read_text(encoding="utf-8"))
        metrics["stages"]["T3"]["attempt_reasons"] = {"first": 1, "resumed": 1, "bogus": 3}
        metrics["stages"]["T8"] = {"status": "completed", "attempts": 3}  # captured before reasons existed
        path.write_text(json.dumps(metrics), encoding="utf-8")
        retro.capture(self.app.root)
        [record] = self.stored()
        self.assertEqual(record["stages"]["planner"]["reasons"], {"first": 1, "resumed": 1})
        self.assertNotIn("stage.planner.retried", record["signals"])
        self.assertNotIn("stage.planner.repeated", record["signals"])
        self.assertIn("stage.delivery.repeated", record["signals"])
        self.assertNotIn("stage.delivery.retried", record["signals"])

    def test_the_new_build_replay_keeps_why_its_flows_failed(self) -> None:
        self.app.development()
        folder = self.app.root / ".ai/workflow/ZN-42"
        write(folder / "replay.json", {"status": "partial", "flows": [
            {"flow": "zebra-a.yaml", "status": "failed", "cause": "step", "log_tail": "Element not found: ZebraPay"},
            {"flow": "b.yaml", "status": "failed", "cause": "device"},
            {"flow": "c.yaml", "status": "failed", "cause": "made-up"},
            {"flow": "d.yaml", "status": "passed"}]})
        retro.capture(self.app.root)
        [record] = self.stored()
        self.assertEqual(record["replay"]["after"]["causes"], {"device": 1, "step": 1})
        self.assertIn("replay.after.flow_step", record["signals"])
        self.assertIn("replay.after.flow_device", record["signals"])
        self.assertNotIn("Zebra", json.dumps(record))

    def test_same_run_same_key_and_outcome_from_the_caller(self) -> None:
        self.app.development()
        first = retro.capture(self.app.root)
        second = retro.capture(self.app.root, outcome="merged")
        self.assertEqual(first["key"], second["key"])
        [record] = self.stored()
        self.assertEqual(record["outcome"], "merged")
        self.assertEqual(retro.capture(self.app.root, outcome="not-an-outcome")["outcome"], "pr_open")

    def test_new_starts_keep_distinct_records_and_replace_their_legacy_snapshot(self) -> None:
        run = self.app.development()
        legacy = retro.capture(self.app.root)
        state = retro._read(run / "run-state.json")
        state["run_id"] = "11111111-1111-1111-1111-111111111111"
        write(run / "run-state.json", state)
        first = retro.capture(self.app.root)
        self.assertEqual(first["key"], retro.capture(self.app.root, outcome="merged")["key"])
        state.update(run_id="22222222-2222-2222-2222-222222222222", created_at=state["created_at"] + 60)
        write(run / "run-state.json", state)
        second = retro.capture(self.app.root)
        records = {record["key"]: record for record in retro.records()}
        self.assertEqual({first["key"], second["key"]}, set(records))
        self.assertEqual({legacy["key"]}, {record["ticket_key"] for record in records.values()})
        self.assertEqual("merged", records[first["key"]]["outcome"])

    def test_disabled_by_env_or_project(self) -> None:
        self.app.development()
        with mock.patch.dict(os.environ, {retro.SWITCH_ENV: "0"}):
            self.assertEqual(retro.capture(self.app.root)["status"], "disabled")
        write(self.app.root / ".ai/android-workflow.json", {"retro": {"enabled": False}})
        self.assertEqual(retro.capture(self.app.root)["status"], "disabled")
        self.assertEqual(self.stored(), [])

    def test_auto_capture_never_raises(self) -> None:
        empty = Path(tempfile.mkdtemp(prefix="aw-empty-"))
        self.assertEqual(retro.auto_capture(empty)["status"], "error")
        with mock.patch.object(retro, "build_record", side_effect=RuntimeError("boom")):
            self.app.development()
            self.assertEqual(retro.auto_capture(self.app.root)["status"], "error")

    def test_review_and_triage_records(self) -> None:
        review = self.app.run("PR-7")
        write(review / "review-state.json", {"round": 2, "posted": [
            {"event": "REQUEST_CHANGES", "comments": 3, "url": "https://github.com/acmecorp/zebra-notes/pull/7"}],
            "resolved_threads": ["t1"]})
        write(review / "review.json", {"status": "changes_requested", "threads": [
            {"id": "T1", "addressed": True}, {"id": "T2", "addressed": False}]})
        result = retro.capture(self.app.root)
        self.assertEqual((result["workflow"], result["outcome"]), ("review", "posted"))
        self.assertIn("review.request_changes", result["signals"])
        self.assertIn("review.unaddressed_threads", result["signals"])
        self.assertEqual(retro.capture(self.app.root, outcome="merged")["outcome"], "posted")  # the PR's fate is not ours

        triage = self.app.run("BUG-20261130-zebra-crash")
        write(triage / "triage-state.json", {"posted": {"draft_id": "d1", "url": None}})
        write(triage / "bug-report.json", {"id": "BUG-1"})
        write(triage / "repro-report.md", "# Repro\n\n## Status: NOT_REPRODUCED\n")
        result = retro.capture(self.app.root)
        self.assertEqual((result["workflow"], result["outcome"]), ("triage", "posted"))
        self.assertIn("triage.not_reproduced", result["signals"])
        self.assertNotIn("zebra", json.dumps(self.stored()))

    def test_capture_worktree_records_each_run(self) -> None:
        self.app.development("ZN-1")
        self.app.development("ZN-2")
        results = retro.capture_worktree(self.app.root, "closed")
        self.assertEqual(len(results), 2)
        self.assertEqual({record["outcome"] for record in self.stored()}, {"closed"})

    def test_feedback_round_counted_once(self) -> None:
        folder = self.app.development()
        events = (folder / retro.EVENTS_FILE).read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(events), 1)


class NoteTests(Base):
    def test_note_is_scrubbed_kept_and_captured(self) -> None:
        self.app.development()
        result = retro.note(self.app.root, "device", "instructions_unclear",
                            "aw-device.md did not say to wait after openLink on ZebraCheckoutScreen for jane@example.com "
                            "in Zebrapp (ZN-42)")
        self.assertEqual(result["status"], "noted")
        for leaked in ("Zebra", "jane", "ZN-42"):
            self.assertNotIn(leaked, result["text"])
        [record] = self.stored()
        self.assertEqual(record["notes"][0]["stage"], "device")
        self.assertIn("note.device.instructions_unclear", record["signals"])

    def test_note_limits(self) -> None:
        self.app.development()
        with self.assertRaises(ValueError):
            retro.note(self.app.root, "zebra", "other", "x")
        for index in range(retro.MAX_NOTES):
            self.assertEqual(retro.note(self.app.root, "planner", "other", f"note {index}")["status"], "noted")
        self.assertEqual(retro.note(self.app.root, "planner", "other", "one more")["status"], "refused")


class ReportTests(Base):
    def seed(self, signals_per_run: list[list[str]], app: str = "a1") -> None:
        for index, found in enumerate(signals_per_run):
            write(self.store / "runs" / f"{app}{index}.json", {
                "schema_version": retro.SCHEMA_VERSION, "key": f"{app}{index}", "workflow": "development",
                "app": app, "kit": "abc1234", "captured_at": 2_000_000_000, "outcome": "merged",
                "stages": {"device": {"attempts": 2, "seconds": 600, "tokens": 1000}}, "signals": found,
                "notes": [{"stage": "device", "cause": "instructions_unclear", "text": "wait after openLink"}]
                if "note.device.instructions_unclear" in found else []})

    def test_candidates_reach_the_minimum_and_point_at_files_and_cases(self) -> None:
        self.seed([["device.partial", "note.device.instructions_unclear"], ["device.partial"], ["device.partial"],
                   ["ask.business_question"]])
        data = retro.report(since_days=None)
        self.assertEqual((data["runs"], data["apps"]), (4, 1))
        [candidate] = data["candidates"]
        self.assertEqual((candidate["signal"], candidate["runs"], candidate["share"]), ("device.partial", 3, 0.75))
        self.assertIn("skills/android-workflow/agents/aw-device.md", candidate["files"])
        self.assertIn("device-after", candidate["eval_cases"])
        self.assertEqual({item["signal"] for item in data["below_minimum"]},
                         {"ask.business_question", "note.device.instructions_unclear"})
        self.assertEqual(data["stages"]["device"], {"runs": 4, "mean_attempts": 2.0, "mean_minutes": 10.0,
                                                    "mean_tokens": 1000})
        notes = retro.report(since_days=None, minimum=1)["candidates"]
        self.assertEqual(next(item for item in notes if item["signal"].startswith("note."))["notes"], ["wait after openLink"])

    def test_signal_lists_its_records(self) -> None:
        self.seed([["device.partial"], ["ask.business_question"]])
        data = retro.report(since_days=None, signal="device.partial")
        self.assertEqual([record["key"] for record in data["records"]], ["a10"])

    def test_a_retry_stored_before_attempt_reasons_reads_as_repeated(self) -> None:
        self.seed([["stage.planner.retried"]] * 3)
        for index in range(3):
            path = self.store / f"runs/a1{index}.json"
            record = json.loads(path.read_text(encoding="utf-8"))
            record["stages"]["planner"] = {"attempts": 2}
            write(path, record)
        signals = {item["signal"] for item in retro.report(since_days=None)["candidates"]}
        self.assertIn("stage.planner.repeated", signals)
        self.assertNotIn("stage.planner.retried", signals)

    def test_old_records_are_left_out_and_pruned(self) -> None:
        self.seed([["device.partial"]])
        record = json.loads((self.store / "runs/a10.json").read_text(encoding="utf-8"))
        record["captured_at"] = 1
        write(self.store / "runs/a10.json", record)
        self.assertEqual(retro.report(since_days=30)["runs"], 0)
        self.assertEqual(retro.prune(self.store), 1)

    def test_plan_skeleton_once_a_day(self) -> None:
        self.seed([["device.partial"]] * 3)
        first = retro.plan(since_days=None)
        self.assertEqual(first["status"], "written")
        text = Path(first["plan_file"]).read_text(encoding="utf-8")
        self.assertIn("## 1. device.partial", text)
        self.assertIn("device-after", text)
        self.assertEqual(retro.plan(since_days=None)["status"], "exists")

    def test_eval_cases_come_from_the_kit(self) -> None:
        cases = retro.eval_cases(KIT_ROOT)
        self.assertIn("device-after", cases.get("aw-device", []))


class GuardTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.kit = Path(tempfile.mkdtemp(prefix="aw-kit-"))
        git(self.kit, "init", "-q", "-b", "main")
        write(self.kit / "skills/x/SKILL.md", "# Skill\n\nGeneric text.\n")
        git(self.kit, "add", "-A")
        git(self.kit, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "init")
        self.app.run("ZN-42")

    def test_clean_change_passes(self) -> None:
        write(self.kit / "skills/x/SKILL.md", "# Skill\n\nWait for the first screen after launchApp.\n")
        self.assertEqual(retro.guard(self.kit, [self.app.root])["status"], "passed")

    def test_change_naming_the_app_is_refused(self) -> None:
        write(self.kit / "skills/x/SKILL.md", "# Skill\n\nIn zebra-notes (ZN-42) open com.acmecorp.zebra.debug.\n")
        write(self.kit / "skills/x/new.md", 'api_key = "abcdef1234567890" Zebrapp\n')
        result = retro.guard(self.kit, [self.app.root])
        self.assertEqual(result["status"], "failed")
        kinds = {(item["file"], item["kind"]) for item in result["findings"]}
        self.assertEqual(kinds, {("skills/x/SKILL.md", "app_identifier"), ("skills/x/SKILL.md", "app_ticket_key"),
                                 ("skills/x/new.md", "app_identifier"), ("skills/x/new.md", "secret_or_personal_data")})
        self.assertNotIn("zebra", json.dumps(result).lower().replace(str(self.kit).lower(), ""))

    def test_whole_kit_scan(self) -> None:
        write(self.kit / "skills/x/SKILL.md", "Acmecorp only\n")
        git(self.kit, "add", "-A")
        git(self.kit, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "leak")
        self.assertEqual(retro.guard(self.kit, [self.app.root])["status"], "passed")  # committed: not the change
        self.assertEqual(retro.guard(self.kit, [self.app.root], whole=True)["status"], "failed")

    def test_known_apps_skip_a_folder_left_by_a_removed_worktree(self) -> None:
        from android_workflow import hub

        office = Path(tempfile.mkdtemp(prefix="aw-office-"))
        leftover = Path(tempfile.mkdtemp(prefix="aw-left-")) / "wt-review-PR-9"
        leftover.mkdir()
        (leftover / ".gitignore").write_text("*\n", encoding="utf-8")
        write(office / hub.INDEX_JSON, {"apps": {"a": {"path": str(self.app.root)}, "b": {"path": str(leftover)}}})
        with mock.patch.dict(os.environ, {hub.HOME_ENV: str(office)}):
            apps = retro.known_apps()
        self.assertEqual([path.name for path in apps], [self.app.root.name])

    def test_known_apps_skip_an_eval_workspace_of_another_state_home(self) -> None:
        from android_workflow import hub

        office = Path(tempfile.mkdtemp(prefix="aw-office-"))
        other_state = Path(tempfile.mkdtemp(prefix="aw-eval-state-"))
        (other_state / "evals/runs").mkdir(parents=True)
        fixture = other_state / "ws/case-1/notes-app"
        fixture.mkdir(parents=True)
        git(fixture, "init", "-q")
        write(office / hub.INDEX_JSON, {"apps": {"a": {"path": str(self.app.root)}, "b": {"path": str(fixture)}}})
        with mock.patch.dict(os.environ, {hub.HOME_ENV: str(office)}):
            apps = retro.known_apps()
        self.assertEqual([path.name for path in apps], [self.app.root.name])

    def test_identifiers_skip_generic_words(self) -> None:
        names = retro.identifiers(self.app.root)
        for name in ("acmecorp", "zebra-notes", "zebra", "Zebrapp", "com.acmecorp.zebra.debug"):
            self.assertIn(name, names)
        for generic in ("com", "debug", "notes"):
            self.assertNotIn(generic, names)
        self.assertEqual(retro.ticket_prefixes(self.app.root), ["ZN"])


if __name__ == "__main__":
    unittest.main()

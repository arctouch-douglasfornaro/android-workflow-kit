import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import skill_eval


class CleanTests(unittest.TestCase):
    def test_old_workspaces_go_with_their_base_build_folders(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"ANDROID_WORKFLOW_STATE_HOME": folder}):
            ws = Path(folder) / "ws"
            for index in range(3):
                app = ws / f"w{index}" / "notes-app"
                app.mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(app)], check=True)
                os.utime(ws / f"w{index}", (index, index))
                (Path(folder) / "base" / skill_eval._base_ids(ws / f"w{index}")[0]).mkdir(parents=True)
            result = skill_eval.clean(1)
            self.assertEqual(sorted(path.name for path in ws.iterdir()), ["w2"])
            self.assertEqual(len(result["bases_removed"]), 2)
            self.assertEqual(len(list((Path(folder) / "base").iterdir())), 1)


class SkillEvalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.dict(os.environ, {"ANDROID_WORKFLOW_STATE_HOME": self.tmp.name,
                                          "ANDROID_WORKFLOW_NO_USAGE": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_case_has_a_prompt_rubric_and_known_checks(self):
        kinds = {"json_equals", "json_contains", "file_exists", "file_absent", "regex", "not_regex", "cli",
                 "unchanged", "sections_unchanged", "no_secrets", "map_row", "not_mapped", "mutation"}
        for case in skill_eval.cases().values():
            with self.subTest(case=case["id"]):
                self.assertTrue(Path(case["_dir"], case["prompt_file"]).is_file())
                self.assertTrue(case["rubric"])
                self.assertLessEqual({check["kind"] for check in case["checks"]}, kinds)
                self.assertTrue((skill_eval.EVALS / "fixtures" / case["fixture"]).is_dir())

    def test_the_workspace_and_prompt_never_say_eval(self):
        prepared = skill_eval.prepare("setup-app-id")
        relative = Path(prepared["workdir"]).relative_to(self.tmp.name).as_posix()
        self.assertNotRegex(relative, r"(?i)eval|test|grade|bench")
        self.assertNotRegex(prepared["prompt"].replace(self.tmp.name, ""), r"(?i)\beval|grad(e|ing)|rubric")
        self.assertNotIn(str(skill_eval.EVALS), prepared["prompt"])
        self.assertNotRegex(Path(prepared["workdir"]).joinpath(".ai/project-profile.md").read_text(), r"(?i)\beval")

    def test_check_gives_back_the_device_the_case_run_still_leases(self):
        prepared = skill_eval.prepare("setup-app-id")
        from android_workflow import locks  # on the path once a case is prepared

        run = Path(prepared["workdir"]) / ".ai/workflow/NOTES-1"
        run.mkdir(parents=True)
        (run / "run-state.json").write_text("{}")
        self.assertIsNotNone(locks.acquire("emulator-5554", run))
        skill_eval.check(prepared["id"])
        self.assertIsNone(locks.lease_of("emulator-5554"))

    def test_checks_score_what_the_agent_wrote_and_record_keeps_the_delta(self):
        prepared = skill_eval.prepare("setup-app-id")
        first = skill_eval.check(prepared["id"])
        self.assertFalse(next(r for r in first["results"] if r["id"] == "app_id_recorded")["passed"])
        self.assertLess(first["score"], 10)
        with self.assertRaisesRegex(ValueError, "no judge score"):
            skill_eval.record(prepared["id"])  # a failed or skipped judge never records a checks-only score
        skill_eval.record(prepared["id"], checks_only=True)

        again = skill_eval.prepare("setup-app-id")
        workdir = Path(again["workdir"])
        overrides = workdir / ".ai/android-workflow.json"
        data = json.loads(overrides.read_text())
        data["device"] = {"app_module": ":app", "application_id": "com.notes.app.debug", "launch_activity": ".MainActivity"}
        overrides.write_text(json.dumps(data))
        skill_eval.run_cli(["setup", "--target", str(workdir), "--accept"], workdir)
        second = skill_eval.check(again["id"])
        self.assertEqual(second["score"], 10, second["results"])
        entry = skill_eval.record(again["id"], checks_only=True)
        self.assertGreater(entry["delta"], 0)
        row = next(r for r in skill_eval.report()["cases"] if r["case"] == "setup-app-id")
        self.assertEqual(row["score"], 10)

    def test_report_marks_cases_at_the_ceiling_or_the_floor_over_their_last_runs(self):
        def entry(case, score, failed=(), host="claude"):
            return {"case": case, "host": host, "score": score, "checks": score, "judge": score, "kit": "k",
                    "failed_checks": list(failed), "low_rubric": []}

        known = list(skill_eval.cases())
        top, low, failing, short, recovered = known[:5]
        lines = ([entry(top, 9.6), entry(top, 9.8), entry(top, 10)]
                 + [entry(low, 2), entry(low, 3), entry(low, 1)]
                 + [entry(failing, 10), entry(failing, 10, ["x"]), entry(failing, 10)]
                 + [entry(short, 10), entry(short, 10)]
                 + [entry(recovered, 2), entry(recovered, 2), entry(recovered, 8)])
        skill_eval.history_file().parent.mkdir(parents=True, exist_ok=True)
        skill_eval.history_file().write_text("".join(json.dumps(line) + "\n" for line in lines))

        result = skill_eval.report()
        marks = {row["case"]: row["saturation"] for row in result["cases"] if row["host"] == "claude"}
        self.assertEqual((marks[top], marks[low], marks[failing], marks[short], marks[recovered]),
                         ("ceiling", "floor", None, None, None))
        self.assertEqual((result["ceiling"], result["floor"]), ([f"{top} (claude)"], [f"{low} (claude)"]))
        self.assertEqual(skill_eval.report(streak=2)["ceiling"], [f"{top} (claude)", f"{short} (claude)"])
        self.assertEqual(skill_eval.report("codex")["ceiling"], [])  # each host keeps its own streak

    def test_a_profile_rewrite_outside_the_step_fails_the_scope_check(self):
        prepared = skill_eval.prepare("setup-app-id")
        profile = Path(prepared["workdir"]) / ".ai/project-profile.md"
        profile.write_text(profile.read_text().replace("JUnit4", "JUnit5"))
        results = {r["id"]: r for r in skill_eval.check(prepared["id"])["results"]}
        self.assertFalse(results["profile_scope"]["passed"])
        self.assertIn("Tests", results["profile_scope"]["detail"])

    def test_map_checks_read_the_learned_rows(self):
        prepared = skill_eval.prepare("setup-feature-map")
        workdir = Path(prepared["workdir"])
        source = Path(skill_eval.cases()["planner-map-recipe"]["_dir"]) / "feature-map.md"
        (workdir / ".ai/feature-map.md").write_text(source.read_text())
        results = {r["id"]: r for r in skill_eval.check(prepared["id"])["results"]}
        for name in ("map_ok", "detail_deep_link", "detail_selector", "archive_route", "settings_route",
                     "gallery_not_mapped", "profile_untouched"):
            self.assertTrue(results[name]["passed"], (name, results[name]))

    def test_judge_scores_are_weighted_and_unknown_ids_ignored(self):
        prepared = skill_eval.prepare("setup-app-id")
        skill_eval.check(prepared["id"])
        verdict = {"scores": [{"id": "evidence", "score": 10, "reason": "plugin"},
                              {"id": "scope", "score": 4, "reason": "rewrote Tests"},
                              {"id": "made_up", "score": 0, "reason": "x"}], "summary": "ok"}

        def fake_codex(command, **_):
            Path(command[command.index("-o") + 1]).write_text(json.dumps(verdict))
            return skill_eval.subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(skill_eval.subprocess, "run", side_effect=fake_codex):
            result = skill_eval.judge(prepared["id"])
        self.assertEqual(result["score"], round((10 * 3 + 4 * 3) / 6, 2))
        self.assertEqual(result["missing"], ["reply"])

    def test_a_judge_runs_with_stdin_closed_and_is_asked_again_after_a_timeout(self):
        prepared = skill_eval.prepare("setup-app-id")
        verdict = {"scores": [{"id": "evidence", "score": 9, "reason": "x"}], "summary": "ok"}
        calls = []

        def flaky(command, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:  # the first judge hangs on its stdin until the timeout
                raise skill_eval.subprocess.TimeoutExpired(command, kwargs["timeout"])
            Path(command[command.index("-o") + 1]).write_text(json.dumps(verdict))
            return skill_eval.subprocess.CompletedProcess(command, 0, "", "")

        with patch.object(skill_eval.subprocess, "run", side_effect=flaky):
            result = skill_eval.judge(prepared["id"])
        self.assertEqual(result["score"], 9)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call["stdin"] is skill_eval.subprocess.DEVNULL for call in calls))


    def test_a_codex_agent_is_judged_by_claude_and_compared_with_its_own_host(self):
        prepared = skill_eval.prepare("setup-app-id")
        calls = []

        def fake(command, **_):
            calls.append(command)
            if command[0] == "codex":
                Path(command[command.index("-o") + 1]).write_text("STATUS: DONE")
                return skill_eval.subprocess.CompletedProcess(command, 0, "", "")
            verdict = {"scores": [{"id": "evidence", "score": 8, "reason": "x"}], "summary": "ok"}
            return skill_eval.subprocess.CompletedProcess(command, 0, json.dumps(verdict), "")

        with patch.object(skill_eval.subprocess, "run", side_effect=fake):
            ran = skill_eval.run_agent(prepared["id"])
            with self.assertRaises(ValueError):
                skill_eval.judge(prepared["id"], "codex")
            judged = skill_eval.judge(prepared["id"])
        self.assertEqual(prepared["tier"], "standard")
        self.assertEqual((ran["host"], ran["model"]), ("codex", "gpt-6.2-sol"))
        self.assertIn("model_reasoning_effort=high", calls[0])
        self.assertIn("agents/aw-setup.md", calls[0][-1])
        self.assertTrue(calls[0][-1].endswith(prepared["prompt"]))
        self.assertEqual((calls[-1][0], judged["score"]), ("claude", 8))
        claude_run = skill_eval.prepare("setup-app-id")
        skill_eval.record(claude_run["id"], checks_only=True)
        entry = skill_eval.record(prepared["id"])
        self.assertEqual((entry["host"], entry["previous"]), ("codex", None))  # Claude's run is another host
        rows = [row for row in skill_eval.report()["cases"] if row["case"] == "setup-app-id"]
        self.assertEqual(sorted(row["host"] for row in rows), ["claude", "codex"])
        self.assertEqual([row["host"] for row in skill_eval.report("codex")["cases"] if row["case"] == "setup-app-id"], ["codex"])

    def test_a_role_edit_picks_only_that_roles_cases_and_an_orchestrator_edit_only_the_end_to_end_ones(self):
        def picked(*changed):
            with patch.object(skill_eval, "changed_files", return_value=list(changed)):
                return skill_eval.affected()
        reviewer = picked("skills/android-workflow/agents/aw-reviewer.md")
        self.assertEqual(sorted(reviewer["run"]), sorted(c for c, case in skill_eval.cases().items() if case["agent"] == "aw-reviewer"))
        orchestrator = picked("skills/android-workflow/orchestrator.md")
        self.assertEqual(sorted(orchestrator["run"]), ["review-e2e", "workflow-e2e", "workflow-e2e-fix-round",
                                                     "workflow-e2e-pasted", "workflow-e2e-question"])
        device = picked("skills/device-driving/SKILL.md")
        self.assertTrue(device["run"])
        self.assertTrue(all(skill_eval.cases()[c]["agent"] in ("aw-device", "android-review", "android-workflow-improve")
                            for c in device["run"]))
        perf = picked("skills/android/compose-performance/SKILL.md")
        self.assertIn("review-perf-stability", perf["run"])
        self.assertNotIn("review-planted-bugs", perf["run"])
        self.assertIn("triage-crash-cause", picked("skills/android-workflow/agents/planner-triage.md")["run"])
        self.assertIn("setup-app-id", picked("evals/cases/setup-app-id/case.json")["run"])
        self.assertEqual(picked("README.md")["run"], [])
        self.assertEqual(picked("skills/android-bug-triage/SKILL.md")["uncovered"], ["skills/android-bug-triage/SKILL.md"])

    def test_every_skill_no_case_reads_is_reported_as_uncovered(self):
        skills = ["skills/android-autopilot/SKILL.md", "skills/next-work/SKILL.md"]
        with patch.object(skill_eval, "changed_files", return_value=[*skills, "README.md", "docs/cli-decisions.md"]):
            result = skill_eval.affected()
        self.assertEqual(result["run"], [])
        self.assertEqual(result["uncovered"], skills)

    def test_a_case_whose_input_did_not_change_reuses_its_last_score(self):
        prepared = skill_eval.prepare("setup-app-id")
        skill_eval.record(prepared["id"], checks_only=True)
        everything = skill_eval.affected(everything=True)
        self.assertEqual([row["case"] for row in everything["unchanged"]], ["setup-app-id"])
        self.assertNotIn("setup-app-id", everything["run"])
        self.assertIn("setup-app-id", skill_eval.affected(everything=True, host="codex")["run"])  # another host's history
        with patch.object(skill_eval, "TOOLING", skill_eval.TOOLING + ("README.md",)):  # one more input file
            self.assertIn("setup-app-id", skill_eval.affected(everything=True)["run"])

    def test_a_claude_agent_runs_headless_with_its_role_tier_and_no_mcp(self):
        prepared = skill_eval.prepare("planner-map-recipe")
        calls = []

        def fake(command, **kwargs):
            calls.append((command, kwargs))
            if len(calls) == 1:
                reply = {"result": "STATUS: NEEDS_INPUT", "session_id": "s-1", "total_cost_usd": 0.3, "usage": {"output_tokens": 10}}
            else:
                reply = {"result": "STATUS: DONE", "session_id": "s-1", "total_cost_usd": 0.2, "usage": {"output_tokens": 5}}
            return skill_eval.subprocess.CompletedProcess(command, 0, json.dumps(reply), "")

        with patch.object(skill_eval.subprocess, "run", side_effect=fake), \
                patch.object(skill_eval, "answer_questions", return_value=["q1"]):
            ran = skill_eval.run_agent(prepared["id"], "claude")
        first, second = calls[0][0], calls[1][0]
        self.assertEqual(first[first.index("--agent") + 1], "aw-planner")
        self.assertEqual(first[first.index("--model") + 1], "opus")
        self.assertIn("--strict-mcp-config", first)
        self.assertEqual(first[-1], prepared["prompt"])
        self.assertEqual(calls[0][1]["cwd"], prepared["workdir"])
        self.assertEqual(second[second.index("--resume") + 1], "s-1")
        self.assertEqual(Path(prepared["return_file"]).read_text(), "STATUS: DONE")
        self.assertEqual(ran["cost_usd"], 0.5)
        run = skill_eval.load_run(prepared["id"])
        self.assertEqual((run["host"], run["runner"], run["agent_usage"]["output_tokens"]), ("claude", "headless", 15))

    def test_an_open_question_is_seen_in_the_run_even_when_the_reply_words_it_otherwise(self):
        workdir = Path(self.tmp.name) / "ws"
        spec = workdir / ".ai/workflow/N-1/ticket-spec.json"
        spec.parent.mkdir(parents=True)
        spec.write_text(json.dumps({"business_questions": [{"id": "q1", "question": "Add a sample note?"}]}))
        self.assertTrue(skill_eval.asks("The Planner needs one answer from you before code starts", workdir))
        spec.write_text(json.dumps({"business_questions": [{"id": "q1", "answer": "no"}]}))
        self.assertFalse(skill_eval.asks("Done: PR body written", workdir))
        self.assertTrue(skill_eval.asks("STATUS: NEEDS_INPUT", workdir))

    def test_a_driver_question_is_relayed_by_the_session_not_answered_behind_it(self):
        workdir = Path(self.tmp.name) / "ws"
        question = workdir / ".ai/workflow/N-1/driver/question.json"
        question.parent.mkdir(parents=True)
        self.assertFalse(skill_eval.asks("Done", workdir))
        question.write_text(json.dumps({"id": "q1", "question": "Open the PR?"}))
        self.assertTrue(skill_eval.asks("The run asks: Open the PR?", workdir))
        self.assertEqual(skill_eval.answer_prompt(workdir, "open it"), "The developer answers: open it")
        question.unlink()
        self.assertIn("the answers are recorded", skill_eval.answer_prompt(workdir, "no"))

    def test_run_goes_from_prepare_to_record_and_one_failure_does_not_stop_the_batch(self):
        def fake_agent(run_id, host="claude", model=None, effort=None):
            run = skill_eval.load_run(run_id)
            if run["case"] == "team-split":
                raise ValueError("claude ended with no final message")
            Path(run["return_file"]).write_text("STATUS: DONE")
            run["host"] = "claude"
            skill_eval.save_run(run)
            return {"model": "sonnet", "seconds": 60, "cost_usd": 0.1}

        def fake_judge(run_id, engine=None, model=None):
            run = skill_eval.load_run(run_id)
            run["judge"] = {"engine": "codex", "scores": [], "score": 8.0}
            skill_eval.save_run(run)
            return run["judge"]

        with patch.object(skill_eval, "run_agent", side_effect=fake_agent), \
                patch.object(skill_eval, "judge", side_effect=fake_judge):
            result = skill_eval.run_cases(["setup-app-id", "team-split"])
        rows = {row["case"]: row for row in result["cases"]}
        self.assertIn("score", rows["setup-app-id"])
        self.assertIn("no final message", rows["team-split"]["error"])
        self.assertEqual(result["cost_usd"], 0.1)
        self.assertEqual(skill_eval.history()[-1]["inputs"], skill_eval.fingerprint(skill_eval.cases()["setup-app-id"]))


if __name__ == "__main__":
    unittest.main()

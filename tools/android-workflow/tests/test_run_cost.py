"""What a whole run cost: every request of its agents and of the orchestrator's session, priced."""

from __future__ import annotations

import os
import tempfile

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", tempfile.mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", tempfile.mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import itertools
import json
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from android_workflow import retro, usage

IDS = itertools.count(1)
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"


def iso(when: float) -> str:
    return datetime.fromtimestamp(when, timezone.utc).isoformat().replace("+00:00", "Z")


def request(when: float, model: str, ident: str | None = None, read: int = 1000, write: int = 100,
            ttl: str = "1h", output: int = 10) -> dict:
    split = {"ephemeral_1h_input_tokens": write if ttl == "1h" else 0,
             "ephemeral_5m_input_tokens": write if ttl == "5m" else 0}
    return {"type": "assistant", "timestamp": iso(when),
            "message": {"id": ident or f"msg_{next(IDS)}", "model": model, "role": "assistant",
                        "usage": {"input_tokens": 1, "cache_creation_input_tokens": write,
                                  "cache_read_input_tokens": read, "output_tokens": output,
                                  "cache_creation": split}}}


def user(when: float, text: str) -> dict:
    return {"type": "user", "timestamp": iso(when), "message": {"role": "user", "content": text}}


def write_lines(path: Path, lines: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


class RunCostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.claude, self.codex = base / "claude", base / "codex"
        self.env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_HOME": str(self.codex),
                                                retro.STORE_ENV: str(base / "store")})
        self.env.start()
        os.environ.pop("ANDROID_WORKFLOW_NO_USAGE", None)
        for cache in (usage._CACHE, usage._SESSIONS, usage._FIRST_PROMPTS, usage._NAMED):
            cache.clear()
        self.target = (base / "app").resolve()
        self.now = time.time()
        self.run = self.make_run("TICK-1", self.now - 600)

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()
        for cache in (usage._CACHE, usage._SESSIONS, usage._FIRST_PROMPTS, usage._NAMED):
            cache.clear()

    def make_run(self, name: str, created: float) -> Path:
        run = self.target / ".ai" / "workflow" / name
        run.mkdir(parents=True, exist_ok=True)
        (run / "run-state.json").write_text(json.dumps({"created_at": int(created)}), encoding="utf-8")
        return run

    def subagent(self, agent_type: str, run: Path, lines: list[dict]) -> Path:
        path = self.claude / "projects" / "-app" / "sess" / "subagents" / f"agent-a{next(IDS)}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".meta.json").write_text(json.dumps({"agentType": agent_type}), encoding="utf-8")
        prompt = user(self.now - 500, f"TARGET={self.target}\nRUN={run}\nDo the work.")
        return write_lines(path, [prompt, *lines])

    def session(self, lines: list[dict]) -> Path:
        return write_lines(self.claude / "projects" / "-app" / f"s{next(IDS)}.jsonl", lines)

    def cost(self, run: Path | None = None) -> dict | None:
        run = run or self.run
        return usage.run_cost(self.target, run, retro.run_started(run), retro.prices(self.target))

    def test_sums_every_request_once_by_kind_and_prices_it(self) -> None:
        # The same request written once per content block: counted once, with its last usage.
        self.subagent("aw-planner", self.run, [
            request(self.now - 400, OPUS, ident="m1", output=5),
            request(self.now - 400, OPUS, ident="m1", output=50),
            request(self.now - 300, OPUS, ident="m2", ttl="5m"),
        ])
        cost = self.cost()
        planner = cost["stages"]["T3"]
        self.assertEqual(planner["requests"], 2)
        self.assertEqual(planner["model"], OPUS)
        self.assertEqual(planner["processed_tokens"], {"input": 2, "cache_write_1h": 100, "cache_write_5m": 100,
                                                       "cache_read": 2000, "output": 60})
        expected = (2 * 4 + 100 * 8 + 100 * 5 + 2000 * 0.2 + 60 * 20) / 1e6
        self.assertAlmostEqual(planner["cost_usd"], round(expected, 4))
        self.assertAlmostEqual(cost["cost_usd"], round(expected, 4))
        self.assertEqual(cost["processed_tokens"], 2262)

    def test_requests_before_the_run_started_are_left_out(self) -> None:
        self.subagent("aw-implementer", self.run, [request(self.now - 4000, SONNET), request(self.now - 100, SONNET)])
        self.assertEqual(self.cost()["stages"]["T4"]["requests"], 1)

    def test_headless_resume_attributes_requests_to_the_attempt_that_sent_them(self) -> None:
        before, after, head = "1" * 32, "2" * 32, "a" * 40
        opus, sonnet = "claude-opus-5-6", "claude-sonnet-5-6"
        prompt = f"AW_DRIVER=1\nRUN={self.run}\nAW_STAGE=Reviewer\nAW_ATTEMPT="
        duplicate = request(self.now - 250, opus, ident="duplicate", output=20)
        self.session([user(self.now - 300, prompt + before + " " + head), duplicate,
                      user(self.now - 200, prompt + after + " " + head), duplicate,
                      request(self.now - 100, sonnet)])
        result = retro.record_cost(self.target, self.run)
        self.assertEqual(2, result["stages"]["T6"]["requests"])
        self.assertEqual({before, after}, set(result["attempts"]))
        self.assertEqual({opus}, set(result["attempts"][before]["models"]))
        self.assertEqual({sonnet}, set(result["attempts"][after]["models"]))
        self.assertAlmostEqual(0.001404, result["attempts"][before]["usd"])
        self.assertAlmostEqual(0.000602, result["attempts"][after]["usd"])
        self.assertEqual("reviewer", retro._cost(self.run)["attempts"][after]["stage"])

    def test_an_agent_of_another_run_is_not_counted(self) -> None:
        other = self.make_run("TICK-2", self.now - 600)
        self.subagent("aw-reviewer", other, [request(self.now - 100, OPUS)])
        self.assertIsNone(self.cost())

    def test_orchestrator_session_serving_two_runs_splits_by_the_run_it_named_last(self) -> None:
        second = self.make_run("TICK-2", self.now - 300)
        first_cmd = f"python3 cli.py next --target {self.target}  # {self.target}/.ai/workflow/TICK-1"
        second_cmd = f"cat {self.target}/.ai/workflow/TICK-2/plan.md"
        self.session([
            user(self.now - 700, "/android-workflow TICK-1"),
            request(self.now - 690, OPUS),  # before any mention, 110 s before the run started: this run's
            user(self.now - 650, first_cmd),
            request(self.now - 640, OPUS),
            request(self.now - 630, OPUS),
            user(self.now - 320, second_cmd),
            request(self.now - 310, OPUS),
            request(self.now - 200, OPUS),
            request(self.now - 190, OPUS),
        ])
        first, other = self.cost(), self.cost(second)
        self.assertEqual(first["stages"]["orchestrator"]["requests"], 3)
        self.assertEqual(other["stages"]["orchestrator"]["requests"], 3)
        self.assertEqual(first["stages"]["orchestrator"]["model"], OPUS)

    def test_a_session_that_names_the_run_only_under_another_app_is_not_this_runs(self) -> None:
        self.session([user(self.now - 100, "cat /elsewhere/app/.ai/workflow/TICK-1/plan.md"), request(self.now - 90, OPUS)])
        self.assertIsNone(self.cost())

    def test_a_session_that_only_reads_the_run_is_not_its_orchestrator(self) -> None:
        quoted = {"type": "user", "timestamp": iso(self.now - 95), "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "<command-name>/android-workflow</command-name>"}]}}
        self.session([user(self.now - 100, f"why is {self.target}/.ai/workflow/TICK-1 slow?"), quoted,
                      request(self.now - 90, OPUS)])
        self.assertIsNone(self.cost())

    def test_the_drivers_setup_before_the_run_counts_as_setup(self) -> None:
        prompt = user(self.now - 900, f"TARGET={self.target}\nCLI=python3 ~/.ai/bin/android-workflow\n"
                                      "AW_STAGE=Setup\nAW_DRIVER=1\nLearn the project.")
        self.session([prompt, request(self.now - 890, OPUS), request(self.now - 700, OPUS)])
        later = user(self.now + 600, f"TARGET={self.target}\nAW_STAGE=Setup\nAW_DRIVER=1\nLearn it again.")
        self.session([later, request(self.now + 610, OPUS)])
        cost = self.cost()
        self.assertEqual(cost["stages"]["T0"]["requests"], 2)

    def test_kit_folders_are_not_runs(self) -> None:
        self.session([user(self.now - 100, f"ls {self.target}/.ai/workflow/_cache"), request(self.now - 90, OPUS)])
        self.assertIsNone(self.cost())

    def test_no_transcript_leaves_no_cost_and_capture_still_works(self) -> None:
        self.assertIsNone(self.cost())
        result = retro.capture(self.target, agent_dir=self.run)
        self.assertEqual(result["status"], "captured")
        self.assertNotIn("cost", json.loads((self.run / "run-state.json").read_text()))
        self.assertFalse((self.run / "stage-metrics.json").exists())
        record = retro.records()[0]
        self.assertNotIn("cost", record)

    def test_a_timed_out_checkpoint_keeps_the_previous_claude_stage(self) -> None:
        self.subagent("aw-planner", self.run, [request(self.now - 100, OPUS)])
        first = retro.record_cost(self.target, self.run)
        self.subagent("aw-implementer", self.run, [request(self.now - 60, SONNET)])
        truncated = self.cost()
        truncated.update(stages={"T4": truncated["stages"]["T4"]}, incomplete=True)
        with mock.patch.object(usage, "run_cost", return_value=truncated):
            refreshed = retro.record_cost(self.target, self.run, budget=5)
        self.assertEqual(first["stages"]["T3"], refreshed["stages"]["T3"])
        self.assertEqual(2, sum(stage["requests"] for stage in refreshed["stages"].values()))
        self.assertEqual(2_222, refreshed["processed_tokens"])
        self.assertTrue(refreshed["incomplete"])

    def test_a_model_without_price_counts_its_tokens_and_leaves_its_usd_out(self) -> None:
        self.subagent("aw-device", self.run, [request(self.now - 100, "claude-unknown-9")])
        self.subagent("aw-planner", self.run, [request(self.now - 100, OPUS)])
        cost = self.cost()
        self.assertIsNone(cost["stages"]["T7"]["cost_usd"])
        self.assertEqual(cost["unpriced"], ["T7"])
        self.assertAlmostEqual(cost["cost_usd"], cost["stages"]["T3"]["cost_usd"])

    def test_project_config_overrides_a_price(self) -> None:
        (self.target / ".ai" / "android-workflow.json").write_text(
            json.dumps({"cost": {"prices_per_mtok": {OPUS: {"output": 100}}}}), encoding="utf-8")
        self.assertEqual(retro.prices(self.target)[OPUS]["output"], 100)
        self.assertEqual(retro.prices(self.target)[OPUS]["input"], 4.0)

    def test_codex_agent_in_the_same_checkout_without_a_run_link_is_excluded(self) -> None:
        now = datetime.now()
        path = self.codex / "sessions" / f"{now.year:04d}" / f"{now.month:02d}" / f"{now.day:02d}" / "rollout-x.jsonl"
        spawn = {"agent_path": "/root/reviewer", "agent_role": None}

        def count(ordinal: int, total: dict) -> dict:
            return {"timestamp": iso(self.now - 100), "ordinal": ordinal, "type": "event_msg",
                    "payload": {"type": "token_count", "info": {"total_token_usage": total,
                                                                "last_token_usage": {"total_tokens": 5}}}}
        write_lines(path, [
            {"timestamp": iso(self.now - 200), "ordinal": 0, "type": "session_meta",
             "payload": {"id": "unlinked-reviewer", "cwd": str(self.target), "source": {"subagent": {"thread_spawn": spawn}},
                         "subagent_history_start_ordinal": 2}},
            # The parent's running total, copied in with the forked history: taken away.
            count(1, {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 100}),
            count(2, {"input_tokens": 1500, "cached_input_tokens": 1200, "output_tokens": 130}),
            count(3, {"input_tokens": 3000, "cached_input_tokens": 2500, "output_tokens": 160}),
        ])
        self.assertIsNone(self.cost())

    def test_capture_keeps_the_cost_in_stage_metrics_and_the_record_and_report_sums_it(self) -> None:
        (self.run / "stage-metrics.json").write_text(json.dumps({"schema_version": 1, "stages": {
            "T3": {"tokens": 1234, "attempts": 1, "status": "completed"}}}), encoding="utf-8")
        self.subagent("aw-planner", self.run, [request(self.now - 100, OPUS)])
        self.subagent("aw-media", self.run, [request(self.now - 100, SONNET)])
        self.session([user(self.now - 95, "/android-workflow TICK-1"),
                      user(self.now - 90, f"{self.target}/.ai/workflow/TICK-1"), request(self.now - 80, OPUS)])
        retro.capture(self.target, agent_dir=self.run)
        metrics = json.loads((self.run / "stage-metrics.json").read_text())
        self.assertEqual(metrics["stages"]["T3"]["tokens"], 1234)  # the existing figure does not change
        self.assertEqual(sorted(metrics["cost"]["stages"]), ["T3", "media", "orchestrator"])
        record = retro.records()[0]
        self.assertEqual(sorted(record["cost"]["stages"]), ["media", "orchestrator", "planner"])
        self.assertEqual(record["cost"]["stages"]["planner"]["model"], OPUS)
        self.assertNotIn(str(self.target), json.dumps(record))
        summary = retro.report()["cost"]["development"]
        self.assertEqual(summary["runs"], 1)
        self.assertAlmostEqual(summary["mean_usd_per_run"], round(record["cost"]["usd"], 2))
        self.assertEqual(list(summary["mean_usd_per_stage"])[0], "orchestrator")

    def test_report_reads_old_records_without_cost(self) -> None:
        retro.capture(self.target, agent_dir=self.run)
        self.assertEqual(retro.report()["cost"], {})

    def test_off_switch(self) -> None:
        self.subagent("aw-planner", self.run, [request(self.now - 100, OPUS)])
        with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_NO_USAGE": "1"}):
            self.assertIsNone(self.cost())


if __name__ == "__main__":
    unittest.main()

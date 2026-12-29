"""Codex usage counts only attributable requests and prices them in credits."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from android_workflow import codex_usage, retro, usage


class CodexUsageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.target = self.root / "app"
        self.run = self.target / ".ai" / "workflow" / "TASK-7"
        self.run.mkdir(parents=True)
        self.since = int(time.time()) - 10
        (self.run / "run-state.json").write_text(json.dumps({"created_at": self.since}))
        patch = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "codex"),
                                             "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                                             "ANDROID_WORKFLOW_STATE_HOME": str(self.root / "state"),
                                             "AW_RETRO_DIR": str(self.root / "retro"),
                                             "ANDROID_WORKFLOW_NO_USAGE": ""})
        patch.start()
        self.addCleanup(patch.stop)

    def line(self, kind, payload, ordinal=10):
        return {"type": kind, "payload": payload, "ordinal": ordinal,
                "timestamp": datetime.fromtimestamp(self.since + 1, timezone.utc).isoformat()}

    def rollout(self, ident, *lines, parent=None, cwd=None):
        folder = self.root / "codex" / "sessions" / datetime.now().strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        meta = {"id": ident, "cwd": str(cwd or self.target), "source": "cli"}
        if parent:
            meta.update(source={"subagent": {"thread_spawn": {"parent_thread_id": parent}}},
                        subagent_history_start_ordinal=3)
        all_lines = [self.line("session_meta", meta), *lines]
        (folder / f"rollout-{ident}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in all_lines))

    def user(self, text):
        return self.line("response_item", {"type": "message", "role": "user", "content": [{"text": text}]})

    def model(self, name):
        return self.line("turn_context", {"model": name})

    def count(self, totals, last=None, ordinal=10):
        return self.line("event_msg", {"type": "token_count", "info": {
            "total_token_usage": dict(zip(codex_usage.TOKEN_KEYS, totals)),
            "last_token_usage": dict(zip(codex_usage.TOKEN_KEYS, last or totals)),
        }}, ordinal)

    def test_driver_binds_the_run_and_deduplicates_repeated_usage(self):
        context = self.user(f"AW_DRIVER=1\nRUN={self.run}\nAW_STAGE=Planner")
        repeated = self.count((2_000_000, 1_000_000, 20_000), (1_000_000, 500_000, 10_000))
        self.rollout("driver", context, self.model("gpt-6.2-sol"), self.count((1_000_000, 500_000, 10_000)),
                     repeated, repeated)
        self.rollout("other", self.user(f"AW_DRIVER=1\nRUN={self.run.with_name('TASK-8')}"),
                     self.model("gpt-6.2-sol"), self.count((1_000_000, 0, 0)))
        self.rollout("unrelated", self.user(f"Read {self.run}/plan.md"),
                     self.model("gpt-6.2-sol"), self.count((1_000_000, 0, 0)))
        result = usage.run_cost(self.target, self.run, self.since, prices={})
        self.assertIsNone(result["cost_usd"])
        self.assertEqual({"input": 1_000_000, "cache_read": 1_000_000, "output": 20_000}, result["codex"]["tokens"])
        self.assertEqual(57.5, result["codex"]["credits"])
        self.assertEqual(2, result["codex"]["requests"])
        self.assertEqual(2_020_000, result["processed_tokens"])
        self.assertFalse(result["codex"]["partial"])
        self.assertEqual(result["codex"], retro.record_cost(self.target, self.run)["codex"])
        self.assertEqual(result["codex"], retro._cost(self.run)["codex"])
        # A later capture can still find Claude after the Codex log left the machine.
        with mock.patch.object(usage, "run_cost", return_value={"stages": {}, "processed_tokens": 30}):
            refreshed = retro.record_cost(self.target, self.run)
        self.assertEqual(2_020_030, refreshed["processed_tokens"])
        self.assertEqual(57.5, refreshed["codex"]["credits"])
        self.assertTrue(refreshed["codex"]["partial"])

    def test_interactive_child_inherits_one_run_and_excludes_forked_history(self):
        output = self.line("response_item", {"type": "message", "role": "assistant",
                            "content": [{"text": f"Started {self.run}/plan.md"}]})
        self.rollout("owner", self.user("$android-workflow TASK-7"), output, self.model("gpt-6.2-sol"),
                     self.count((100, 80, 5)))
        self.rollout("child", self.count((100, 80, 5), ordinal=2), self.model("gpt-6.1-terra"),
                     self.count((200, 150, 8), (100, 70, 3)), parent="owner")
        self.rollout("other-child", self.model("gpt-6.2-sol"), self.count((10000, 0, 0)), parent="other")
        result = codex_usage.measure(self.target, self.run, self.since, time.monotonic() + 10)
        self.assertEqual({"input": 50, "cache_read": 150, "output": 8}, result["tokens"])
        self.assertEqual({"gpt-6.1-terra", "gpt-6.2-sol"}, set(result["models"]))
        self.assertTrue(result["partial"])

    def test_an_unpriced_model_still_reports_tokens(self):
        self.rollout("driver", self.user(f"AW_DRIVER=step\nRUN={self.run}"), self.model("future-model"),
                     self.count((100, 30, 5)))
        result = codex_usage.measure(self.target, self.run, self.since, time.monotonic() + 10)
        self.assertEqual(1, result["requests"])
        self.assertIsNone(result["credits"])

    def test_a_resumed_thread_keeps_distinct_attempts_and_one_stage_total(self):
        first, second, head = "1" * 32, "2" * 32, "a" * 40
        prompt = f"AW_DRIVER=1\nRUN={self.run}\nAW_STAGE=Reviewer\nAW_ATTEMPT="
        self.rollout("resumed", self.user(prompt + first + " " + head), self.model("gpt-6.2-sol"),
                     self.count((100, 30, 5)), self.user(prompt + second + " " + head), self.model("gpt-6.1-terra"),
                     self.count((280, 150, 10)), self.count((280, 150, 10)))
        result = retro.record_cost(self.target, self.run)["codex"]
        self.assertEqual(2, result["stages"]["reviewer"]["requests"])
        self.assertEqual(result["tokens"], result["stages"]["reviewer"]["tokens"])
        self.assertEqual({first, second}, set(result["attempts"]))
        self.assertEqual({"input": 60, "cache_read": 120, "output": 5}, result["attempts"][second]["tokens"])
        self.assertEqual(head, retro._cost(self.run)["codex"]["attempts"][second]["head"])

    def test_run_id_follows_a_moved_run_and_excludes_the_previous_start(self):
        current = "1" * 8 + "-1111-1111-1111-" + "1" * 12
        previous = "2" * 8 + "-2222-2222-2222-" + "2" * 12
        state = {"run_id": current, "created_at": self.since}
        (self.run / "run-state.json").write_text(json.dumps(state))
        marker = "AW_DRIVER=1\nAW_STAGE=Reviewer\n"
        self.rollout("earlier-start", self.user(f"{marker}RUN={self.run}\nAW_RUN_ID={previous}"),
                     self.model("gpt-6.2-sol"), self.count((900, 0, 0)))
        moved_from = self.root / "old-worktree" / ".ai" / "workflow" / self.run.name
        self.rollout("moved-run", self.user(f"{marker}RUN={moved_from}\nAW_RUN_ID={current}"),
                     self.model("gpt-6.2-sol"), self.count((100, 50, 5)))
        self.rollout("watch", self.user(f"RUN={self.run}\nAW_RUN_ID={current}\nAW_STAGE=PR Watcher"),
                     self.model("gpt-6.2-sol"), self.count((100, 95, 1)))
        measured = codex_usage.measure(self.target, self.run, self.since, time.monotonic() + 10)
        self.assertEqual({"input": 55, "cache_read": 145, "output": 6}, measured["tokens"])
        self.assertEqual({"reviewer", "pr_watcher"}, set(measured["stages"]))

    def test_shared_session_reports_its_own_usage_outside_both_runs(self):
        other = self.run.with_name("TASK-8")
        command = self.line("response_item", {"type": "message", "role": "assistant",
                            "content": [{"text": f"Started {self.run}/plan.md and {other}/plan.md"}]})
        self.rollout("shared", self.user("$android-workflow"), command, self.model("gpt-6.2-sol"),
                     self.count((100, 50, 5)))
        one = retro.record_cost(self.target, self.run)
        two = codex_usage.measure(self.target, other, self.since, time.monotonic() + 10)
        self.assertEqual({}, one["codex"]["tokens"])
        self.assertEqual(one["codex"]["coordination"], retro._cost(self.run)["codex"]["coordination"])
        self.assertEqual(one["codex"]["coordination"], two["coordination"])
        [scope] = two["coordination"].values()
        self.assertEqual({"input": 50, "cache_read": 50, "output": 5}, scope["tokens"])

    def test_cli_binding_identifies_and_then_separates_the_same_interactive_thread(self):
        thread = "33333333-3333-3333-3333-333333333333"
        (self.run / "run-state.json").write_text(json.dumps({"run_id": "11111111-1111-1111-1111-111111111111"}))
        sibling = self.run.with_name("TASK-8")
        sibling.mkdir()
        (sibling / "run-state.json").write_text(json.dumps({"run_id": "22222222-2222-2222-2222-222222222222"}))
        self.rollout(thread, self.model("gpt-6.2-sol"), self.count((100, 50, 5)), cwd=self.root)
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": thread}):
            codex_usage.bind_thread(self.run)
            one = codex_usage.measure(self.target, self.run, self.since, time.monotonic() + 10)
            self.assertEqual(1, one["requests"])
            codex_usage.bind_thread(sibling)
        two = codex_usage.measure(self.target, self.run, self.since, time.monotonic() + 10)
        self.assertEqual(0, two["requests"])
        [shared] = two["coordination"].values()
        self.assertEqual(one["tokens"], shared["tokens"])

    def test_checkpoint_and_merge_replace_the_same_run_with_later_usage(self):
        (self.run / "run-state.json").write_text(json.dumps({
            "created_at": self.since, "run_id": "11111111-1111-1111-1111-111111111111",
        }))
        watch = self.run / "pr-watch.json"
        watch.write_text(json.dumps({"pr": {"number": 42}}))
        marker = self.user(f"AW_DRIVER=1\nRUN={self.run}\nAW_STAGE=PR Watcher")
        model = self.model("gpt-6.2-sol")
        first = self.count((100, 50, 5))
        self.rollout("watch", marker, model, first)
        retro.checkpoint_cost(self.target, self.run)
        [opened] = retro.records()
        self.assertEqual("pr_open", opened["outcome"])
        self.assertEqual(1, opened["cost"]["codex"]["requests"])
        self.rollout("watch", marker, model, first, self.count((200, 120, 8)))
        watch.write_text(json.dumps({"ended": "merged"}))
        retro.capture_worktree(self.target, "merged")
        [merged] = retro.records()
        self.assertEqual(opened["key"], merged["key"])
        self.assertEqual("merged", merged["outcome"])
        self.assertEqual(2, merged["cost"]["codex"]["requests"])

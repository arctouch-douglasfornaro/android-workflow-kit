"""Dashboard: the period's runs, cost, tokens and time from the retro records, joined to the office's names."""

from __future__ import annotations

import os
import tempfile

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", tempfile.mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", tempfile.mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
os.environ["ANDROID_WORKFLOW_NO_USAGE"] = "1"

import contextlib
import io
import json
import subprocess
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from android_workflow import dashboard, dashboard_live, provider_dashboard, retro
from android_workflow.cli import main

DAY = 86400
TICKET = "ZEB-42"
TITLE = "Zebra checkout shows the wrong price"
PR_URL = "https://github.com/acmecorp/zebra-notes/pull/7"


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)


def stage_cost(usd: float, model: str, tokens: int) -> dict:
    return {"usd": usd, "model": model, "host": "claude", "requests": 3,
            "tokens": {"input": 10, "output": tokens // 10, "cache_read": tokens - tokens // 10 - 10,
                       "cache_write_5m": 0, "cache_write_1h": 0}}


def record(key: str, workflow: str, outcome: str, captured: int, usd: float | None = None, app: str = "aaa111",
           started: int | None = None, **extra) -> dict:
    body = {"schema_version": retro.SCHEMA_VERSION, "key": key, "workflow": workflow, "app": app,
            "outcome": outcome, "captured_at": captured, "started_at": started, "kit": "abc1234",
            "stages": {"planner": {"attempts": 1, "seconds": 120, "status": "completed"},
                       "implementer": {"attempts": 2, "seconds": 600, "status": "completed"}},
            "decisions": {}, "notes": [], "signals": [], **extra}
    if usd is not None:
        body["cost"] = {"usd": usd, "tokens": 1000, "unpriced": [],
                        "stages": {"orchestrator": stage_cost(round(usd * 0.6, 4), "claude-opus-5-5", 600),
                                   "implementer": stage_cost(round(usd * 0.4, 4), "claude-sonnet-5-5", 400)}}
    return body


class DashboardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Path(self.temp.name) / "retro"
        (self.store / "runs").mkdir(parents=True)
        self.now = time.time()

    def put(self, *records: dict) -> None:
        for item in records:
            (self.store / "runs" / f"{item['key']}.json").write_text(json.dumps(item), encoding="utf-8")

    def test_live_refresh_reads_new_captures_and_preserves_the_loading_and_error_pages(self) -> None:
        now = int(self.now)
        self.put(record("first", "development", "merged", now, 2))
        server, url = dashboard_live.create_server({"store": self.store})
        self.assertEqual("127.0.0.1", server.server_address[0])
        worker = threading.Thread(target=server.serve_forever)
        with server:
            worker.start()
            try:
                with urlopen(url, timeout=3) as response:
                    self.assertEqual("no-store", response.headers["Cache-Control"])
                    self.assertIn('role="status"', response.read().decode())
                with urlopen(url + "report", timeout=3) as response:
                    self.assertIn("1 runs in", response.read().decode())
                self.put(record("second", "development", "merged", now, 3))
                with urlopen(url + "report", timeout=3) as response:
                    self.assertEqual("no-store", response.headers["Cache-Control"])
                    body = response.read().decode()
                    self.assertIn("2 runs in", body)
                    self.assertIn('<base target="_top">', body)
                with self.assertRaises(HTTPError) as wrong_host:
                    urlopen(Request(url, headers={"Host": "other.example"}), timeout=3)
                self.assertEqual(404, wrong_host.exception.code)
                wrong_host.exception.close()
                with mock.patch.object(dashboard, "build", side_effect=OSError("offline")):
                    with self.assertRaises(HTTPError) as failed:
                        urlopen(url + "report", timeout=3)
                with failed.exception as response:
                    self.assertEqual(500, response.code)
                    self.assertIn("Try again", response.read().decode())
            finally:
                server.shutdown()
                worker.join(timeout=3)

    def test_aggregates_runs_cost_and_coverage(self) -> None:
        now = int(self.now)
        self.put(record("k1", "development", "merged", now - DAY, 10.0, started=now - DAY - 3600,
                        host_slept_seconds=1800, rounds={"gate_failures": 2, "device_not_passed": 1},
                        verdicts={"device": "pass"}, decisions={"ask.other": 2, "fix.device": 1}),
                 record("k2", "development", "pr_open", now - 2 * DAY, 4.0, verdicts={"device": "partial"}),
                 record("k3", "development", "no_pr", now - 3 * DAY, None, draft=True, verdicts={"device": "not_run"}),
                 record("k4", "review", "posted", now - DAY, 2.0),
                 record("old", "development", "merged", now - 60 * DAY, 99.0))
        data = dashboard.build(self.store, 30, now=self.now, index_path=Path(self.temp.name) / "none.json")
        self.assertEqual(4, data["runs"])
        self.assertEqual(16.0, data["cost"]["usd"])
        self.assertEqual(3, data["cost"]["measured"])
        self.assertEqual(1, data["cost"]["unmeasured"])
        self.assertEqual(0.75, data["cost"]["coverage"])
        self.assertEqual(9.6, data["cost"]["orchestrator_usd"])
        self.assertEqual(6.4, data["cost"]["agents_usd"])
        self.assertEqual(["k1", "k2", "k4"], [item["key"] for item in data["cost"]["top"]])
        development = data["workflows"]["development"]
        self.assertEqual(0.5, development["success_rate"])  # merged of the 2 that ended (pr_open is still going)
        self.assertEqual({"gate": 2, "device": 1}, data["quality"]["fix_rounds"])
        self.assertEqual(2, data["quality"]["questions"])
        self.assertEqual(1, data["quality"]["drafts"])
        self.assertEqual(0.5, data["quality"]["device_pass_rate"])  # not_run is not a device check
        self.assertEqual({"claude-opus-5-5", "claude-sonnet-5-5"}, set(data["cost"]["by_model"]))
        self.assertEqual(30.0, data["time"]["wall_minutes"]["median"])  # 1 h minus the 30 min the host slept

    def test_cost_splits_by_outcome_so_stopped_runs_do_not_hide_a_finished_one(self) -> None:
        now = int(self.now)
        self.put(record("m1", "development", "merged", now - DAY, 10.0),
                 record("m2", "development", "merged", now - DAY, 12.0),
                 record("n1", "development", "no_pr", now - DAY, 1.0),
                 record("n2", "development", "no_pr", now - DAY, 1.2),
                 record("n3", "development", "no_pr", now - DAY, 1.4),
                 record("r1", "review", "posted", now - DAY, 2.0))
        data = dashboard.build(self.store, 30, now=self.now, index_path=Path(self.temp.name) / "none.json")
        outcomes = data["workflows"]["development"]["by_outcome"]
        self.assertEqual(["no_pr", "merged"], list(outcomes))  # most runs first
        self.assertEqual({"runs": 2, "median_usd": 10.0, "mean_usd": 11.0, "p90_usd": 12.0}, outcomes["merged"])
        self.assertEqual(3, outcomes["no_pr"]["runs"])
        self.assertEqual((2, 10.0), (data["workflows"]["development"]["finished_runs"],
                                     data["workflows"]["development"]["finished_median_usd"]))
        self.assertEqual(2.0, data["workflows"]["review"]["finished_median_usd"])
        self.assertEqual(1.4, data["cost"]["median_usd"])  # every outcome: the stopped runs pull it down
        self.assertIn("## Cost by outcome", dashboard.markdown(data))
        page = dashboard.page(data)
        self.assertIn("Cost by outcome", page)
        self.assertIn("median per finished development run (2)", page)

    def test_matches_retro_report_totals(self) -> None:
        now = int(self.now)
        self.put(record("a", "development", "merged", now - DAY, 3.25), record("b", "review", "posted", now - DAY, 1.5),
                 record("c", "triage", "posted", now - DAY, 0.75))
        data = dashboard.build(self.store, 30, now=self.now, index_path=Path(self.temp.name) / "none.json")
        report = retro.report(self.store, 30)
        self.assertEqual(report["runs"], data["runs"])
        self.assertEqual(round(sum(item["total_usd"] for item in report["cost"].values()), 2), data["cost"]["usd"])

    def test_run_without_captured_at_counts_from_its_start(self) -> None:
        item = record("s", "development", "unfinished", 0, 1.0, started=int(self.now) - DAY)
        item.pop("captured_at")
        self.assertEqual(int(self.now) - DAY, dashboard.when(item))

    def test_percentile_is_nearest_rank(self) -> None:
        values = list(range(1, 11))
        self.assertEqual(5, dashboard.percentile(values, 0.5))
        self.assertEqual(9, dashboard.percentile(values, 0.9))
        self.assertEqual(7, dashboard.percentile([7], 0.9))
        self.assertIsNone(dashboard.percentile([], 0.5))

    def test_week_starts_on_monday_in_local_time(self) -> None:
        with mock.patch.dict(os.environ, {"TZ": "America/Sao_Paulo"}):
            time.tzset()
            try:
                # Monday 00:30 in São Paulo is still Sunday in UTC: the week is the local Monday's.
                monday = datetime(2026, 12, 14, 0, 30).timestamp()
                self.assertEqual("2026-12-14", dashboard.week_start(monday))
                self.assertEqual("2026-12-07", dashboard.week_start(monday - 3600))
            finally:
                os.environ.pop("TZ", None)
        time.tzset()

    def test_weekly_trend_splits_cost_by_workflow(self) -> None:
        now = int(self.now)
        self.put(record("w1", "development", "merged", now - 1, 2.0), record("w2", "review", "posted", now - 2, 1.0),
                 record("w3", "development", "merged", now - 15 * DAY, 5.0))
        data = dashboard.build(self.store, 30, now=self.now, index_path=Path(self.temp.name) / "none.json")
        self.assertEqual(2, len(data["weekly"]))
        self.assertEqual({"development": 2.0, "review": 1.0}, data["weekly"][-1]["usd_by_workflow"])
        self.assertEqual(3.0, data["weekly"][-1]["usd"])

    def test_provider_estimates_keep_their_units_and_allow_an_explicit_conversion(self) -> None:
        now = int(self.now)
        first = record("mixed", "development", "merged", now - 1, 2.50)
        first["cost"]["codex"] = {"credits": 50, "tokens": {"input": 1000, "output": 150},
                                  "requests": 8, "partial": False}
        second = record("solo", "review", "posted", now - 1)
        second["cost"] = {"usd": 0, "tokens": 10, "stages": {"reviewer": {"host": "codex", "tokens": {"input": 10}}}}
        self.put(first, second)
        data = dashboard.build(self.store, 30, now=self.now)
        rows = data["providers"]["runs"]
        self.assertEqual(2, len(rows))
        self.assertEqual(1, data["cost"]["measured"])
        claude, codex = sorted(rows, key=lambda row: row["provider"])
        self.assertEqual((2.50, None, 1000), (claude["usd"], claude["credits"], claude["tokens"]))
        self.assertEqual((None, 50.0, 1150), (codex["usd"], codex["credits"], codex["tokens"]))
        self.assertIn("Run usage by provider", dashboard.page(data))
        self.assertIn("Credits estimate", dashboard.markdown(data))
        self.assertEqual(50, data["providers"]["workflows"][1]["finished_credits_median"])
        first["cost"]["codex"].update(tokens={"input": 1_000_000, "cache_read": 500_000, "output": 200_000},
                                      models={"gpt-6.2-sol": {"input": 500_000, "cache_read": 500_000},
                                              "gpt-6.1-terra": {"input": 500_000, "output": 200_000}})
        self.put(first)
        priced = dashboard.build(self.store, 30, now=self.now)
        self.assertEqual(2.55, priced["providers"]["totals"][1]["usd"])
        converted = dashboard.build(self.store, 30, now=self.now, codex_usd_per_credit=0.2)
        self.assertEqual(10, converted["providers"]["totals"][1]["usd"])
        self.assertEqual(2.50, converted["cost"]["usd"])
        del first["cost"]["codex"]["models"]["gpt-6.1-terra"]
        self.put(first)
        incomplete = dashboard.build(self.store, 30, now=self.now)
        self.assertIsNone(incomplete["providers"]["totals"][1]["usd"])

    def test_unknown_prices_keep_attributed_tokens_without_importing_mixed_legacy_stages(self) -> None:
        now = int(self.now)
        record_with_unknown = record("legacy", "review", "unposted", now, 2.0)
        record_with_unknown["cost"]["stages"]["reviewer"] = stage_cost(None, "claude-future", 200)
        self.put(record_with_unknown)
        data = dashboard.build(self.store, 30, now=self.now)
        self.assertEqual(1000, data["providers"]["runs"][0]["tokens"])
        self.assertTrue(data["providers"]["runs"][0]["partial"])
        record_with_unknown["cost"]["claude_stages_attributed"] = True
        self.put(record_with_unknown)
        data = dashboard.build(self.store, 30, now=self.now)
        self.assertEqual(1200, data["providers"]["runs"][0]["tokens"])
        self.assertIsNone(next(r for r in data["providers"]["stages"] if r["stage"] == "reviewer")["usd"])

    def test_ticket_totals_keep_separate_runs_and_exclude_shared_coordination(self) -> None:
        now = int(self.now)
        ticket = "1" * 16
        rows = [record("first", "development", "merged", now - 5),
                record("second", "development", "pr_open", now - 4)]
        measure = {"tokens": {"input": 1_000_000}, "models": {"gpt-6.2-sol": {"input": 1_000_000}},
                   "requests": 2, "credits": 50}
        for row in rows:
            row["ticket_key"] = ticket
            row["cost"] = {"codex": {**measure, "coordination": {"2" * 16: {**measure, "at": now - 100}}},
                           "measured_at": now - 2}
        self.put(*rows)
        data = dashboard.build(self.store, 1, now=self.now)
        usage = data["providers"]
        [total] = usage["tickets"]
        self.assertEqual((2, 1, 4.0), (total["runs"], total["partial"], total["usd"]))
        [shared] = [row for row in usage["runs"] if row["scope"] == "coordination"]
        self.assertEqual(2.0, shared["usd"])
        self.assertEqual(6.0, usage["totals"][0]["usd"])
        self.assertIn("Ticket usage by provider", dashboard.page(data))
        self.assertIn("Measured at", dashboard.markdown(data))

    def test_history_adds_missing_runs_and_deduplicates_same_run_captures(self) -> None:
        now = int(self.now)
        captured = record("duplicate", "development", "merged", now, 2, started=now - DAY)
        captured["cost"]["codex"] = {"credits": 150, "tokens": {"input": 1000}, "requests": 5}
        self.put(captured)
        row = {"key": "afe0123456789bcd", "match_key": "duplicate", "provider": "codex", "ticket": TICKET,
               "project": "zebra-notes", "pr": PR_URL, "scope": "run", "at": now - DAY, "workflow": "development",
               "outcome": "merged", "requests": 3, "tokens": {"input": 5}, "credits": 12}
        (self.store / provider_dashboard.HISTORY_FILE).write_text(json.dumps({
            "schema_version": 1, "through": now - 5, "rows": [row, {**row, "key": "bcd0123456789afe",
                                                                    "workflow": "review", "outcome": "posted"}],
        }))
        local = dashboard.build(self.store, 30, now=self.now)
        codex = [item for item in local["providers"]["runs"] if item["provider"] == "codex"]
        self.assertEqual(2, len(codex))
        self.assertEqual({12.0}, {r["credits"] for r in codex})
        self.assertEqual({TICKET}, {r["ticket"] for r in codex})
        review = dashboard.build(self.store, 30, "review", share=True, now=self.now)
        self.assertEqual(1, len(review["providers"]["runs"]))
        for fmt in dashboard.FORMATS:
            for leak in (TICKET, "zebra-notes", PR_URL):
                self.assertNotIn(leak, dashboard.render(review, fmt))
        self.put({**captured, "started_at": now})
        new = dashboard.build(self.store, 30, now=self.now)
        self.assertEqual(174, new["providers"]["totals"][1]["credits"])

    def test_names_come_from_the_office_index_and_share_drops_them(self) -> None:
        app = Path(self.temp.name) / "zebra-notes"
        app.mkdir()
        git(app, "init", "-q")
        git(app, "remote", "add", "origin", "git@github.com:acmecorp/zebra-notes.git")
        app_key = retro.app_hash(app, self.store)
        key = retro.run_key(app_key, "development", TICKET, self.store)
        self.put(record(key, "development", "merged", int(self.now) - DAY, 7.0, app=app_key))
        index = Path(self.temp.name) / "index.json"
        index.write_text(json.dumps({
            "apps": {"x1": {"id": "x1", "path": str(app), "project": "p1", "project_name": "zebra-notes",
                            "branch": "feature/zebra-price"}},
            "runs": {"x1/" + TICKET: {"app": "x1", "ticket": TICKET, "title": TITLE, "pr": PR_URL}}}),
            encoding="utf-8")
        local = dashboard.build(self.store, 30, now=self.now, index_path=index)
        self.assertEqual(1, local["named"])
        self.assertEqual(TICKET, local["cost"]["top"][0]["ticket"])
        self.assertIn(TICKET, dashboard.page(local))
        self.assertEqual(1, dashboard.build(self.store, 30, app=app, now=self.now, index_path=index)["runs"])
        shared = dashboard.build(self.store, 30, share=True, now=self.now, index_path=index)
        self.assertEqual("share", shared["mode"])
        for fmt in dashboard.FORMATS:
            text = dashboard.render(shared, fmt)
            for leak in (TICKET, TITLE, "zebra", "acmecorp", PR_URL, "feature/"):
                self.assertNotIn(leak, text, f"{leak} in {fmt}")

    def test_command_writes_each_format(self) -> None:
        self.put(record("c1", "development", "merged", int(self.now) - DAY, 1.25))
        out = Path(self.temp.name) / "out"
        for fmt, marker in (("html", "<svg"), ("md", "| Workflow |"), ("json", '"workflows"')):
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = main(["dashboard", "--store", str(self.store), "--format", fmt, "--no-open", "--share",
                             "--out", str(out / f"d.{fmt}")])
            self.assertEqual(0, code)
            result = json.loads(buffer.getvalue())
            self.assertEqual(1, result["runs"])
            self.assertEqual(1.25, result["usd"])
            self.assertIn(marker, (out / f"d.{fmt}").read_text(encoding="utf-8"))

    def test_empty_period_still_renders(self) -> None:
        data = dashboard.build(self.store, 30, now=self.now, index_path=Path(self.temp.name) / "none.json")
        self.assertEqual(0, data["runs"])
        for fmt in dashboard.FORMATS:
            self.assertTrue(dashboard.render(data, fmt))


    def test_review_stage_and_attempt_cost_keeps_unpublished_spend_and_hides_shared_shas(self) -> None:
        now, head = int(self.now), "a" * 40
        staged = {"tokens": {"input": 500_000, "cache_read": 500_000, "output": 100_000},
                  "models": {"gpt-6.2-sol": {"input": 500_000, "cache_read": 500_000, "output": 100_000}},
                  "requests": 4, "credits": 51.25}
        completed = record("first", "review", "posted", now, published_reviews=2)
        stopped = record("second", "review", "unposted", now, published_reviews=0)
        for row in (completed, stopped):
            row["cost"] = {"codex": {**staged, "stages": {"reviewer": staged}}}
        completed["cost"]["codex"]["attempts"] = {"1" * 32: {**staged, "stage": "reviewer", "head": head}}
        self.put(completed, stopped)
        data = dashboard.build(self.store, 30, now=self.now)
        providers = data["providers"]
        total = providers["workflows"][0]
        self.assertEqual((2, 1, 2.05), (total["published_reviews"], total["finished_usd_measurements"],
                                        total["finished_usd_p90"]))
        self.assertEqual((4.10, 8), (providers["stages"][0]["usd"], providers["stages"][0]["requests"]))
        self.assertEqual(2.05, total["observed_usd_per_published_review"])
        self.assertEqual(head, providers["attempts"][0]["head"])
        self.assertIn("Attempt usage", dashboard.page(data))
        shared = dashboard.build(self.store, 30, now=self.now, share=True)
        self.assertNotIn(head, dashboard.render(shared, "json"))


if __name__ == "__main__":
    unittest.main()

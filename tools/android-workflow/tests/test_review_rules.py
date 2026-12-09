from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("ANDROID_WORKFLOW_NO_WATCH", "1")

from android_workflow import review_rules, rule_mining
from android_workflow.decide import gate_failures

RULE = """id: runcatching-in-coroutine
language: kotlin
severity: {severity}
message: runCatching also catches CancellationException
rule:
  pattern: runCatching {{ $$$ }}
  inside:
    kind: function_declaration
    regex: '^suspend '
    stopBy: end
"""

OLD = """class Repo {
    suspend fun old() = runCatching { load() }
}
"""


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True, check=True).stdout


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "app"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.com")
        git(self.root, "config", "user.name", "t")
        (self.root / "src").mkdir()
        (self.root / "src/Repo.kt").write_text(OLD)
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "base")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        self.home = Path(self.tmp.name) / "home-rules"
        self.store = Path(self.tmp.name) / "rule-store"
        patcher = mock.patch.dict(os.environ, {"AW_REVIEW_RULES_HOME": str(self.home), "AW_RULES_DIR": str(self.store)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def rule(self, severity: str = "warning", folder: Path | None = None) -> Path:
        folder = folder or self.root / review_rules.RULES_DIR
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "runcatching-in-coroutine.yml"
        path.write_text(RULE.format(severity=severity))
        return path


class AddedLinesTests(RepoCase):
    def test_only_the_lines_the_change_adds_and_untracked_files_whole(self) -> None:
        (self.root / "src/Repo.kt").write_text(OLD[:-2] + "    fun more() = 1\n}\n")
        (self.root / "src/New.kt").write_text("class New\nclass Two\n")
        (self.root / "notes.md").write_text("not kotlin\n")
        added = review_rules.added_lines(self.root, self.base)
        self.assertEqual(added["src/Repo.kt"], {3})
        self.assertEqual(added["src/New.kt"], {1, 2})
        self.assertNotIn("notes.md", added)


class CheckTests(RepoCase):
    def test_no_rules_skips(self) -> None:
        self.assertEqual(review_rules.check(self.root, self.base)["status"], "skipped")

    def test_no_ast_grep_skips_and_never_fails(self) -> None:
        self.rule("error")
        (self.root / "src/New.kt").write_text("suspend fun x() = runCatching { 1 }\n")
        with mock.patch.object(review_rules, "binary", return_value=None):
            result = review_rules.check(self.root, self.base)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("ast-grep", result["reason"])

    def test_a_broken_check_is_skipped_in_the_gate(self) -> None:
        with mock.patch.object(review_rules, "check", side_effect=RuntimeError("boom")):
            self.assertEqual(review_rules.check_safely(self.root, self.base)["status"], "skipped")

    def test_app_rule_overrides_the_global_one_of_the_same_name(self) -> None:
        self.rule("warning", self.home)
        app = self.rule("error")
        self.assertEqual([path.resolve() for path in review_rules.rule_files(self.root)], [app.resolve()])
        self.assertEqual([row["scope"] for row in review_rules.listing(self.root)], ["app"])
        self.assertEqual(review_rules.listing(self.root)[0]["mode"], "block")


@unittest.skipUnless(shutil.which("ast-grep"), "ast-grep is not installed")
class ScanTests(RepoCase):
    def test_warn_reports_only_new_code(self) -> None:
        self.rule("warning")
        (self.root / "src/Repo.kt").write_text(OLD[:-2] + "    suspend fun fresh() = runCatching { load() }\n}\n")
        result = review_rules.check(self.root, self.base)
        self.assertEqual(result["status"], "passed")
        self.assertEqual([(f["file"], f["line"], f["mode"]) for f in result["findings"]], [("src/Repo.kt", 3, "warn")])

    def test_block_fails_and_untouched_code_never_trips(self) -> None:
        self.rule("error")
        (self.root / "src/Other.kt").write_text("fun plain() = runCatching { 1 }\n")
        self.assertEqual(review_rules.check(self.root, self.base)["findings"], [])
        (self.root / "src/New.kt").write_text("suspend fun x() = runCatching { 1 }\n")
        result = review_rules.check(self.root, self.base)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["findings"][0]["mode"], "block")

    def test_a_broken_rule_is_an_error_not_a_failure(self) -> None:
        folder = self.root / review_rules.RULES_DIR
        folder.mkdir(parents=True)
        (folder / "bad.yml").write_text("id: bad\nlanguage: kotlin\nrule:\n  nonsense: [\n")
        (self.root / "src/New.kt").write_text("class New\n")
        result = review_rules.check(self.root, self.base)
        self.assertEqual(result["status"], "passed")
        self.assertTrue(result["errors"])

    def test_test_counts_matches_over_the_app(self) -> None:
        result = review_rules.test(self.root, self.rule())
        self.assertEqual((result["matches"], result["files"], result["examples"]), (1, 1, ["src/Repo.kt:2"]))


class PatternTests(RepoCase):
    def write_review(self, run: str, review: dict, archived: bool = False) -> None:
        folder = self.root / ".ai/workflow" / ("_archive" if archived else "") / run
        folder.mkdir(parents=True)
        (folder / "review.json").write_text(json.dumps(review))

    def test_terms_shared_by_runs_become_patterns(self) -> None:
        self.write_review("ABC-1", {"concerns": ["`runCatching` swallows CancellationException in load()"]})
        self.write_review("PR-2", {"blocking": [{"id": "B1", "file": "a/Vm.kt", "line": 4,
                                                 "problem": "runCatching around a suspend call hides cancel"}]},
                          archived=True)
        self.write_review("ABC-3", {"concerns": [{"file": "a/Vm.kt:9", "problem": "Double tap sends exit twice"}],
                                   "suggestions": ["Rename the helper"]})
        self.rule()
        result = review_rules.patterns(self.root, 2)
        self.assertEqual((result["reviews"], result["findings"]), (3, 4))
        by_term = {term: group for group in result["patterns"] for term in group["terms"]}
        self.assertEqual(by_term["runCatching"]["runs"], ["ABC-1", "PR-2"])
        self.assertEqual(by_term["runCatching"]["covered_by"], ["runcatching-in-coroutine"])
        self.assertEqual(by_term["Vm.kt"]["runs"], ["ABC-3", "PR-2"])
        self.assertNotIn("CancellationException", by_term)  # one run only
        self.assertEqual(review_rules.patterns(self.root, 3)["patterns"], [])

    def test_ids_and_plain_words_are_not_terms(self) -> None:
        self.assertEqual(review_rules.terms("AC1 and C2 fail; the Device must rerun", None), set())


DAY = 86400.0
NOW = 1_800_000_000.0


def comment(cid: int, body: str, pr: int, path: str = "a/Vm.kt", **extra) -> dict:
    return {"id": cid, "reply": None, "bot": False, "path": path, "line": 3, "created_at": "2027-01-01T00:00:00Z",
            "body": body, "url": f"https://example.com/pull/{pr}#r{cid}", "pr": f"https://api.example.com/pulls/{pr}",
            **extra}


class CollectTests(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.calls: list[str] = []
        self.batches: list[list[dict]] = []

    def fetch(self, target: Path, since: str) -> list[dict]:
        self.calls.append(since)
        return self.batches.pop(0) if self.batches else []

    def write_review(self, run: str, review: dict) -> None:
        folder = self.root / ".ai/workflow" / run
        folder.mkdir(parents=True)
        (folder / "review.json").write_text(json.dumps(review))

    def test_first_collect_backfills_then_reads_from_the_cursor(self) -> None:
        self.batches = [[comment(1, "Use `collectAsStateWithLifecycle` here, not collectAsState", 10)], []]
        first = rule_mining.collect(self.root, backfill=3, now=NOW, fetch=self.fetch)
        self.assertEqual(self.calls, [rule_mining._iso(NOW - 3 * DAY)])
        self.assertEqual(first["added"], {"review": 0, "team": 1})
        self.assertEqual(first["collected_until"], rule_mining._iso(NOW))
        rule_mining.collect(self.root, now=NOW + 3 * DAY, fetch=self.fetch)
        self.assertEqual(self.calls[1], rule_mining._iso(NOW))  # three days later reads three days

    def test_backfill_days_comes_from_the_config(self) -> None:
        (self.root / ".ai").mkdir(exist_ok=True)
        (self.root / ".ai/android-workflow.json").write_text(json.dumps({"rules": {"backfill_days": 7}}))
        rule_mining.collect(self.root, now=NOW, fetch=self.fetch)
        self.assertEqual(self.calls, [rule_mining._iso(NOW - 7 * DAY)])

    def test_a_failed_fetch_keeps_the_cursor_and_the_local_rows(self) -> None:
        self.write_review("ABC-1", {"concerns": ["`runCatching` swallows CancellationException"]})

        def broken(target: Path, since: str) -> list[dict]:
            raise ValueError("network down")

        result = rule_mining.collect(self.root, backfill=3, now=NOW, fetch=broken)
        self.assertIn("network down", result["team_error"])
        self.assertIsNone(result["collected_until"])
        self.assertEqual(result["added"]["review"], 1)
        rule_mining.collect(self.root, backfill=3, now=NOW + DAY, fetch=self.fetch)
        self.assertEqual(self.calls, [rule_mining._iso(NOW + DAY - 3 * DAY)])  # same window, from the backfill

    def test_only_human_top_level_comments_with_content_are_kept_without_the_author(self) -> None:
        self.batches = [[
            comment(1, "Wrap this in `remember`, it allocates on every recomposition", 10, user="author-login"),
            comment(2, "done", 10),
            comment(3, "Please add a timeout to this request call", 11, bot=True),
            comment(4, "Agreed, I will change the remember call later", 10, reply=1),
            comment(5, "Token ghp_abcdefghijklmnopqrstuvwxyz0123456789 leaked in this `remember` block, "
                       "cc @some-dev and @org/android-team; keep @get:Rule and @Composable", 12),
        ]]
        rule_mining.collect(self.root, backfill=3, now=NOW, fetch=self.fetch)
        rows = rule_mining.stored_rows(self.root)
        self.assertEqual([row["id"] for row in rows], ["team:1", "team:5"])
        self.assertNotIn("author-login", json.dumps(rows))
        self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz0123456789", rows[1]["text"])
        self.assertNotIn("some-dev", rows[1]["text"])
        self.assertNotIn("android-team", rows[1]["text"])
        self.assertIn("@get:Rule and @Composable", rows[1]["text"])
        self.assertEqual(rows[0]["run"], "pr#10")

    def test_reading_a_window_twice_adds_nothing_and_old_rows_expire(self) -> None:
        self.batches = [[comment(1, "Wrap this in `remember` please, it allocates", 10)],
                        [comment(1, "Wrap this in `remember` please, it allocates", 10)]]
        rule_mining.collect(self.root, backfill=3, now=NOW, fetch=self.fetch)
        again = rule_mining.collect(self.root, now=NOW + DAY, fetch=self.fetch)
        self.assertEqual((again["added"]["team"], again["rows"]), (0, 1))
        late = rule_mining.collect(self.root, now=1_798_243_200.0 + 200 * DAY, fetch=self.fetch)
        self.assertEqual((late["rows"], late["dropped_old"]), (0, 1))

    def test_findings_of_a_removed_worktree_survive_in_the_store(self) -> None:
        self.write_review("ABC-1", {"concerns": ["`runCatching` swallows CancellationException"]})
        rule_mining.auto_collect(self.root)
        shutil.rmtree(self.root / ".ai/workflow")
        self.batches = [[comment(1, "Don't use `runCatching` in a suspend function", 10)]]
        rule_mining.collect(self.root, backfill=3, now=NOW, fetch=self.fetch)
        result = review_rules.patterns(self.root, 2)
        group = next(g for g in result["patterns"] if "runCatching" in g["terms"])
        self.assertEqual(group["runs"], ["ABC-1", "pr#10"])
        self.assertEqual(group["sources"], {"review": 1, "team": 1})

    def test_a_file_the_team_comments_on_often_is_not_a_pattern(self) -> None:
        self.batches = [[comment(1, "Please rename this variable to something clearer", 10, path="a/Busy.kt"),
                         comment(2, "This branch looks unreachable, can we drop it?", 11, path="a/Busy.kt"),
                         comment(3, "Should be `false` by default", 12), comment(4, "Default `false` here too", 13)]]
        rule_mining.collect(self.root, backfill=3, now=NOW, fetch=self.fetch)
        self.assertEqual(review_rules.patterns(self.root, 2)["patterns"], [])

    def test_a_decided_term_comes_back_only_with_a_newer_finding(self) -> None:
        self.batches = [[comment(1, "Don't use `runCatching` in a suspend function", 10),
                         comment(2, "`runCatching` here eats the cancellation", 11)]]
        rule_mining.collect(self.root, backfill=3, now=NOW, fetch=self.fetch)
        self.assertTrue(any("runCatching" in g["terms"] for g in review_rules.patterns(self.root, 2)["patterns"]))
        rule_mining.decide(self.root, "runCatching", "rejected", now=time_after(NOW))
        result = review_rules.patterns(self.root, 2)
        self.assertFalse(any("runCatching" in g["terms"] for g in result["patterns"]))
        self.assertGreaterEqual(result["decided_hidden"], 1)
        newer = comment(3, "Again `runCatching` in suspend code", 12, created_at=rule_mining._iso(NOW + 30 * DAY))
        self.batches = [[newer]]
        rule_mining.collect(self.root, now=NOW + 31 * DAY, fetch=self.fetch)
        group = next(g for g in review_rules.patterns(self.root, 2)["patterns"] if "runCatching" in g["terms"])
        self.assertEqual((group["reopened"]["decision"], group["reopened"]["new_findings"]), ("rejected", 1))

    def test_accepting_needs_the_rule_and_the_decision_is_checked(self) -> None:
        with self.assertRaises(ValueError):
            rule_mining.decide(self.root, "runCatching", "accepted")
        with self.assertRaises(ValueError):
            rule_mining.decide(self.root, "runCatching", "maybe")
        saved = rule_mining.decide(self.root, "runCatching", "accepted", rule="runcatching-in-coroutine")
        self.assertEqual(rule_mining.decisions(self.root)["runCatching"]["rule"], saved["rule"])


def time_after(seconds: float) -> float:
    """A decision made just after the comments of `seconds`'s collect were written (their own dates are earlier)."""
    return seconds + 1


class GateTests(unittest.TestCase):
    def test_a_blocking_rule_is_its_own_gate_failure(self) -> None:
        gate = {"status": "failed", "steps": [], "review_rules": {"status": "failed"}}
        self.assertEqual(gate_failures(gate), ["G-rules"])


if __name__ == "__main__":
    unittest.main()

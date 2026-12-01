"""Review precision: human PR comments matched to our findings (caught / caught_other_head / missed) and stats."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import json
import tempfile
import unittest
from pathlib import Path

from android_workflow import precision

PATH = "app/src/main/java/com/example/Repo.kt"
HEAD = "a" * 40
OTHER = "b" * 40


def comment(n: int, line: int | None = 20, path: str = PATH, login: str = "alice", kind: str = "User",
            commit: str = HEAD, reply: int | None = None, review: int | None = 900, at: str = "2026-11-20T12:00:00Z",
            start: int | None = None) -> dict:
    return {"html_url": f"https://github.com/o/r/pull/7#discussion_r{n}", "path": path, "original_line": line,
            "original_start_line": start, "original_commit_id": commit, "in_reply_to_id": reply,
            "pull_request_review_id": review, "created_at": at, "user": {"login": login, "type": kind}}


def ledger(head: str | None = HEAD, at: float = 0.0, line: int = 22, severity: str = "concern") -> dict:
    return {"at": at, "mode": "pr", "head": head,
            "findings": [{"id": "C1", "severity": severity, "source": "review", "path": PATH, "line": line, "inline": True}]}


class ClassifyTest(unittest.TestCase):
    def test_window_of_three_lines(self) -> None:
        self.assertEqual(precision.classify(comment(1, line=19), [ledger(line=22)])["verdict"], "caught")
        self.assertEqual(precision.classify(comment(1, line=18), [ledger(line=22)])["verdict"], "missed")
        # a multi-line comment widens the window from its first line
        self.assertEqual(precision.classify(comment(1, line=30, start=25), [ledger(line=22)])["verdict"], "caught")

    def test_other_path_is_missed(self) -> None:
        self.assertEqual(precision.classify(comment(1, path="Other.kt"), [ledger()])["verdict"], "missed")

    def test_a_head_we_never_reviewed_is_apart_from_missed(self) -> None:
        self.assertEqual(precision.classify(comment(1, path="Other.kt", commit=OTHER), [ledger()])["verdict"],
                         "unreviewed_head")
        # a workflow round has no head: every later miss counts
        self.assertEqual(precision.classify(comment(1, path="Other.kt", commit=OTHER), [ledger(head=None)])["verdict"],
                         "missed")

    def test_head_decides_caught_or_other_head(self) -> None:
        self.assertEqual(precision.classify(comment(1, commit=OTHER), [ledger()])["verdict"], "caught_other_head")
        self.assertEqual(precision.classify(comment(1), [ledger(head=None)])["verdict"], "caught_other_head")
        # the same head wins over another head when both match
        result = precision.classify(comment(1), [ledger(head=OTHER), ledger(head=HEAD, severity="blocking")])
        self.assertEqual((result["verdict"], result["severity"]), ("caught", "blocking"))

    def test_finding_after_the_comment_is_not_a_catch(self) -> None:
        from android_workflow.watch import _epoch

        when = _epoch("2026-11-20T12:00:00Z")
        self.assertEqual(precision.classify(comment(1), [ledger(at=when + 60)])["verdict"], "before_review")
        self.assertEqual(precision.classify(comment(1), [ledger(at=when - 60)])["verdict"], "caught")

    def test_file_level_comment_only_matches_file_level_finding(self) -> None:
        self.assertEqual(precision.classify(comment(1, line=None), [ledger()])["verdict"], "missed")
        row = ledger()
        row["findings"][0]["line"] = None
        self.assertEqual(precision.classify(comment(1, line=None), [row])["verdict"], "caught")


class HumanCommentsTest(unittest.TestCase):
    def test_bots_replies_author_and_our_reviews_are_left_out(self) -> None:
        comments = [
            comment(1),                                        # kept
            comment(2, login="ci-bot", kind="Bot"),            # bot by type
            comment(3, login="renovate[bot]"),                 # bot by name
            comment(4, reply=1),                               # a reply
            comment(5, login="author"),                        # the PR's author
            comment(6, review=555),                            # inside a review we posted
        ]
        kept = precision.human_comments(comments, "author", [555])
        self.assertEqual([c["html_url"][-1] for c in kept], ["1"])


class MeasureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-precision-"))
        self.agent = self.tmp / "run"
        self.agent.mkdir()
        self.store = self.tmp / "store"
        (self.agent / precision.LEDGER_FILE).write_text(json.dumps(ledger()) + "\n", encoding="utf-8")
        (self.agent / "review-decisions.jsonl").write_text(json.dumps(
            {"edit": {"dropped": [{"id": "C2"}], "event": {"from": "COMMENT", "to": "APPROVE"}}}) + "\n", encoding="utf-8")
        (self.agent / "stage-metrics.json").write_text(json.dumps({"stages": {"T6": {"tokens": 1200}}}), encoding="utf-8")
        self.pr = {"number": 7, "merged_at": "2026-11-21T00:00:00Z", "user": {"login": "author"}}

    def test_idempotent_by_url_and_stats(self) -> None:
        comments = [comment(1), comment(2, line=80), comment(3, login="me"), comment(4, path="New.kt", commit=OTHER)]
        first = precision.measure_pr(self.agent, "pr", "o/r", self.pr, comments, [], self.store, viewer="me")
        self.assertEqual((first["caught"], first["missed"], first["unreviewed_head"], first["new"]), (2, 1, 1, 4))
        second = precision.measure_pr(self.agent, "pr", "o/r", self.pr, comments, [], self.store, viewer="me")
        self.assertEqual((second["new"], second["already_measured"]), (0, True))
        rows = [json.loads(x) for x in (self.store / precision.COMMENTS_FILE).read_text().splitlines()]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all("body" not in row and "path" not in row for row in rows))
        self.assertEqual(sum(1 for row in rows if row["by_viewer"]), 1)
        self.assertEqual(len((self.store / precision.RUNS_FILE).read_text().splitlines()), 1)

        group = precision.stats(self.store)["groups"][0]
        self.assertEqual(group["human_comments"], {"caught": 2, "caught_other_head": 0, "missed": 1,
                                                  "unreviewed_head": 1, "before_review": 0})
        self.assertEqual(group["recall"], round(2 / 3, 3))
        self.assertEqual((group["dropped"], group["event_changed"], group["dismiss_rate"]), (1, 1, 0.5))
        self.assertEqual(group["findings"]["concern"], 1)
        self.assertEqual(group["caught_by_severity"]["concern"], 2)
        self.assertEqual(group["tokens_per_run"], 1200)
        self.assertEqual(precision.stats(self.store, mode="workflow")["groups"], [])
        self.assertEqual(precision.stats(self.store, repo="x/y")["groups"], [])

    def test_rebuilt_round_for_a_run_before_the_ledger(self) -> None:
        (self.agent / precision.LEDGER_FILE).unlink()
        (self.agent / "review.json").write_text(json.dumps(
            {"status": "approved", "concerns": [{"problem": "leak", "file": PATH, "line": 21}]}), encoding="utf-8")
        (self.agent / "review-state.json").write_text(json.dumps({"posted": [{"at": 1, "head": HEAD, "id": 555}]}),
                                                      encoding="utf-8")
        rows = precision.rounds(self.agent, "pr")
        self.assertEqual((len(rows), rows[0]["head"], rows[0]["findings"][0]["line"]), (1, HEAD, 21))
        result = precision.measure_pr(self.agent, "pr", "o/r", self.pr, [comment(8, review=555), comment(9)],
                                      [555], self.store)
        self.assertEqual((result["human_comments"], result["caught"]), (1, 1))

    def test_record_round_from_review_json(self) -> None:
        (self.agent / precision.LEDGER_FILE).unlink()
        (self.agent / "review.json").write_text(json.dumps(
            {"status": "changes_requested", "blocking": [{"problem": "npe", "file": PATH, "line": 5}],
             "suggestions": ["rename"]}), encoding="utf-8")
        self.assertEqual(precision.record_round(self.agent, "workflow", None), 2)
        row = precision.rounds(self.agent, "workflow")[0]
        self.assertEqual([(f["severity"], f["line"]) for f in row["findings"]], [("blocking", 5), ("nit", None)])

    def test_a_run_with_no_round_records_no_run(self) -> None:
        (self.agent / precision.LEDGER_FILE).unlink()
        result = precision.measure_pr(self.agent, "pr", "o/r", self.pr, [comment(1)], [], self.store)
        self.assertEqual((result["rounds"], result["before_review"]), (0, 1))
        self.assertFalse((self.store / precision.RUNS_FILE).exists())

    def test_decode_pages(self) -> None:
        self.assertEqual(precision._decode_pages('[{"a":1}]\n[{"a":2}]'), [{"a": 1}, {"a": 2}])
        self.assertEqual(precision._decode_pages(""), [])


if __name__ == "__main__":
    unittest.main()

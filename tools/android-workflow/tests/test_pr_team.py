from __future__ import annotations


import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import delivery, pr_team


def config(root: Path, pr: dict | None) -> None:
    (root / ".ai").mkdir(parents=True, exist_ok=True)
    (root / ".ai/android-workflow.json").write_text(json.dumps({"pr": pr} if pr is not None else {}))


class FakeGh:
    def __init__(self, view: dict, edit_code: int = 0, viewer: str = "dev") -> None:
        self.view, self.edit_code, self.viewer, self.calls = view, edit_code, viewer, []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess:
        self.calls.append(args)
        if args[:2] == ["pr", "view"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(self.view), "")
        if args[:2] == ["api", "user"]:
            return subprocess.CompletedProcess(args, 0, self.viewer + "\n", "")
        return subprocess.CompletedProcess(args, self.edit_code, "", "HTTP 422: no such user" if self.edit_code else "")

    def edits(self) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["pr", "edit"]]


READY = {"number": 7, "state": "OPEN", "isDraft": False, "author": {"login": "dev"}, "assignees": [],
         "reviewRequests": [], "latestReviews": []}


class TeamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_no_config_changes_nothing(self) -> None:
        config(self.root, None)
        gh = FakeGh(READY)
        with mock.patch("android_workflow.options.home", return_value=self.root):
            self.assertIsNone(pr_team.apply(self.root, 7, gh=gh))
        self.assertEqual(gh.calls, [])

    def test_a_ready_pr_gets_the_reviewers_and_the_author_as_assignee(self) -> None:
        config(self.root, {"reviewers": ["alice", "@bob", "dev", "org/android"]})
        gh = FakeGh(READY)
        out = pr_team.apply(self.root, 7, gh=gh)
        self.assertEqual(out["status"], "added")
        self.assertEqual(gh.edits(), [["pr", "edit", "7", "--add-reviewer", "alice,bob,org/android",
                                       "--add-assignee", "@me"]])  # never the author

    def test_without_an_account_the_calls_still_go_to_the_repositorys_host(self) -> None:
        config(self.root, {"reviewers": ["alice"]})
        gh, hosts = FakeGh(READY), []

        def answer(args, env=None, **_kwargs):
            hosts.append((env or {}).get("GH_HOST"))
            return gh(args)

        with mock.patch("android_workflow.watch._remote", return_value=("scm.example.test", "team/app")), \
                mock.patch("android_workflow.watch.github_env", side_effect=ValueError("no login")), \
                mock.patch("android_workflow.watch._gh", side_effect=answer):
            pr_team.apply(self.root, 7)
        self.assertEqual(set(hosts), {"scm.example.test"})

    def test_a_draft_gets_nobody(self) -> None:
        config(self.root, {"reviewers": ["alice"]})
        gh = FakeGh({**READY, "isDraft": True})
        self.assertEqual(pr_team.apply(self.root, 7, gh=gh)["status"], "skipped")
        self.assertEqual(gh.edits(), [])

    def test_nobody_is_added_twice(self) -> None:
        config(self.root, {"reviewers": ["alice", "bob"], "assignees": ["@me"]})
        gh = FakeGh({**READY, "reviewRequests": [{"login": "alice"}], "latestReviews": [{"author": {"login": "bob"}}],
                     "assignees": [{"login": "dev"}]})
        self.assertEqual(pr_team.apply(self.root, 7, gh=gh), {"status": "unchanged"})
        self.assertEqual(gh.edits(), [])

    def test_reviewers_count_picks_the_same_n_for_the_same_pr(self) -> None:
        config(self.root, {"reviewers": ["a", "b", "c", "d"], "reviewers_count": 2, "assignees": []})
        picks = [pr_team.plan(pr_team.team_config(self.root), READY, "dev")["reviewers"] for _ in range(3)]
        self.assertEqual(len(picks[0]), 2)
        self.assertEqual(picks[0], picks[1])
        one_asked = pr_team.plan(pr_team.team_config(self.root), {**READY, "reviewRequests": [{"login": "a"}]}, "dev")
        self.assertEqual(len(one_asked["reviewers"]), 1)  # one already asked: one more makes two

    def test_a_gh_failure_is_a_warning(self) -> None:
        config(self.root, {"reviewers": ["ghost"]})
        out = pr_team.apply(self.root, 7, gh=FakeGh(READY, edit_code=1))
        self.assertEqual(out["status"], "warning")
        self.assertIn("no such user", out["warning"])

    def test_a_worktree_without_config_reads_the_main_checkout(self) -> None:
        main = self.root / "main"
        config(main, {"reviewers": ["alice"]})
        worktree = self.root / "wt"
        worktree.mkdir()
        with mock.patch("android_workflow.options.home", return_value=main):
            self.assertEqual(pr_team.team_config(worktree)["reviewers"], ["alice"])


class DeliveryTeamTests(unittest.TestCase):
    def run_add(self, pr: dict) -> mock.MagicMock:
        warnings: list[str] = []
        with mock.patch.object(pr_team, "apply", return_value={"status": "warning", "warning": "boom"}) as applied:
            delivery.add_team(Path("/tmp/x"), "github", pr, "b", warnings)
        if applied.called:
            self.assertEqual(warnings, ["team not added: boom"])  # a warning, never a failed delivery
        return applied

    def test_only_a_ready_pr_gets_the_team(self) -> None:
        self.assertTrue(self.run_add({"status": "created", "draft": False, "url": "u"}).called)       # opens ready
        self.assertTrue(self.run_add({"status": "updated", "ready": True, "url": "u"}).called)        # draft → ready
        self.assertTrue(self.run_add({"status": "updated", "url": "u"}).called)                       # already ready
        self.assertFalse(self.run_add({"status": "created", "draft": True}).called)
        self.assertFalse(self.run_add({"status": "updated", "draft": True}).called)
        self.assertFalse(self.run_add({"status": "updated", "ready": False}).called)                  # gh pr ready failed
        self.assertFalse(self.run_add({"status": "manual"}).called)


if __name__ == "__main__":
    unittest.main()

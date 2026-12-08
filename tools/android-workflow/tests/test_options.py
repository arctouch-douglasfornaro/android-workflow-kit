from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import options


class OptionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def config(self, value: dict | None = None) -> dict:
        path = self.root / ".ai/android-workflow.json"
        if value is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value))
        return json.loads(path.read_text())

    def keys(self, now: float | None = None) -> list[str]:
        return [item["key"] for item in options.pending(self.root, now)]

    def test_an_old_setup_is_offered_the_new_options_with_a_guess_from_codeowners(self) -> None:
        self.config({"commands": {"build": "./gradlew :app:assembleDebug"}})
        (self.root / ".github").mkdir()
        (self.root / ".github/CODEOWNERS").write_text("* @org/android @ana\n/core/ @bia\n")
        found = {item["key"]: item for item in options.pending(self.root)}
        self.assertEqual(list(found), ["pr.reviewers", "review.post_mode"])
        self.assertEqual(found["pr.reviewers"]["suggested"], ["ana", "org/android", "bia"])
        self.assertEqual(found["review.post_mode"]["suggested"], "default")

    def test_accepting_writes_only_that_key(self) -> None:
        self.config({"commands": {"build": "x"}, "review": {"max_inline_comments": 5}})
        out = options.answer(self.root, set_values=['pr.reviewers=["ana", "org/android"]', "review.post_mode=full"])
        self.assertEqual(out["pending"], [])
        self.assertEqual(self.config(), {"commands": {"build": "x"}, "pr": {"reviewers": ["ana", "org/android"]},
                                         "review": {"max_inline_comments": 5, "post_mode": "full"}})

    def test_a_declined_option_never_comes_back_and_later_comes_back_the_next_day(self) -> None:
        self.config({})
        options.answer(self.root, decline=["pr.reviewers"], later=["review.post_mode"], now=1000)
        self.assertEqual(self.keys(now=1000 + 3600), [])
        self.assertEqual(self.keys(now=1000 + 25 * 3600), ["review.post_mode"])

    def test_a_complete_project_gets_nothing_and_a_legacy_switch_counts(self) -> None:
        self.config({"pr": {"reviewers": []}, "review": {"auto_post": False}})
        self.assertEqual(self.keys(), [])

    def test_bad_answers_are_refused_before_anything_is_written(self) -> None:
        self.config({"a": 1})
        for bad in (["review.post_mode=sometimes"], ["pr.reviewers=[\"a b\"]"], ["nope=1"], ["pr.reviewers"]):
            with self.assertRaises(ValueError):
                options.answer(self.root, set_values=bad)
        with self.assertRaises(ValueError):
            options.answer(self.root, decline=["nope"])
        self.assertEqual(self.config(), {"a": 1})

    def test_a_worktree_answer_lands_in_the_main_checkout_and_its_own_copy(self) -> None:
        main, worktree = self.root / "main", self.root / "wt"
        for path in (main, worktree):
            (path / ".ai").mkdir(parents=True)
            (path / ".ai/android-workflow.json").write_text("{}")
        with mock.patch.object(options, "home", return_value=main):
            options.answer(worktree, set_values=["review.post_mode=manual"])
            self.assertNotIn("review.post_mode", [o["key"] for o in options.pending(worktree)])
        for path in (main, worktree):
            self.assertEqual(json.loads((path / ".ai/android-workflow.json").read_text())["review"]["post_mode"], "manual")


if __name__ == "__main__":
    unittest.main()

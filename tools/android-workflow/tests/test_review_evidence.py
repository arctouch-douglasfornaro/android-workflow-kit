"""Android Review: the captures that prove a problem go up with the review and show where they prove it."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import test_review as base  # not its classes: unittest would run them again here

from android_workflow import pr_media, review, review_evidence
from android_workflow.cli import read_json

SCREEN, Project, ask_developer, fake_pr = base.SCREEN, base.Project, base.ask_developer, base.fake_pr

UI = {SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}
FAILED = ("# Status\n\nFAIL\n\n# Scenarios\n\n- AC1 save: FAIL. Expected a toast. Observed nothing.\n- AC2 title: PASS\n"
          "\n# Evidence\n\n- AC2: media/after/title.png\n")
ASSET = "https://github.com/user-attachments/assets/"


class FakeGh:
    """`gh` as the CLI uses it: the comment upload, its read back, its last edit, and the review."""

    def __init__(self, broken: tuple[str, ...] = (), refuse: bool = False) -> None:
        self.calls: list[list[str]] = []
        self.broken, self.refuse = broken, refuse
        self.late = 0  # reads that answer 404 before the comment is served
        self.uploaded: list[str] = []
        self.review: dict = {}
        self.comment = ""

    def __call__(self, args, env=None, stdin=None, timeout=120, cwd=None):
        self.calls.append(args)
        answer = lambda out="", code=0, err="": subprocess.CompletedProcess(args, code, out, err)  # noqa: E731
        if args[:2] == ["pr", "comment"]:
            if self.refuse:
                return answer(code=1, err="HTTP 422")
            text = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
            for index, path in enumerate(args[i + 1] for i, arg in enumerate(args) if arg == "--attach"):
                local = "/".join(Path(path).parts[-3:])
                if Path(path).name not in self.broken:
                    self.uploaded.append(local)
                    text = text.replace(f"({local})", f"({ASSET}{len(self.uploaded):04d}-{index})")
            self.comment = text
            return answer("https://github.com/org/app/pull/7#issuecomment-55\n", 1 if self.broken else 0,
                          "one file failed" if self.broken else "")
        if "PATCH" in args:
            self.comment = json.loads(stdin)["body"]
            return answer("{}")
        if "DELETE" in args:
            self.comment = ""
            return answer()
        if args[-1] == ".body":
            self.late -= 1
            if self.late >= 0:
                return answer(code=1, err="HTTP 404")
            return answer(self.comment)
        self.review = json.loads(stdin)
        return answer(json.dumps({"id": 9, "html_url": "https://github.com/org/app/pull/7#pullrequestreview-9"}))


class EvidenceTests(unittest.TestCase):
    def drafted(self, project: Project, finding: dict | None = None, report: str = FAILED, config: dict | None = None):
        """A device run with AC1 (a clip, base and PR) failing and AC2 (a still) passing."""
        if config is not None:
            (project.main / ".ai").mkdir(exist_ok=True)
            (project.main / ".ai" / "android-workflow.json").write_text(json.dumps(config))
        rows = [{"id": "AC1", "text": "Saving shows a toast"}, {"id": "AC2", "text": "The title shows"}]
        base.DeviceTests("test_a_ui_change_routes_through_the_device").drafted_with_device(project, report, rows)
        worktree = next(project.root.rglob("wt-review-PR-7"))
        agent_dir = review.agent_dir_for(worktree)
        media = agent_dir / "media"
        (media / "flows").mkdir(exist_ok=True)
        (media / "flows" / "save.yaml").write_text(
            "# aw-ac: AC1\nappId: a\n---\n- startRecording: save\n- takeScreenshot: save\n- stopRecording\n")
        for phase in ("before", "after"):
            (media / phase / "save.mp4").write_bytes(phase.encode())
            (media / phase / "save.png").write_bytes(phase.encode())
        (media / "after" / "title.png").write_bytes(b"title")
        spec = read_json(agent_dir / review.SPEC_FILE)
        spec["acceptance"][0]["capture"] = "video"
        (agent_dir / review.SPEC_FILE).write_text(json.dumps(spec))
        if finding:
            value = read_json(agent_dir / "review.json")
            (agent_dir / "review.json").write_text(json.dumps({**value, "blocking": [finding]}))
        review.draft(worktree)
        return worktree, agent_dir, read_json(agent_dir / review.DRAFT_FILE)

    def post(self, project: Project, worktree: Path, gh: FakeGh) -> dict:
        draft_id = read_json(review.agent_dir_for(worktree) / review.DRAFT_FILE)["id"]
        review.shown(worktree, draft_id)
        with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                mock.patch("android_workflow.watch._gh", side_effect=gh), \
                mock.patch("android_workflow.delivery.gh_can_attach", return_value=True), \
                mock.patch.object(review, "_start_follow"):
            return review.post(worktree, draft_id)

    FINDING = {"id": "B1", "file": SCREEN, "line": 4, "problem": "The toast is never shown", "ac": "AC1"}

    def test_a_failed_ac_shows_its_clip_in_the_body_and_a_passing_one_nothing(self) -> None:
        with Project(UI) as project:
            worktree, agent_dir, value = self.drafted(project)
            (item,) = value["evidence"]
            self.assertEqual([(row["name"], row["kind"]) for row in item["captures"]], [("save", "video")])
            shown = (agent_dir / review.DRAFT_MD).read_text(encoding="utf-8")
            self.assertIn("`media/before/save.mp4`, `media/after/save.mp4`", shown)
            gh = FakeGh()
            posted = self.post(project, worktree, gh)
            self.assertEqual((posted["status"], posted["evidence"]), ("posted", 2))
            self.assertEqual(gh.uploaded, ["media/before/save.mp4", "media/after/save.mp4"])
            self.assertIn("Before (base) | After (this PR)\n---|---\n<video src=", gh.review["body"])
            self.assertIn("AC1: Saving shows a toast", gh.review["body"])
            self.assertNotIn("media/", gh.review["body"])
            self.assertIn("**Evidence** for the review of", gh.comment)

    def test_a_finding_about_the_ac_shows_it_under_its_inline_comment_only(self) -> None:
        with Project(UI) as project:
            worktree, _, value = self.drafted(project, self.FINDING)
            self.assertEqual([item["finding"] for item in value["evidence"]], ["B1"])
            gh = FakeGh()
            self.post(project, worktree, gh)
            (comment,) = gh.review["comments"]
            self.assertIn("<video src=", comment["body"])
            self.assertTrue(comment["body"].startswith("**Blocking:** The toast is never shown"))
            self.assertNotIn("<video", gh.review["body"])

    def test_nothing_goes_up_for_a_pass_a_base_failure_or_with_the_setting_off(self) -> None:
        passed = FAILED.replace("FAIL. Expected a toast. Observed nothing.", "PASS").replace("FAIL", "PASS")
        on_base = FAILED.replace("FAIL. Expected a toast.", "FAIL, also fails on base.")
        for report, config in ((passed, None), (on_base, None), (FAILED, {"review": {"attach_evidence": False}}),
                               (FAILED, {"upload_media": False})):
            with self.subTest(report=report[:60], config=config), Project(UI) as project:
                worktree, _, value = self.drafted(project, report=report, config=config)
                self.assertNotIn("evidence", value)
                gh = FakeGh()
                self.assertEqual(self.post(project, worktree, gh)["status"], "posted")
                self.assertEqual(len(gh.calls), 1)

    def test_a_failed_upload_never_holds_the_review(self) -> None:
        with Project(UI) as project:
            worktree, _, _ = self.drafted(project, self.FINDING)
            gh = FakeGh(refuse=True)
            posted = self.post(project, worktree, gh)
            self.assertEqual((posted["status"], posted["evidence_failed"]), ("posted", "HTTP 422"))
            self.assertEqual(gh.review["comments"][0]["body"], "**Blocking:** The toast is never shown")

    def test_a_company_server_takes_no_attachment_and_gh_is_not_asked(self) -> None:
        with Project(UI) as project:
            worktree, _, _ = self.drafted(project, self.FINDING)
            gh = FakeGh()
            with mock.patch("android_workflow.watch.github_env", return_value={"GH_HOST": "scm.example.test"}):
                posted = self.post(project, worktree, gh)
            self.assertEqual(posted["status"], "posted")
            self.assertIn("Enterprise Server", posted["evidence_failed"])
            self.assertFalse(any("--attach" in call for call in getattr(gh, "calls", [])))

    def test_a_comment_github_serves_late_is_read_again(self) -> None:
        with Project(UI) as project, mock.patch.object(review_evidence, "READ_WAIT", 0):
            worktree, _, _ = self.drafted(project)
            gh = FakeGh()
            gh.late = 2
            posted = self.post(project, worktree, gh)
            self.assertEqual((posted["evidence"], posted.get("evidence_failed")), (2, None))
            self.assertIn("<video", gh.review["body"])

    def test_a_partial_upload_shows_what_went_up_and_an_empty_one_leaves_no_comment(self) -> None:
        with Project(UI) as project:
            worktree, agent_dir, value = self.drafted(project)
            (agent_dir / "media" / "before" / "save.mp4").rename(agent_dir / "media" / "before" / "base.mp4")
            review.draft(worktree)
            gh = FakeGh(broken=("save.mp4",))
            posted = self.post(project, worktree, gh)
            self.assertEqual(posted["status"], "posted")
            self.assertEqual(gh.comment, "")
            self.assertNotIn("Evidence", gh.review["body"])
            self.assertNotIn("evidence_comments", read_json(agent_dir / review.STATE_FILE))
        items = [{"id": "E1", "for": "AC1", "title": "AC1", "finding": None, "sha256": {},
                  "captures": [{"name": "a", "kind": "image", "before": "before/a.png", "after": "after/a.png"}]}]
        self.assertEqual(review_evidence.section(items, {"before/a.png": ASSET + "1"}), "")
        self.assertNotIn("|", review_evidence.section(items, {"after/a.png": ASSET + "1"}))

    def test_a_retry_after_the_review_failed_uploads_nothing_again(self) -> None:
        with Project(UI) as project:
            worktree, agent_dir, _ = self.drafted(project)
            gh = FakeGh()
            real = gh.__call__

            def failing(args, **kwargs):
                if args[-2:] == ["--input", "-"] and "POST" in args:
                    return subprocess.CompletedProcess(args, 1, "", "HTTP 502")
                return real(args, **kwargs)

            self.assertEqual(self.post(project, worktree, failing)["status"], "failed")
            posted = self.post(project, worktree, gh)
            self.assertEqual(posted["status"], "posted")
            self.assertEqual(sum(1 for call in gh.calls if call[:2] == ["pr", "comment"]), 1)
            self.assertIn("<video", gh.review["body"])
            state = read_json(agent_dir / review.STATE_FILE)
            mine = {"id": "IC_1", "author": {"login": "bob"}, "body": "**Evidence**", "createdAt": "2099-01-01T00:00:00Z",
                    "url": state["evidence_comments"][0]}
            self.assertEqual(review.manual_comments({"comments": {"nodes": [mine]}}, "bob", state), [])

    def test_a_retaken_capture_makes_the_draft_stale(self) -> None:
        with Project(UI) as project:
            worktree, agent_dir, _ = self.drafted(project)
            (agent_dir / "media" / "after" / "save.mp4").write_bytes(b"another take")
            gh = FakeGh()
            posted = self.post(project, worktree, gh)
            self.assertEqual((posted["reason"], posted["changed"]), ("inputs_changed", ["evidence"]))
            self.assertEqual(gh.calls, [])

    def test_the_developer_drops_a_capture_or_its_comment_and_a_redraft_keeps_it_out(self) -> None:
        with Project(UI) as project:
            worktree, agent_dir, value = self.drafted(project, self.FINDING)
            ask_developer(worktree)
            edited = review.edit(worktree, drop=["E1"])
            self.assertNotEqual(edited["draft_id"], value["id"])
            self.assertEqual(read_json(agent_dir / review.DRAFT_FILE)["evidence"], [])
            (agent_dir / review.CI_FILE).write_text(json.dumps({"status": "failed", "failed": ["build"]}))
            review.draft(worktree)
            redrafted = read_json(agent_dir / review.DRAFT_FILE)
            self.assertEqual((redrafted["evidence"], len(redrafted["comments"])), ([], 1))
            review.draft(worktree)  # unchanged checks: starts over
            ask_developer(worktree)
            review.edit(worktree, drop=["C1"])
            self.assertEqual(read_json(agent_dir / review.DRAFT_FILE)["evidence"], [])

    def test_a_render_finding_shows_the_frames_it_names(self) -> None:
        with Project(base.FlowTests.CHANGE) as project:
            project.start()
            worktree = next(project.root.rglob("wt-review-PR-7"))
            agent_dir = review.agent_dir_for(worktree)
            (agent_dir / "media" / "after").mkdir(parents=True)
            (agent_dir / "media" / "after" / "render-empty-dark.png").write_bytes(b"png")
            finding = {"id": "RF1", "severity": "concern", "ac": [], "captures": review_evidence.frame_names(["empty-dark.png"])}
            (item,) = review_evidence.collect(worktree, agent_dir, [finding], {}, "", {}, {})
            self.assertEqual(item["captures"][0]["after"], "after/render-empty-dark.png")
            nit = {**finding, "severity": "nit"}
            self.assertEqual(review_evidence.collect(worktree, agent_dir, [nit], {}, "", {}, {}), [])

    def test_only_files_of_this_run_go_up(self) -> None:
        with Project(base.FlowTests.CHANGE) as project:
            project.start()
            media = review.agent_dir_for(next(project.root.rglob("wt-review-PR-7"))) / "media"
            (media / "after").mkdir(parents=True)
            (media / "after" / "leak.png").symlink_to(project.main / "settings.gradle.kts")
            (media / "after" / "a b.png").write_bytes(b"x")
            (media / "after" / "ok.png").write_bytes(b"x")
            found = {row["after"]: review_evidence._ours(media, row["after"]) for row in pr_media.captures(media.parent)}
            self.assertEqual(found, {"after/leak.png": False, "after/a b.png": False, "after/ok.png": True})


if __name__ == "__main__":
    unittest.main()

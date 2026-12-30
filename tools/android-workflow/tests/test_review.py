"""Android Review: review an open PR, decide by code, post one review only with the approved draft."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import review
from android_workflow import watch as watch_module
from android_workflow.cli import log_stage, read_json, write_json
from android_workflow.paths import STATE_HOME_ENV, cache_dir
from android_workflow.replay import build_current

_TMP = Path(__file__).resolve().parent / "_tmp"
SCREEN = "app/src/main/java/com/example/ProfileScreen.kt"
REPO = "app/src/main/java/com/example/ProfileRepository.kt"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], text=True, capture_output=True, check=True).stdout.strip()


def make_origin(root: Path, files: dict[str, str]) -> tuple[Path, str, str]:
    """A main checkout whose `origin` holds `main` and `refs/pull/7/head` (the PR's commits)."""
    origin = root / "origin.git"
    main = root / "app"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(origin)], check=True)
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    git(main, "config", "user.email", "t@example.com")
    git(main, "config", "user.name", "T")
    (main / "settings.gradle.kts").write_text('include(":app")\n', encoding="utf-8")
    (main / "app/src/main/java/com/example").mkdir(parents=True)
    (main / "app/build.gradle.kts").write_text('plugins { id("com.android.application") }\n', encoding="utf-8")
    (main / SCREEN).write_text("package com.example\n\nclass ProfileScreen\n", encoding="utf-8")
    (main / REPO).write_text("package com.example\n\nclass ProfileRepository {\n  fun load() = 1\n}\n", encoding="utf-8")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "base")
    git(main, "remote", "add", "origin", str(origin))
    git(main, "push", "-q", "origin", "main")
    base = git(main, "rev-parse", "HEAD")
    git(main, "checkout", "-q", "-b", "feature")
    for path, text in files.items():
        (main / path).parent.mkdir(parents=True, exist_ok=True)
        (main / path).write_text(text, encoding="utf-8")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "change")
    head = git(main, "rev-parse", "HEAD")
    git(main, "push", "-q", "origin", "feature:refs/pull/7/head")
    git(main, "checkout", "-q", "main")
    git(main, "branch", "-q", "-D", "feature")
    return main, base, head


def fake_pr(head: str, body: str = "Loads the profile once.\n\n- [x] Tests added\n- [ ] Dark mode", **fields: object) -> dict:
    pr = {"number": 7, "url": "https://github.com/org/app/pull/7", "title": "APP-12 Load profile once", "body": body,
          "state": "OPEN", "isDraft": False, "author": {"login": "alice"}, "viewer": "bob",
          "baseRefName": "main", "headRefName": "alice/APP-12-load", "headRefOid": head,
          "files": {"totalCount": 1, "nodes": []}, "comments": {"nodes": []}, "reviewThreads": {"nodes": []},
          "commits": {"nodes": [{"commit": {"oid": head, "statusCheckRollup": {"contexts": {"nodes": [
              {"__typename": "CheckRun", "name": "build", "status": "COMPLETED", "conclusion": "SUCCESS",
               "isRequired": True}]}}}}]}}
    pr.update(fields)
    return pr



def ask_developer(worktree: Path) -> None:
    """The developer was asked about the current draft (as `next` answering ask_user records), so an edit
    without --by agent is theirs."""
    run = review.agent_dir_for(worktree)
    value = read_json(run / review.DRAFT_FILE)
    value["asked"] = True
    (run / review.DRAFT_FILE).write_text(json.dumps(value))

class Project:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    def __enter__(self) -> "Project":
        _TMP.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=_TMP)
        self.root = Path(self.temp.name)
        self.main, self.base, self.head = make_origin(self.root, self.files)
        self.patches = [
            mock.patch("android_workflow.watch._remote", return_value=("github.com", "org/app")),
            mock.patch("android_workflow.watch.github_env", return_value={}),
        ]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_: object) -> None:
        for patch in self.patches:
            patch.stop()
        self.temp.cleanup()

    def start(self, pr: dict | None = None, ticket: bool = True) -> dict:
        with mock.patch.object(review, "fetch_pr", return_value=pr or fake_pr(self.head)), \
                mock.patch.object(review, "signed_media", return_value={}):
            result = review.start(self.main, "7")
        if ticket and result.get("status") == "ready":  # the orchestrator read the Jira ticket
            folder = Path(result["run"]) / review.TICKET_DIR
            folder.mkdir(exist_ok=True)
            (folder / "APP-12.md").write_text("# APP-12 Load profile once\n", encoding="utf-8")
        return result


class PureRuleTests(unittest.TestCase):
    def test_pr_reference(self) -> None:
        self.assertEqual(review.parse_pr("https://github.com/o/r/pull/123/files"), 123)
        self.assertEqual(review.parse_pr("#12"), 12)
        with self.assertRaises(ValueError):
            review.parse_pr("abc")

    def test_template_checklist_and_jira_keys(self) -> None:
        items = review.template_items("- [x] Tests added\n- [ ] Dark mode\n* [X] Screenshots")
        self.assertEqual([(i["text"], i["checked"]) for i in items],
                         [("Tests added", True), ("Dark mode", False), ("Screenshots", True)])
        self.assertEqual(review.jira_keys("APP-12 fix", "see MOB-3 and APP-12"), ["APP-12", "MOB-3"])
        self.assertEqual(review.jira_keys("NOTICKET-0 tweak", "ABC-578 follow-up"), ["ABC-578"])
        config = {"linear_prefixes": ["ABC"]}
        self.assertEqual([review.ticket_source(key, config) for key in ("ABC-578", "APP-4021")], ["linear", "jira"])

    def test_only_github_attachment_urls_are_media(self) -> None:
        body = ("![a](https://github.com/user-attachments/assets/1a2b-3c) "
                "<img src=\"https://evil.example.com/x.png\"> https://github.com/user-attachments/assets/1a2b-3c")
        self.assertEqual(review.media_urls(body), ["https://github.com/user-attachments/assets/1a2b-3c"])
        with self.assertRaises(ValueError):
            review._fetch("https://evil.example.com/x.png", "token", 10)

    def test_a_company_hosts_attachments_are_its_own_and_the_token_goes_once(self) -> None:
        host = "scm.example.test"
        page = f"https://{host}/user-attachments/assets/1a2b-3c"
        old = f"https://media.{host}/user/5/files/9f-8e"
        body = f"![a]({page}) {old}?token=x https://github.com/user-attachments/assets/77 https://media.evil.test/user/5/files/1"
        self.assertEqual(review.media_urls(body, host=host), [page, old])
        signed = f"https://{host}/storage/9?sig=1"
        sent = []

        def request(url, token=None, **_kwargs):
            sent.append((url, token))
            if url == page:
                return 302, {"location": signed}, b""
            return (404, {}, b"") if token else (200, {"content-type": "image/png"}, b"png")

        with mock.patch.object(review.hosts, "request", side_effect=request):
            self.assertEqual(review._fetch_from(host, page, "t", 10), (b"png", "image/png"))
            self.assertEqual(sent, [(page, "t"), (signed, None)])
            for elsewhere in ("https://evil.example.com/x.png", f"http://{host}/x.png", f"https://{host}:8443/x.png"):
                with self.subTest(elsewhere), self.assertRaises(ValueError):
                    review._fetch_from(host, elsewhere, "t", 10)
            sent.clear()
            review._fetch_from(host, old, "t", 10)
            self.assertEqual(sent, [(old, None)])

    def test_the_token_is_the_one_of_the_repositorys_host(self) -> None:
        asked = []

        def gh(args, env=None, **_kwargs):
            asked.append(args)
            return subprocess.CompletedProcess(args, 0, "company\n", "")

        with mock.patch("android_workflow.watch._remote", return_value=("scm.example.test", "o/r")), \
                mock.patch("android_workflow.watch._gh", side_effect=gh), \
                mock.patch.dict("os.environ", {"GH_TOKEN": "public"}):
            self.assertEqual(review._gh_token(Path("."), {"GH_HOST": "scm.example.test"}), "company")
            self.assertEqual(review._gh_token(Path("."), {"GH_ENTERPRISE_TOKEN": "mine"}), "mine")
        self.assertEqual(asked, [["auth", "token", "--hostname", "scm.example.test"]])

    def test_ci_is_trusted_only_when_required_checks_passed_on_the_head(self) -> None:
        context = {"head": "abc"}
        ok = {"name": "build", "outcome": "passed", "required": True}
        self.assertEqual(review.assess_ci(context, [ok], "abc")["status"], "passed")
        self.assertEqual(review.assess_ci(context, [ok], "old")["status"], "pending")
        self.assertEqual(review.assess_ci(context, [], "abc")["status"], "none")
        self.assertEqual(review.assess_ci(context, [{**ok, "outcome": "pending"}], "abc")["status"], "pending")
        # an optional check failing is info, never "CI failing"
        optional = review.assess_ci(context, [ok, {"name": "lint", "outcome": "failed", "required": False}], "abc")
        self.assertEqual((optional["status"], optional["optional_failed"]), ("passed", ["lint"]))
        failed = review.assess_ci(context, [{**ok, "outcome": "failed"}, {"name": "lint", "outcome": "failed"}], "abc")
        self.assertEqual((failed["status"], failed["failed"], failed["optional_failed"]), ("failed", ["build"], ["lint"]))
        # no check marked required: every check counts
        unmarked = review.assess_ci(context, [{"name": "lint", "outcome": "failed"}], "abc")
        self.assertEqual((unmarked["status"], unmarked["failed"]), ("failed", ["lint"]))
        skipped = review.assess_ci(context, [{"name": "x", "outcome": "pending", "required": False},
                                             {"name": "build", "outcome": "passed", "required": False}], "abc")
        self.assertEqual(skipped["status"], "pending")

    def test_verdict_rules(self) -> None:
        nit = {"severity": "nit"}
        concern = {"severity": "concern"}
        blocking = {"severity": "blocking"}
        self.assertEqual(review.verdict([nit], None, [], {}, True)[0], "APPROVE")
        self.assertEqual(review.verdict([concern], None, [], {}, True)[0], "COMMENT")
        self.assertEqual(review.verdict([blocking, nit], "pass", [], {}, True)[0], "REQUEST_CHANGES")
        self.assertEqual(review.verdict([], "fail", [], {}, True)[0], "REQUEST_CHANGES")
        # our device could not finish, or a claim is unproven: listed in the body, never the verdict
        self.assertEqual(review.verdict([], "partial", [], {}, True)[0], "APPROVE")
        self.assertEqual(review.verdict([], "blocked", [{"status": "unverified", "evidence": "device"}], {}, True)[0],
                         "APPROVE")
        self.assertEqual(review.verdict([], None, [{"status": "unverified"}], {}, True)[0], "APPROVE")
        self.assertEqual(review.verdict([], None, [{"status": "follow_up"}], {}, True)[0], "APPROVE")
        self.assertEqual(review.verdict([], None, [{"status": "unmet"}], {}, True)[0], "REQUEST_CHANGES")
        # only what the PR itself introduces blocks: a template item, a failure the base has too, an open question
        template = {"status": "unmet", "source": "template"}
        self.assertEqual(review.verdict([], None, [template, {**template, "status": "unverified"}], {}, True),
                         ("APPROVE", []))
        self.assertEqual(review.verdict([], None, [{"status": "unmet", "on_base": True}], {}, True)[0], "APPROVE")
        self.assertEqual(review.verdict([], None, [{"status": "open"}], {}, True)[0], "COMMENT")
        # review.max_event caps what the CLI picks by itself
        capped = review.verdict([blocking], None, [], {}, True, max_event="COMMENT")
        self.assertEqual(capped[0], "COMMENT")
        self.assertIn("edit --event REQUEST_CHANGES", capped[1][-1])
        self.assertEqual(review.verdict([nit], None, [], {}, True, max_event="COMMENT")[0], "APPROVE")
        # review.allow_request_changes false: a COMMENT instead, and the developer sees why
        softened = review.verdict([blocking], "fail", [], {}, True, allow_request_changes=False)
        self.assertEqual(softened, ("COMMENT", ["1 blocking finding(s)", "the device check failed",
                                                review.NO_REQUEST_CHANGES]))
        self.assertEqual(review.verdict([nit], None, [], {}, True, allow_request_changes=False)[0], "APPROVE")
        self.assertEqual(review.verdict([], None, [], {}, False)[0], "COMMENT")
        self.assertEqual(review.verdict([blocking], None, [], {"own_pr": True}, True)[0], "COMMENT")
        # approve_with_concerns: concerns ride along an approval
        self.assertEqual(review.verdict([concern, nit], None, [], {}, True, True), ("APPROVE", []))
        self.assertEqual(review.verdict([concern], None, [{"status": "unverified"}], {}, True, True)[0], "APPROVE")

    def test_headline_follows_the_event(self) -> None:
        counts = {"blocking": 0, "concern": 2, "nit": 1}
        self.assertEqual(review.headline("APPROVE", counts, []),
                         "Looks good to me. 2 point(s) worth a look below, none blocking. 1 optional nit(s).")
        self.assertEqual(review.headline("COMMENT", counts, ["2 concern(s)"]), "A few points to look at. (2 concern(s))")
        self.assertEqual(review.headline("APPROVE", {"nit": 2}, []), "Looks good to me. 2 optional nit(s), none blocking.")

    def test_manual_comments_are_what_the_developer_wrote_by_hand_after_the_post(self) -> None:
        state = {"posted": [{"at": 1793822000, "url": "https://g/pull/7#pullrequestreview-1"}],
                 "replies": {"handled": {"x": {"how": "replied", "reply": "c_reply"}}}}
        ours = {"url": "https://g/pull/7#pullrequestreview-1"}
        def node(cid: str, who: str, body: str = "text", stamp: str = "2026-11-04T20:47:39Z", review_url: dict | None = None):
            return {"id": cid, "author": {"login": who}, "body": body, "url": f"u/{cid}", "createdAt": stamp,
                    "pullRequestReview": review_url}
        pr = {"reviewThreads": {"nodes": [{"path": REPO, "line": 3, "comments": {"nodes": [
                  node("c_ours", "bob", review_url=ours),                    # our posted review
                  node("c_manual", "bob", "As a fast follow, aggregate these", review_url={"url": "https://g/pull/7#pullrequestreview-2"}),
                  node("c_reply", "bob"),                                     # a reply this workflow posted
                  node("c_alice", "alice"),                                   # someone else
                  node("c_old", "bob", stamp="2026-11-01T00:00:00Z")]}}]},   # before our review
              "reviews": {"nodes": [{"id": "r2", "author": {"login": "bob"}, "body": "", "url": "https://g/pull/7#pullrequestreview-2",
                                     "submittedAt": "2026-11-04T20:47:39Z"}]},
              "comments": {"nodes": [node("pc1", "bob", "Also: the summary endpoint")]}}
        found = review.manual_comments(pr, "bob", state)
        self.assertEqual([(i["id"], i["kind"]) for i in found], [("c_manual", "inline"), ("pc1", "comment")])
        self.assertEqual(review.manual_comments(pr, "bob", {**state, "manual_seen": ["c_manual", "pc1"]}), [])
        self.assertEqual(review.manual_comments(pr, "bob", {}), [])

    def test_others_threads_and_discussion_leave_ours_out(self) -> None:
        def note(login: str, body: str, kind: str = "User", **extra: str) -> dict:
            return {"author": {"__typename": kind, "login": login}, "body": body, "url": f"u/{body}", **extra}

        pr = {"reviewThreads": {"nodes": [
            {"id": "T1", "isResolved": True, "path": "A.kt", "line": 3, "comments": {"nodes": [note("carol", "old")]}},
            {"id": "T2", "isResolved": False, "path": "A.kt", "line": 4,
             "comments": {"nodes": [note("dave", "why?"), note("bob", "agreed")]}},
            {"id": "T3", "isResolved": False, "comments": {"nodes": [note("bob", "ours")]}}]},
            "comments": {"nodes": [note("ci[bot]", "coverage 80%", "Bot", createdAt="2026-01-02"),
                                   note("bob", "mine", createdAt="2026-01-01")]},
            "reviews": {"nodes": [note("carol", "LGTM", state="APPROVED", submittedAt="2026-01-01"),
                                  note("dave", "", state="COMMENTED")]}}
        threads = review.other_threads(pr, "bob")
        self.assertEqual([t["id"] for t in threads], ["T2", "T1"])  # open first, ours left out
        self.assertEqual(threads[0]["replies"], [{"author": "bob", "ours": True, "body": "agreed"}])
        talk = review.discussion(pr, "bob")
        self.assertEqual([(d["author"], d["kind"], d["bot"]) for d in talk],
                         [("carol", "review", False), ("ci[bot]", "comment", True)])

    def test_comment_cap_is_clamped(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)
            (target / ".ai").mkdir()
            (target / ".ai/android-workflow.json").write_text(json.dumps({"review": {"max_inline_comments": 40}}))
            self.assertEqual(review.review_config(target)["max_inline_comments"], 15)
            (target / ".ai/android-workflow.json").write_text("{}")
            self.assertEqual(review.review_config(target)["max_inline_comments"], 10)


class StartTests(unittest.TestCase):
    def test_start_checks_out_the_pr_head_in_a_worktree(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository {\n  fun load() = 2\n}\n"}) as project:
            result = project.start()
            worktree = Path(result["worktree_path"])
            context = read_json(Path(result["run"]) / review.CONTEXT_FILE)
            self.assertEqual(result["status"], "ready")
            self.assertEqual(git(worktree, "rev-parse", "HEAD"), project.head)
            self.assertEqual(git(project.main, "rev-parse", "--abbrev-ref", "HEAD"), "main")
            self.assertEqual((context["base"], context["files"]), (project.base, [REPO]))
            self.assertEqual(context["jira"], ["APP-12"])
            self.assertFalse(context["ui_change"]["ui"])
            self.assertFalse(context["own_pr"])
            self.assertEqual(context["checks"][0]["outcome"], "passed")

    def test_a_compose_change_is_a_ui_change(self) -> None:
        with Project({REPO: "package com.example\n\n@Composable\nfun Profile() {}\n"}) as project:
            self.assertTrue(project.start()["ui_change"])

    def test_resources_and_screen_files_are_ui_changes(self) -> None:
        with Project({"app/src/main/res/values/strings.xml": "<resources/>\n"}) as project:
            context = read_json(Path(project.start()["run"]) / review.CONTEXT_FILE)
        self.assertEqual(context["ui_change"]["reasons"], ["app/src/main/res/values/strings.xml: UI resource"])

    def test_a_closed_pr_is_not_reviewed(self) -> None:
        with Project({REPO: "x\n"}) as project:
            self.assertEqual(project.start(fake_pr(project.head, state="MERGED"))["status"], "not_open")


def push_fix(project: "Project", path: str = REPO, text: str = "package com.example\n\nclass ProfileRepository\n") -> str:
    """The author pushes one more commit to the PR; returns the new head."""
    clone = project.root / f"author-{len(list(project.root.glob('author-*')))}"
    subprocess.run(["git", "clone", "-q", str(project.root / "origin.git"), str(clone)], check=True)
    git(clone, "fetch", "-q", "origin", "refs/pull/7/head")
    git(clone, "checkout", "-q", "FETCH_HEAD")
    (clone / path).parent.mkdir(parents=True, exist_ok=True)
    (clone / path).write_text(text, encoding="utf-8")
    git(clone, "add", "-A")
    git(clone, "-c", "user.email=a@x", "-c", "user.name=A", "commit", "-qm", "fix")
    git(clone, "push", "-q", "origin", "HEAD:refs/pull/7/head")
    return git(clone, "rev-parse", "HEAD")


class WorktreeTheKitChangedTests(unittest.TestCase):
    """The PR's own device build, or a forced scenario, changed a tracked file of the review worktree."""
    STAMP = "app/src/main/java/com/example/BuildStamp.kt"

    def setUp(self) -> None:
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        patch = mock.patch.dict(os.environ, {STATE_HOME_ENV: state.name})
        patch.start()
        self.addCleanup(patch.stop)
        self.project = Project({REPO: "package com.example\n\nclass ProfileRepository {\n  fun load() = 2\n}\n",
                                self.STAMP: "const val BUILT_AT = 0\n"})
        self.project.__enter__()
        self.addCleanup(self.project.__exit__)
        started = self.project.start()
        self.worktree, self.agent_dir = Path(started["worktree_path"]), Path(started["run"])

    def built(self) -> None:
        """The first device build of the repository: nobody knew yet that it writes the stamp."""
        folder = cache_dir(self.worktree)
        folder.mkdir(parents=True, exist_ok=True)
        apk = "app/build/outputs/apk/debug"
        (folder / "project-config.json").write_text(json.dumps({"commands": {
            "build": f"sh -c 'date +%s%N > {self.STAMP}; mkdir -p {apk}; cp {REPO} {apk}/app-debug.apk'"}}), encoding="utf-8")
        self.assertEqual(build_current(self.worktree)["status"], "passed")
        self.assertIn(self.STAMP, git(self.worktree, "status", "--porcelain"))

    def test_a_review_goes_on_after_its_build_rewrote_a_tracked_file(self) -> None:
        self.built()
        again = self.project.start()
        self.assertEqual((again["status"], again["round"]), ("ready", 1))

    def test_a_build_that_ends_while_the_reviewer_works_leaves_the_review_valid(self) -> None:
        for name in ("ticket-spec", "project-profile"):
            (self.agent_dir / f"{name}.json").write_text("{}", encoding="utf-8")
        write_json(self.agent_dir / "run-state.json", {"mode": "review", "stages": {}})
        write_json(self.agent_dir / "stage-metrics.json", {"stages": {}})
        log_stage(self.worktree, "Reviewer", "started", "PR review", actor="cli")
        self.built()
        write_json(self.agent_dir / "review.json", {"schema_version": 1, "status": "approved", "blocking": [], "concerns": [],
                                                    "suggestions": [], "acceptance": [{"id": "AC1", "status": "met", "evidence": "read"}]})
        log_stage(self.worktree, "Reviewer", "completed", "approved", actor="host")
        entry = read_json(self.agent_dir / "run-state.json")["stages"]["T6"]
        self.assertEqual((entry["verdict"], entry["reviewed_tree"]), ("approved", git(self.worktree, "rev-parse", "HEAD^{tree}")))

    def test_new_commits_are_read_after_a_build_rewrote_a_tracked_file(self) -> None:
        self.built()
        written = (self.worktree / self.STAMP).read_text(encoding="utf-8")
        head = push_fix(self.project, self.STAMP, "const val BUILT_AT = 1\n")
        again = self.project.start(fake_pr(head))
        self.assertEqual((again["status"], again["round"]), ("ready", 2))
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), head)
        self.assertEqual((self.worktree / self.STAMP).read_text(encoding="utf-8"), "const val BUILT_AT = 1\n")
        patch = Path(again["build_writes_patch"])
        self.assertEqual(patch.parent, self.agent_dir)
        self.assertIn("+" + written, patch.read_text(encoding="utf-8"))

        (self.worktree / self.STAMP).write_text("const val BUILT_AT = 2\n", encoding="utf-8")
        newer = push_fix(self.project, self.STAMP, "const val BUILT_AT = 3\n")
        another = self.project.start(fake_pr(newer))
        self.assertEqual((another["status"], another["round"]), ("ready", 3))
        self.assertIn("+" + written, patch.read_text(encoding="utf-8"))
        self.assertIn("+const val BUILT_AT = 2", Path(another["build_writes_patch"]).read_text(encoding="utf-8"))

    def test_failed_patch_write_keeps_the_worktree_at_the_previous_head(self) -> None:
        self.built()
        path = self.worktree / self.STAMP
        written = path.read_bytes()
        head = push_fix(self.project, self.STAMP, "const val BUILT_AT = 1\n")
        run_git = review._git

        def git_with_failed_patch(cwd: Path, *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
            if cwd == self.worktree and any(arg.startswith("--output=") for arg in args):
                return subprocess.CompletedProcess(args, 1, "", "cannot write patch")
            return run_git(cwd, *args, **kwargs)

        with mock.patch.object(review, "_git", side_effect=git_with_failed_patch):
            with self.assertRaisesRegex(ValueError, "cannot write patch"):
                self.project.start(fake_pr(head))
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), self.project.head)
        self.assertEqual(path.read_bytes(), written)
        self.assertEqual(list(self.agent_dir.glob("build-writes*.patch")), [])

    def test_staged_and_unstaged_edits_to_a_build_file_are_left_alone(self) -> None:
        self.built()
        path = self.worktree / self.STAMP
        staged = "const val BUILT_AT = 17"
        path.write_text(staged + "\n", encoding="utf-8")
        git(self.worktree, "add", "--", self.STAMP)
        unstaged = "const val BUILT_AT = 23\n"
        path.write_text(unstaged, encoding="utf-8")
        head = push_fix(self.project, self.STAMP, "const val BUILT_AT = 1\n")

        answer = self.project.start(fake_pr(head))

        self.assertEqual(answer["status"], "dirty_worktree")
        self.assertIn("staged", answer["next"])
        self.assertEqual(git(self.worktree, "rev-parse", "HEAD"), self.project.head)
        self.assertEqual(git(self.worktree, "show", f":{self.STAMP}"), staged)
        self.assertEqual(path.read_text(encoding="utf-8"), unstaged)

    def test_an_edit_beside_what_the_build_wrote_is_never_reset(self) -> None:
        self.built()
        (self.worktree / REPO).write_text("mine\n", encoding="utf-8")
        self.assertEqual(self.project.start(fake_pr(push_fix(self.project)))["status"], "dirty_worktree")
        self.assertEqual((self.worktree / REPO).read_text(encoding="utf-8"), "mine\n")
        self.assertIn(self.STAMP, git(self.worktree, "status", "--porcelain"))

    def test_a_forced_scenario_left_in_the_worktree_says_how_to_take_it_off(self) -> None:
        patch = self.agent_dir / "scenarios/empty.patch"
        patch.parent.mkdir()
        source = (self.worktree / REPO).read_text(encoding="utf-8")
        (self.worktree / REPO).write_text(source.replace("= 2", "= 0"), encoding="utf-8")
        patch.write_text(git(self.worktree, "diff") + "\n", encoding="utf-8")
        answer = self.project.start()
        self.assertEqual(answer["status"], "dirty_worktree")
        self.assertIn("the forced scenario `empty`", answer["next"])
        self.assertIn("CLI device scenario --target TARGET --revert", answer["next"])


class DeltaAfterANewBaseTests(unittest.TestCase):
    """The author merged or rebased on a newer main between two rounds."""

    OTHERS = "app/src/main/java/com/example/Others.kt"
    MINE = "package com.example\n\nclass ProfileRepository {\n  fun load() = 2\n}\n"

    def _round_two(self, project: "Project", move_base: dict[str, str], how: str, text: str) -> tuple[str, dict, dict]:
        """main moves, the author brings it in by `how` (writing `text` where it conflicts) and pushes a fix."""
        from android_workflow.cli import review_delta

        first = project.start()
        clone = project.root / "author"
        subprocess.run(["git", "clone", "-q", str(project.root / "origin.git"), str(clone)], check=True)
        git(clone, "config", "user.email", "a@x")
        git(clone, "config", "user.name", "A")
        for path, content in move_base.items():
            (clone / path).write_text(content, encoding="utf-8")
        git(clone, "add", "-A")
        git(clone, "commit", "-qm", "others")
        git(clone, "push", "-q", "origin", "main")
        git(clone, "fetch", "-q", "origin", "refs/pull/7/head")
        git(clone, "checkout", "-q", "-B", "mine", "FETCH_HEAD")
        subprocess.run(["git", "-C", str(clone), how, "main"], capture_output=True, check=False)
        (clone / REPO).write_text(text, encoding="utf-8")
        git(clone, "add", "-A")
        git(clone, "commit", "-qm", "fix")
        git(clone, "push", "-qf", "origin", "HEAD:refs/pull/7/head")
        result = project.start(fake_pr(git(clone, "rev-parse", "HEAD")))
        self.assertEqual(result["round"], 2)
        run = Path(result["run"])
        review.begin(Path(first["worktree_path"]))
        return ((run / review.DELTA_FILE).read_text(encoding="utf-8"), read_json(run / review.CONTEXT_FILE),
                review_delta(Path(first["worktree_path"])))

    def test_a_merge_or_a_rebase_leaves_other_peoples_changes_out(self) -> None:
        fixed = self.MINE.replace("= 2", "= 3")
        for how in ("merge", "rebase"):
            with self.subTest(how), Project({REPO: self.MINE}) as project:
                diff, context, answer = self._round_two(project, {self.OTHERS: "class Others\n"}, how, fixed)
                self.assertEqual((context["delta_files"], answer["files"]), ([REPO], [REPO]))
                self.assertIn("+  fun load() = 3", diff)
                self.assertNotIn("Others", diff)

    def test_a_conflict_solved_by_hand_stays_in_the_delta(self) -> None:
        theirs = self.MINE.replace("= 2", "= 9")
        with Project({REPO: self.MINE}) as project:
            diff, context, _ = self._round_two(
                project, {REPO: theirs, self.OTHERS: "class Others\n"}, "merge", self.MINE.replace("= 2", "= 29"))
        self.assertEqual(context["delta_files"], [REPO])
        self.assertIn("+  fun load() = 29", diff)

    def test_git_that_cannot_merge_the_trees_falls_back_to_the_whole_difference(self) -> None:
        real = review._git

        def old_git(cwd: Path, *args: str, **kwargs: object) -> object:
            if args[0] == "merge-tree":
                return subprocess.CompletedProcess(args, 129, "", "usage")
            return real(cwd, *args, **kwargs)

        with Project({REPO: self.MINE}) as project, mock.patch.object(review, "_git", side_effect=old_git):
            _, context, _ = self._round_two(project, {self.OTHERS: "class Others\n"}, "merge",
                                            self.MINE.replace("= 2", "= 3"))
        self.assertEqual(sorted(context["delta_files"]), sorted([self.OTHERS, REPO]))


class UntrustedHeadTests(unittest.TestCase):
    def _start(self, project: "Project", allow: bool = False, **fields: object) -> dict:
        with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head, **fields)), \
                mock.patch.object(review, "signed_media", return_value={}):
            return review.start(project.main, "7", allow_untrusted=allow)

    def test_a_fork_is_not_checked_out_before_the_ok(self) -> None:
        with Project({REPO: "x\n"}) as project:
            asked = self._start(project, isCrossRepository=True)
            self.assertEqual(asked["status"], "untrusted")
            self.assertIn("fork", asked["why"][0])
            self.assertFalse((project.root / "wt-review-PR-7").exists())
            self.assertEqual(self._start(project, allow=True, isCrossRepository=True)["status"], "ready")
            # The OK stands for that head only.
            self.assertEqual(self._start(project, isCrossRepository=True)["status"], "ready")
            reviewed, project.head = project.head, push_fix(project)
            self.assertEqual(self._start(project, isCrossRepository=True)["status"], "untrusted")
            self.assertEqual(git(project.root / "wt-review-PR-7", "rev-parse", "HEAD"), reviewed)

    def test_the_developers_own_fork_needs_no_ok(self) -> None:
        with Project({REPO: "x\n"}) as project:
            self.assertEqual(self._start(project, isCrossRepository=True, author={"login": "bob"})["status"], "ready")

    def test_a_new_symbolic_link_is_not_checked_out_before_the_ok(self) -> None:
        with Project({REPO: "x\n"}) as project:
            clone = project.root / "linker"
            subprocess.run(["git", "clone", "-q", str(project.root / "origin.git"), str(clone)], check=True)
            (clone / "notes file.md").symlink_to("/etc/hosts")
            git(clone, "add", "-A")
            git(clone, "-c", "user.email=a@x", "-c", "user.name=A", "commit", "-qm", "link")
            git(clone, "push", "-qf", "origin", "HEAD:refs/pull/7/head")
            project.head = git(clone, "rev-parse", "HEAD")
            asked = self._start(project)
        self.assertEqual(asked["status"], "untrusted")
        self.assertIn("notes file.md", asked["why"][0])


def write_profile(worktree: Path) -> None:
    (worktree / ".ai").mkdir(exist_ok=True)
    (worktree / ".ai/project-profile.md").write_text("# Profile\n", encoding="utf-8")


class FlowTests(unittest.TestCase):
    CHANGE = {REPO: "package com.example\n\nclass ProfileRepository {\n  fun load() = 2\n  fun cache() = 3\n}\n"}

    def run_to_draft(self, project: Project, review_json: dict) -> Path:
        result = project.start()
        worktree = Path(result["worktree_path"])
        self.assertEqual(review.next_action(worktree)["next"], "setup")
        write_profile(worktree)
        planner = review.next_action(worktree)
        self.assertEqual((planner["next"], planner["agent"], planner["mode"]), ("spawn", "aw-planner", "review"))
        # app code with no UI change: the APKs build while the Planner reads, in case a device AC comes up
        self.assertEqual(planner["also"], ["CLI prebuild --target TARGET", "CLI device build --target TARGET"])
        agent_dir = Path(result["run"])
        spec = read_json(agent_dir / "ticket-spec.json")
        self.assertNotIn("T7", spec["route"])
        self.assertEqual(read_json(worktree / ".ai/workflow/_cache/repo-map.json")["base_commit"], project.base)
        self.assertEqual(review.next_action(worktree)["next"], "wait")
        (agent_dir / review.SPEC_FILE).write_text(json.dumps({
            "schema_version": 1, "status": "ready", "intent": "load once",
            "acceptance": [{"id": "AC1", "text": "Profile loads once", "source": "pr_body", "evidence": "test"},
                           {"id": "AC2", "text": "Tests added", "source": "template", "evidence": "test"}]}))
        log_stage(worktree, "Planner", "completed", "2 AC", "host")
        checks = review.next_action(worktree)
        self.assertEqual(checks["next"], "checks")
        self.assertEqual([item["agent"] for item in checks["run"]], ["aw-reviewer"])
        self.assertEqual(checks["commands"], ["CLI review ci --target TARGET"])
        self.assertNotIn("also", checks)  # no UI change: no base build, no device APK
        (agent_dir / "review.json").write_text(json.dumps(review_json))
        log_stage(worktree, "Reviewer", "completed", "done", "host")
        with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)):
            self.assertEqual(review.ci(worktree)["status"], "passed")
        self.assertEqual(review.next_action(worktree)["next"], "draft")
        return worktree

    def test_full_review_until_the_post(self) -> None:
        many_nits = [{"id": f"S{i}", "file": REPO, "line": 4, "problem": f"name {i}", "fix": "rename"} for i in range(1, 13)]
        review_json = {"schema_version": 1, "status": "approved", "blocking": [],
                       "concerns": [{"id": "C1", "file": f"{REPO}:5", "problem": "cache() is never invalidated"},
                                    {"id": "C2", "file": SCREEN, "line": 1, "problem": "off the diff"}],
                       "suggestions": many_nits,
                       "acceptance": [{"id": "AC1", "status": "met"}, {"id": "AC2", "status": "unverified"}]}
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, review_json)
            drafted = review.draft(worktree)
            agent_dir = review.agent_dir_for(worktree)
            value = read_json(agent_dir / review.DRAFT_FILE)
            self.assertEqual(drafted["event"], "APPROVE")  # concerns approve; a template item never holds it
            self.assertEqual(len(value["comments"]), 10)
            self.assertEqual(value["comments"][0]["body"], "cache() is never invalidated")
            self.assertTrue(value["comments"][1]["body"].startswith("nit: "))
            self.assertIn("**Device:** not needed: no UI change.", value["body"])
            self.assertIn("⚠️ not verified: Tests added _(PR template)_", value["body"])
            self.assertIn(f"`{SCREEN}:1` — off the diff", value["body"])  # SCREEN did not change: body, not inline
            self.assertEqual(drafted["in_body"], 4)
            ask = review.next_action(worktree)
            self.assertEqual((ask["next"], ask["draft_id"]), ("ask_user", drafted["draft_id"]))

            ask_developer(worktree)
            edited = review.edit(worktree, drop=["C2"], set_text=[["C3", "nit: shorter"]])
            self.assertNotEqual(edited["draft_id"], drafted["draft_id"])
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh:
                refused = review.post(worktree, drafted["draft_id"])
                self.assertEqual((refused["status"], refused["reason"]), ("refused", "draft_changed"))
                # the edited draft was never shown to the developer: no OK can cover it yet
                unseen = review.post(worktree, edited["draft_id"])
                self.assertEqual((unseen["status"], unseen["reason"]), ("refused", "not_shown"))
                self.assertIn("review-draft.md", unseen["next"])
                gh.assert_not_called()
                again = review.next_action(worktree)
                self.assertEqual((again["next"], again["draft_id"]), ("ask_user", edited["draft_id"]))
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 99, "html_url": "u"}), "")
                posted = review.post(worktree, edited["draft_id"])
                payload = json.loads(gh.call_args.kwargs["stdin"])
            self.assertEqual(posted["status"], "posted")
            self.assertEqual((payload["event"], payload["commit_id"], len(payload["comments"])),
                             ("APPROVE", project.head, 9))
            self.assertEqual(payload["comments"][1]["body"], "nit: shorter")
            self.assertIn("/pulls/7/reviews", gh.call_args.args[0][3])
            self.assertEqual(review.next_action(worktree)["next"], "done")
            # posted: the run only follows the PR now, and its clock stops at the post
            from android_workflow import office
            from android_workflow.cli import run_dir as current_run

            run_state = read_json(current_run(worktree) / "run-state.json")
            self.assertEqual(run_state["status"], "watching")
            self.assertIsInstance(run_state["watching_since"], int)
            self.assertFalse(office.run_is_live(current_run(worktree)))
            self.assertEqual(office.run_status(current_run(worktree), run_state),
                             ("watching", float(run_state["watching_since"])))

    def test_a_redraft_keeps_the_comment_edits_and_a_stale_draft_is_not_posted(self) -> None:
        review_json = {"schema_version": 1, "status": "approved", "blocking": [], "acceptance": [],
                       "concerns": [{"id": "C1", "file": f"{REPO}:5", "problem": "cache() is never invalidated"},
                                    {"id": "C2", "file": f"{REPO}:4", "problem": "load() name is vague"}]}
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, review_json)
            agent_dir = review.agent_dir_for(worktree)
            review.draft(worktree)
            ids = {c["finding"]: c["id"] for c in read_json(agent_dir / review.DRAFT_FILE)["comments"]}
            ask_developer(worktree)
            edited = review.edit(worktree, drop=[ids["C1"]], set_text=[[ids["C2"], "nit: rename load()"]], body="Mine.")
            self.assertEqual(review.next_action(worktree)["next"], "ask_user")  # shown
            # The Reviewer adds a concern after the developer saw the draft.
            review_json["concerns"].insert(0, {"id": "C0", "file": f"{REPO}:4", "problem": "load() is untested"})
            (agent_dir / "review.json").write_text(json.dumps(review_json))
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh:
                refused = review.post(worktree, edited["draft_id"])
                gh.assert_not_called()
            ask = review.next_action(worktree)
            redrafted = review.draft(worktree)
            value = read_json(agent_dir / review.DRAFT_FILE)
        self.assertEqual((refused["reason"], refused["changed"]), ("inputs_changed", ["review.json"]))
        self.assertEqual(ask["next"], "draft")
        self.assertIn("review.json changed since the draft", ask["why"])
        self.assertIn("edits to comments and threads carry over", ask["why"])
        self.assertEqual((redrafted["edits_kept"], redrafted["edits_not_kept"]), (2, ["body"]))
        bodies = {c["finding"]: c["body"] for c in value["comments"]}
        self.assertNotIn("C1", bodies)
        self.assertEqual(bodies["C2"], "nit: rename load()")
        self.assertIn("C0", bodies)
        self.assertNotEqual(value["body"], "Mine.")  # the body summarizes the checks: composed again
        self.assertEqual(value["edits"]["drop"], ["C1"])  # a later redraft carries them again

    def test_a_moved_head_refuses_the_post(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, {"status": "approved", "blocking": [], "acceptance": []})
            drafted = review.draft(worktree)
            self.assertEqual(drafted["event"], "APPROVE")
            review.next_action(worktree)
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr("f" * 40)), \
                    mock.patch("android_workflow.watch._gh") as gh:
                refused = review.post(worktree, drafted["draft_id"])
            self.assertEqual(refused["reason"], "head_moved")
            gh.assert_not_called()

    def test_a_fix_with_a_suggestion_posts_githubs_suggested_change(self) -> None:
        findings = {"status": "changes_requested", "acceptance": [], "blocking": [
            {"id": "B1", "file": REPO, "line": 5, "problem": "cache() never expires", "fix": "return load()",
             "suggestion": {"line": 5, "replacement": "  fun cache() = load()\n"}}],
            "concerns": [
                {"id": "C1", "file": REPO, "line": 4, "problem": "two members", "fix": "merge them",
                 "suggestion": {"start_line": 4, "line": 5, "replacement": "  fun load() = 2 // ```"}},
                {"id": "C2", "file": REPO, "line": 3, "problem": "same code", "fix": "nothing",
                 "suggestion": {"line": 3, "replacement": "class ProfileRepository {"}},
                {"id": "C3", "file": REPO, "line": 6, "problem": "too far", "fix": "x",
                 "suggestion": {"start_line": 6, "line": 9, "replacement": "}"}}]}
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, findings)
            drafted = review.draft(worktree)
            value = read_json(review.agent_dir_for(worktree) / review.DRAFT_FILE)
            shown = (review.agent_dir_for(worktree) / review.DRAFT_MD).read_text()
            ask = review.next_action(worktree)
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh:
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 1, "html_url": "u"}), "")
                review.post(worktree, drafted["draft_id"])
                payload = json.loads(gh.call_args.kwargs["stdin"])
        by_finding = {c["finding"]: c for c in value["comments"]}
        self.assertEqual(drafted["suggestions"], 1)
        self.assertTrue(by_finding["B1"]["body"].endswith("```suggestion\n  fun cache() = load()\n```"))
        self.assertNotIn("start_line", by_finding["B1"])
        # C1 overlaps B1's line 5: stays a text fix; C2 changes nothing; C3 runs past the file
        self.assertEqual({d["finding"] for d in drafted["suggestions_as_text"]}, {"C1", "C2", "C3"})
        self.assertNotIn("```suggestion", by_finding["C1"]["body"])
        self.assertIn("1 with a suggested change", ask["question"])
        self.assertIn("· blocking · suggestion", shown)
        self.assertEqual(payload["comments"][0]["line"], 5)

    def test_attribution_on_signs_the_body_and_every_inline_comment(self) -> None:
        findings = {"status": "changes_requested", "acceptance": [], "blocking": [
            {"id": "B1", "file": REPO, "line": 5, "problem": "cache() never expires", "fix": "return load()",
             "suggestion": {"line": 5, "replacement": "  fun cache() = load()\n"}}],
            "concerns": [{"id": "C1", "file": REPO, "line": 4,
                          "problem": "two members\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"}]}
        footer = "🤖 Generated with Claude Code"
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, findings)
            config = worktree / ".ai" / "android-workflow.json"
            current = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
            config.write_text(json.dumps({**current, "attribution": {"enabled": True}}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_HOST": "claude"}):
                drafted = review.draft(worktree)
            shown = (review.agent_dir_for(worktree) / review.DRAFT_MD).read_text()
            review.next_action(worktree)
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh:
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 1, "html_url": "u"}), "")
                review.post(worktree, drafted["draft_id"])
                payload = json.loads(gh.call_args.kwargs["stdin"])
        self.assertTrue(payload["body"].endswith(f"\n\n{footer}"))
        self.assertEqual(2, len(payload["comments"]))
        for comment in payload["comments"]:
            self.assertTrue(comment["body"].endswith(f"\n\n{footer}"), comment["body"])
            self.assertEqual(1, comment["body"].count("Generated with"))
            self.assertNotIn("claude.com", comment["body"])
        self.assertIn("```suggestion\n  fun cache() = load()\n```\n\n" + footer,
                      next(c["body"] for c in payload["comments"] if "suggestion" in c["body"]))
        self.assertEqual(3, shown.count(footer))  # the developer sees it on the body and on each comment

    def test_attribution_off_posts_no_footer_and_drops_one_an_agent_wrote(self) -> None:
        findings = {"status": "approved", "acceptance": [], "blocking": [], "concerns": [
            {"id": "C1", "file": REPO, "line": 4,
             "problem": "two members\n\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"}]}
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, findings)
            drafted = review.draft(worktree)
            review.next_action(worktree)
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh:
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 1, "html_url": "u"}), "")
                review.post(worktree, drafted["draft_id"])
                payload = json.loads(gh.call_args.kwargs["stdin"])
        self.assertNotIn("Generated with", payload["body"])
        self.assertEqual("two members", payload["comments"][0]["body"])

    def test_a_multi_line_suggestion_spans_its_range_and_fences_backticks(self) -> None:
        findings = {"status": "approved", "acceptance": [], "blocking": [], "suggestions": [
            {"id": "S1", "file": REPO, "line": 4, "problem": "one member", "fix": "merge",
             "suggestion": {"start_line": 4, "line": 5, "replacement": "  fun load() = 2 // ```"}}]}
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, findings)
            drafted = review.draft(worktree)
            self.assertEqual(review.shown(worktree, "0" * 12)["reason"], "draft_changed")
            self.assertEqual(review.shown(worktree, drafted["draft_id"])["status"], "shown")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh:
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 1, "html_url": "u"}), "")
                review.post(worktree, drafted["draft_id"])
                comment = json.loads(gh.call_args.kwargs["stdin"])["comments"][0]
            ask_developer(worktree)
            edited = review.edit(worktree, set_text=[["C1", "nit: merge them"]])
            value = read_json(review.agent_dir_for(worktree) / review.DRAFT_FILE)
        self.assertEqual((comment["start_line"], comment["line"], comment["start_side"]), (4, 5, "RIGHT"))
        self.assertTrue(comment["body"].endswith("````suggestion\n  fun load() = 2 // ```\n````"))
        self.assertTrue(edited["draft_id"])
        self.assertNotIn("start_line", value["comments"][0])  # the developer's text dropped the suggestion

    def test_others_threads_back_a_finding_and_get_replies(self) -> None:
        threads = [{"id": "T_carol", "path": REPO, "line": 5, "resolved": False, "outdated": False, "author": "carol",
                    "comment": "cache() looks stale", "url": "https://x/t1", "replies": []},
                   {"id": "T_done", "path": REPO, "line": 4, "resolved": True, "outdated": False, "author": "dave",
                    "comment": "rename", "url": "https://x/t2", "replies": []}]
        findings = {"status": "approved", "acceptance": [], "blocking": [], "concerns": [
            {"id": "C1", "file": REPO, "line": 5, "problem": "cache() never expires after logout", "fix": "clear it",
             "thread": "T_carol"}],
            "replies": [{"thread": "T_carol", "stance": "agree", "body": "Agreed, and logout keeps it too."},
                        {"thread": "T_done", "stance": "agree", "body": "late"},
                        {"thread": "T_nope", "body": "x"}]}
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, findings)
            agent_dir = review.agent_dir_for(worktree)
            context = read_json(agent_dir / review.CONTEXT_FILE)
            (agent_dir / review.CONTEXT_FILE).write_text(json.dumps({**context, "other_threads": threads}))
            drafted = review.draft(worktree)
            value = read_json(agent_dir / review.DRAFT_FILE)
            shown = (agent_dir / review.DRAFT_MD).read_text()
            ask = review.next_action(worktree)
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh, \
                    mock.patch("android_workflow.watch._graphql") as graphql:
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 1, "html_url": "u"}), "")
                graphql.return_value = {"addPullRequestReviewThreadReply": {"comment": {"id": "c9", "url": "https://x/r"}}}
                posted = review.post(worktree, drafted["draft_id"])
                again = review.post(worktree, drafted["draft_id"])
            state = read_json(agent_dir / review.STATE_FILE)
        self.assertIn("_Also raised in [this thread](https://x/t1)", value["comments"][0]["body"])
        self.assertEqual([r["thread"] for r in value["thread_replies"]], ["T_carol"])
        self.assertEqual({d["reason"] for d in drafted["replies_dropped"]}, {"thread already resolved", "unknown thread"})
        self.assertIn("## Replies in others' threads (1)", shown)
        # An approval with every check done is posted without asking.
        self.assertEqual((ask["next"], ask["draft_id"]), ("post", drafted["draft_id"]))
        self.assertEqual(graphql.call_count, 1)  # the retry posts nothing twice
        self.assertEqual(graphql.call_args.kwargs["thread"], "T_carol")
        self.assertEqual(posted["thread_replies"], [{"id": "R1", "url": "https://x/r"}])
        self.assertEqual(again["status"], "already_posted")
        self.assertEqual(len(state["thread_replies"]), 1)

    def test_a_blocking_finding_requests_changes_and_flags_security(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, {"status": "changes_requested", "blocking": [
                {"id": "B1", "file": REPO, "line": 5, "problem": "logs the user's email", "fix": "drop it",
                 "security": True}], "acceptance": []})
            drafted = review.draft(worktree)
            value = read_json(review.agent_dir_for(worktree) / review.DRAFT_FILE)
        self.assertEqual(drafted["event"], "REQUEST_CHANGES")
        self.assertEqual(drafted["security"]["findings"], ["B1"])
        self.assertTrue(value["comments"][0]["body"].startswith("**Blocking:** logs the user's email"))

    def test_no_ci_does_not_run_the_local_gate(self) -> None:
        with Project(self.CHANGE) as project:
            pr = fake_pr(project.head, commits={"nodes": []})
            result = project.start(pr)
            worktree = Path(result["worktree_path"])
            write_profile(worktree)
            review.next_action(worktree)
            agent_dir = Path(result["run"])
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": []}))
            log_stage(worktree, "Planner", "completed", "0 AC", "host")
            review.next_action(worktree)
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=pr):
                self.assertEqual(review.ci(worktree)["status"], "none")
            step = review.next_action(worktree)
        self.assertEqual(step["next"], "draft")  # no CI: the local gate does not run either

    def test_new_commits_start_a_delta_round(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, {"status": "approved", "blocking": []})
            state_path = review.agent_dir_for(worktree) / review.STATE_FILE
            state = read_json(state_path)
            state["posted"] = [{"head": project.head, "draft_id": "x"}]
            state_path.write_text(json.dumps(state))
            clone = project.root / "author"
            subprocess.run(["git", "clone", "-q", str(project.root / "origin.git"), str(clone)], check=True)
            git(clone, "fetch", "-q", "origin", "refs/pull/7/head")
            git(clone, "checkout", "-q", "FETCH_HEAD")
            (clone / REPO).write_text("package com.example\n\nclass ProfileRepository\n", encoding="utf-8")
            git(clone, "-c", "user.email=a@x", "-c", "user.name=A", "commit", "-qam", "fix")
            git(clone, "push", "-q", "origin", "HEAD:refs/pull/7/head")
            new_head = git(clone, "rev-parse", "HEAD")
            result = project.start(fake_pr(new_head))
            agent_dir = Path(result["run"])
            self.assertEqual((result["round"], result["head"]), (2, new_head))
            self.assertTrue((agent_dir / review.DELTA_FILE).read_text())
            self.assertFalse((agent_dir / "review.json").exists())
            self.assertTrue((agent_dir / review.SPEC_FILE).exists())  # same PR text: the spec stands
            checks = review.next_action(worktree)  # no Planner again: straight to the delta review
            self.assertEqual(read_json(agent_dir / "run-state.json")["stages"]["T3"]["status"], "completed")
            self.assertIn("spec kept", (agent_dir / "stage-log.md").read_text())
        self.assertEqual(checks["run"][0]["mode"], "pr-delta")
        self.assertEqual(checks["run"][0]["tier"], "standard")  # a delta review runs on the standard tier

    def test_delta_answers_with_the_pr_rounds_own_diff(self) -> None:
        from android_workflow.cli import review_delta

        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, {"status": "approved", "blocking": []})
            first = review_delta(worktree)
            agent_dir = review.agent_dir_for(worktree)
            state = read_json(agent_dir / review.STATE_FILE)
            state.update({"round": 2, "previous_head": project.base})
            (agent_dir / review.STATE_FILE).write_text(json.dumps(state), encoding="utf-8")
            patch = git(worktree, "diff", project.base, project.head)
            (agent_dir / review.DELTA_FILE).write_text(patch, encoding="utf-8")
            second = review_delta(worktree)
            kept = (agent_dir / review.DELTA_FILE).read_text(encoding="utf-8")
        self.assertEqual(first["status"], "no_previous_review")
        self.assertEqual((second["status"], second["previous_head"], second["head"]),
                         ("ok", project.base, project.head))
        self.assertEqual(second["files"], [REPO])
        self.assertEqual(kept, patch)  # the prepared diff is read, never written again

    def test_a_changed_pr_text_runs_the_planner_again(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, {"status": "approved", "blocking": []})
            state_path = review.agent_dir_for(worktree) / review.STATE_FILE
            state = read_json(state_path)
            state["posted"] = [{"head": project.head, "draft_id": "x"}]
            state_path.write_text(json.dumps(state))
            new_head = push_fix(project)
            result = project.start(fake_pr(new_head, body="Loads the profile once, and caches it."))
            agent_dir = Path(result["run"])
            self.assertFalse((agent_dir / review.SPEC_FILE).exists())
            planner = review.next_action(worktree)
        self.assertEqual((planner["next"], planner["agent"]), ("spawn", "aw-planner"))


    def test_addressed_threads_of_ours_are_resolved_after_the_post_with_the_same_ok(self) -> None:
        review_json = {"status": "approved", "blocking": [], "acceptance": [],
                       "threads": [{"id": "T_a", "addressed": True, "note": "cleared on logout now"},
                                   {"id": "T_b", "addressed": False, "note": "still cached"},
                                   {"id": "T_c", "addressed": True},                # already resolved
                                   {"id": "T_x", "addressed": True}]}               # not one of ours
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, review_json)
            agent_dir = review.agent_dir_for(worktree)
            context = read_json(agent_dir / review.CONTEXT_FILE)
            context["our_threads"] = [{"id": "T_a", "path": REPO, "line": 5, "resolved": False},
                                      {"id": "T_b", "path": REPO, "line": 4, "resolved": False},
                                      {"id": "T_c", "path": REPO, "line": 4, "resolved": True}]
            (agent_dir / review.CONTEXT_FILE).write_text(json.dumps(context))
            drafted = review.draft(worktree)
            value = read_json(agent_dir / review.DRAFT_FILE)
            self.assertEqual([(t["id"], t["thread"]) for t in value["resolve"]], [("T1", "T_a")])
            self.assertIn("Threads to resolve after posting (1)", (agent_dir / review.DRAFT_MD).read_text())
            ask_developer(worktree)
            kept = review.edit(worktree, keep_open=["T1"])
            self.assertNotEqual(kept["draft_id"], drafted["draft_id"])  # the OK covers what gets resolved
            self.assertEqual(kept["resolve"], 0)
            with self.assertRaises(ValueError):
                review.edit(worktree, keep_open=["T9"])
            redrafted = review.draft(worktree)
            self.assertEqual(redrafted["draft_id"], drafted["draft_id"])
            review.next_action(worktree)  # shows it again
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh, \
                    mock.patch("android_workflow.watch._graphql") as graphql:
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 99, "html_url": "u"}), "")
                posted = review.post(worktree, drafted["draft_id"])
                self.assertEqual((posted["status"], posted["resolved"]), ("posted", ["T_a"]))
                self.assertIn("resolveReviewThread", graphql.call_args.args[1])
                self.assertEqual(graphql.call_args.kwargs, {"thread": "T_a"})
                again = review.post(worktree, drafted["draft_id"])
            self.assertEqual((again["status"], again["resolved"]), ("already_posted", []))
            self.assertEqual((gh.call_count, graphql.call_count), (1, 1))  # nothing posted or resolved twice

    def test_a_failed_resolution_does_not_fail_the_post_and_a_retry_finishes_it(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.run_to_draft(project, {"status": "approved", "blocking": [], "acceptance": [],
                                                   "threads": [{"id": "T_a", "addressed": True}]})
            agent_dir = review.agent_dir_for(worktree)
            context = read_json(agent_dir / review.CONTEXT_FILE)
            context["our_threads"] = [{"id": "T_a", "path": REPO, "line": 5, "resolved": False}]
            (agent_dir / review.CONTEXT_FILE).write_text(json.dumps(context))
            drafted = review.draft(worktree)
            review.next_action(worktree)
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch("android_workflow.watch._gh") as gh, \
                    mock.patch("android_workflow.watch._graphql", side_effect=[RuntimeError("forbidden"), {}]):
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 99, "html_url": "u"}), "")
                posted = review.post(worktree, drafted["draft_id"])
                self.assertEqual(posted["status"], "posted")
                self.assertEqual(posted["resolve_failed"][0]["thread"], "T_a")
                again = review.post(worktree, drafted["draft_id"])
            self.assertEqual(again["resolved"], ["T_a"])


class ReviewModeRunTests(unittest.TestCase):
    def test_the_run_takes_the_pr_diff_as_change_set_and_implements_nothing(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            agent_dir = review.agent_dir_for(worktree)
            change_set = read_json(agent_dir / "change-set-map.json")
            log = (agent_dir / "stage-log.md").read_text()
            metrics = read_json(agent_dir / "stage-metrics.json")
            self.assertEqual([item["path"] for item in change_set["candidate_files"]], [REPO])
            self.assertEqual(change_set["source"], "pr_diff")
            self.assertIn("1 file(s) changed by the PR", log)  # no ticket-text guess
            self.assertLess(metrics["stages"]["T2"]["wall_time_seconds"], 5)
            self.assertNotIn("awaiting_host", log)
            self.assertNotIn("Implementer", log)
            self.assertFalse((agent_dir / "implementation-notes.md").exists())
            self.assertNotIn("T4", metrics["stages"])
            self.assertEqual(metrics["stages"]["T3"]["attempts"], 1)  # the Planner ran once, counted once


class QuietRoundTests(unittest.TestCase):
    CHANGE = FlowTests.CHANGE

    def approved_then_new_commits(self, project: Project, threads: list[dict] | None = None, ci: str = "pending") -> Path:
        """Round 1 approved and posted; the author pushes; round 2's delta review finds nothing new."""
        worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": [], "acceptance": []})
        agent_dir = review.agent_dir_for(worktree)
        state = read_json(agent_dir / review.STATE_FILE)
        state["posted"] = [{"head": project.head, "draft_id": "x", "event": "APPROVE", "url": "https://g/pull/7#pullrequestreview-1",
                            "at": 1793822000}]
        (agent_dir / review.STATE_FILE).write_text(json.dumps(state))
        new_head = push_fix(project)
        checks = {"nodes": [{"commit": {"oid": new_head, "statusCheckRollup": {"contexts": {"nodes": [
            {"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS" if ci == "pending" else "COMPLETED",
             "conclusion": None if ci == "pending" else "SUCCESS", "isRequired": True}]}}}}]}
        pr = fake_pr(new_head, commits=checks)
        project.start(pr)
        self.assertEqual(review.next_action(worktree)["next"], "checks")
        (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": [], "concerns": [],
                                                           "suggestions": [], "threads": threads or []}))
        log_stage(worktree, "Reviewer", "completed", "delta", "host")
        with mock.patch.object(review, "fetch_pr", return_value=pr):
            review.ci(worktree)
        return worktree

    def test_nothing_new_after_our_approval_posts_nothing_and_does_not_wait_for_ci(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.approved_then_new_commits(project)
            done = review.next_action(worktree)
            state = read_json(review.agent_dir_for(worktree) / review.STATE_FILE)
        self.assertEqual(done["next"], "done")
        self.assertIn("no new review", done["why"])
        self.assertEqual((state["posted"][-1]["quiet"], state["posted"][-1]["event"]), (True, None))

    def test_addressed_threads_are_resolved_without_a_new_review_after_the_ok(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.approved_then_new_commits(project, threads=[{"id": "T_a", "addressed": True, "note": "fixed"}])
            agent_dir = review.agent_dir_for(worktree)
            context = read_json(agent_dir / review.CONTEXT_FILE)
            context["our_threads"] = [{"id": "T_a", "path": REPO, "line": 3, "resolved": False}]
            (agent_dir / review.CONTEXT_FILE).write_text(json.dumps(context))
            self.assertEqual(review.next_action(worktree)["next"], "draft")  # not wait_ci
            drafted = review.draft(worktree)
            self.assertTrue(drafted["quiet"])
            ask = review.next_action(worktree)
            self.assertEqual((ask["next"], ask["draft_id"]), ("ask_user", drafted["draft_id"]))
            self.assertIn("without a new review", ask["question"])
            self.assertIn("no new review is posted", (agent_dir / review.DRAFT_MD).read_text())
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(context["head"])), \
                    mock.patch("android_workflow.watch._gh") as gh, \
                    mock.patch("android_workflow.watch._graphql") as graphql:
                posted = review.post(worktree, drafted["draft_id"])
            gh.assert_not_called()  # no review POST
            self.assertEqual((posted["status"], posted["resolved"]), ("posted", ["T_a"]))
            self.assertEqual(graphql.call_args.kwargs, {"thread": "T_a"})
            self.assertEqual(review.next_action(worktree)["next"], "done")

    def test_the_developer_can_still_post_a_review(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.approved_then_new_commits(project, threads=[{"id": "T_a", "addressed": True}])
            agent_dir = review.agent_dir_for(worktree)
            context = read_json(agent_dir / review.CONTEXT_FILE)
            context["our_threads"] = [{"id": "T_a", "path": REPO, "line": 3, "resolved": False}]
            (agent_dir / review.CONTEXT_FILE).write_text(json.dumps(context))
            review.draft(worktree)
            ask_developer(worktree)
            edited = review.edit(worktree, event="APPROVE")
            value = read_json(agent_dir / review.DRAFT_FILE)
        self.assertEqual(edited["event"], "APPROVE")
        self.assertFalse(value.get("quiet"))
        self.assertTrue(value["body"].startswith("Looks good to me."))

    def test_a_new_finding_after_our_approval_is_a_normal_review(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = self.approved_then_new_commits(project, ci="passed")
            agent_dir = review.agent_dir_for(worktree)
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": [], "suggestions": [
                {"id": "S1", "file": REPO, "line": 3, "problem": "name"}]}))
            self.assertEqual(review.next_action(worktree)["next"], "draft")
            self.assertFalse(review.draft(worktree).get("quiet"))


class DraftEditTests(unittest.TestCase):
    def test_an_event_override_rewrites_the_headline_and_is_logged(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": [], "acceptance": [
                {"id": "AC1", "status": "open", "question": "q?"}], "concerns": [{"id": "C1", "file": REPO, "line": 5, "problem": "p"}]})
            agent_dir = review.agent_dir_for(worktree)
            drafted = review.draft(worktree)
            self.assertEqual(drafted["event"], "COMMENT")
            self.assertTrue(read_json(agent_dir / review.DRAFT_FILE)["body"].startswith("A few points to look at."))
            ask_developer(worktree)
            review.edit(worktree, event="APPROVE", set_text=[["C1", "shorter"]])
            value = read_json(agent_dir / review.DRAFT_FILE)
            self.assertTrue(value["body"].startswith("Looks good to me. 1 point(s) worth a look below"))
            ask_developer(worktree)
            review.edit(worktree, body="Approving, thanks!")
            edits = [json.loads(line)["edit"] for line in (agent_dir / "review-decisions.jsonl").read_text().splitlines()
                     if "edit" in json.loads(line)]
        self.assertEqual((edits[0]["event"]["from"], edits[0]["event"]["to"]), ("COMMENT", "APPROVE"))
        self.assertIn("1 acceptance criterion/criteria waiting for an answer", edits[0]["event"]["computed"])
        self.assertEqual((edits[0]["rewritten"][0]["before"], edits[0]["rewritten"][0]["after"]), ("p", "shorter"))
        self.assertIn("+Approving, thanks!", edits[1]["body"]["diff"])

    def test_pending_ci_is_not_waited_for(self) -> None:
        with Project({"README.md": "# Benchmarks\n"}) as project:
            pending = {"nodes": [{"commit": {"oid": project.head, "statusCheckRollup": {"contexts": {"nodes": [
                {"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS", "conclusion": None, "isRequired": True}]}}}}]}
            pr = fake_pr(project.head, commits=pending)
            result = project.start(pr)
            worktree = Path(result["worktree_path"])
            write_profile(worktree)
            review.next_action(worktree)
            agent_dir = Path(result["run"])
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": []}))
            log_stage(worktree, "Planner", "completed", "0 AC", "host")
            review.next_action(worktree)
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=pr):
                self.assertEqual(review.ci(worktree)["status"], "pending")
            self.assertEqual(review.next_action(worktree)["next"], "draft")
            drafted = review.draft(worktree)
            body = read_json(agent_dir / review.DRAFT_FILE)["body"]
        self.assertEqual(drafted["event"], "APPROVE")
        self.assertIn("CI still running on", body)


class DeviceTests(unittest.TestCase):
    def test_a_ui_change_routes_through_the_device(self) -> None:
        with Project({SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}) as project:
            result = project.start()
            worktree = Path(result["worktree_path"])
            agent_dir = Path(result["run"])
            write_profile(worktree)
            planner = review.next_action(worktree)
            # both APKs build while the Planner and the Reviewer read, not after them
            self.assertEqual(planner["also"], ["CLI prebuild --target TARGET", "CLI device build --target TARGET"])
            self.assertIn("T7", read_json(agent_dir / "ticket-spec.json")["route"])
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": []}))
            log_stage(worktree, "Planner", "completed", "0 AC", "host")
            checks = review.next_action(worktree)
            self.assertEqual(checks["also"], ["CLI prebuild --target TARGET", "CLI device build --target TARGET"])
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)):
                review.ci(worktree)
            with mock.patch("android_workflow.emulator.claim", return_value={"status": "failed", "reason": "no boot"}):
                asked = review.next_action(worktree)
                self.assertEqual((asked["next"], asked["options"]["retry"]), ("ask_user", "CLI review next --target TARGET"))
                self.assertIn("CLI review next --target TARGET --no-device", asked["options"]["skip"])
                # an autonomous run asks nothing, and a review has no draft PR to end in
                with mock.patch("android_workflow.autonomy.get", return_value="draft"):
                    self.assertNotIn(review.next_action(worktree, record=False)["next"], {"finish", "ask_user"})
            serial = ("emulator-5554", None, "")
            with mock.patch("android_workflow.decide._device_for", return_value=serial):
                spawn = review.next_action(worktree)
            self.assertEqual((spawn["agent"], spawn["mode"], spawn["serial"]), ("aw-device", "after", "emulator-5554"))
            self.assertEqual(review.next_action(worktree)["next"], "wait")

    def test_a_review_runs_at_most_one_extra_device_round_then_records_blocked(self) -> None:
        with Project({SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}) as project:
            result = project.start()
            worktree = Path(result["worktree_path"])
            agent_dir = Path(result["run"])
            write_profile(worktree)
            review.next_action(worktree)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": []}))
            log_stage(worktree, "Planner", "completed", "0 AC", "host")
            review.next_action(worktree)
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)):
                review.ci(worktree)
            spawns = []
            with mock.patch("android_workflow.decide._device_for", return_value=("emulator-5554", None, "")):
                for _ in range(3):
                    answer = review.next_action(worktree)
                    if answer.get("agent") != "aw-device":
                        break
                    spawns.append(answer)
                    # The agent came back with notes but no verdict (the old loop: spawned again and again).
                    (agent_dir / "device-report.md").write_text("Device notes: a login wall?\n", encoding="utf-8")
                    with self.assertRaises(ValueError):  # no verdict: refused, the agent is resumed
                        log_stage(worktree, "Device", "completed", "notes", "host")
                    metrics = read_json(agent_dir / "stage-metrics.json")
                    metrics["stages"]["T7"]["attempts"] = len(spawns)  # each resume is one more device round
                    (agent_dir / "stage-metrics.json").write_text(json.dumps(metrics), encoding="utf-8")
            report = (agent_dir / "device-report.md").read_text(encoding="utf-8")
        self.assertEqual(len(spawns), 2)
        self.assertEqual(answer["next"], "draft")
        self.assertTrue(report.startswith("## Status: BLOCKED"))
        self.assertIn("2 device rounds", report)

    def test_no_device_says_so_in_the_review(self) -> None:
        with Project({SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}) as project:
            result = project.start()
            worktree = Path(result["worktree_path"])
            agent_dir = Path(result["run"])
            write_profile(worktree)
            review.next_action(worktree)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": []}))
            log_stage(worktree, "Planner", "completed", "0 AC", "host")
            review.next_action(worktree)
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)):
                review.ci(worktree)
            with mock.patch("android_workflow.decide._device_for", return_value=(None, None, "no SDK")):
                self.assertEqual(review.next_action(worktree)["next"], "draft")
            drafted = review.draft(worktree)
            body = read_json(agent_dir / review.DRAFT_FILE)["body"]
        self.assertEqual(drafted["event"], "APPROVE")
        self.assertIn("not verified on a device: no device: no SDK", body)

    def drafted_with_device(self, project: Project, report: str, acceptance: list[dict], ci: dict | None = None,
                            before: bool = True, after: bool = True) -> tuple[dict, dict]:
        """A UI change whose device run ended with `report`; returns (draft result, draft json)."""
        result = project.start()
        worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
        write_profile(worktree)
        review.next_action(worktree)
        (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
            {"id": row["id"], "text": row.get("text", row["id"]), "evidence": row.get("evidence", "device")}
            for row in acceptance]}))
        log_stage(worktree, "Planner", "completed", "AC", "host")
        review.next_action(worktree)
        (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": [], "acceptance": [
            {"id": row["id"], "status": row.get("status", "unverified")} for row in acceptance]}))
        log_stage(worktree, "Reviewer", "completed", "done", "host")
        (agent_dir / review.CI_FILE).write_text(json.dumps(ci or {"status": "passed", "passed": 1}))
        (agent_dir / "device-report.md").write_text(report)
        for phase, present in (("before", before), ("after", after)):
            if present:
                (agent_dir / "media" / phase).mkdir(parents=True, exist_ok=True)
                (agent_dir / "media" / phase / "profile.png").write_bytes(b"png")
        drafted = review.draft(worktree)
        return drafted, read_json(agent_dir / review.DRAFT_FILE)

    def test_in_a_copilot_chat_a_late_before_that_waited_past_the_limit_is_skipped(self) -> None:
        busy = {"status": "busy", "reason": "the emulator pool is full"}
        with Project({SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}) as project, \
                mock.patch("android_workflow.copilot.active", return_value=True), \
                mock.patch("android_workflow.decide.device_wait_max_seconds", return_value=5), \
                mock.patch("android_workflow.prebuild.current_status", return_value={"status": "passed"}), \
                mock.patch("android_workflow.emulator.claim", return_value=busy):
            result = project.start()
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
            write_profile(worktree)
            review.next_action(worktree)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": []}))
            log_stage(worktree, "Planner", "completed", "0 AC", "host")
            review.next_action(worktree)
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            (agent_dir / review.CI_FILE).write_text(json.dumps({"status": "passed", "passed": 1}))
            (agent_dir / "device-report.md").write_text("# Status\n\nPASS\n", encoding="utf-8")
            (agent_dir / "media/flows").mkdir(parents=True)
            (agent_dir / "media/flows/profile.yaml").write_text("appId: com.example\n---\n- launchApp\n", encoding="utf-8")
            state = read_json(agent_dir / "run-state.json")
            state["stages"]["T7"] = {"status": "completed"}
            (agent_dir / "run-state.json").write_text(json.dumps(state), encoding="utf-8")
            waiting = review.next_action(worktree)
            self.assertEqual(waiting["next"], "wait_device")
            self.assertTrue(waiting["command"].endswith("--wait-free --timeout 5"))
            log = agent_dir / "review-decisions.jsonl"
            started = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["at"]
            with mock.patch("android_workflow.decide.time.time", return_value=started + 2):
                waiting = review.next_action(worktree)
            self.assertTrue(waiting["command"].endswith("--wait-free --timeout 3"))
            self.assertEqual(waiting["then"], "CLI review next --target TARGET")
            with mock.patch("android_workflow.decide.time.time", return_value=started + 5):
                self.assertEqual(review.next_action(worktree)["next"], "draft")
            self.assertIn("the emulator pool is full", read_json(agent_dir / "run-state.json")["device_before"])

    def test_our_device_gap_or_a_base_failure_does_not_hold_the_approval(self) -> None:
        ui = {SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}
        blocked = "# Status\n\nBLOCKED\n\n# Not verified\n\n- The login wall hides the profile.\n"
        with Project(ui) as project:
            drafted, value = self.drafted_with_device(project, blocked, [{"id": "AC1"}],
                                                      ci={"status": "passed", "passed": 2, "optional_failed": ["lint"]})
        self.assertEqual(drafted["event"], "APPROVE")
        self.assertIn("Optional check(s) failing (not required): lint.", value["body"])
        on_base = "# Status\n\nFAIL\n\n# Scenarios\n\n- AC1 profile: FAIL, also fails on base\n"
        with Project(ui) as project:
            drafted, value = self.drafted_with_device(project, on_base, [{"id": "AC1"}])
        self.assertEqual(drafted["event"], "APPROVE")
        self.assertIn("fails on the base too: not introduced by this PR", value["body"])
        with Project(ui) as project:
            drafted, value = self.drafted_with_device(project, blocked, [{"id": "AC1"}], ci={"status": "pending"})
        self.assertEqual(drafted["event"], "APPROVE")  # CI still running changes nothing: the body says so
        self.assertIn("CI still running on", value["body"])

    def test_the_device_line_says_what_actually_ran(self) -> None:
        ui = {SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}
        passed = "# Status\n\nPASS\n\n# Scenarios\n\n- AC1 profile: PASS\n"
        with Project(ui) as project:
            _, value = self.drafted_with_device(project, passed, [{"id": "AC1", "text": "Profile shows"},
                                                                 {"id": "AC2", "text": "", "status": "met"}])
        self.assertIn("**Device:** PASS — before (base) and after (this PR) checked on a device.", value["body"])
        self.assertNotIn("- ✅\n", value["body"] + "\n")  # a met AC with no text is not a row
        self.assertIn("- ✅ Profile shows _(on device)_", value["body"])
        with Project(ui) as project:
            _, value = self.drafted_with_device(project, passed, [{"id": "AC1"}], before=False)
        self.assertIn("**Device:** PASS — after (this PR) only, on a device; base replay missing (the device was driven "
                      "by hand: no saved flows to replay on the base).", value["body"])
        self.assertNotIn("before (base) and after", value["body"])
        blocked = "# Status\n\nBLOCKED\n\n# Not verified\n\n- The login wall hides the profile.\n"
        with Project(ui) as project:
            _, value = self.drafted_with_device(project, blocked, [{"id": "AC1"}], before=False, after=False)
        self.assertIn("**Device:** BLOCKED — the device could not reach the changed screen; not verified. "
                      "Not covered: The login wall hides the profile.", value["body"])
        with Project(ui) as project:
            _, value = self.drafted_with_device(project, "# Status\n\nPARTIAL\n", [{"id": "AC1"}], before=False, after=False)
        self.assertIn("**Device:** PARTIAL — no before or after capture was saved", value["body"])

    def test_the_device_line_gives_the_reason_of_a_skipped_before_without_its_marker(self) -> None:
        passed = "# Status\n\nPASS\n"
        with Project({SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}) as project:
            drafted, _ = self.drafted_with_device(project, passed, [{"id": "AC1"}], before=False)
            agent_dir = Path(drafted["show"]).parent
            path = agent_dir / "run-state.json"
            for reason in ("no device (the emulator pool is full)", "no base APK after a rebuild (prebuild failed)",
                           "express builds no base (no base APK in the cache)"):
                with self.subTest(reason=reason):
                    path.write_text(json.dumps({**read_json(path), "device_before": f"late: skipped, {reason}"}))
                    self.assertEqual(review.device_line(agent_dir, "PASS", passed), "PASS — after (this PR) only, on a "
                                     f"device; base replay missing ({reason}).")

    def test_the_reviewer_can_require_the_device_never_remove_it(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            result = project.start()
            worktree = Path(result["worktree_path"])
            write_profile(worktree)
            review.next_action(worktree)
            review.require_device(worktree, "UI state of ProfileViewModel changes")
            spec = read_json(Path(result["run"]) / "ticket-spec.json")
        self.assertIn("T7", spec["route"])
        self.assertIn("ui", spec["surfaces"])

    def test_a_device_ac_routes_through_the_device_without_a_ui_change(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            result = project.start()
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
            write_profile(worktree)
            planner = review.next_action(worktree)
            # app code with no UI: the APKs still build while the Planner reads (a device AC is likely)
            self.assertEqual(planner["also"], ["CLI prebuild --target TARGET", "CLI device build --target TARGET"])
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
                {"id": "AC1", "text": "profile_viewed is logged once", "evidence": "device"},
                {"id": "AC2", "text": "load() returns 1", "evidence": "test"}]}))
            log_stage(worktree, "Planner", "completed", "2 AC", "host")
            checks = review.next_action(worktree)
            self.assertEqual(checks["also"], ["CLI prebuild --target TARGET", "CLI device build --target TARGET"])
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)):
                review.ci(worktree)
            with mock.patch("android_workflow.decide._device_for", return_value=("emulator-5554", None, "")):
                spawn = review.next_action(worktree)
            route = read_json(agent_dir / "ticket-spec.json")["route"]
        self.assertEqual((spawn["agent"], spawn["mode"]), ("aw-device", "after"))
        self.assertEqual(spawn["why"], "device AC (AC1): verify the PR head on the device")
        self.assertIn("T7", route)

    def test_a_check_landing_after_the_draft_redrafts_it(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            result = project.start()
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
            write_profile(worktree)
            review.next_action(worktree)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
                {"id": "AC1", "text": "load() returns 1", "evidence": "test"}]}))
            log_stage(worktree, "Planner", "completed", "1 AC", "host")
            review.next_action(worktree)
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": []}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            (agent_dir / review.CI_FILE).write_text(json.dumps({"status": "passed", "passed": 1, "at": 1}))
            review.draft(worktree)
            self.assertEqual(review.next_action(worktree)["next"], "post")  # every check done
            (agent_dir / review.CI_FILE).write_text(json.dumps({"status": "passed", "passed": 1, "at": 2}))
            self.assertEqual(review.next_action(worktree)["next"], "post")
            ask_developer(worktree)
            review.edit(worktree, body="Edited.")  # the developer is in the loop: asked again
            self.assertEqual(review.next_action(worktree)["next"], "ask_user")
            (agent_dir / "device-report.md").write_text("# Status\n\nPASS\n")
            redraft = review.next_action(worktree)
            self.assertEqual(redraft["next"], "draft")
            review.draft(worktree)
            self.assertEqual(review.next_action(worktree)["next"], "ask_user")



class OthersMeanwhileTests(unittest.TestCase):
    """What other people wrote or decided between the review and the post."""

    CLEAN = {"schema_version": 1, "status": "approved", "blocking": [], "acceptance": [{"id": "AC1", "status": "met"}]}
    drafted = lambda self, *args, **kwargs: AutoPostTests.drafted(self, *args, **kwargs)  # noqa: E731

    @staticmethod
    def note(cid: str, login: str, body: str = "Does logout clear this?", kind: str = "User") -> dict:
        return {"id": cid, "author": {"__typename": kind, "login": login}, "body": body, "url": f"u/{cid}"}

    @staticmethod
    def blocked_by(login: str) -> dict:
        return {"nodes": [{"author": {"__typename": "User", "login": login}, "state": "CHANGES_REQUESTED"}]}

    def test_only_people_count_and_an_approval_text_does_not(self) -> None:
        pr = {"comments": {"nodes": [self.note("c1", "carol"), self.note("c2", "bob"), self.note("c3", "ci", kind="Bot"),
                                     self.note("c4", "dave", body=" ")]},
              "reviews": {"nodes": [{**self.note("r1", "erin", "LGTM"), "state": "APPROVED"},
                                    {**self.note("r2", "erin", "One bug"), "state": "COMMENTED"}]},
              "latestOpinionatedReviews": {"nodes": [
                  {"author": {"login": "carol"}, "state": "CHANGES_REQUESTED"}, {"author": {"login": "erin"}, "state": "APPROVED"},
                  {"author": {"login": "bob"}, "state": "CHANGES_REQUESTED"}]}}
        self.assertEqual([item["id"] for item in review.people_comments(pr, "bob")], ["c1", "r2"])
        self.assertEqual(review.changes_requested_by(pr, "bob"), ["carol"])

    def test_a_new_comment_sends_the_reviewer_back_and_an_unchanged_review_then_posts(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            found = self.drafted(project, self.CLEAN, config={"post_mode": "full"})
            worktree, draft_id = found["worktree"], found["draft"]["id"]
            agent_dir = review.agent_dir_for(worktree)
            pr = fake_pr(project.head, comments={"nodes": [self.note("c1", "carol")]})
            with mock.patch.object(review, "fetch_pr", return_value=pr), \
                    mock.patch("android_workflow.watch._gh") as gh, mock.patch.object(review, "_start_follow"):
                answer = review.drive(worktree, found["next"])
                gh.assert_not_called()
                self.assertEqual(answer["drove"][-1]["status"], "refused")
                self.assertEqual(answer["next"], "checks")
                (run,) = answer["run"]
                self.assertEqual((run["agent"], run["resume"]), ("aw-reviewer", True))
                self.assertEqual([c["id"] for c in read_json(agent_dir / review.CONTEXT_FILE)["new_comments"]], ["c1"])
                self.assertEqual(review.next_action(worktree)["next"], "wait")
                (agent_dir / "review.json").write_text(json.dumps(self.CLEAN))
                log_stage(worktree, "Reviewer", "completed", "nothing new", "host")
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 9, "html_url": "u"}), "")
                answer = review.drive(worktree, review.next_action(worktree))
            self.assertEqual((answer["next"], answer["drove"][0]["draft_id"], answer["drove"][0]["status"]),
                             ("done", draft_id, "posted"))

    def test_the_developers_ok_stands_when_the_comments_change_nothing(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            found = self.drafted(project, self.CLEAN, config={"post_mode": "manual"})
            worktree, draft_id = found["worktree"], found["draft"]["id"]
            agent_dir = review.agent_dir_for(worktree)
            self.assertEqual(found["next"]["next"], "ask_user")
            pr = fake_pr(project.head, comments={"nodes": [self.note("c1", "carol")]})
            with mock.patch.object(review, "fetch_pr", return_value=pr), mock.patch("android_workflow.watch._gh") as gh:
                self.assertEqual(review.post(worktree, draft_id)["reason"], "new_comments")
                gh.assert_not_called()
            self.assertEqual(review.next_action(worktree)["next"], "checks")
            (agent_dir / "review.json").write_text(json.dumps(self.CLEAN))
            log_stage(worktree, "Reviewer", "completed", "nothing new", "host")
            answer = review.next_action(worktree)
            self.assertEqual((answer["next"], answer["draft_id"]), ("post", draft_id))

    def test_a_busy_pr_holds_the_post_only_twice(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            found = self.drafted(project, self.CLEAN, config={"post_mode": "full"})
            worktree = found["worktree"]
            agent_dir = review.agent_dir_for(worktree)
            state, value = read_json(agent_dir / review.STATE_FILE), read_json(agent_dir / review.DRAFT_FILE)
            held = []
            for index in range(3):
                pr = fake_pr(project.head, comments={"nodes": [self.note(f"c{n}", "carol") for n in range(index + 1)]})
                held.append(bool(review._moved_on(agent_dir, value, pr, state)))
            self.assertEqual(held, [True, True, False])

    def test_someone_elses_change_request_turns_the_approval_into_a_comment(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            found = self.drafted(project, self.CLEAN, config={"post_mode": "full"})
            worktree = found["worktree"]
            self.assertEqual(found["draft"]["event"], "APPROVE")
            pr = fake_pr(project.head, latestOpinionatedReviews=self.blocked_by("carol"))
            with mock.patch.object(review, "fetch_pr", return_value=pr), \
                    mock.patch("android_workflow.watch._gh") as gh, mock.patch.object(review, "_start_follow"):
                gh.return_value = subprocess.CompletedProcess([], 0, json.dumps({"id": 9, "html_url": "u"}), "")
                answer = review.drive(worktree, found["next"])
                payload = json.loads(gh.call_args.kwargs["stdin"])
            self.assertEqual([step["step"] for step in answer["drove"]][:3], ["post", "draft", "post"])
            self.assertEqual(payload["event"], "COMMENT")
            self.assertIn("changes requested by carol still open", payload["body"])


class InferredFindingTests(unittest.TestCase):
    """A finding the Reviewer reasoned to but did not prove is asked, never stated."""

    drafted = lambda self, *args, **kwargs: AutoPostTests.drafted(self, *args, **kwargs)  # noqa: E731

    @staticmethod
    def finding(**fields: object) -> dict:
        return {"id": "B1", "file": f"{REPO}:4", "problem": "Can the server send no profile here? load() crashes on it.",
                "fix": "return null", "inferred": True, **fields}

    def test_an_unproved_blocker_asks_the_author_and_waits_for_the_ok(self) -> None:
        review_json = {"status": "changes_requested", "blocking": [self.finding()],
                       "acceptance": [{"id": "AC1", "status": "met"}]}
        with Project(FlowTests.CHANGE) as project:
            found = self.drafted(project, review_json, config={"panel": "single"})
        draft = found["draft"]
        self.assertEqual((draft["event"], found["next"]["next"]), ("COMMENT", "ask_user"))
        self.assertIn("possible blocker not proved on the code", draft["gaps"])
        self.assertIn("1 possible blocker(s) to confirm with the author", draft["body"])
        self.assertEqual(draft["comments"][0]["body"],
                         "Question: Can the server send no profile here? load() crashes on it.\n\nIf so: return null")

    def test_both_reviewers_or_a_security_risk_keep_it_blocking(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            agent_dir = Path(project.start()["run"])
            def severity(key: str = "blocking", **fields: object) -> tuple:
                (agent_dir / "review.json").write_text(json.dumps({key: [self.finding(**fields)]}))
                (found,) = review._findings(agent_dir)
                return found["severity"], found["question"], found["unproved"]
            self.assertEqual(severity(raised_by=2), ("blocking", False, False))
            self.assertEqual(severity(security=True), ("blocking", False, False))
            self.assertEqual(severity(inferred=False), ("blocking", False, False))
            self.assertEqual(severity(), ("concern", True, True))
            self.assertEqual(severity("concerns"), ("concern", True, False))  # asked, and still approves
            self.assertEqual(severity("suggestions"), ("nit", False, False))


class BlindSecondReviewerTests(unittest.TestCase):
    def test_the_second_reviewer_never_gets_the_authors_text_or_anyones_comments(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            pr = fake_pr(project.head, comments={"nodes": [OthersMeanwhileTests.note("c1", "carol")]})
            result = project.start(pr)
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
            context = read_json(agent_dir / review.CONTEXT_FILE)
            self.assertTrue(context["body"] and context["discussion"])
            dry = review._second_entry(worktree, agent_dir, context, [], "risk", False, write=False)
            self.assertFalse((agent_dir / review.SECOND_CONTEXT_FILE).exists())
            entry = review._second_entry(worktree, agent_dir, context, [], "risk", False)
            blind = read_json(agent_dir / review.SECOND_CONTEXT_FILE)
        self.assertEqual(dry["read"], entry["read"])
        self.assertIn(f"RUN/{review.SECOND_CONTEXT_FILE}", entry["read"])
        self.assertNotIn(f"RUN/{review.CONTEXT_FILE}", entry["read"])
        self.assertIn(f"RUN/{review.CONTEXT_FILE}", entry["never_read"])
        self.assertFalse(review.NOT_FOR_SECOND & set(blind))
        self.assertEqual((blind["head"], blind["base"], blind["files"]), (context["head"], context["base"], context["files"]))


class AutoPostTests(unittest.TestCase):
    """APPROVE or COMMENT with every check done posts without asking; anything else waits for the OK."""

    def drafted(self, project: Project, review_json: dict, ci: str = "passed", config: dict | None = None,
                acceptance: list | None = None) -> dict:
        result = project.start()
        worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
        write_profile(worktree)
        if config is not None:
            (worktree / ".ai/android-workflow.json").write_text(json.dumps({"review": config}))
        review.next_action(worktree)
        (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": acceptance or [
            {"id": "AC1", "text": "load() returns 1", "evidence": "test"}]}))
        log_stage(worktree, "Planner", "completed", "1 AC", "host")
        review.next_action(worktree)
        (agent_dir / "review.json").write_text(json.dumps(review_json))
        log_stage(worktree, "Reviewer", "completed", "done", "host")
        (agent_dir / review.CI_FILE).write_text(json.dumps({"status": ci, "passed": 1, "failed": ["build"], "at": 1}))
        drafted = review.draft(worktree)
        return {"draft": read_json(agent_dir / review.DRAFT_FILE), "next": review.next_action(worktree),
                "drafted": drafted, "worktree": worktree}

    def test_an_approval_with_every_check_done_is_posted(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, {"status": "approved", "blocking": [],
                                         "acceptance": [{"id": "AC1", "status": "met"}]})
        self.assertEqual((out["draft"]["event"], out["draft"]["gaps"]), ("APPROVE", []))
        self.assertEqual(out["next"]["next"], "post")
        self.assertIn(f"--draft-id {out['drafted']['draft_id']}", out["next"]["command"])
        self.assertEqual(out["next"]["show"], f"RUN/{review.DRAFT_MD}")

    def test_comments_and_nits_are_posted_by_themselves(self) -> None:
        findings = {"status": "approved", "blocking": [], "acceptance": [{"id": "AC1", "status": "met"}],
                    "concerns": [{"file": REPO, "line": 3, "problem": "name is vague", "fix": "rename"}],
                    "suggestions": [{"file": REPO, "line": 3, "problem": "nit: trailing blank line"}]}
        for config, event in (({}, "APPROVE"), ({"approve_with_concerns": False}, "COMMENT")):
            with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
                out = self.drafted(project, findings, config=config)
            self.assertEqual((out["draft"]["event"], out["draft"]["gaps"]), (event, []))
            self.assertEqual(out["next"]["next"], "post")

    def test_request_changes_waits_for_the_ok(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, {"status": "changes_requested", "blocking": [
                {"id": "B1", "file": REPO, "line": 3, "problem": "crashes on null", "fix": "guard"}]})
        self.assertEqual(out["draft"]["event"], "REQUEST_CHANGES")
        self.assertEqual(out["next"]["next"], "ask_user")

    def test_an_unverified_ac_waits_for_the_ok_but_ci_never_does(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, {"status": "approved", "blocking": [],
                                         "acceptance": [{"id": "AC1", "status": "unverified"}]}, ci="failed")
        self.assertEqual(out["next"]["next"], "ask_user")
        self.assertEqual(out["draft"]["gaps"], ["AC AC1 unverified"])  # failing CI is no gap
        self.assertEqual(out["draft"]["event"], "APPROVE")
        self.assertIn("not checked:", out["next"]["why"])

    def test_auto_post_off_always_asks(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, {"status": "approved", "blocking": [],
                                         "acceptance": [{"id": "AC1", "status": "met"}]}, config={"auto_post": False})
        self.assertEqual(out["next"]["next"], "ask_user")

    def test_a_session_the_inbox_launched_asks_when_inbox_auto_post_is_off(self) -> None:
        from android_workflow import review_inbox

        clean = {"status": "approved", "blocking": [], "acceptance": [{"id": "AC1", "status": "met"}]}
        for launched, inbox_auto_post, expected in ((True, False, "ask_user"), (True, True, "post"),
                                                    (False, False, "post")):
            with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project, \
                    mock.patch.object(review_inbox, "session_alive", return_value=launched), \
                    mock.patch.object(review_inbox, "inbox_config",
                                      return_value={**review_inbox.DEFAULT_INBOX, "auto_post": inbox_auto_post}):
                out = self.drafted(project, clean)
            self.assertEqual(out["next"]["next"], expected, (launched, inbox_auto_post))

    def test_post_mode_full_posts_everything_but_a_draft_the_developer_edited(self) -> None:
        blocking = {"status": "changes_requested", "blocking": [
            {"id": "B1", "file": REPO, "line": 3, "problem": "crashes on null", "fix": "guard"}]}
        unverified = {"status": "approved", "blocking": [], "acceptance": [{"id": "AC1", "status": "unverified"}]}
        for findings, event in ((blocking, "REQUEST_CHANGES"), (unverified, "APPROVE")):
            with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
                out = self.drafted(project, findings, config={"post_mode": "full"})
            self.assertEqual((out["draft"]["event"], out["next"]["next"]), (event, "post"))
        self.assertIn("AC AC1 unverified", out["next"]["why"])
        secret = {"status": "changes_requested", "blocking": [
            {"id": "B1", "file": REPO, "line": 3, "problem": "token logged", "fix": "drop it", "security": True}]}
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, secret, config={"post_mode": "full"})
        self.assertIn("possible security issue: the developer decides", out["draft"]["gaps"])
        self.assertEqual(out["next"]["next"], "post")  # full posts a possible security finding too
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, secret)  # default still asks
        self.assertEqual(out["next"]["next"], "ask_user")

    def test_without_request_changes_a_blocker_is_a_comment_worded_as_advice_that_still_asks(self) -> None:
        blocking = {"status": "changes_requested", "blocking": [
            {"id": "B1", "file": REPO, "line": 3, "problem": "crashes on null", "fix": "guard"}]}
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, blocking, config={"allow_request_changes": False})
            worktree = out["worktree"]
            saved = read_json(review.agent_dir_for(worktree) / review.DRAFT_FILE)
            self.assertEqual(out["draft"]["event"], "COMMENT")
            self.assertEqual(out["next"]["next"], "ask_user")  # it stands in for REQUEST_CHANGES: still asks
            self.assertTrue(saved["body"].startswith("A few things I'd fix before this merges. (1 blocking finding(s))"))
            self.assertNotIn("allow_request_changes", saved["body"])
            self.assertNotIn("Blocking", saved["body"] + "".join(c["body"] for c in saved["comments"]))
            self.assertTrue(saved["comments"][0]["body"].startswith("**Before merging:** crashes on null"))
            with self.assertRaisesRegex(ValueError, "allow_request_changes is false"):
                review.edit(worktree, event="REQUEST_CHANGES")
            review.edit(worktree, event="COMMENT")  # the developer may still edit the event otherwise
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, blocking, config={"allow_request_changes": False, "post_mode": "full"})
        self.assertEqual((out["draft"]["event"], out["next"]["next"]), ("COMMENT", "post"))

    def test_the_agents_own_correction_keeps_the_draft_posting_by_itself(self) -> None:
        blocking = {"status": "changes_requested", "blocking": [
            {"id": "B1", "file": REPO, "line": 3, "problem": "crashes on null", "fix": "guard"}]}
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, blocking, config={"post_mode": "full"})
            worktree = out["worktree"]
            run = review.agent_dir_for(worktree)
            edited = review.edit(worktree, body="One blocker, rechecked on the device.", by_agent=True)
            self.assertEqual((edited["status"], edited["by"]), ("edited", "agent"))
            self.assertNotIn("edited", read_json(run / review.DRAFT_FILE))
            decisions = run / "review-decisions.jsonl"
            logged = decisions.read_text(encoding="utf-8") if decisions.exists() else ""
            self.assertNotIn('"edit":', logged)
            self.assertEqual(review.next_action(worktree)["next"], "post")
            with self.assertRaises(ValueError):
                review.edit(worktree, event="APPROVE", by_agent=True)
            # Nobody asked the developer, so an edit without --by agent is still the agent's own.
            unasked = review.edit(worktree, body="Reworded by the orchestrator.")
            self.assertEqual((unasked["by"], review.next_action(worktree)["next"]), ("agent", "post"))
            self.assertNotIn("edited", read_json(run / review.DRAFT_FILE))
            with self.assertRaisesRegex(ValueError, "no question about this draft is open"):
                review.edit(worktree, event="COMMENT")

    def test_an_edit_is_the_developers_only_after_next_asked_about_the_draft(self) -> None:
        blocking = {"status": "changes_requested", "blocking": [
            {"id": "B1", "file": REPO, "line": 3, "problem": "crashes on null", "fix": "guard"}]}
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            out = self.drafted(project, blocking)  # default mode: a REQUEST_CHANGES asks
            worktree = out["worktree"]
            run = review.agent_dir_for(worktree)
            self.assertEqual(out["next"]["next"], "ask_user")
            asked = read_json(run / review.DRAFT_FILE)
            self.assertTrue(asked["asked"])
            self.assertEqual(asked["id"], out["next"]["draft_id"])  # the id the developer saw is kept
            edited = review.edit(worktree, event="COMMENT", body="The developer's words.")
            self.assertNotEqual(edited.get("by"), "agent")
            self.assertTrue(read_json(run / review.DRAFT_FILE)["edited"])
            self.assertEqual(review.next_action(worktree)["next"], "ask_user")
            review.draft(worktree)  # a redraft of the same head keeps the question open
            self.assertTrue(read_json(run / review.DRAFT_FILE)["asked"])

    def test_post_mode_manual_asks_and_auto_post_false_still_means_manual(self) -> None:
        clean = {"status": "approved", "blocking": [], "acceptance": [{"id": "AC1", "status": "met"}]}
        for config, expected in (({"post_mode": "manual"}, "ask_user"), ({"post_mode": "default"}, "post"),
                                 ({"auto_post": False}, "ask_user"), ({"auto_post": False, "post_mode": "full"}, "post"),
                                 ({"post_mode": "bogus"}, "post")):
            with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
                out = self.drafted(project, clean, config=config)
            self.assertEqual(out["next"]["next"], expected, config)

    def test_the_inbox_post_mode_overrides_the_project_one_for_its_sessions(self) -> None:
        from android_workflow import review_inbox

        blocking = {"status": "changes_requested", "blocking": [
            {"id": "B1", "file": REPO, "line": 3, "problem": "crashes on null", "fix": "guard"}]}
        for launched, inbox, expected in ((True, {"post_mode": "full"}, "post"), (False, {"post_mode": "full"}, "ask_user"),
                                          (True, {"post_mode": "full", "auto_post": False}, "post")):
            with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project, \
                    mock.patch.object(review_inbox, "session_alive", return_value=launched), \
                    mock.patch.object(review_inbox, "inbox_config", return_value={**review_inbox.DEFAULT_INBOX, **inbox}):
                out = self.drafted(project, blocking)
            self.assertEqual(out["next"]["next"], expected, (launched, inbox))


class CarryOverTests(unittest.TestCase):
    """A delta round reuses what the new commits cannot have changed: the device PASS and the media review."""
    UI = {SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}
    MEDIA = [{"id": "M1", "url": "https://github.com/user-attachments/assets/1", "status": "downloaded",
              "kind": "image", "path": "M1.png", "bytes": 10, "sha256": "aa"}]

    def round_one_with_device_pass(self, project: Project) -> tuple[Path, Path]:
        with mock.patch.object(review, "download_media", return_value=self.MEDIA):
            result = project.start(fake_pr(project.head, body="Shows the profile ![s](https://github.com/user-attachments/assets/1)"))
        worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
        write_profile(worktree)
        review.next_action(worktree)
        (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
            {"id": "AC1", "text": "Profile shows", "evidence": "device"}]}))
        log_stage(worktree, "Planner", "completed", "1 AC", "host")
        review.next_action(worktree)
        (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": [],
                                                           "acceptance": [{"id": "AC1", "status": "unverified"}]}))
        log_stage(worktree, "Reviewer", "completed", "done", "host")
        (agent_dir / review.MEDIA_FILE).write_text(json.dumps({"findings": [], "acceptance": []}))
        (agent_dir / "device-report.md").write_text("# Status\n\nPASS\n\n# Scenarios\n\n- AC1 profile: PASS. ok\n")
        run_state = read_json(agent_dir / "run-state.json")
        run_state.setdefault("stages", {})["T7"] = {"status": "completed"}
        (agent_dir / "run-state.json").write_text(json.dumps(run_state))
        state = read_json(agent_dir / review.STATE_FILE)
        state["posted"] = [{"head": project.head, "draft_id": "x", "event": "APPROVE"}]
        (agent_dir / review.STATE_FILE).write_text(json.dumps(state))
        return worktree, agent_dir

    def delta(self, project: Project, new_head: str) -> dict:
        with mock.patch.object(review, "download_media", return_value=self.MEDIA):
            return project.start(fake_pr(new_head, body="Shows the profile ![s](https://github.com/user-attachments/assets/1)"))

    def test_device_pass_and_media_review_carry_over_when_no_ui_changed(self) -> None:
        with Project(self.UI) as project:
            worktree, agent_dir = self.round_one_with_device_pass(project)
            result = self.delta(project, push_fix(project))
            self.assertIn("carried over", result["device_carried"])
            self.assertTrue(result["media"]["review_kept"])
            self.assertTrue((agent_dir / review.MEDIA_FILE).is_file())
            checks = review.next_action(worktree)
            self.assertEqual([item["agent"] for item in checks["run"]], ["aw-reviewer"])  # no aw-media again
            self.assertNotIn("also", checks)  # no APK builds: the device does not run
            self.assertEqual(read_json(agent_dir / "run-state.json")["stages"]["T7"]["status"], "skipped")
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": [],
                                                               "acceptance": [{"id": "AC1", "status": "unverified"}]}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(result["head"])):
                review.ci(worktree)
            self.assertEqual(review.next_action(worktree)["next"], "done")  # nothing new after our approval
            drafted = review.draft(worktree, allow_quiet=False)
            body = read_json(agent_dir / review.DRAFT_FILE)["body"]
        self.assertEqual(drafted["event"], "APPROVE")  # AC1 still proved by the carried device run
        self.assertIn(f"PASS on {project.head[:7]} carried over", body)

    def round_one_with_render_proof(self, project: Project, via_draft: bool) -> tuple[Path, Path]:
        worktree, agent_dir = self.round_one_with_device_pass(project)
        (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
            {"id": "AC1", "text": "Profile shows", "evidence": "device"},
            {"id": "AC2", "text": "New pill drawn", "evidence": "render"}]}))
        if via_draft:
            (agent_dir / review.DRAFT_FILE).write_text(json.dumps({"head": project.head, "acceptance": [
                {"id": "AC2", "text": "New pill drawn", "status": "met", "proved_by": "render"}]}))
        else:
            run_state = read_json(agent_dir / "run-state.json")
            run_state["render"] = {"verdict": "pass", "met": ["AC2"]}
            (agent_dir / "run-state.json").write_text(json.dumps(run_state))
        return worktree, agent_dir

    def draft_round_two(self, worktree: Path, agent_dir: Path, head: str) -> dict:
        review.next_action(worktree)
        (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": [], "acceptance": [
            {"id": "AC1", "status": "unverified"}, {"id": "AC2", "text": "New pill drawn", "status": "unverified"}]}))
        log_stage(worktree, "Reviewer", "completed", "done", "host")
        with mock.patch.object(review, "fetch_pr", return_value=fake_pr(head)):
            review.ci(worktree)
        review.draft(worktree, allow_quiet=False)
        return read_json(agent_dir / review.DRAFT_FILE)

    def test_a_render_proof_carries_over_a_test_only_commit(self) -> None:
        for via_draft in (True, False):
            with self.subTest(via_draft=via_draft), Project(self.UI) as project:
                worktree, agent_dir = self.round_one_with_render_proof(project, via_draft)
                head = push_fix(project, "app/src/test/java/com/example/ProfileScreenTest.kt",
                                "package com.example\n\nclass ProfileScreenTest\n")
                self.delta(project, head)
                saved = self.draft_round_two(worktree, agent_dir, head)
                row = next(r for r in saved["acceptance"] if r["id"] == "AC2")
                self.assertEqual((row["status"], row["proved_by"], row["carried_by"]), ("met", "carried", "render"))
                self.assertIn(f"in a JVM render on {project.head[:7]}; no UI change since", saved["body"])

    def test_a_ui_change_or_a_reworded_criterion_drops_the_carried_proof(self) -> None:
        with Project(self.UI) as project:
            worktree, agent_dir = self.round_one_with_render_proof(project, via_draft=True)
            head = push_fix(project, SCREEN, "package com.example\n\n@Composable\nfun ProfileScreen(x: Int) {}\n")
            self.delta(project, head)
            self.assertEqual(read_json(agent_dir / review.CONTEXT_FILE).get("proof_carry"), {})
        with Project(self.UI) as project:
            worktree, agent_dir = self.round_one_with_render_proof(project, via_draft=True)
            head = push_fix(project, "app/src/test/java/com/example/ProfileScreenTest.kt",
                            "package com.example\n\nclass ProfileScreenTest\n")
            self.delta(project, head)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
                {"id": "AC1", "text": "Profile shows", "evidence": "device"},
                {"id": "AC2", "text": "Badge drawn", "evidence": "render"}]}))
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": [], "acceptance": [
                {"id": "AC2", "text": "Badge drawn", "status": "unverified"}]}))
            row = review._acceptance(agent_dir, read_json(agent_dir / review.CONTEXT_FILE))[0]
        self.assertEqual(row["status"], "unverified")

    def test_a_behavior_ac_runs_the_device_again_after_any_new_commit(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            _, agent_dir = self.round_one_with_device_pass(project)
            result = self.delta(project, push_fix(project, REPO, "package com.example\n\nclass ProfileRepository {\n  fun load() = 1\n}\n"))
            carry = read_json(agent_dir / review.STATE_FILE).get("device_carry")
        self.assertTrue(carry)  # the earlier PASS is known, but the behavior it proved may have changed
        self.assertFalse(result.get("device_carried"))

    def test_a_new_ui_change_or_new_media_runs_them_again(self) -> None:
        with Project(self.UI) as project:
            worktree, agent_dir = self.round_one_with_device_pass(project)
            self.MEDIA = [{**self.MEDIA[0], "sha256": "bb"}]
            result = self.delta(project, push_fix(project, SCREEN,
                                                  "package com.example\n\n@Composable\nfun ProfileScreen(x: Int) {}\n"))
            self.assertIsNone(result["device_carried"])
            self.assertNotIn("review_kept", result["media"])
            self.assertFalse((agent_dir / review.MEDIA_FILE).exists())
            checks = review.next_action(worktree)
        self.assertEqual(sorted(item["agent"] for item in checks["run"]), ["aw-media", "aw-reviewer"])
        self.assertEqual(checks["also"], ["CLI prebuild --target TARGET", "CLI device build --target TARGET"])



class TriageTests(unittest.TestCase):
    """Cheap decisions from the diff: the Reviewer's tier and whether the attached media is read at all."""

    def test_a_small_diff_with_no_risky_area_gets_the_standard_reviewer(self) -> None:
        with Project(FlowTests.CHANGE) as project:
            result = project.start()
            self.assertEqual(result["reviewer_tier"], "standard")
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
            write_profile(worktree)
            review.next_action(worktree)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": []}))
            log_stage(worktree, "Planner", "completed", "0 AC", "host")
            checks = review.next_action(worktree)
        self.assertEqual((checks["run"][0]["mode"], checks["run"][0]["tier"]), ("pr", "standard"))

    def test_a_risky_area_or_a_big_diff_keeps_the_strong_reviewer(self) -> None:
        risky = {REPO: "package com.example\n\n@Module\nclass ProfileRepository {\n  @Provides fun load() = 2\n}\n"}
        with Project(risky) as project:
            context = read_json(Path(project.start()["run"]) / review.CONTEXT_FILE)
        self.assertEqual(context["reviewer"]["tier"], "strong")
        self.assertIn("@Module", context["reviewer"]["reason"])
        big = {REPO: "package com.example\n\nclass ProfileRepository {\n" + "".join(f"  fun f{i}() = {i}\n" for i in range(200)) + "}\n"}
        with Project(big) as project:
            self.assertEqual(project.start()["reviewer_tier"], "strong")

    def test_tests_of_a_screen_are_no_ui_change(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            files = ["app/src/test/java/com/example/ProfileScreenTest.kt",
                     "app/src/androidTest/java/com/example/ProfileScreenUiTest.kt"]
            self.assertFalse(review.ui_change(Path(folder), "a", "b", files)["ui"])
            self.assertTrue(review.ui_change(Path(folder), "a", "b", [SCREEN])["ui"])

    def test_only_app_code_or_resources_start_the_builds_early(self) -> None:
        self.assertTrue(review.runtime_change([REPO]))
        self.assertTrue(review.runtime_change(["app/src/main/res/values/strings.xml"]))
        self.assertFalse(review.runtime_change(["app/src/test/java/com/example/ProfileScreenTest.kt",
                                                "README.md", ".github/workflows/ci.yml", "app/build.gradle.kts"]))

    def test_media_is_read_only_when_it_can_prove_something(self) -> None:
        media = [{"id": "M1", "url": "https://github.com/user-attachments/assets/1", "status": "downloaded",
                  "kind": "image", "path": "M1.png", "bytes": 10, "sha256": "aa"}]
        with Project(FlowTests.CHANGE) as project:
            with mock.patch.object(review, "download_media", return_value=media):
                result = project.start()
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
            write_profile(worktree)
            review.next_action(worktree)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
                {"id": "AC1", "text": "loads once", "evidence": "test"}]}))
            log_stage(worktree, "Planner", "completed", "1 AC", "host")
            checks = review.next_action(worktree)
            self.assertEqual([item["agent"] for item in checks["run"]], ["aw-reviewer"])  # no UI, no media AC
            self.assertIn("no UI change", read_json(agent_dir / review.STATE_FILE)["media_skipped"])
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
                {"id": "AC1", "text": "event logged, see the screenshot", "evidence": "media"}]}))
            checks = review.next_action(worktree)
        self.assertEqual([item["agent"] for item in checks["run"]], ["aw-media"])



class RenderRouteTests(unittest.TestCase):
    """Static UI the Planner proves with `evidence: render` is rendered on the JVM, not driven on a device."""

    def test_static_ui_is_proved_by_renders_and_the_draft_says_so(self) -> None:
        from android_workflow import render
        from android_workflow.cli import source_fingerprint

        with Project({SCREEN: "package com.example\n\n@Composable\nfun ProfileScreen() {}\n"}) as project:
            result = project.start()
            worktree, agent_dir = Path(result["worktree_path"]), Path(result["run"])
            write_profile(worktree)
            overrides = read_json(worktree / ".ai/android-workflow.json") if (worktree / ".ai/android-workflow.json").is_file() else {}
            overrides["render"] = {"modules": {":app": {"ok": True, "seconds": 40}}}
            (worktree / ".ai/android-workflow.json").write_text(json.dumps(overrides))
            review.next_action(worktree)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"status": "ready", "acceptance": [
                {"id": "AC1", "text": "The title reads Profile", "source": "pr_body", "evidence": "render"}]}))
            log_stage(worktree, "Planner", "completed", "1 AC", "host")
            checks = review.next_action(worktree)
            self.assertNotIn("also", checks)  # no APK builds: nothing is installed
            (agent_dir / "review.json").write_text(json.dumps({"status": "approved", "blocking": [],
                                                               "acceptance": [{"id": "AC1", "status": "unverified"}]}))
            log_stage(worktree, "Reviewer", "completed", "done", "host")
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)):
                review.ci(worktree)
            spawn = review.next_action(worktree)
            self.assertEqual((spawn["agent"], spawn["mode"], spawn["ac"]), ("aw-media", "render", ["AC1"]))
            (agent_dir / "media/render").mkdir(parents=True, exist_ok=True)
            (agent_dir / "media/render/title.png").write_bytes(b"png")
            (agent_dir / render.REPORT_FILE).write_text(json.dumps({
                "status": "passed", "module": ":app", "seconds": 41, "fingerprint": source_fingerprint(worktree),
                "captures": [{"name": "title", "status": "rendered", "path": str(agent_dir / "media/render/title.png")}]}))
            (agent_dir / render.REVIEW_FILE).write_text(json.dumps({"status": "pass", "acceptance": [
                {"id": "AC1", "text": "The title reads Profile", "status": "met", "captures": ["title"]}]}))
            self.assertEqual(render.verdict(worktree)["device_report"], "written")
            self.assertEqual(review.next_action(worktree)["next"], "draft")
            drafted = review.draft(worktree)
            body = read_json(agent_dir / review.DRAFT_FILE)["body"]
        self.assertEqual(drafted["event"], "APPROVE")
        self.assertIn("not run — PASS from JVM renders", body)
        self.assertIn("_(in a JVM render)_", body)


class FollowUpTests(unittest.TestCase):
    def test_an_ac_left_to_a_follow_up_is_listed_and_never_blocks(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            agent_dir = Path(folder)
            (agent_dir / review.SPEC_FILE).write_text(json.dumps({"acceptance": [
                {"id": "AC7", "text": "icons per mode", "follow_up": "ABC-990 adds the icons"},
                {"id": "AC1", "text": "highlight"}]}), encoding="utf-8")
            (agent_dir / "review.json").write_text(json.dumps({"acceptance": [
                {"id": "AC7", "status": "unmet"}, {"id": "AC1", "status": "met"}]}), encoding="utf-8")
            (agent_dir / review.MEDIA_FILE).write_text(json.dumps({"findings": [
                {"severity": "blocking", "ac": "AC7", "problem": "no icons in the video"},
                {"severity": "blocking", "ac": ["AC1"], "problem": "wrong highlight"}]}), encoding="utf-8")
            rows = review._acceptance(agent_dir)
            findings = review._findings(agent_dir)
        self.assertEqual([(row["id"], row["status"]) for row in rows], [("AC7", "follow_up"), ("AC1", "met")])
        self.assertEqual(rows[0]["follow_up"], "ABC-990 adds the icons")
        self.assertEqual([item["severity"] for item in findings], ["concern", "blocking"])


class SignalTests(unittest.TestCase):
    CHANGE = FlowTests.CHANGE

    def test_the_linked_ticket_is_read_before_the_planner(self) -> None:
        with Project(self.CHANGE) as project:
            result = project.start(ticket=False)
            worktree = Path(result["worktree_path"])
            write_profile(worktree)
            fetch = review.next_action(worktree)
            self.assertEqual((fetch["next"], fetch["keys"]), ("fetch_ticket", ["APP-12"]))
            self.assertEqual(fetch["sources"], {"APP-12": "jira"})
            self.assertIn("get_issue", fetch["how"])
            ticket_file = Path(result["run"]) / review.TICKET_DIR / "APP-12.md"
            ticket_file.parent.mkdir(exist_ok=True)
            ticket_file.write_text("# APP-12\n", encoding="utf-8")
            planner = review.next_action(worktree)
        self.assertEqual(planner["agent"], "aw-planner")
        self.assertIn("RUN/ticket/APP-12.md", planner["read"])

    def test_no_jira_tool_skips_the_ticket(self) -> None:
        with Project(self.CHANGE) as project:
            result = project.start(ticket=False)
            worktree = Path(result["worktree_path"])
            write_profile(worktree)
            review.ticket(worktree, "no Jira tool on this host")
            self.assertEqual(review.next_action(worktree)["agent"], "aw-planner")

    def test_a_copied_file_gets_a_divergence_diff(self) -> None:
        body = "".join(f"  fun step{i}() = {i}\n" for i in range(30))
        original = f"package com.example\n\nclass ProfileRepository {{\n{body}}}\n"
        legacy = "app/src/main/java/com/example/LegacyProfileRepository.kt"
        _TMP.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=_TMP) as folder:
            repo = Path(folder) / "repo"
            (repo / Path(REPO).parent).mkdir(parents=True)
            git(repo, "init", "-q")
            (repo / REPO).write_text(original, encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "-c", "user.email=t@x", "-c", "user.name=T", "commit", "-qm", "base")
            base = git(repo, "rev-parse", "HEAD")
            (repo / REPO).write_text("package com.example\n\nclass ProfileRepository\n", encoding="utf-8")
            (repo / legacy).write_text(original.replace("class ProfileRepository", "class LegacyProfileRepository")
                                       .replace("step3() = 3", "step3() = 4"), encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "-c", "user.email=t@x", "-c", "user.name=T", "commit", "-qm", "split")
            head = git(repo, "rev-parse", "HEAD")
            out = Path(folder) / "run"
            out.mkdir()
            copies = review.copied_code(repo, out, base, head)
            diff = (out / "copy-diff/LegacyProfileRepository.diff").read_text()
        self.assertEqual(len(copies), 1)
        self.assertEqual((copies[0]["from"], copies[0]["diff"]), (REPO, "RUN/copy-diff/LegacyProfileRepository.diff"))
        self.assertIn("+  fun step3() = 4", diff)

    def test_device_results_reconcile_the_acceptance(self) -> None:
        report = "# Status\n\nPARTIAL\n\n# Scenarios\n\n- AC1 legacy: PASS. ok\n- AC2 redesign (flag): FAIL. broken\n" \
                 "\n# Not verified\n\n- Audio output.\n- Swipe.\n"
        self.assertEqual(review.device_scenarios(report), {"AC1": "pass", "AC2": "fail"})
        self.assertEqual(review.device_not_verified(report), ["Audio output.", "Swipe."])
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "review.json").write_text(json.dumps({"acceptance": [
                {"id": "AC1", "status": "unverified"}, {"id": "AC2", "status": "unverified"},
                {"id": "AC3", "status": "unverified"}, {"id": "AC4", "status": "unverified"}]}))
            (run / review.SPEC_FILE).write_text(json.dumps({"acceptance": [
                {"id": "AC1", "text": "a", "evidence": "device"}, {"id": "AC2", "text": "b", "evidence": "device"},
                {"id": "AC3", "text": "c", "evidence": "media"}, {"id": "AC4", "text": "d", "evidence": "code"}]}))
            context = {"media": [{"id": "M1", "status": "not_downloaded"}]}
            rows = {r["id"]: r["status"] for r in review._acceptance(run, context, report)}
        self.assertEqual(rows, {"AC1": "met", "AC2": "unmet", "AC3": "unchecked", "AC4": "unverified"})

    def test_a_reviewer_met_needs_the_device_pass_when_the_device_ran_partial(self) -> None:
        report = "# Status\n\nPARTIAL\n\n# Scenarios\n\n- AC1 legacy: PASS. ok\n\n# Not verified\n\n- AC2 swipe.\n"
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "review.json").write_text(json.dumps({"acceptance": [
                {"id": "AC1", "status": "met"}, {"id": "AC2", "status": "met"},
                {"id": "AC3", "status": "met"}, {"id": "AC4", "status": "met"}]}))
            (run / review.SPEC_FILE).write_text(json.dumps({"acceptance": [
                {"id": "AC1", "text": "a", "evidence": "device"}, {"id": "AC2", "text": "b", "evidence": "device"},
                {"id": "AC3", "text": "c", "evidence": "code"}, {"id": "AC4", "text": "d", "evidence": "device"}]}))
            (run / review.MEDIA_FILE).write_text(json.dumps({"acceptance": [{"id": "AC4", "shown": True}]}))
            partial = {r["id"]: r["status"] for r in review._acceptance(run, {}, report, None, "partial")}
            passed = {r["id"]: r["status"] for r in review._acceptance(run, {}, report, None, "pass")}
            rows = review._acceptance(run, {}, report, None, "partial")
        self.assertEqual(partial, {"AC1": "met", "AC2": "unverified", "AC3": "met", "AC4": "met"})
        self.assertEqual(passed, {"AC1": "met", "AC2": "met", "AC3": "met", "AC4": "met"})
        for row, planned in zip(rows, ("device", "device", "code", "device")):
            row["evidence"] = planned
        device_open = [a for a in rows if a.get("evidence") == "device" and a["status"] in {"unverified", "unmet"}]
        self.assertEqual([a["id"] for a in device_open], ["AC2"])  # so a PARTIAL device keeps its gap
        self.assertEqual(review.unchecked(True, None, None, "partial", "partial", rows, [], {}),
                         ["device partial", "AC AC2 unverified"])

    def test_a_follow_up_ac_does_not_need_the_device(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / review.SPEC_FILE).write_text(json.dumps({"acceptance": [
                {"id": "AC1", "text": "a", "evidence": "device", "follow_up": "the next PR of the stack"},
                {"id": "AC2", "text": "b", "evidence": "code"}]}))
            self.assertEqual(review.device_acceptance(run), [])
            (run / review.SPEC_FILE).write_text(json.dumps({"acceptance": [
                {"id": "AC1", "text": "a", "evidence": "device"}]}))
            self.assertEqual(review.device_acceptance(run), ["AC1"])

    def test_acceptance_knows_template_items_base_failures_and_open_questions(self) -> None:
        report = "# Status\n\nFAIL\n\n# Scenarios\n\n- AC2 empty state: FAIL, also fails on base\n- AC3 retry: FAIL\n"
        self.assertEqual(review.device_on_base(report), {"AC2"})
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "review.json").write_text(json.dumps({"acceptance": [
                {"id": "AC1", "status": "unmet"}, {"id": "AC2", "status": "unverified"},
                {"id": "AC3", "status": "unverified"}, {"id": "AC4", "status": "unmet", "question": "Which copy?"},
                {"id": "AC5", "status": "unmet", "on_base": True}]}))
            (run / review.SPEC_FILE).write_text(json.dumps({"acceptance": [
                {"id": "AC1", "text": "Tested on device."}, {"id": "AC2", "text": "b", "evidence": "device"},
                {"id": "AC3", "text": "c", "evidence": "device"}, {"id": "AC4", "text": "d"}, {"id": "AC5", "text": "e"}]}))
            context = {"template_items": [{"id": "T1", "text": "Tested on device", "checked": True},
                                          {"id": "T2", "text": "e", "checked": False}]}
            rows = {r["id"]: r for r in review._acceptance(run, context, report)}
        self.assertEqual(rows["AC1"]["source"], "template")  # a checked template item, by its text
        self.assertIsNone(rows["AC5"]["source"])              # unchecked items are no claims
        self.assertEqual((rows["AC2"]["status"], rows["AC2"].get("on_base")), ("unmet", True))
        self.assertEqual((rows["AC3"]["status"], rows["AC3"].get("on_base")), ("unmet", None))
        self.assertEqual((rows["AC4"]["status"], rows["AC4"]["question"]), ("open", "Which copy?"))
        self.assertTrue(rows["AC5"]["on_base"])
        event, reasons = review.verdict([], None, list(rows.values()), {}, True)
        self.assertEqual((event, reasons), ("REQUEST_CHANGES", ["1 acceptance criterion/criteria not met"]))  # AC3 only

    def test_max_event_config(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)
            (target / ".ai").mkdir()
            self.assertIsNone(review.review_config(target)["max_event"])
            (target / ".ai/android-workflow.json").write_text(json.dumps({"review": {"max_event": "comment"}}))
            self.assertEqual(review.review_config(target)["max_event"], "COMMENT")
            (target / ".ai/android-workflow.json").write_text(json.dumps({"review": {"max_event": "nope"}}))
            self.assertIsNone(review.review_config(target)["max_event"])

    def test_nits_alone_approve(self) -> None:
        nit = [{"id": "S1", "severity": "nit", "problem": "rename", "path": REPO, "line": 4}]
        event, reasons = review.verdict(nit, "pass",
                                        [{"id": "AC1", "status": "met"}, {"id": "AC2", "status": "unchecked"}],
                                        {"own_pr": False}, True)
        self.assertEqual((event, reasons), ("APPROVE", []))

    def test_signed_attachment_urls_come_from_the_rendered_body(self) -> None:
        uuid = "82b230b0-8514-4826-bb90-c561cf364d99"
        rendered = json.dumps({"body_html": f'<video src="https://private-user-images.githubusercontent.com/1/2-{uuid}.mov?jwt=a&amp;b=c"></video>'})
        replies = [subprocess.CompletedProcess([], 0, rendered, ""), subprocess.CompletedProcess([], 0, "[]", "")]
        with mock.patch("android_workflow.watch._gh", side_effect=replies):
            signed = review.signed_media({}, "org/app", 7)
        self.assertEqual(signed, {uuid: f"https://private-user-images.githubusercontent.com/1/2-{uuid}.mov?jwt=a&b=c"})
        rendered = json.dumps({"body_html": f'<img src="https://media.scm.example.test/user/5/files/{uuid}?token=a&amp;b=c">'
                                            f'<img src="https://media.evil.test/user/5/files/{uuid}?token=a">'})
        replies = [subprocess.CompletedProcess([], 0, rendered, ""), subprocess.CompletedProcess([], 0, "[]", "")]
        with mock.patch("android_workflow.watch._gh", side_effect=replies):
            signed = review.signed_media({}, "org/app", 7, "scm.example.test")
        self.assertEqual(signed, {uuid: f"https://media.scm.example.test/user/5/files/{uuid}?token=a&b=c"})


def thread(thread_id: str, *comments: tuple[str, str, str], resolved: bool = False) -> dict:
    return {"id": thread_id, "isResolved": resolved, "isOutdated": False, "path": REPO, "line": 4,
            "comments": {"nodes": [{"id": cid, "author": {"__typename": "User", "login": who}, "body": body,
                                    "url": f"u/{cid}", "createdAt": "2026-11-04T12:00:00Z"} for cid, who, body in comments]}}


class ReplyWatchTests(unittest.TestCase):
    CHANGE = FlowTests.CHANGE

    def test_the_inbox_holds_answers_to_our_threads_and_mentions_only(self) -> None:
        pr = fake_pr("a" * 40, reviewThreads={"nodes": [
            thread("T1", ("c1", "bob", "cache() is never invalidated"), ("c2", "alice", "It is, on logout. See X.")),
            thread("T2", ("c3", "bob", "nit: name"), ("c4", "alice", "ok"), ("c5", "bob", "thanks")),  # we spoke last
            thread("T3", ("c6", "carol", "other reviewer"), ("c7", "alice", "done")),                  # not ours
            thread("T4", ("c8", "bob", "x"), ("c9", "alice", "y"), resolved=True),
            thread("T5", ("c10", "bob", "x"), ("c11", "cursor[bot]", "bot")),
        ]}, comments={"nodes": [
            {"id": "p1", "author": {"login": "alice"}, "body": "@bob could you look again?", "createdAt": "2026-11-04T12:00:00Z"},
            {"id": "p2", "author": {"login": "alice"}, "body": "@bob old", "createdAt": "2020-01-01T00:00:00Z"},
            {"id": "p3", "author": {"login": "alice"}, "body": "no mention", "createdAt": "2026-11-04T12:00:00Z"},
        ]})
        items = review.reply_inbox(pr, "bob", handled={"c99"}, since=1_700_000_000)
        self.assertEqual([(i["id"], i["comment"], i["kind"]) for i in items],
                         [("R1", "c2", "thread"), ("R2", "p1", "comment")])
        self.assertEqual(items[0]["conversation"][0], {"author": "bob", "ours": True, "body": "cache() is never invalidated"})
        self.assertEqual(review.reply_inbox(pr, "bob", handled={"c2", "p1", "p2"}, since=None), [])

    def test_replies_that_need_no_answer_keep_the_watch_going(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            agent_dir = review.agent_dir_for(worktree)
            state = read_json(agent_dir / review.STATE_FILE)
            state["posted"] = [{"head": project.head, "draft_id": "x", "event": "COMMENT", "at": 1_700_000_000}]
            (agent_dir / review.STATE_FILE).write_text(json.dumps(state))
            pr = fake_pr(project.head, id="PR_node", reviewThreads={"nodes": [
                thread("T1", ("c1", "bob", "nit: name"), ("c2", "alice", "Thanks, renamed."))]})
            with mock.patch.object(review, "fetch_pr", return_value=pr):
                waited = review.wait(worktree, timeout=0)
            self.assertEqual(waited["status"], "replies")
            self.assertTrue(read_json(agent_dir / review.STATE_FILE)["watch"]["last_poll"])
            (agent_dir / review.REPLIES_FILE).write_text(json.dumps({"skipped": [{"id": "R1", "reason": "a thanks"}]}))
            out = review.replies(worktree)
        self.assertEqual(out["status"], "nothing_to_post")
        self.assertIn("CLI review wait", out["next"])

    def test_done_after_an_approval_ends_the_watch_and_after_changes_keeps_it(self) -> None:
        context = {"number": 7}
        approved = review._done({"main": "/app", "posted": [{"event": "APPROVE"}]}, context, "posted")
        self.assertIn("no watch", approved["then"])
        self.assertIn("--approved", approved["then"])
        changes = review._done({"main": "/app", "posted": [{"event": "REQUEST_CHANGES"}]}, context, "posted")
        self.assertIn("CLI review wait", changes["then"])
        self.assertIn("background follower", changes["tell"])

    def test_replies_are_posted_only_with_the_approved_batch_and_never_twice(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            agent_dir = review.agent_dir_for(worktree)
            state = read_json(agent_dir / review.STATE_FILE)
            state["posted"] = [{"head": project.head, "draft_id": "x", "at": 1_700_000_000}]
            (agent_dir / review.STATE_FILE).write_text(json.dumps(state))
            pr = fake_pr(project.head, id="PR_node", reviewThreads={"nodes": [
                thread("T1", ("c1", "bob", "cache() is never invalidated"), ("c2", "alice", "Why? It is cleared on logout.")),
                thread("T2", ("c3", "bob", "nit: name"), ("c4", "alice", "👍"))]})
            self.assertEqual(review.next_action(worktree)["next"], "done")
            with mock.patch.object(review, "fetch_pr", return_value=pr):
                waited = review.wait(worktree, timeout=0)
            self.assertEqual((waited["status"], waited["count"]), ("replies", 2))
            with self.assertRaises(ValueError):  # the agent has not proposed anything yet
                review.replies(worktree)
            (agent_dir / review.REPLIES_FILE).write_text(json.dumps({
                "replies": [{"id": "R1", "body": "Right, logout clears it; but a token refresh does not (Repo.kt:40)."}],
                "skipped": [{"id": "R2", "reason": "an emoji"}]}))
            drafted = review.replies(worktree)
            self.assertEqual((drafted["replies"], drafted["skipped"], drafted["ask_user"]), (1, 1, []))
            self.assertIn("token refresh", (agent_dir / review.REPLIES_MD).read_text())
            edited = review.replies(worktree, set_text=[["R1", "Makes sense, thanks."]])
            self.assertNotEqual(edited["draft_id"], drafted["draft_id"])
            with mock.patch("android_workflow.watch._graphql") as graphql:
                refused = review.reply(worktree, drafted["draft_id"])
                self.assertEqual(refused["reason"], "draft_changed")
                graphql.assert_not_called()
                graphql.return_value = {"addPullRequestReviewThreadReply": {"comment": {"id": "c5", "url": "u/c5"}}}
                posted = review.reply(worktree, edited["draft_id"])
                self.assertEqual(posted["status"], "posted")
                self.assertEqual(graphql.call_args.kwargs, {"thread": "T1", "body": "Makes sense, thanks."})
                again = review.reply(worktree, edited["draft_id"])
                self.assertEqual(graphql.call_count, 1)  # already handled: nothing posted twice
            self.assertEqual(again["posted"], [])
            with mock.patch.object(review, "fetch_pr", return_value=pr):
                self.assertEqual(review.wait(worktree, timeout=0)["status"], "timed_out")  # both handled
            self.assertFalse((agent_dir / review.INBOX_FILE).exists())

    def test_post_mode_full_posts_the_agents_replies_without_asking_until_the_developer_edits_them(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            agent_dir = review.agent_dir_for(worktree)
            state = read_json(agent_dir / review.STATE_FILE)
            state["posted"] = [{"head": project.head, "draft_id": "x", "at": 1_700_000_000}]
            (agent_dir / review.STATE_FILE).write_text(json.dumps(state))
            config_path = worktree / ".ai/android-workflow.json"
            config = read_json(config_path) if config_path.is_file() else {}
            config_path.write_text(json.dumps({**config, "review": {"post_mode": "full"}}))
            pr = fake_pr(project.head, id="PR_node", reviewThreads={"nodes": [
                thread("T1", ("c1", "bob", "cache() is never invalidated"), ("c2", "alice", "Why? It is cleared on logout.")),
                thread("T2", ("c3", "bob", "nit: name"), ("c4", "alice", "Which one?"))]})
            with mock.patch.object(review, "fetch_pr", return_value=pr):
                review.wait(worktree, timeout=0)
            (agent_dir / review.REPLIES_FILE).write_text(json.dumps({
                "replies": [{"id": "R1", "body": "A token refresh does not clear it (Repo.kt:40)."}],
                "ask_user": [{"id": "R2", "question": "rename to what?"}]}))
            drafted = review.replies(worktree)
            self.assertTrue(drafted["auto"])
            self.assertIn("without asking", drafted["next"])
            self.assertIn("ask_user items stay open", drafted["next"])
            # The orchestrator rewording its own proposal (nobody asked the developer) still posts by itself.
            reworded = review.replies(worktree, set_text=[["R1", "A token refresh keeps it (Repo.kt:40)."]])
            self.assertTrue(reworded["auto"])
            self.assertEqual(read_json(agent_dir / review.REPLIES_DRAFT)["replies"]["R1"],
                             "A token refresh keeps it (Repo.kt:40).")
            # Answering one of the developer's calls is their edit: their OK posts it.
            edited = review.replies(worktree, set_text=[["R2", "loadProfile"]])
            self.assertNotIn("auto", edited)
            self.assertNotIn("auto", review.replies(worktree, drop=["R1"]))  # asked now: theirs

    def test_a_settled_thread_we_opened_is_resolved_after_its_reply(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            agent_dir = review.agent_dir_for(worktree)
            state = read_json(agent_dir / review.STATE_FILE)
            state["posted"] = [{"head": project.head, "draft_id": "x", "at": 1_700_000_000}]
            (agent_dir / review.STATE_FILE).write_text(json.dumps(state))
            pr = fake_pr(project.head, id="PR_node", reviewThreads={"nodes": [
                thread("T1", ("c1", "bob", "cache() is never invalidated"), ("c2", "alice", "Cleared on logout, X.kt:42")),
                thread("T2", ("c3", "carol", "naming?"), ("c4", "bob", "agree"), ("c5", "alice", "renamed")),
                thread("T3", ("c6", "bob", "nit: name"), ("c7", "alice", "done"))]})
            with mock.patch.object(review, "fetch_pr", return_value=pr):
                self.assertEqual(review.wait(worktree, timeout=0)["count"], 3)
            inbox = read_json(agent_dir / review.INBOX_FILE)
            self.assertEqual([i["opened_by_us"] for i in inbox["items"]], [True, False, True])
            (agent_dir / review.REPLIES_FILE).write_text(json.dumps({
                "replies": [{"id": "R1", "body": "Right, X.kt:42 clears it."}],
                "skipped": [{"id": "R2", "reason": "not our thread"}, {"id": "R3", "reason": "done, the head shows it"}],
                "resolve": ["R1", "R2", "R3"]}))  # R2: carol's thread, never ours to resolve
            drafted = review.replies(worktree)
            self.assertEqual(drafted["resolve"], 2)
            self.assertIn("Then resolve the thread", (agent_dir / review.REPLIES_MD).read_text())
            kept = review.replies(worktree, keep_open=["R3"])
            self.assertNotEqual(kept["draft_id"], drafted["draft_id"])
            with self.assertRaises(ValueError):
                review.replies(worktree, keep_open=["R2"])
            with mock.patch("android_workflow.watch._graphql") as graphql:
                graphql.return_value = {"addPullRequestReviewThreadReply": {"comment": {"id": "c8", "url": "u/c8"}}}
                posted = review.reply(worktree, kept["draft_id"])
            self.assertEqual(posted["resolved"], ["T1"])
            self.assertEqual([c.kwargs for c in graphql.call_args_list],
                             [{"thread": "T1", "body": "Right, X.kt:42 clears it."}, {"thread": "T1"}])

    def test_the_watch_hands_over_after_watch_max_hours_like_our_own_prs(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            agent_dir = review.agent_dir_for(worktree)
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)), \
                    mock.patch.dict(watch_module.DEFAULT_WATCH, {"max_hours": 72}):
                self.assertEqual(review.wait(worktree, timeout=0)["status"], "timed_out")
                state = read_json(agent_dir / review.STATE_FILE)
                state["watch"]["started_at"] -= 73 * 3600
                (agent_dir / review.STATE_FILE).write_text(json.dumps(state))
                waited = review.wait(worktree, timeout=0)
        self.assertEqual((waited["status"], waited["reason"]), ("needs_user", "watched for 72 hours"))

    def test_github_unreachable_keeps_the_watch_going(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            with mock.patch.object(review, "fetch_pr", side_effect=watch_module.GitHubUnreachable("no route")):
                waited = review.wait(worktree, timeout=0)
        self.assertEqual((waited["status"], waited["next"]), ("timed_out", "CLI review wait --target TARGET"))
        self.assertIn("no route", waited["offline"][0])

    def test_a_merged_pr_ends_the_run_and_manual_comments_are_recorded(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            agent_dir = review.agent_dir_for(worktree)
            state = read_json(agent_dir / review.STATE_FILE)
            state["posted"] = [{"head": project.head, "draft_id": "x", "event": "APPROVE", "at": 1793822000,
                                "url": "https://g/pull/7#pullrequestreview-1"}]
            (agent_dir / review.STATE_FILE).write_text(json.dumps(state))
            manual = {"id": "pc1", "author": {"login": "bob"}, "body": "fast follow: aggregate use case",
                      "url": "u/pc1", "createdAt": "2026-11-04T20:47:39Z"}
            with mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head, state="MERGED",
                                                                           comments={"nodes": [manual]})):
                waited = review.wait(worktree, timeout=0)
            decisions = (agent_dir / "review-decisions.jsonl").read_text()
            run_state = read_json(agent_dir / "run-state.json")
        self.assertEqual(waited["status"], "merged")
        self.assertEqual((run_state["status"], run_state["outcome"]), ("completed", "merged"))
        self.assertIn('"missed"', decisions)
        self.assertIn("aggregate use case", decisions)

    def test_new_commits_come_before_replies(self) -> None:
        with Project(self.CHANGE) as project:
            worktree = FlowTests().run_to_draft(project, {"status": "approved", "blocking": []})
            pr = fake_pr("f" * 40, reviewThreads={"nodes": [thread("T1", ("c1", "bob", "x"), ("c2", "alice", "fixed"))]})
            with mock.patch.object(review, "fetch_pr", return_value=pr):
                waited = review.wait(worktree, timeout=0)
        self.assertEqual((waited["status"], waited["replies_pending"]), ("new_commits", 1))


class StatusTests(unittest.TestCase):
    """`CLI review status`: were our comments addressed? Read from GitHub, no worktree needed."""

    @staticmethod
    def pr() -> dict:
        def note(login: str, body: str, kind: str = "User") -> dict:
            return {"author": {"__typename": kind, "login": login}, "body": body, "url": f"u/{body}"}

        def node(tid: str, path: str, *comments: dict, resolved: bool = False, outdated: bool = False) -> dict:
            return {"id": tid, "path": path, "line": 4, "isResolved": resolved, "isOutdated": outdated,
                    "comments": {"nodes": list(comments)}}

        return {"number": 7, "url": "https://g/pull/7", "state": "OPEN", "headRefOid": "b" * 40,
                "reviews": {"nodes": [{"author": {"login": "bob"}, "state": "COMMENTED", "commit": {"oid": "a" * 40}}]},
                "reviewThreads": {"nodes": [
                    node("T_line", REPO, note("bob", "cache never expires"), outdated=True),
                    node("T_file", SCREEN, note("bob", "name it")),
                    node("T_reply", "B.kt", note("bob", "why?"), note("alice", "on purpose: see ticket")),
                    node("T_open", "C.kt", note("bob", "null here"), note("ci[bot]", "coverage", "Bot")),
                    node("T_silent", "D.kt", note("bob", "leak"), resolved=True),
                    node("T_done", REPO, note("bob", "rename"), resolved=True, outdated=True),
                    node("T_theirs", REPO, note("carol", "mine"))]}}

    def test_each_thread_we_opened_gets_what_happened_to_it(self) -> None:
        rows = {t["thread"]: t for t in review.comment_status(self.pr(), "bob", "a" * 40, [SCREEN])}
        self.assertEqual({key: row["status"] for key, row in rows.items()}, {
            "T_line": "addressed", "T_file": "addressed", "T_reply": "addressed", "T_open": "open",
            "T_silent": "resolved_without_change_or_reply", "T_done": "resolved"})
        self.assertIn(f"{SCREEN} changed since aaaaaaa", rows["T_file"]["evidence"])
        self.assertEqual(rows["T_reply"]["last_reply"]["author"], "alice")
        self.assertEqual(review.comment_status(self.pr(), "bob", None, [])[0]["status"], "open")  # open first

    def test_status_reads_github_and_suggests_a_delta_round(self) -> None:
        compare = json.dumps({"status": "ahead", "commits": [{"sha": "c" * 40, "commit": {"message": "Fix cache\n\nbody"}}],
                              "files": [{"filename": SCREEN}]})
        _TMP.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=_TMP) as folder:
            main = Path(folder) / "app"
            run = Path(folder) / "wt-review-PR-7" / ".ai" / "workflow" / "PR-7"
            run.mkdir(parents=True)
            main.mkdir()
            with mock.patch("android_workflow.watch._remote", return_value=("github.com", "org/app")), \
                    mock.patch("android_workflow.watch.github_env", return_value={"GH_TOKEN": "t"}), \
                    mock.patch("android_workflow.watch._graphql", return_value={"viewer": {"login": "bob"},
                                                                                 "repository": {"pullRequest": self.pr()}}), \
                    mock.patch("android_workflow.watch._gh") as gh:
                gh.side_effect = [subprocess.CompletedProcess([], 0, "7\n", ""),
                                  subprocess.CompletedProcess([], 0, compare, "")]
                result = review.status(main, "alice/APP-12-load")
            branch_call, compare_call = gh.call_args_list
            summary = (run / review.STATUS_FILE).read_text()
        self.assertEqual(branch_call.args[0][:3], ["pr", "view", "alice/APP-12-load"])
        self.assertEqual(branch_call.kwargs["env"], {"GH_TOKEN": "t"})  # the CLI's own account, no GH_TOKEN in the shell
        self.assertIn(f"repos/org/app/compare/{'a' * 40}...{'b' * 40}", compare_call.args[0][1])
        self.assertEqual((result["pr"], result["reviewed_head"]), (7, "a" * 40))
        self.assertEqual(result["commits_since"], [{"sha": "ccccccc", "message": "Fix cache"}])
        self.assertEqual(result["counts"], {"addressed": 3, "open": 1, "resolved": 1, "resolved_without_change_or_reply": 1})
        self.assertEqual([t["thread"] for t in result["flagged"]], ["T_silent"])
        self.assertIn("/android-review 7 for a delta round", result["next"])
        self.assertIn("⚠️ resolved without a change or a reply", summary)

    def test_start_takes_a_branch_name(self) -> None:
        with Project({REPO: "package com.example\n\nclass ProfileRepository\n"}) as project:
            with mock.patch("android_workflow.watch._gh",
                            return_value=subprocess.CompletedProcess([], 0, "7\n", "")) as gh, \
                    mock.patch.object(review, "fetch_pr", return_value=fake_pr(project.head)) as fetch, \
                    mock.patch.object(review, "signed_media", return_value={}):
                result = review.start(project.main, "alice/APP-12-load")
            self.assertEqual((result["status"], result["pr"]), ("ready", 7))
            self.assertEqual(fetch.call_args.args[2], 7)
            self.assertEqual(gh.call_args.args[0][:3], ["pr", "view", "alice/APP-12-load"])
        with mock.patch("android_workflow.watch._gh", return_value=subprocess.CompletedProcess([], 1, "", "no pr")):
            with self.assertRaises(ValueError):
                review.resolve_pr({}, "org/app", "gone-branch")

    def test_done_keeps_watching_until_the_pr_is_merged_or_closed(self) -> None:
        done = review._done({"main": "/app", "posted": []}, {"number": 7}, "posted")
        self.assertTrue(done["then"].startswith("CLI review wait --target TARGET now"))
        self.assertIn("until it says merged or closed", done["then"])
        self.assertIn("Watching PR #7 until we approve it or it is merged or closed", done["tell"])
        self.assertIn("/android-review 7", done["tell"])
        self.assertIn("CLI review status --target /app --pr 7", done["tell"])


class SkillContractTests(unittest.TestCase):
    def test_the_skill_names_every_review_command_the_cli_has(self) -> None:
        from android_workflow.paths import KIT_ROOT

        text = (KIT_ROOT / "skills/android-review/SKILL.md").read_text(encoding="utf-8")
        for action in ("start", "next", "ci", "draft", "edit", "shown", "post", "answer", "device", "ticket", "wait", "replies",
                       "reply", "status"):
            self.assertIn(f"CLI review {action}", text)
        self.assertIn("Nothing reaches GitHub before the developer's OK", text)
        # the model routes "were my comments addressed?" here: the skill is not slash-only
        front = text.split("---", 2)[1]
        self.assertNotIn("disable-model-invocation", front)
        self.assertIn("comments on a PR were addressed", " ".join(front.split()))


class NotVerifiedGapsTest(unittest.TestCase):
    def test_only_device_gaps_count_as_not_covered(self) -> None:
        report = ("# Status\n\nPARTIAL\n\n# Not verified\n\n"
                  "- AC2 return from background: not seen; tried: Recents (no card).\n"
                  "- AC7: proved by unit tests, not on the device.\n"
                  "- AC4 equal bounds: covered by the Compose test.\n"
                  "- AC8, AC9: follow-ups (another ticket).\n"
                  "- State left on the account: none.\n\n# Anomalies\n\nNone.\n")
        self.assertEqual(review.device_not_verified(report),
                         ["AC2 return from background: not seen; tried: Recents (no card)."])


    def test_an_events_only_change_needs_no_base_capture(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            agent_dir = Path(folder)
            (agent_dir / "media" / "after").mkdir(parents=True)
            (agent_dir / "media" / "after" / "events.png").write_bytes(b"png")
            (agent_dir / "ticket-spec.json").write_text(json.dumps({"surfaces": ["analytics"]}), encoding="utf-8")
            self.assertEqual(review._captured_what(agent_dir), "after (this PR) checked on a device; no base replay: "
                             "nothing changes on screen to compare.")

if __name__ == "__main__":
    unittest.main()

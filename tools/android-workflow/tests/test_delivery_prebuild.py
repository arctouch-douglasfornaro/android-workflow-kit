from __future__ import annotations

import os

# Commands start the office watcher for a live run; tests never leave background processes behind.
os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
# The one office every app publishes to: a throwaway folder, never the developer's own.
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
# The developer's own emulator may be connected; tests never ask adb.
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
# Machine-wide state (build slots, device leases, base checkouts): a throwaway folder, never the developer's.
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
# Delivery opens media/ in Finder after a real PR; tests never do.
os.environ["ANDROID_WORKFLOW_NO_OPEN"] = "1"

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow.cli import finish_run, main, read_json, run
from android_workflow.delivery import add_paths, artifact_description, commit_subject, deliver, pull_request_disclosures, stage_plan
from android_workflow.paths import run_dir
from android_workflow.prebuild import current_status, start_prebuild, wait_prebuild
from tests.test_workflow import AndroidProject, approve_review, fake_gradle_project, implement


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        text=True, capture_output=True, check=True,
    )
    return result.stdout.strip()


def with_remote(root: Path, remote: Path, branch: str = "user/D-1-change") -> str:
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    base = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-q", "origin", base)
    git(root, "fetch", "-q", "origin")
    git(root, "remote", "set-head", "origin", base)
    git(root, "checkout", "-q", "-b", branch)
    return base


BODY = "### What changed\n\nAdds the empty state helper.\n"


def finished_run(
    root: Path, ticket: str = "D-1", body: str = BODY, skip_device: str | None = None, extra: bool = False,
    pr_format: str = "",
) -> None:
    fake_gradle_project(root, {})
    if pr_format:
        path = root / ".github/pull_request_template.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(pr_format, encoding="utf-8")
        git(root, "add", str(path))
        git(root, "commit", "-qm", "Add a PR format")
    with_remote_path = root.parent / f"{root.name}-remote.git"
    with_remote(root, with_remote_path)
    run(root, {"id": ticket, "title": "Change ProfileScreen", "type": "chore"})
    implement(root)
    if extra:
        (root / "app/src/main/java/com/example/New.kt").write_text("class New\n", encoding="utf-8")
    assert main(["gate", "--target", str(root)]) == 0
    assert approve_review(root) == 0
    finish_run(root, skip_device=skip_device)
    (run_dir(root) / "pr-description.md").write_text(body, encoding="utf-8")


class DeliverTests(unittest.TestCase):
    def test_artifact_body_keeps_template_and_manual_fields_without_committing(self) -> None:
        pr_format = ("## Traceability\nAddresses [TICKET]\n\n## What has changed in this PR and why?\n<!-- describe changes -->\n\n"
                    "## How to test\n\n## Checklist\n- [ ] Verify with the product team\n\n"
                    "## Screenshots\n| Before | After |\n|---|---|\n| | |\n")
        with AndroidProject() as root:
            finished_run(root, body="", pr_format=pr_format)
            folder = run_dir(root)
            (folder / "implementation-notes.md").write_text("## What changed\n- Shows an empty-state message.\n")
            (folder / "plan.md").write_text("## Verification\n- Open the screen\n  with an empty account.\n")
            draft, reason = artifact_description(folder, read_json(folder / "ticket-spec.json"),
                                                 read_json(folder / "run-state.json"),
                                                 read_json(folder / "gate-report.json"), pr_format)
            self.assertFalse(reason)
            self.assertIn("| Before | After |", draft)
            original = git(root, "rev-parse", "HEAD")
            result = deliver(root, from_artifacts=True, no_commit=True)
            actual = (folder / "pr-description.md").read_text()
            self.assertEqual(original, git(root, "rev-parse", "HEAD"))
            self.assertEqual("", git(root, "diff", "--cached", "--name-only"))
        self.assertFalse(result["committed"])
        self.assertEqual("artifacts", result["body_source"])
        for text in ("Addresses D-1", "<!-- describe changes -->", "Shows an empty-state message.",
                     "Open the screen with an empty account.", "The local gate passed.",
                     "- [ ] Verify with the product team", "_No screenshots: not a UI change._"):
            self.assertIn(text, actual)

    def test_artifact_description_keeps_a_wrapped_objective_whole(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "implementation-notes.md").write_text("# Decisions\n- Keep the existing adapter.\n")
            (folder / "plan.md").write_text("# Objective\n\nKeeps rows ordered by\nmost recent edit.\n\n# Verification\n")
            body, reason = artifact_description(folder, {}, {}, {"status": "passed"}, None)
        self.assertFalse(reason)
        self.assertIn("Keeps rows ordered by most recent edit.", body)

    def test_a_local_id_never_reaches_the_commit_or_the_pr(self) -> None:
        pr_format = ("## Ticket\nAddresses [TICKET]\n\n## What changed\n\n"
                     "## Checklist\n- [ ] Link to the Jira ticket\n")
        with AndroidProject() as root:
            finished_run(root, ticket="LOCAL-12281731", body="", pr_format=pr_format)
            folder = run_dir(root)
            (folder / "implementation-notes.md").write_text("## What changed\n- Shows an empty-state message.\n")
            links = {"tickets": {"links": {"jira": "https://jira.example.com/browse/{key}"}}}
            with mock.patch("android_workflow.review.tickets_config", return_value=links["tickets"]):
                result = deliver(root, from_artifacts=True, no_push=True)
            body = (folder / "pr-description.md").read_text()
            log = git(root, "log", "-1", "--format=%B")
        self.assertEqual((result["subject"], log), ("Change ProfileScreen", "Change ProfileScreen"))
        self.assertNotIn("LOCAL-", body)
        self.assertIn("No ticket number: the request came as text.", body)
        self.assertIn("- [ ] Link to the Jira ticket", body)

    def test_a_given_title_loses_only_a_local_id(self) -> None:
        local = {"id": "LOCAL-12281731", "title": "Sort the archive"}
        for given, wanted in ((None, "Sort the archive"), ("LOCAL-12281731: address review feedback", "address review feedback"),
                              ("LOCAL-12281731", "Sort the archive"), ("Local cache is cleared", "Local cache is cleared")):
            self.assertEqual(commit_subject(local, given), wanted)
        self.assertEqual(commit_subject({"id": "D-1", "title": "T"}), "D-1: T")
        self.assertEqual(commit_subject({"id": "D-1", "title": "T"}, "D-1: other"), "D-1: other")

    def test_unmapped_template_returns_to_the_agent_without_writing_or_pushing(self) -> None:
        with AndroidProject() as root:
            finished_run(root, body="", pr_format="## Summary\n\n## Rollback strategy\n<!-- required -->\n")
            folder = run_dir(root)
            (folder / "implementation-notes.md").write_text("## Summary\nAdds an empty-state message.\n")
            original = git(root, "rev-parse", "HEAD")
            result = deliver(root, from_artifacts=True)
            self.assertEqual(original, git(root, "rev-parse", "HEAD"))
            self.assertEqual("", (folder / "pr-description.md").read_text())
            self.assertFalse((folder / "delivery.json").exists())
        self.assertEqual("needs_agent", result["status"])
        self.assertIn("Rollback strategy", result["reason"])

    def test_artifact_delivery_reuses_the_pushed_commit_after_pr_creation_fails(self) -> None:
        with AndroidProject() as root:
            finished_run(root, body="")
            folder = run_dir(root)
            (folder / "implementation-notes.md").write_text("## Summary\nAdds an empty-state message.\n")
            with mock.patch("android_workflow.delivery.open_pull_request",
                            side_effect=[ValueError("host temporarily unavailable"), {"status": "updated"}]) as pr:
                with self.assertRaisesRegex(ValueError, "temporarily unavailable"):
                    deliver(root, from_artifacts=True)
                published = git(root, "rev-parse", "@{upstream}")
                result = deliver(root, from_artifacts=True)
            self.assertEqual(published, result["sha"])
            self.assertFalse(result["committed"])
            self.assertEqual("existing", result["body_source"])
            self.assertEqual(2, pr.call_count)

    def test_artifact_delivery_waits_for_pr_approval(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            original = git(root, "rev-parse", "HEAD")
            with mock.patch("android_workflow.autonomy.get", return_value="ask"):
                with self.assertRaisesRegex(ValueError, "awaits approval"):
                    deliver(root, from_artifacts=True)
            self.assertEqual(original, git(root, "rev-parse", "HEAD"))

    def test_commits_pushes_and_never_ships_workflow_files(self) -> None:
        with AndroidProject() as root:
            finished_run(root, extra=True)
            (root / "local.properties").write_text("sdk.dir=/x\n", encoding="utf-8")
            (root / "notes.txt").write_text("scratch\n", encoding="utf-8")
            result = deliver(root, subject="D-1: Add the empty state helper", no_pr=True)
            remote = root.parent / f"{root.name}-remote.git"
            pushed = subprocess.run(
                ["git", "-C", str(remote), "log", "-1", "--format=%s", "user/D-1-change"],
                text=True, capture_output=True, check=True,
            ).stdout.strip()
            committed = git(root, "show", "--name-only", "--format=", "HEAD").splitlines()
        self.assertTrue(result["committed"] and result["pushed"])
        self.assertEqual(pushed, "D-1: Add the empty state helper")
        self.assertIn("app/src/main/java/com/example/ProfileScreen.kt", committed)
        self.assertIn("app/src/main/java/com/example/New.kt", committed)
        self.assertNotIn("local.properties", committed)
        self.assertFalse(any(name.startswith(".ai/") for name in committed))
        self.assertFalse(any("notes.txt" in name for name in committed))
        self.assertTrue(any("notes.txt" in warning for warning in result["warnings"]))

    def test_unfinished_run_is_refused(self) -> None:
        with AndroidProject() as root:
            fake_gradle_project(root, {})
            run(root, {"id": "D-2", "title": "Change ProfileScreen", "type": "chore"})
            with self.assertRaises(ValueError) as raised:
                deliver(root)
        self.assertIn("run `finish` first", str(raised.exception))

    def test_edit_after_finish_is_refused(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text(screen.read_text(encoding="utf-8") + "fun another() = 1\n", encoding="utf-8")
            with self.assertRaises(ValueError) as raised:
                deliver(root, no_pr=True)
        self.assertIn("source changed after `finish`", str(raised.exception))

    def test_base_branch_is_never_delivered(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            base = git(root, "rev-parse", "--abbrev-ref", "origin/HEAD").split("/", 1)[1]
            git(root, "checkout", "-q", base)
            with self.assertRaises(ValueError) as raised:
                deliver(root, no_pr=True)
        self.assertIn("base branch", str(raised.exception))

    def test_stub_pr_body_is_refused(self) -> None:
        with AndroidProject() as root:
            finished_run(root, body="")
            with self.assertRaises(ValueError) as raised:
                deliver(root, no_pr=True)
        self.assertIn("pr-description.md", str(raised.exception))

    def test_tool_attribution_is_stripped_from_commit_and_body(self) -> None:
        body = BODY + "\n🤖 Generated with [Claude Code](https://claude.com/claude-code)\n"
        with AndroidProject() as root:
            finished_run(root, body=body)
            deliver(
                root, subject="D-1: Add helper\n\nCo-Authored-By: Claude <noreply@anthropic.com>", no_pr=True,
            )
            message = git(root, "log", "-1", "--format=%B")
            text = (run_dir(root) / "pr-description.md").read_text(encoding="utf-8")
        self.assertNotIn("Claude", message)
        self.assertNotIn("Claude", text)
        self.assertIn("empty state helper", text)

    def test_no_push_stops_after_the_commit(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            result = deliver(root, no_push=True)
            remote = root.parent / f"{root.name}-remote.git"
            refs = subprocess.run(["git", "-C", str(remote), "branch", "--list"], text=True, capture_output=True).stdout
        self.assertTrue(result["committed"])
        self.assertFalse(result["pushed"])
        self.assertNotIn("user/D-1-change", refs)

    def test_an_app_in_a_subfolder_of_the_repository_is_staged(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            app = repo / "games/one"
            (app / "src").mkdir(parents=True)
            (app / "src/Old.kt").write_text("class Old\n", encoding="utf-8")
            git(repo, "init", "-q")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "base")
            (app / "src/Old.kt").write_text("class Old2\n", encoding="utf-8")
            (app / "src/New.kt").write_text("class New\n", encoding="utf-8")
            (app / ".ai").mkdir()
            (app / ".ai/android-workflow.json").write_text("{}\n", encoding="utf-8")
            (app / ".ai/project-profile.md").write_text("profile\n", encoding="utf-8")
            (repo / "scripts").mkdir()
            (repo / "scripts/other.js").write_text("x\n", encoding="utf-8")
            paths, left_out = stage_plan(app)
            add_paths(app, paths)
            staged = git(repo, "diff", "--cached", "--name-only").splitlines()
        self.assertEqual(paths, ["games/one/src/New.kt", "games/one/src/Old.kt"])
        self.assertEqual(sorted(staged), paths)
        self.assertEqual(left_out, ["scripts/other.js"])

    def test_a_deletion_already_staged_is_delivered(self) -> None:
        with AndroidProject() as root:
            fake_gradle_project(root, {})
            with_remote(root, root.parent / f"{root.name}-remote.git")
            gone = "app/src/main/java/com/example/Old.kt"
            (root / gone).write_text("package com.example\nclass Old\n", encoding="utf-8")
            git(root, "add", gone)
            git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "old file")
            git(root, "push", "-q", "origin", "HEAD")
            run(root, {"id": "D-2", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            git(root, "rm", "-q", gone)
            assert main(["gate", "--target", str(root)]) == 0
            assert approve_review(root) == 0
            finish_run(root)
            (run_dir(root) / "pr-description.md").write_text(BODY, encoding="utf-8")
            result = deliver(root, no_pr=True)
            shipped = git(root, "show", "--name-status", "--format=", "HEAD")
        self.assertTrue(result["committed"])
        self.assertIn(f"D\t{gone}", shipped)

    def test_rerun_after_a_partial_delivery_reuses_the_commit(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            first = deliver(root, no_push=True)
            second = deliver(root, no_pr=True)
        self.assertEqual(first["sha"], second["sha"])
        self.assertFalse(second["committed"])
        self.assertTrue(second["pushed"])

    def test_other_remote_hosts_get_a_compare_url_instead_of_a_pr(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            git(root, "remote", "set-url", "origin", str(root.parent / f"{root.name}-remote.git"))
            result = deliver(root)
        self.assertEqual(result["pr"]["status"], "manual")

    def on_company_host(self, root: Path, gh: str, api: tuple = (200, {"x-github-request-id": "a"}, b"")):
        """`origin` on a company host, pushed to a folder here, and a `gh` that runs the shell lines `gh`."""
        from android_workflow import hosts

        remote = git(root, "remote", "get-url", "origin")
        git(root, "remote", "set-url", "origin", "git@scm.example.test:team/app.git")
        git(root, "remote", "set-url", "--push", "origin", remote)
        folder = Path(tempfile.mkdtemp(dir=root.parent, prefix="fakebin-"))
        (folder / "gh").write_text(f'#!/bin/sh\necho "$GH_HOST $*" >> {folder}/calls\n{gh}\n', encoding="utf-8")
        (folder / "gh").chmod(0o755)
        hosts._SEEN.clear()
        self.addCleanup(hosts._SEEN.clear)
        for patch in (mock.patch.dict("os.environ", {"PATH": f"{folder}:/usr/bin:/bin", "GH_CONFIG_DIR": str(folder)}),
                      mock.patch.object(hosts, "request", return_value=api)):
            patch.start()
            self.addCleanup(patch.stop)
        return folder / "calls", remote

    LOGGED_IN = """case "$1 $2" in
"auth status") echo "account dev (keyring)";;
"auth token") echo t;;
"api repos/team/app") ;;
"pr view") [ -e "$GH_CONFIG_DIR/open" ] && echo '{"state": "OPEN", "url": "https://scm.example.test/team/app/pull/7", "body": ""}' || exit 1;;
"pr create") touch "$GH_CONFIG_DIR/open"; echo https://scm.example.test/team/app/pull/7;;
esac"""

    def test_a_company_host_with_a_login_gets_its_pr(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            media = run_dir(root) / "media/after"
            media.mkdir(parents=True, exist_ok=True)
            (media / "screen.png").write_bytes(b"png")
            calls, _ = self.on_company_host(root, self.LOGGED_IN)
            result = deliver(root)
            said = calls.read_text(encoding="utf-8")
            again = deliver(root)
        self.assertFalse([warning for warning in again["warnings"] if "drag" in warning])  # asked once per capture
        self.assertEqual((result["pr"]["status"], result["pr"]["url"]),
                         ("created", "https://scm.example.test/team/app/pull/7"))
        self.assertNotIn("missing", result["pr"])
        self.assertNotIn("--attach", said)
        self.assertTrue(any(line.startswith("scm.example.test pr create") for line in said.splitlines()))
        self.assertTrue(any("drag them into the PR" in warning for warning in result["warnings"]), result["warnings"])

    def test_a_pr_that_cannot_be_opened_is_named_after_the_push(self) -> None:
        cases = {"not logged in": ("exit 1", (401, {"x-github-request-id": "a"}, b""), "gh auth login --hostname scm.example.test"),
                 "not GitHub": ("exit 1", (404, {}, b""), "scm.example.test is not GitHub, so no PR can be opened there"),
                 "refused": (self.LOGGED_IN.replace("touch", "echo 'Resource not accessible' >&2; exit 1; touch"),
                             (404, {}, b""), "refused the PR: Resource not accessible")}
        for name, (gh, api, says) in cases.items():
            with self.subTest(name), AndroidProject() as root:
                finished_run(root)
                _, remote = self.on_company_host(root, gh, api)
                result = deliver(root, subject="D-1: Show the empty state")
                pushed = subprocess.run(["git", "-C", remote, "rev-parse", "user/D-1-change"], text=True,
                                        capture_output=True).stdout.strip()
                self.assertEqual((result["pr"]["status"], pushed), ("manual", result["sha"]))
                self.assertIn(says, result["pr"]["missing"])
                self.assertEqual(read_json(run_dir(root) / "delivery.json")["pr"], result["pr"])
                self.assertEqual(bool(result["pr"].get("compare_url")), name != "not GitHub")

    def test_the_pr_opens_from_the_pushed_commit_once_the_login_is_there(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            self.on_company_host(root, "exit 1")
            first = deliver(root, subject="D-1: Show the empty state")
            calls, _ = self.on_company_host_again(root)
            second = deliver(root)
            said = calls.read_text(encoding="utf-8")
        self.assertEqual((first["sha"], second["pr"]["status"]), (second["sha"], "created"))
        self.assertFalse(second["committed"])
        self.assertIn("D-1: Show the empty state", said)

    def test_an_open_pr_keeps_its_record_when_the_login_ends(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            calls, _ = self.on_company_host(root, self.LOGGED_IN)
            url = deliver(root)["pr"]["url"]
            (calls.parent / "gh").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            from android_workflow import hosts

            hosts._SEEN.clear()
            with self.assertRaisesRegex(ValueError, f"pushed to {url}.*gh auth login --hostname"):
                deliver(root)
            self.assertEqual(read_json(run_dir(root) / "delivery.json")["pr"]["url"], url)

    def on_company_host_again(self, root: Path):
        git(root, "remote", "set-url", "origin", git(root, "remote", "get-url", "--push", "origin"))
        git(root, "config", "--unset-all", "remote.origin.pushurl")
        return self.on_company_host(root, self.LOGGED_IN)

    def test_the_plans_out_of_scope_becomes_one_follow_up_line(self) -> None:
        plan = "# Steps\n\n- a\n\n## Out of scope\n- Search on the Archive screen.\n- Restoring a note (NOTES-23).\n\n# Verification\n"
        lines = pull_request_disclosures({}, {}, BODY, plan)
        self.assertEqual(lines, ["Follow-up / out of scope: Search on the Archive screen; Restoring a note (NOTES-23)."])
        self.assertEqual(pull_request_disclosures({}, {}, BODY + "Follow-up / out of scope: search", plan), [])
        wrapped = "# Out of scope\n\n- Adding an archive action (the ticket asks\n  for ordering only).\n- Search; the list order stays.\n\nA note.\n"
        self.assertEqual(pull_request_disclosures({}, {}, BODY, wrapped), [
            "Follow-up / out of scope: Adding an archive action (the ticket asks for ordering only); Search; the list order stays."])
        stub = "# Out of scope\n\n- Files and modules outside `change-set-map.json`.\n"
        self.assertEqual(pull_request_disclosures({}, {}, BODY, stub), [])

    def test_disclosures_cover_waived_lint_and_skipped_device(self) -> None:
        gate = {"waivers": [{"count": 4, "file_count": 2}, {"count": 3, "file_count": 1}]}
        state = {"stages": {"T7": {"status": "skipped", "reason": "no emulator"}}}
        lines = pull_request_disclosures(gate, state, BODY)
        self.assertEqual(len(lines), 2)
        self.assertIn("7 finding(s) in 3 file(s)", lines[0])
        self.assertIn("no emulator", lines[1])
        self.assertEqual(pull_request_disclosures(gate, state, BODY + "Lint: pre-existing, untouched. Device: none."), [])

    def test_draft_lists_what_is_not_ready(self) -> None:
        state = {"draft": {"reason": "review still blocking", "issues": ["review.json is not approved"]}}
        lines = pull_request_disclosures({}, state, BODY)
        self.assertIn("**Not ready for review:** review still blocking.", lines)
        self.assertIn("- review.json is not approved", lines)
        self.assertEqual(pull_request_disclosures({}, {"draft": None}, BODY), [])

    def test_draft_run_opens_a_draft_pull_request(self) -> None:
        from unittest import mock

        from android_workflow.delivery import open_pull_request

        with AndroidProject() as root:
            bin_dir = root / "fakebin"
            bin_dir.mkdir()
            calls = root / "gh-calls.txt"
            gh = bin_dir / "gh"
            gh.write_text(
                "#!/bin/sh\n"
                f"echo \"$@\" >> {calls}\n"
                "[ \"$2\" = view ] && exit 1\n"
                "echo https://github.com/o/r/pull/7\n",
                encoding="utf-8",
            )
            gh.chmod(0o755)
            body = root / "body.md"
            body.write_text(BODY, encoding="utf-8")
            with mock.patch.dict("os.environ", {"PATH": f"{bin_dir}:/usr/bin:/bin"}):
                draft = open_pull_request(root, "github", "git@github.com:o/r.git", "b", "main", "S", body, 30, draft=True)
                ready = open_pull_request(root, "github", "git@github.com:o/r.git", "b", "main", "S", body, 30)
            created = [line for line in calls.read_text(encoding="utf-8").splitlines() if line.startswith("pr create")]
        self.assertEqual((draft["status"], draft["draft"]), ("created", True))
        self.assertFalse(ready["draft"])
        self.assertTrue(created[0].endswith("--draft"))
        self.assertFalse(created[1].endswith("--draft"))

    def test_a_merged_pr_is_never_reopened_by_the_next_round(self) -> None:
        from unittest import mock

        from android_workflow import delivery, watch

        with AndroidProject() as root:
            bin_dir = root / "fakebin"
            bin_dir.mkdir()
            gh = bin_dir / "gh"
            gh.write_text("#!/bin/sh\necho '{\"state\": \"MERGED\", \"url\": \"https://github.com/o/r/pull/7\"}'\n",
                          encoding="utf-8")
            gh.chmod(0o755)
            agent_dir = root / "run"
            agent_dir.mkdir()
            patches = (mock.patch.dict("os.environ", {"PATH": f"{bin_dir}:/usr/bin:/bin"}),
                       mock.patch.object(delivery, "remote_host", return_value=("github", "git@github.com:o/r.git")),
                       mock.patch.object(watch, "github_env", return_value={}))
            with patches[0], patches[1], patches[2]:
                self.assertIsNone(delivery.ended_pull_request(root, agent_dir, "b"))  # no PR opened by this run
                (agent_dir / "delivery.json").write_text('{"url": "https://github.com/o/r/pull/7"}', encoding="utf-8")
                ended = delivery.ended_pull_request(root, agent_dir, "b")
        self.assertEqual(ended, {"state": "MERGED", "url": "https://github.com/o/r/pull/7"})

    def test_redelivering_a_ready_run_marks_the_draft_pr_ready(self) -> None:
        from unittest import mock

        from android_workflow.delivery import open_pull_request

        with AndroidProject() as root:
            bin_dir = root / "fakebin"
            bin_dir.mkdir()
            calls = root / "gh-calls.txt"
            gh = bin_dir / "gh"
            gh.write_text(
                "#!/bin/sh\n"
                f"echo \"$@\" >> {calls}\n"
                "[ \"$2\" = view ] && echo '{\"state\": \"OPEN\", \"isDraft\": true, \"url\": \"https://github.com/o/r/pull/7\", \"body\": \"\"}' && exit 0\n"
                "exit 0\n",
                encoding="utf-8",
            )
            gh.chmod(0o755)
            body = root / "body.md"
            body.write_text(BODY, encoding="utf-8")
            with mock.patch.dict("os.environ", {"PATH": f"{bin_dir}:/usr/bin:/bin"}):
                still_draft = open_pull_request(root, "github", "git@github.com:o/r.git", "b", "main", "S", body, 30,
                                                draft=True)
                first = calls.read_text(encoding="utf-8").splitlines()
                ready = open_pull_request(root, "github", "git@github.com:o/r.git", "b", "main", "S", body, 30,
                                          keep_body=True)
            second = calls.read_text(encoding="utf-8").splitlines()[len(first):]
        self.assertFalse(any(line.startswith("pr ready") for line in first))  # issues remain: stays a draft
        self.assertTrue(still_draft["draft"])
        self.assertIn("pr ready b", second)
        self.assertEqual((ready["status"], ready["url"], ready["ready"]), ("updated", "https://github.com/o/r/pull/7", True))

    def test_redelivering_keeps_what_the_developer_edited_on_the_pr(self) -> None:
        from unittest import mock

        from android_workflow.delivery import open_pull_request

        posted = "## Summary\nOld summary.\n\n## Testing\n- unit tests\n"
        live = "## Summary\nSummary the developer rewrote on GitHub.\n\n![shot](x.png)\n\n## Testing\n- unit tests\n"
        new = "## Summary\nOld summary.\n\n## Testing\n- unit tests\n- device: PASS\n"
        with AndroidProject() as root:
            bin_dir = root / "fakebin"
            bin_dir.mkdir()
            calls = root / "gh-calls.txt"
            (root / "live.json").write_text(json.dumps({"state": "OPEN", "isDraft": False, "url": "https://github.com/o/r/pull/7",
                                                         "body": live}), encoding="utf-8")
            gh = bin_dir / "gh"
            gh.write_text(
                "#!/bin/sh\n"
                f"echo \"$@\" >> {calls}\n"
                f"[ \"$2\" = view ] && cat {root / 'live.json'} && exit 0\n"
                f"[ \"$2\" = edit ] && cp \"$5\" {root / 'sent.md'}\n"
                "exit 0\n",
                encoding="utf-8",
            )
            gh.chmod(0o755)
            rundir = root / "run"
            rundir.mkdir()
            body = rundir / "pr-description.md"
            body.write_text(new, encoding="utf-8")
            (rundir / "pr-body-posted.md").write_text(posted, encoding="utf-8")
            with mock.patch.dict("os.environ", {"PATH": f"{bin_dir}:/usr/bin:/bin"}):
                result = open_pull_request(root, "github", "git@github.com:o/r.git", "b", "main", "S", body, 30)
            sent = (root / "sent.md").read_text(encoding="utf-8")
            local = body.read_text(encoding="utf-8")
            recorded = (rundir / "pr-body-posted.md").read_text(encoding="utf-8")
        self.assertIn("Summary the developer rewrote on GitHub.", sent)  # their edit is never reverted
        self.assertNotIn("Old summary.", sent)
        self.assertIn("- device: PASS", sent)  # the workflow's own change still lands
        self.assertIn("![shot](x.png)", sent)
        self.assertNotIn("kept_from_pr", result)  # Summary: the workflow did not change it, nothing to resolve
        self.assertEqual(result["applied"], ["## Testing"])
        self.assertEqual((local, recorded), (sent, sent))  # the local copy mirrors the PR from now on

    def test_waived_lint_is_disclosed_in_the_body_that_ships(self) -> None:
        with AndroidProject() as root:
            finished_run(root)
            report = read_json(run_dir(root) / "gate-report.json")
            report["waivers"] = [{"command": "x", "count": 5, "file_count": 2}]
            (run_dir(root) / "gate-report.json").write_text(json.dumps(report), encoding="utf-8")
            result = deliver(root, no_push=True)
            text = (run_dir(root) / "pr-description.md").read_text(encoding="utf-8")
        self.assertEqual(len(result["disclosures_added"]), 1)
        self.assertIn("5 finding(s) in 2 file(s)", text)

    def test_stage_plan_excludes_generated_and_secret_files(self) -> None:
        with AndroidProject() as root:
            fake_gradle_project(root, {})
            (root / "app/build/outputs").mkdir(parents=True)
            (root / "app/build/outputs/app.apk").write_text("x", encoding="utf-8")
            (root / "release.jks").write_text("x", encoding="utf-8")
            (root / "core/domain/lint-baseline.xml").write_text("<issues/>", encoding="utf-8")
            (root / "app/src/main/java/com/example/Added.kt").write_text("class Added\n", encoding="utf-8")
            include, left_out = stage_plan(root)
        self.assertEqual(include, ["app/src/main/java/com/example/Added.kt"])
        self.assertEqual(left_out, [])


    def test_a_docs_and_config_change_ships_tracked_ai_files_but_not_run_state(self) -> None:
        from android_workflow.cli import implementation_errors

        with AndroidProject() as root:
            (root / ".ai/skills/demo").mkdir(parents=True)
            (root / ".ai/skills/demo/SKILL.md").write_text("old\n", encoding="utf-8")
            (root / "tool.json").write_text("{}\n", encoding="utf-8")
            git(root, "init", "-q")
            git(root, "add", "-A")
            git(root, "commit", "-qm", "docs")
            run(root, {"id": "D-2", "title": "Drop a tool", "type": "chore", "surfaces": ["domain"]})
            (root / ".ai/skills/demo/SKILL.md").write_text("new\n", encoding="utf-8")
            git(root, "rm", "-q", "tool.json")
            (run_dir(root) / "implementation-notes.md").write_text("# Decisions\n\nDropped the tool.\n", encoding="utf-8")
            include, _ = stage_plan(root)
            errors = implementation_errors(root)
        self.assertEqual(include, [".ai/skills/demo/SKILL.md", "tool.json"])
        self.assertEqual(errors, [])

    def test_stages_a_tracked_file_under_a_locally_excluded_folder(self) -> None:
        with AndroidProject() as root:
            git(root, "init", "-q")
            (root / ".agent/skills").mkdir(parents=True)
            (root / ".agent/skills/SKILL.md").write_text("old\n", encoding="utf-8")
            git(root, "add", "-A")
            git(root, "commit", "-qm", "base")
            (root / ".git/info/exclude").write_text(".agent/\n", encoding="utf-8")
            (root / ".agent/skills/SKILL.md").write_text("new\n", encoding="utf-8")
            (root / "app/src/main/java/com/example/Added.kt").write_text("class Added\n", encoding="utf-8")
            from android_workflow.delivery import git as delivery_git
            include, _ = stage_plan(root)
            for mode, group in (("-u", [".agent/skills/SKILL.md"]), ("-A", ["app/src/main/java/com/example/Added.kt"])):
                self.assertEqual(delivery_git(root, "add", mode, "--", *group).returncode, 0)
        self.assertIn(".agent/skills/SKILL.md", include)

    def test_no_diff_outside_run_state_is_still_incomplete(self) -> None:
        from android_workflow.cli import implementation_errors

        with AndroidProject() as root:
            git(root, "init", "-q")
            git(root, "add", "-A")
            git(root, "commit", "-qm", "base")
            run(root, {"id": "D-3", "title": "Nothing", "type": "chore", "surfaces": ["domain"]})
            (run_dir(root) / "implementation-notes.md").write_text("# Decisions\n\nNone.\n", encoding="utf-8")
            errors = implementation_errors(root)
        self.assertEqual(errors, ["no diff outside workflow artifact dirs"])


class PrebuildTests(unittest.TestCase):
    def prepared(self, root: Path, command: str, surfaces: str = "ui") -> None:
        fake_gradle_project(root, {})
        (root / ".ai/android-workflow.json").write_text(
            json.dumps({"commands": {"build": command}}), encoding="utf-8")
        run(root, {"id": "P-1", "title": "Change the button", "type": "chore", "surfaces": [surfaces]})

    def test_builds_the_base_in_the_background_and_records_the_apk(self) -> None:
        with AndroidProject() as root:
            script = root / "build.sh"
            script.write_text(
                "#!/bin/sh\nsleep 1\nmkdir -p app/build/outputs/apk/debug\n"
                "echo apk > app/build/outputs/apk/debug/app-debug.apk\n", encoding="utf-8")
            script.chmod(0o755)
            self.prepared(root, str(script))
            started = start_prebuild(root)
            self.assertEqual(started["status"], "running")
            finished = wait_prebuild(root, timeout=60, poll=0.2)
        self.assertEqual(finished["status"], "passed")
        self.assertTrue(finished["apks"][0]["path"].endswith("app-debug.apk"))

    def test_the_base_builds_in_its_own_checkout_so_edits_never_reach_it(self) -> None:
        with AndroidProject() as root:
            script = root / "build.sh"
            script.write_text(
                "#!/bin/sh\nsleep 1\nmkdir -p app/build/outputs/apk/debug\n"
                "cp app/src/main/java/com/example/ProfileScreen.kt app/build/outputs/apk/debug/app-debug.apk\n",
                encoding="utf-8")
            script.chmod(0o755)
            self.prepared(root, str(script))
            original = (root / "app/src/main/java/com/example/ProfileScreen.kt").read_text(encoding="utf-8")
            start_prebuild(root)
            (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text("class Edited\n", encoding="utf-8")
            finished = wait_prebuild(root, timeout=60, poll=0.2)
            apk = Path(finished["apks"][0]["path"]).read_text(encoding="utf-8")
            built_in = finished["checkout"]
        self.assertEqual(finished["status"], "passed")
        self.assertEqual(apk, original)  # the base, not the edit
        self.assertFalse(built_in.startswith(str(root)))

    def test_a_second_run_on_the_same_base_gets_the_cached_apk_at_once(self) -> None:
        with AndroidProject() as root:
            script = root / "build.sh"
            script.write_text("#!/bin/sh\nmkdir -p app/build/outputs/apk/debug\necho apk > app/build/outputs/apk/debug/app-debug.apk\n",
                              encoding="utf-8")
            script.chmod(0o755)
            self.prepared(root, str(script))
            start_prebuild(root)
            first = wait_prebuild(root, timeout=60, poll=0.2)
            (run_dir(root) / "prebuild.json").unlink()  # a new run, same base commit
            again = start_prebuild(root)
        self.assertEqual(first["status"], "passed")
        self.assertEqual((again["status"], again["cached"]), ("passed", True))
        self.assertEqual(again["apks"][0]["sha256"], first["apks"][0]["sha256"])

    def test_a_failing_build_is_reported(self) -> None:
        with AndroidProject() as root:
            self.prepared(root, "/usr/bin/false")
            start_prebuild(root)
            finished = wait_prebuild(root, timeout=60, poll=0.2)
        self.assertEqual(finished["status"], "failed")

    def test_skipped_when_the_route_has_no_device_stage(self) -> None:
        with AndroidProject() as root:
            fake_gradle_project(root, {})
            run(root, {"id": "P-2", "title": "Rename a function", "type": "chore"})
            result = start_prebuild(root)
        self.assertEqual(result["status"], "skipped")

    def test_starts_even_after_the_source_has_changed(self) -> None:
        with AndroidProject() as root:
            self.prepared(root, "/usr/bin/true")
            implement(root)
            result = start_prebuild(root)
            if result.get("status") == "running":
                wait_prebuild(root, timeout=60, poll=0.2)
        self.assertNotEqual(result["status"], "skipped")

    def test_dead_worker_is_not_left_running(self) -> None:
        with AndroidProject() as root:
            self.prepared(root, "/usr/bin/true")
            from android_workflow.prebuild import write_record

            write_record(root, {"status": "running", "pid": 999999, "log": "x"})
            status = current_status(root)
        self.assertEqual(status["status"], "failed")

    def test_cli_status_reports_not_started(self) -> None:
        with AndroidProject() as root:
            fake_gradle_project(root, {})
            run(root, {"id": "P-3", "title": "Change the button", "type": "chore"})
            self.assertEqual(main(["prebuild", "--target", str(root), "--status"]), 0)
            time.sleep(0)

class TicketLinkTests(unittest.TestCase):
    URL = "https://linear.app/acme/issue/ABC-12"

    def test_bare_and_bracketed_keys_become_links(self) -> None:
        from android_workflow.delivery import link_ticket

        body = "<!-- e.g. [ABC-12] -->\nAddresses [ABC-12]\nSee ABC-12, not ABC-123 or branch ABC-12-fix."
        linked, count = link_ticket(body, "ABC-12", self.URL)
        self.assertEqual(count, 2)
        self.assertIn("<!-- e.g. [ABC-12] -->", linked)
        self.assertIn(f"Addresses [ABC-12]({self.URL})", linked)
        self.assertIn(f"See [ABC-12]({self.URL}), not ABC-123 or branch ABC-12-fix.", linked)
        self.assertEqual(link_ticket(linked, "ABC-12", self.URL), (linked, 0))  # a second deliver changes nothing

    def test_no_url_leaves_the_key(self) -> None:
        from android_workflow.delivery import link_ticket

        self.assertEqual(link_ticket("Addresses ABC-12", "ABC-12", None), ("Addresses ABC-12", 0))

    def test_the_tracker_of_the_key_picks_the_template(self) -> None:
        from android_workflow.review import ticket_url

        config = {"linear_prefixes": ["ABC"], "links": {"linear": "https://linear.app/acme/issue/{key}",
                                                      "jira": "https://acme.atlassian.net/browse/{key}"}}
        self.assertEqual(ticket_url("ABC-12", config), self.URL)
        self.assertEqual(ticket_url("XYZ-9", config), "https://acme.atlassian.net/browse/XYZ-9")
        self.assertIsNone(ticket_url("XYZ-9", {"linear_prefixes": ["ABC"], "links": {}}))



if __name__ == "__main__":
    unittest.main()

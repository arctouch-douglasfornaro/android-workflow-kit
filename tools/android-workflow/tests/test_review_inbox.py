"""Android Review inbox: which PRs start a review session, which wait, which are only reported."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import review_inbox as inbox
from android_workflow.paths import cache_dir


def pr(number: int, **fields: object) -> dict:
    value = {"number": number, "title": f"PR {number}", "url": f"https://github.com/o/r/pull/{number}",
             "isDraft": False, "isCrossRepository": False, "authorAssociation": "MEMBER",
             "headRefOid": "a" * 40, "author": {"__typename": "User", "login": "dev"}, "reasons": ["review_requested"]}
    value.update(fields)
    return value


class InboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name) / "app"
        self.target.mkdir()
        self.config = inbox.inbox_config(self.target)
        self.alive: set[int] = set()
        self.watching: set[int] = set()
        self.polling: set[int] = set()
        patches = [mock.patch.object(inbox, "session_alive", side_effect=lambda _t, n: n in self.alive),
                   mock.patch.object(inbox, "_session_polling", side_effect=lambda _t, n: n in self.polling),
                   mock.patch.object(inbox, "session_watching", side_effect=lambda _t, n: n in self.watching)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def scan(self, *prs: dict) -> dict:
        return inbox.scan(self.target, {p["number"]: p for p in prs}, self.config)

    def launched(self, number: int) -> None:
        path = cache_dir(self.target) / inbox.STATE_FILE
        state = json.loads(path.read_text())
        state["prs"][str(number)]["launched_at"] = 1
        state["prs"][str(number)].pop("relaunch", None)
        path.write_text(json.dumps(state))

    def test_a_new_request_is_launched_once(self) -> None:
        first = self.scan(pr(1))
        self.assertEqual([item["pr"] for item in first["launch"]], [1])
        self.launched(1)
        self.assertEqual(self.scan(pr(1))["launch"], [])

    def test_a_rerequest_after_our_review_launches_again_unless_a_session_still_runs(self) -> None:
        self.scan(pr(1))
        self.launched(1)
        self.scan()  # our review removed the request
        again = self.scan(pr(1))
        self.assertEqual([(i["pr"], i["why"]) for i in again["launch"]], [(1, "rerequested")])
        self.alive.add(1)
        self.scan()
        self.assertEqual(self.scan(pr(1))["launch"], [])  # the live session's own watch handles it

    def test_a_rerequest_not_launched_yet_is_retried(self) -> None:
        self.scan(pr(1))
        self.launched(1)
        self.scan()
        self.assertEqual(len(self.scan(pr(1))["launch"]), 1)
        self.assertEqual(len(self.scan(pr(1))["launch"]), 1)  # launch never ran: still due

    def reviewed(self, number: int, state: str, commit: str, at: str = "2026-12-01T10:00:00Z",
                 requested_at: str | None = None, head: str = "a" * 40) -> dict:
        return pr(number, headRefOid=head, requested_at=requested_at,
                  our_review={"state": state, "commit": commit, "at": at})

    def test_new_commits_after_our_review_launch_a_round_even_if_the_pr_never_left_the_list(self) -> None:
        # Assigned (or listener off while our review went out): the PR never left the list.
        self.scan(pr(1))
        self.launched(1)
        self.assertEqual(self.scan(self.reviewed(1, "CHANGES_REQUESTED", "a" * 40))["launch"], [])
        found = self.scan(self.reviewed(1, "CHANGES_REQUESTED", "a" * 40, head="b" * 40))
        self.assertEqual([(i["pr"], i["why"]) for i in found["launch"]], [(1, "new_commits")])
        self.assertEqual(len(self.scan(self.reviewed(1, "COMMENTED", "a" * 40, head="b" * 40))["launch"]), 1)  # retried
        with mock.patch.object(inbox, "open_command", return_value=["true"]):
            inbox.launch(self.target, "1")
        self.assertEqual(self.scan(self.reviewed(1, "COMMENTED", "a" * 40, head="b" * 40))["launch"], [])  # once a round
        self.alive.add(1)
        self.polling.add(1)
        self.assertEqual(self.scan(self.reviewed(1, "COMMENTED", "a" * 40, head="c" * 40))["launch"], [])  # its own watch
        self.polling.discard(1)  # the session stopped polling: the new round replaces it
        found = self.scan(self.reviewed(1, "COMMENTED", "a" * 40, head="c" * 40))
        self.assertEqual([(i["pr"], i["why"], i.get("replace")) for i in found["launch"]], [(1, "new_commits", True)])
        stale = mock.patch.object(inbox, "session_alive", return_value=True)
        with stale, mock.patch.object(inbox, "session_pid", return_value=4242), \
                mock.patch("android_workflow.follow.developer_wrote", return_value=False), \
                mock.patch.object(inbox, "stop_session") as stop, mock.patch.object(inbox.time, "sleep"), \
                mock.patch.object(inbox, "open_command", return_value=["true"]):
            self.assertEqual(inbox.launch(self.target, "1")["status"], "launched")
        stop.assert_called_once_with(4242, 0)

    def test_a_rerequest_on_the_same_head_launches_a_round(self) -> None:
        self.scan(pr(1))
        self.launched(1)
        found = self.scan(self.reviewed(1, "COMMENTED", "a" * 40, requested_at="2026-12-02T09:00:00Z"))
        self.assertEqual([(i["pr"], i["why"]) for i in found["launch"]], [(1, "rerequested")])
        older = self.reviewed(2, "COMMENTED", "a" * 40, requested_at="2026-11-30T09:00:00Z")
        self.scan(pr(2))
        self.launched(2)
        self.assertEqual(self.scan(older)["launch"], [])  # the request our review already answered

    def test_a_pr_we_approved_is_reported_once_and_not_reviewed_again(self) -> None:
        self.scan(pr(1))
        self.launched(1)
        approved = self.reviewed(1, "APPROVED", "a" * 40, head="b" * 40, requested_at="2026-12-02T09:00:00Z")
        found = self.scan(approved)
        self.assertEqual((found["launch"], [i["pr"] for i in found["skipped"]]), ([], [1]))
        self.assertIn("already approved", found["skipped"][0]["why"])
        self.assertEqual(self.scan(approved)["skipped"], [])
        self.assertEqual([i["pr"] for i in self.scan(self.reviewed(1, "DISMISSED", "a" * 40, head="b" * 40))["launch"]],
                         [1])  # a dismissed approval is no approval

    def test_the_search_node_gives_our_latest_review_and_request(self) -> None:
        node = {"reviews": {"nodes": [
                    {"state": "APPROVED", "submittedAt": "2026-12-01T00:00:00Z", "author": {"login": "other"},
                     "commit": {"oid": "x"}},
                    {"state": "CHANGES_REQUESTED", "submittedAt": "2026-12-02T00:00:00Z", "author": {"login": "me"},
                     "commit": {"oid": "y"}},
                    {"state": "COMMENTED", "body": "", "submittedAt": "2026-12-02T05:00:00Z",
                     "author": {"login": "me"}, "commit": {"oid": "z"}}]},
                "timelineItems": {"nodes": [
                    {"createdAt": "2026-12-03T00:00:00Z", "requestedReviewer": {"__typename": "User", "login": "me"}},
                    {"createdAt": "2026-12-04T00:00:00Z", "requestedReviewer": {"__typename": "Team"}}]}}
        self.assertEqual(inbox.since_our_review(node, "me"),
                         {"our_review": {"state": "CHANGES_REQUESTED", "commit": "y", "at": "2026-12-02T00:00:00Z"},
                          "requested_at": "2026-12-03T00:00:00Z"})
        self.assertEqual(inbox.since_our_review({}, "me"), {"our_review": None, "requested_at": None})
        approved_then_comment = {"reviews": {"nodes": [
            {"state": "APPROVED", "body": "", "submittedAt": "2026-12-01T00:00:00Z", "author": {"login": "me"},
             "commit": {"oid": "x"}},
            {"state": "COMMENTED", "body": "one more nit", "submittedAt": "2026-12-02T00:00:00Z",
             "author": {"login": "me"}, "commit": {"oid": "y"}}]}}
        self.assertEqual(inbox.since_our_review(approved_then_comment, "me")["our_review"],
                         {"state": "APPROVED", "commit": "y", "at": "2026-12-02T00:00:00Z"})

    def test_untrusted_or_draft_prs_are_reported_once_and_never_launched(self) -> None:
        found = self.scan(pr(1, isCrossRepository=True), pr(2, authorAssociation="NONE"), pr(3, isDraft=True),
                          pr(4, author={"__typename": "Bot", "login": "dependabot"}))
        self.assertEqual(found["launch"], [])
        self.assertEqual([item["pr"] for item in found["skipped"]], [1, 2, 3, 4])
        self.assertIn("fork", found["skipped"][0]["why"])
        self.assertEqual(self.scan(pr(1, isCrossRepository=True))["skipped"], [])
        self.assertEqual([i["pr"] for i in self.scan(pr(3, isDraft=False))["launch"]], [3])  # ready for review

    def test_max_parallel_queues_while_sessions_review_but_not_while_they_only_watch(self) -> None:
        self.config["max_parallel"] = 2
        self.alive |= {1, 2}
        self.scan(pr(1), pr(2))
        found = self.scan(pr(1), pr(2), pr(3))
        self.assertEqual((found["launch"], [q["pr"] for q in found["queued"]]), ([], [3]))
        self.watching.add(1)
        self.assertEqual([i["pr"] for i in self.scan(pr(1), pr(2), pr(3))["launch"]], [3])

    def test_queries_follow_the_config(self) -> None:
        self.assertEqual([r for r, _ in inbox.queries("o/r", self.config)], ["review_requested", "assigned", "reviewed"])
        team = {**self.config, "team_requests": True, "assigned": False}
        self.assertEqual([r for r, _ in inbox.queries("o/r", team)],
                         ["review_requested", "team_review_requested", "reviewed"])
        self.assertTrue(all("repo:o/r" in q and "-author:@me" in q for _, q in inbox.queries("o/r", team)))

    def test_the_review_listener_reports_the_board_opt_out(self) -> None:
        config = self.target / ".ai" / "android-workflow.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"review": {"inbox": {"board_tasks": False}}}))
        with (mock.patch("android_workflow.watch._remote", return_value=("github.com", "o/r")),
              mock.patch("android_workflow.watch.github_env", return_value={}),
              mock.patch.object(inbox, "search", return_value={1: pr(1)})):
            result = inbox.inbox(self.target)
        self.assertEqual(result["status"], "new")
        self.assertIs(result["board_tasks"], False)


class LaunchTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name) / "my app"
        self.target.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_project_board_opt_out_applies_to_reviews_and_worktree_watchers(self) -> None:
        main = self.target
        worktree = main.parent / "worktree"
        for checkout in (main, worktree):
            config_dir = checkout / ".ai"
            config_dir.mkdir(parents=True)
            (config_dir / "android-workflow.json").write_text(json.dumps({
                "review": {"inbox": {"board_tasks": checkout == worktree, "command": "true {script}"}},
            }))
        with mock.patch.object(inbox, "script_home", return_value=main):
            review = inbox.launch(main, "42", dry_run=True, agent="codex")
            watch = inbox.open_watch(worktree, 42, "ABC-1", dry_run=True, agent="claude")
        review_script = Path(review["script"]).read_text()
        watch_script = Path(watch["script"]).read_text()
        self.assertIn("exec codex 'review: Use the android-review skill: /android-review 42", review_script)
        self.assertIn("exec claude -n watch '/android-workflow ABC-1 --watch --pr 42", watch_script)
        for script in (review_script, watch_script):
            self.assertIn("Do not create or update Terminal One board tasks", script)

    def test_the_script_records_its_pid_and_execs_the_review(self) -> None:
        script = inbox.write_script(self.target, 42, inbox.inbox_config(self.target, "claude"))
        text = script.read_text()
        self.assertIn(f"cd {shlex.quote(str(self.target))}", text)
        self.assertIn("PR-42.pid", text)
        self.assertIn("exec claude -n 'review PR-42' '/android-review 42 --target", text)
        self.assertIn("export PATH=", text)
        self.assertLess(text.index("export PATH="), text.index("exec claude"))

    def test_a_running_session_is_not_launched_twice_and_the_pid_is_checked(self) -> None:
        path = inbox.pid_file(self.target, 42)
        path.parent.mkdir(parents=True)
        path.write_text(str(os.getpid()))
        self.assertTrue(inbox.session_alive(self.target, 42))
        self.assertEqual(inbox.launch(self.target, "42")["status"], "running")
        dead = subprocess.Popen(["true"])
        dead.wait()
        path.write_text(str(dead.pid))
        self.assertFalse(inbox.session_alive(self.target, 42))

    def test_launch_opens_the_configured_terminal_and_marks_the_pr(self) -> None:
        (self.target / ".ai").mkdir()
        (self.target / ".ai" / "android-workflow.json").write_text(
            json.dumps({"review": {"inbox": {"terminal": "command", "command": "echo {script}"}}}))
        self.assertEqual(inbox.launch(self.target, "#7", dry_run=True)["command"][-1].split()[0], "echo")
        result = inbox.launch(self.target, "https://github.com/o/r/pull/7")
        self.assertEqual(result["status"], "launched")
        state = json.loads((cache_dir(self.target) / inbox.STATE_FILE).read_text())
        self.assertEqual(state["prs"]["7"]["launches"], 1)

    def test_terminal_kinds(self) -> None:
        script = Path("/tmp/x y.sh")
        with mock.patch.object(inbox.sys, "platform", "darwin"), mock.patch.dict(os.environ, {"TERM_PROGRAM": "iTerm.app"}):
            self.assertIn("iTerm", " ".join(inbox.open_command(script, dict(inbox.DEFAULT_INBOX))))
        with mock.patch.object(inbox.sys, "platform", "darwin"), mock.patch.dict(os.environ, {"TERM_PROGRAM": "Other", "__CFBundleIdentifier": ""}):
            self.assertIn('"Terminal"', " ".join(inbox.open_command(script, dict(inbox.DEFAULT_INBOX))))
        with self.assertRaises(ValueError):
            inbox.open_command(script, {**inbox.DEFAULT_INBOX, "terminal": "command", "command": "open"})

    def test_auto_opens_the_tab_in_the_host_app_when_it_runs_shell_scripts(self) -> None:
        import plistlib

        script = Path("/tmp/x y.sh")
        app = self.target / "Host.app"
        (app / "Contents").mkdir(parents=True)
        info = app / "Contents" / "Info.plist"
        shown = subprocess.CompletedProcess([], 0, stdout=f'"LSBundlePath"="{app}"\n', stderr="")
        with mock.patch.object(inbox.sys, "platform", "darwin"), \
                mock.patch.dict(os.environ, {"TERM_PROGRAM": "Host", "__CFBundleIdentifier": "dev.example.host"}), \
                mock.patch.object(inbox.subprocess, "run", return_value=shown):
            info.write_bytes(plistlib.dumps({"CFBundleDocumentTypes": [{"CFBundleTypeRole": "Shell"}]}))
            self.assertEqual(inbox.open_command(script, dict(inbox.DEFAULT_INBOX)),
                             ["open", "-g", "-b", "dev.example.host", str(script)])
            info.write_bytes(plistlib.dumps({"CFBundleDocumentTypes": [{"CFBundleTypeRole": "Editor"}]}))
            self.assertIn('"Terminal"', " ".join(inbox.open_command(script, dict(inbox.DEFAULT_INBOX))))

    def test_the_host_app_is_found_in_the_multi_line_lsappinfo_of_newer_macos(self) -> None:
        """Newer macOS prints several `key=value` lines before `bundle path=`: the first `=` is not the path."""
        import plistlib

        app = self.target / "Host One.app"
        (app / "Contents").mkdir(parents=True)
        (app / "Contents" / "Info.plist").write_bytes(
            plistlib.dumps({"CFBundleDocumentTypes": [{"CFBundleTypeRole": "Shell"}]}))
        shown = subprocess.CompletedProcess([], 0, stderr="", stdout=(
            '[ NULL ]  ASN:0x0-0x53053: (in front) \n    bundleID=[ NULL ] \n'
            f'    bundle path="{app}"\n    executable path=[ NULL ] \n'))
        with mock.patch.object(inbox.sys, "platform", "darwin"), \
                mock.patch.dict(os.environ, {"TERM_PROGRAM": "Host", "__CFBundleIdentifier": "dev.example.host"}), \
                mock.patch.object(inbox.subprocess, "run", return_value=shown):
            self.assertEqual(inbox.host_app(), "dev.example.host")
            self.assertEqual(inbox.terminal_kind(dict(inbox.DEFAULT_INBOX)), "app")


if __name__ == "__main__":
    unittest.main()


class AgentAndFinishTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name) / "app"
        (self.target / ".ai").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.target)], check=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def configure(self, **inbox_config: object) -> None:
        (self.target / ".ai" / "android-workflow.json").write_text(json.dumps({"review": {"inbox": inbox_config}}))

    def test_codex_gets_its_own_command_and_a_prompt_naming_the_skill(self) -> None:
        self.configure(agent="codex")
        text = inbox.write_script(self.target, 42, inbox.inbox_config(self.target)).read_text()
        # Codex has no name flag: the prompt opens with the session's name, which Codex makes its title.
        self.assertIn("exec codex 'review PR-42: Use the android-review skill: /android-review 42 --target", text)
        self.assertNotIn("claude", next(line for line in text.splitlines() if line.startswith("exec ")))

    def test_an_explicit_agent_command_still_wins(self) -> None:
        self.configure(agent_command="my-agent {prompt}")
        text = inbox.write_script(self.target, 5, inbox.inbox_config(self.target, "claude")).read_text()
        self.assertIn("exec my-agent '/android-review 5 --target", text)

    def test_an_unknown_agent_is_refused(self) -> None:
        self.configure(agent="cursor")
        with self.assertRaises(ValueError):
            inbox.inbox_config(self.target)

    def test_a_pid_reused_by_a_newer_process_is_not_our_session(self) -> None:
        path = inbox.pid_file(self.target, 42)
        path.parent.mkdir(parents=True)
        path.write_text(str(os.getpid()))
        self.assertEqual(inbox.session_pid(self.target, 42), os.getpid())
        old = path.stat().st_mtime - 3600
        os.utime(path, (old, old))  # the file predates this process: the PID was reused
        self.assertIsNone(inbox.session_pid(self.target, 42))

    def test_finish_keeps_everything_while_the_pr_is_open(self) -> None:
        with mock.patch.object(inbox, "pr_state", return_value="OPEN"), \
                mock.patch("android_workflow.cleanup.cleanup") as cleanup, \
                mock.patch.object(inbox, "stop_session") as stop:
            result = inbox.finish(self.target, 42)
        self.assertEqual(result["status"], "open")
        cleanup.assert_not_called()
        stop.assert_not_called()

    def test_finish_after_our_approval_removes_the_open_prs_worktree(self) -> None:
        removed = {"removed": [{"path": "/wt/PR-42"}], "kept": [], "failed": []}
        with mock.patch.object(inbox, "pr_state") as state, \
                mock.patch("android_workflow.cleanup.cleanup", return_value=removed) as cleanup, \
                mock.patch.object(inbox, "stop_session"):
            result = inbox.finish(self.target, 42, approved=True)
        state.assert_not_called()  # the PR stays open: our approval is the reason
        self.assertEqual((result["status"], result["state"]), ("finished", "approved"))
        self.assertEqual(cleanup.call_args.kwargs["scope"], "all")

    def test_finish_removes_the_worktree_and_stops_only_the_launched_session(self) -> None:
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        path = inbox.pid_file(self.target, 42)
        path.parent.mkdir(parents=True)
        path.write_text(str(sleeper.pid))
        removed = {"removed": [{"path": "/wt/PR-42"}], "kept": [], "failed": []}
        with mock.patch.object(inbox, "pr_state", return_value="MERGED"), \
                mock.patch("android_workflow.cleanup.cleanup", return_value=removed) as cleanup, \
                mock.patch.object(inbox, "stop_session") as stop:
            result = inbox.finish(self.target, 42)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["removed"], ["/wt/PR-42"])
        cleanup.assert_called_once_with(self.target.resolve(), pr=42, force=True)
        stop.assert_called_once_with(sleeper.pid, 0)  # another tab: stopped at once
        self.assertEqual(result["session"], {"stopped": True, "pid": sleeper.pid, "itself": False, "launched": True, "in_seconds": 0})
        self.assertFalse(path.exists())

    def test_a_session_ending_itself_keeps_time_for_its_last_message(self) -> None:
        path = inbox.pid_file(self.target, 9)
        path.parent.mkdir(parents=True)
        path.write_text(str(os.getpid()))
        with mock.patch.object(inbox, "pr_state", return_value="CLOSED"), \
                mock.patch("android_workflow.cleanup.cleanup", return_value={"removed": [], "kept": [], "failed": []}), \
                mock.patch.object(inbox, "stop_session") as stop:
            result = inbox.finish(self.target, 9)
        stop.assert_called_once_with(os.getpid(), 30.0)
        self.assertTrue(result["session"]["itself"])
        self.assertIn("next", result)

    def test_a_session_elsewhere_is_never_stopped(self) -> None:
        with mock.patch.object(inbox, "pr_state", return_value="MERGED"), \
                mock.patch("android_workflow.cleanup.cleanup", return_value={"removed": [], "kept": [], "failed": []}), \
                mock.patch.object(inbox, "_cwd", return_value=Path("/somewhere/else")), \
                mock.patch.object(inbox, "stop_session") as stop:
            result = inbox.finish(self.target, 42)
        stop.assert_not_called()
        self.assertFalse(result["session"]["stopped"])

    def test_a_session_started_by_hand_in_the_pr_checkout_ends_itself(self) -> None:
        agent = os.getppid()
        with mock.patch.object(inbox, "pr_state", return_value="MERGED"), \
                mock.patch("android_workflow.cleanup.cleanup", return_value={"removed": [], "kept": [], "failed": []}), \
                mock.patch.object(inbox, "_chain", return_value=[os.getpid(), 4242, agent]), \
                mock.patch.object(inbox, "_comm", side_effect=lambda pid: "/bin/zsh" if pid == 4242 else "claude"), \
                mock.patch.object(inbox, "_cwd", return_value=self.target.resolve() / "app"), \
                mock.patch.object(inbox, "stop_session") as stop:
            result = inbox.finish(self.target, 42, "WATCH")
        stop.assert_called_once_with(agent, 30.0)
        self.assertEqual((result["session"]["itself"], result["session"]["launched"]), (True, False))
        self.assertIn("closes in 30 s", result["tell"])

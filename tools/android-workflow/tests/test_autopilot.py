"""Autopilot: the host every launched session runs, ticket slots, next-work answers and the brakes."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
os.environ.pop("ANDROID_WORKFLOW_HOST", None)

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import autopilot, review_inbox, work_inbox
from android_workflow.paths import cache_dir


class AppTest(unittest.TestCase):
    """A git checkout with an app config, and no agent detected unless a test says so."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.main = (Path(self.tmp.name) / "app").resolve()
        (self.main / ".ai").mkdir(parents=True)
        (self.main / "settings.gradle.kts").write_text("")
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.main)], check=True)
        subprocess.run(["git", "-C", str(self.main), "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q",
                        "--allow-empty", "-m", "init"], check=True)
        self.configure({})
        patches = [mock.patch.object(review_inbox, "detected_host", return_value=None),
                   mock.patch.dict(os.environ, {}, clear=False)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("ANDROID_WORKFLOW_HOST", None)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def configure(self, config: dict) -> None:
        base = {"review": {"inbox": {"terminal": "command", "command": "true {script}"}}}
        for key, value in config.items():
            base[key] = {**base.get(key, {}), **value} if isinstance(value, dict) else value
        (self.main / ".ai" / "android-workflow.json").write_text(json.dumps(base))

    def add_run(self, ticket: str, status: str = "running", pr: int | None = None, checkout: Path | None = None) -> None:
        folder = (checkout or self.main) / ".ai" / "workflow" / ticket
        folder.mkdir(parents=True)
        (folder / "run-state.json").write_text(json.dumps({"status": status, "updated_at": 1}))
        if pr:
            (folder / "pr-watch.json").write_text(json.dumps({"pr": {"number": pr}}))


class HostTest(AppTest):
    def test_the_agent_comes_from_the_explicit_choice_then_the_tab_then_the_config_then_the_session(self) -> None:
        self.assertEqual(review_inbox.resolve_agent(None, None), "claude")
        with mock.patch.object(review_inbox, "detected_host", return_value="codex"):
            self.assertEqual(review_inbox.resolve_agent(None, None), "codex")
            self.assertEqual(review_inbox.resolve_agent(None, "claude"), "claude")
            with mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_HOST": "claude"}):
                self.assertEqual(review_inbox.resolve_agent(None, "codex"), "claude")
                self.assertEqual(review_inbox.resolve_agent("codex", "claude"), "codex")

    def test_an_agent_command_for_the_other_agent_is_ignored_and_a_map_is_per_agent(self) -> None:
        self.configure({"review": {"inbox": {"agent_command": "claude -n 'android review' {prompt}"}}})
        self.assertIn("exec codex 'review PR-3: Use the android-review skill",
                      review_inbox.write_script(self.main, 3, review_inbox.inbox_config(self.main, "codex")).read_text())
        self.assertIn("exec claude -n 'android review' '/android-review 3",
                      review_inbox.write_script(self.main, 3, review_inbox.inbox_config(self.main, "claude")).read_text())
        self.configure({"review": {"inbox": {"agent_command": {"codex": "codex --profile x {prompt}"}}}})
        self.assertIn("exec codex --profile x 'review PR-3: Use",
                      review_inbox.write_script(self.main, 3, review_inbox.inbox_config(self.main, "codex")).read_text())

    def test_a_tab_names_its_host_and_drops_the_launching_sessions_markers(self) -> None:
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s", "CODEX_THREAD_ID": "t",
                                          "CODEX_HOME": "/h"}):
            text = review_inbox.write_script(self.main, 9, review_inbox.inbox_config(self.main, "codex")).read_text()
            env = review_inbox.child_env("codex")
        self.assertIn("export ANDROID_WORKFLOW_HOST=codex", text)
        unset = next(line for line in text.splitlines() if line.startswith("unset "))
        for name in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            self.assertIn(name, unset)
            self.assertNotIn(name, env)
        self.assertNotIn("CODEX_HOME", unset)
        self.assertEqual(env["CODEX_HOME"], "/h")
        self.assertEqual(env["ANDROID_WORKFLOW_HOST"], "codex")
        self.assertLess(text.index("export ANDROID_WORKFLOW_HOST"), text.index("exec codex"))

    def test_a_watch_in_a_new_worktree_can_record_its_pid(self) -> None:
        tree = Path(self.tmp.name) / "wt-new"
        subprocess.run(["git", "-C", str(self.main), "worktree", "add", "-q", "-b", "x/B-1", str(tree)], check=True)
        review_inbox.write_script(tree, 4, review_inbox.inbox_config(tree, "claude"), kind="WATCH")
        self.assertTrue(review_inbox.pid_file(tree, 4, "WATCH").parent.is_dir())

    def test_the_autopilot_host_is_the_session_running_start_unless_configured_or_passed(self) -> None:
        with self.assertRaises(ValueError):
            autopilot.resolve_host(self.main, None)
        with mock.patch.object(review_inbox, "detected_host", return_value="codex"):
            self.assertEqual(autopilot.resolve_host(self.main, None), "codex")
            self.assertEqual(autopilot.resolve_host(self.main, "claude"), "claude")
            self.configure({"autopilot": {"agent": "claude"}})
            self.assertEqual(autopilot.resolve_host(self.main, None), "claude")
        with self.assertRaises(ValueError):
            autopilot.resolve_host(self.main, "cursor")


class WorkInboxTest(AppTest):
    def test_keys_and_titles_are_checked(self) -> None:
        self.assertEqual(work_inbox.valid_key(" abc-12 "), "ABC-12")
        self.assertIsNone(work_inbox.valid_key("rm -rf /"))
        self.assertEqual(work_inbox.clean_title('Fix "the" `bug`\n now'), "Fix 'the' 'bug' now")
        with self.assertRaises(ValueError):
            work_inbox.launch(self.main, "$(boom)", "x")

    def test_each_agent_gets_its_own_prompt_for_the_ticket(self) -> None:
        claude = work_inbox.launch(self.main, "ABC-1", "Add filter", agent="claude", dry_run=True)
        codex = work_inbox.launch(self.main, "ABC-1", "Add filter", agent="codex", dry_run=True)
        self.assertEqual(claude["prompt"], '/android-workflow ABC-1 "Add filter" --worktree')
        self.assertEqual(codex["prompt"], 'Use the android-workflow skill: /android-workflow ABC-1 "Add filter" --worktree')
        text = Path(codex["script"]).read_text()
        self.assertIn(f"cd '{self.main}'" if " " in str(self.main) else f"cd {self.main}", text)
        self.assertIn("WORK-ABC-1.pid", text)
        self.assertIn("export ANDROID_WORKFLOW_HOST=codex", text)

    def test_a_ticket_tab_is_named_after_the_workflow_and_its_ticket(self) -> None:
        claude = work_inbox.launch(self.main, "ABC-1", "Add filter", agent="claude", dry_run=True)
        self.assertIn("exec claude -n 'workflow ABC-1' ", Path(claude["script"]).read_text())

    def test_a_ticket_with_a_run_a_branch_or_an_earlier_launch_is_refused(self) -> None:
        self.add_run("ABC-2")
        self.assertIn("already has a run", work_inbox.refusal(self.main, "ABC-2"))
        subprocess.run(["git", "-C", str(self.main), "branch", "dev/ABC-3-thing"], check=True)
        self.assertIn("branch", work_inbox.refusal(self.main, "ABC-3"))
        self.assertIsNone(work_inbox.refusal(self.main, "ABC-30"))
        result = work_inbox.launch(self.main, "ABC-4", "Thing", agent="claude")
        self.assertEqual(result["status"], "launched")
        self.assertIn("launched before", work_inbox.refusal(self.main, "ABC-4"))
        self.assertEqual(work_inbox.launch(self.main, "ABC-4", "Thing")["status"], "refused")

    def launched(self, **tickets: dict) -> None:
        entries = {key.replace("_", "-"): {"title": "First title", "launches": 1, "launched_at": 1000, **entry}
                   for key, entry in tickets.items()}
        work_inbox._write(work_inbox.state_path(self.main), {"tickets": entries})

    def test_a_ticket_whose_session_ended_with_no_pr_may_start_again(self) -> None:
        self.launched(A_1={}, A_10={}, A_2={}, A_3={}, A_4={}, A_5={"launches": 3}, A_6={"launched_at": time.time()},
                      A_7={})
        self.add_run("A-7", status="completed")
        prs = [{"number": 1, "state": "MERGED", "title": "A-10: done", "headRefName": "x/A-10-done"},
               {"number": 2, "state": "OPEN", "title": "Thing", "headRefName": "x/A-2-thing"},
               {"number": 3, "state": "CLOSED", "title": "A-3: no", "headRefName": "x/other"}]
        with mock.patch.object(work_inbox, "session_alive", side_effect=lambda _m, key: key == "A-4"):
            again, left = work_inbox.interrupted(self.main, prs)
        self.assertEqual(list(again), ["A-1"])
        self.assertEqual(sorted(left), ["A-3", "A-5", "A-6"])
        self.assertIn("#3 was closed", left["A-3"])
        self.assertIn("3 times", left["A-5"])

    def test_an_interrupted_run_waits_until_nobody_works_on_it(self) -> None:
        tree = Path(self.tmp.name) / "wt-a"
        subprocess.run(["git", "-C", str(self.main), "worktree", "add", "-q", "-b", "x/A-1-first", str(tree)], check=True)
        self.add_run("A-1", checkout=tree)
        self.launched(A_1={})
        self.assertIn("changed", work_inbox.interrupted(self.main, [])[1]["A-1"])
        state = tree / ".ai" / "workflow" / "A-1" / "run-state.json"
        os.utime(state, (1, 1))
        self.assertEqual(work_inbox.interrupted(self.main, [])[0]["A-1"]["run"], "running")
        with mock.patch("android_workflow.conductor.status", return_value={"status": "claimed"}):
            self.assertIn("another session", work_inbox.interrupted(self.main, [])[1]["A-1"])
        subprocess.run(["git", "-C", str(self.main), "checkout", "-q", "-b", "x/A-1-by-hand"], check=True)
        self.assertIn("main checkout", work_inbox.interrupted(self.main, [])[1]["A-1"])

    def test_starting_again_keeps_the_first_title_so_the_branch_is_the_same(self) -> None:
        self.launched(A_1={})
        self.assertEqual(work_inbox.launch(self.main, "A-1", "Renamed")["status"], "refused")
        result = work_inbox.launch(self.main, "A-1", "Renamed", agent="claude", again={"A-1": {}})
        self.assertEqual(result["status"], "launched")
        entry = work_inbox._read(work_inbox.state_path(self.main))["tickets"]["A-1"]
        self.assertEqual((entry["title"], entry["launches"]), ("First title", 2))

    def test_unread_prs_are_an_error_never_an_empty_list(self) -> None:
        failed = subprocess.CompletedProcess([], 1, "", "offline")
        with mock.patch("android_workflow.watch._gh", return_value=failed), self.assertRaises(ValueError):
            work_inbox.own_prs({}, self.main)

    def test_a_ticket_counts_while_its_session_lives_and_its_pr_is_not_open(self) -> None:
        now = time.time()
        state = {"tickets": {"A-1": {"launched_at": now}, "A-2": {"launched_at": 1}, "A-3": {"launched_at": now}}}
        work_inbox._write(work_inbox.state_path(self.main), state)
        self.add_run("A-2", pr=12)
        alive = {"A-1", "A-2"}
        with mock.patch.object(work_inbox, "session_alive", side_effect=lambda _m, key: key in alive):
            self.assertEqual([item["ticket"] for item in work_inbox.in_progress(self.main)], ["A-1"])

    def test_a_tab_that_never_started_its_run_frees_its_slot_after_the_grace(self) -> None:
        state = {"tickets": {"A-1": {"launched_at": 1000}, "A-2": {"launched_at": 1000}}}
        work_inbox._write(work_inbox.state_path(self.main), state)
        self.add_run("A-2")
        later = 1000 + work_inbox.STARTING_GRACE_SECONDS
        with mock.patch.object(work_inbox, "session_alive", return_value=True):
            self.assertEqual([i["ticket"] for i in work_inbox.in_progress(self.main, now=later)], ["A-1", "A-2"])
            self.assertEqual([i["ticket"] for i in work_inbox.in_progress(self.main, now=later + 1)], ["A-2"])
            self.assertIn("still running", work_inbox.refusal(self.main, "A-1"))  # never launched twice

    def test_runs_in_worktrees_are_found(self) -> None:
        tree = Path(self.tmp.name) / "wt-a"
        subprocess.run(["git", "-C", str(self.main), "worktree", "add", "-q", "-b", "x/A-9", str(tree)], check=True)
        self.add_run("A-9", pr=5, checkout=tree)
        runs = work_inbox.ticket_runs(self.main)
        self.assertEqual(runs["A-9"]["pr"], 5)
        self.assertEqual(Path(runs["A-9"]["checkout"]), tree.resolve())


class NextWorkTest(AppTest):
    def test_answers_are_read_bare_fenced_or_from_claude_json(self) -> None:
        body = {"tickets": [{"key": "A-1"}]}
        self.assertEqual(autopilot.parse_answer(json.dumps(body)), body)
        self.assertEqual(autopilot.parse_answer("Here:\n```json\n" + json.dumps(body) + "\n```"), body)
        self.assertEqual(autopilot.parse_answer(json.dumps({"type": "result", "result": json.dumps(body)})), body)
        self.assertIsNone(autopilot.parse_answer("no tickets today"))

    def test_the_headless_command_is_read_only_in_each_agent(self) -> None:
        config = autopilot.settings(self.main)
        claude = autopilot.next_work_command("claude", self.main, "p", config)
        self.assertEqual(claude[:3], ["claude", "-p", "p"])
        self.assertIn("dontAsk", claude)
        self.assertIn("Write", claude[claude.index("--disallowedTools"):])
        self.assertEqual(claude[claude.index("--model") + 1], "sonnet")  # a ranking, not the strong tier
        self.assertNotIn("--model", autopilot.next_work_command("claude", self.main, "p",
                                                                {**config, "next_work_model": "inherit"}))
        codex = autopilot.next_work_command("codex", self.main, "p", config)
        self.assertEqual(codex[:2], ["codex", "exec"])
        self.assertIn("-o", codex)
        self.assertTrue(autopilot.next_work_prompt("codex", self.main, 2, ["A-1"]).startswith("Use the next-work skill: "))
        self.assertIn("--running A-1", autopilot.next_work_prompt("claude", self.main, 2, ["A-1"]))
        self.assertIn("--running none", autopilot.next_work_prompt("claude", self.main, 2, []))

    def test_the_headless_run_may_call_only_the_configured_extra_tools(self) -> None:
        command = autopilot.next_work_command("claude", self.main, "p", {"next_work_allowed_tools": ["mcp__x__get"]}, env={})
        self.assertIn("mcp__x__get", command)
        self.assertNotIn("--mcp-config", command)

    BOARD = {"mcpServers": {"board": {"type": "http", "url": "${HOST_HOOK_URL|origin}/mcp",
                                      "headers": {"Authorization": "Bearer ${HOST_TOKEN}"}}}}
    ENV = {"HOST_HOOK_URL": "http://127.0.0.1:5/agent/hook", "HOST_TOKEN": "secret"}

    def test_the_configured_mcp_reaches_the_headless_claude_without_the_token_in_argv(self) -> None:
        command = autopilot.next_work_command("claude", self.main, "p", {"next_work_mcp": self.BOARD}, env=self.ENV)
        server = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["board"]
        self.assertEqual(server["url"], "http://127.0.0.1:5/mcp")
        self.assertEqual(server["headers"]["Authorization"], "Bearer ${HOST_TOKEN}")
        self.assertFalse(any("secret" in part for part in command))

    def test_a_server_whose_variable_is_unset_is_left_out_with_the_reason(self) -> None:
        servers, skipped = autopilot.next_work_servers({"next_work_mcp": self.BOARD}, {"HOST_HOOK_URL": "http://h:1/x"})
        self.assertEqual((servers, skipped), ({}, ["board: HOST_TOKEN unset"]))
        command = autopilot.next_work_command("claude", self.main, "p", {"next_work_mcp": self.BOARD}, env={})
        self.assertNotIn("--mcp-config", command)

    def test_a_launcher_can_hand_the_servers_through_the_environment(self) -> None:
        env = {**self.ENV, autopilot.MCP_ENV: json.dumps(self.BOARD)}
        servers, _ = autopilot.next_work_servers({}, env)
        self.assertEqual(list(servers), ["board"])

    def test_codex_gets_the_same_servers_as_config_overrides(self) -> None:
        command = autopilot.next_work_command("codex", self.main, "p", {"next_work_mcp": self.BOARD}, env=self.ENV)
        self.assertIn('mcp_servers.board.url="http://127.0.0.1:5/mcp"', command)
        self.assertIn('mcp_servers.board.bearer_token_env_var="HOST_TOKEN"', command)
        self.assertFalse(any("secret" in part for part in command))

    def test_step_one_is_gathered_here_and_handed_over_as_a_file(self) -> None:
        subprocess.run(["git", "-C", str(self.main), "branch", "dev/C-1-thing"], check=True)
        context = autopilot.local_context(self.main, {"C-2": {"status": "running", "pr": 7}}, [{"number": 7}])
        self.assertIn("dev/C-1-thing", context["branches"])
        self.assertEqual(context["runs"]["C-2"], {"status": "running", "pr": 7})
        self.assertEqual(context["open_prs"], [{"number": 7}])
        work = autopilot.NextWork(self.main, "claude")
        with mock.patch.object(autopilot.subprocess, "Popen") as popen:
            work.start(2, ["C-2"], autopilot.settings(self.main), context)
        prompt = popen.call_args.args[0][2]
        self.assertIn(f"--context {cache_dir(self.main) / autopilot.NEXT_WORK_CONTEXT}", prompt)
        self.assertEqual(json.loads((cache_dir(self.main) / autopilot.NEXT_WORK_CONTEXT).read_text())["runs"],
                         context["runs"])
        self.assertEqual(popen.call_args.kwargs["env"]["ANDROID_WORKFLOW_HOST"], "claude")

    def test_only_assigned_tickets_of_the_batch_now_are_started(self) -> None:
        self.add_run("A-4")
        answer = {"tickets": [{"key": "A-1", "title": "One", "assigned": True, "batch": "now"},
                              {"key": "A-2", "title": "Two", "assigned": False, "batch": "now"},
                              {"key": "A-3", "title": "Three", "assigned": True, "batch": "next"},
                              {"key": "A-4", "title": "Four", "assigned": True, "batch": "now"},
                              {"key": "bad key", "assigned": True}]}
        chosen, left = autopilot.eligible(self.main, answer, work_inbox.ticket_runs(self.main))
        self.assertEqual([item["key"] for item in chosen], ["A-1"])
        self.assertTrue(any(line.startswith("A-2: not assigned") for line in left))
        self.assertTrue(any(line.startswith("A-4: it already has a run") for line in left))


class TicketSlotsTest(AppTest):
    def setUp(self) -> None:
        super().setUp()
        self.supervisor = autopilot.Supervisor(self.main, "codex")
        self.building: list[dict] = []
        self.launches: list[tuple] = []
        self.started: list[tuple] = []

        def fake_launch(main, key, title, agent=None, dry_run=False, runs=None, again=()):
            self.launches.append((key, agent))
            return {"status": "launched", "ticket": key}

        patches = [mock.patch.object(work_inbox, "in_progress", side_effect=lambda *_a, **_k: list(self.building)),
                   mock.patch.object(work_inbox, "launch", side_effect=fake_launch),
                   mock.patch.object(work_inbox, "session_alive", return_value=False),
                   mock.patch.object(self.supervisor.next_work, "start",
                                     side_effect=lambda slots, running, config, context=None: self.started.append((slots, running)))]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def answer(self, *keys: str, at: float | None = None, **extra: object) -> None:
        tickets = [{"key": key, "title": key, "assigned": True, "batch": "now"} for key in keys]
        autopilot._write(self.supervisor.next_work.cache, {"tickets": tickets, "at": at or time.time(), **extra})

    def tick(self, config: dict | None = None) -> dict:
        state: dict = {}
        return self.supervisor.tickets(state, {**autopilot.settings(self.main), **(config or {})}, {})

    def test_no_answer_asks_next_work_with_the_free_slots_and_the_running_tickets(self) -> None:
        self.building = [{"ticket": "R-1"}]
        report = self.tick()
        self.assertEqual(report["free"], 2)
        self.assertEqual(self.started, [(2, ["R-1"])])
        self.assertEqual(self.launches, [])

    def test_free_slots_are_filled_from_a_fresh_answer_in_the_autopilot_agent(self) -> None:
        self.building = [{"ticket": "R-1"}]
        self.answer("A-1", "A-2", "A-3")
        report = self.tick()
        self.assertEqual(self.launches, [("A-1", "codex"), ("A-2", "codex")])
        self.assertEqual(len(report["launched"]), 2)
        self.assertTrue(self.supervisor.next_work.answer()["consumed"])  # the next answer must know they run
        self.tick()
        self.assertEqual(len(self.started), 1)

    def test_an_interrupted_ticket_is_offered_to_next_work_and_started_again(self) -> None:
        work_inbox._write(work_inbox.state_path(self.main),
                          {"tickets": {"A-1": {"title": "One", "launched_at": 1000, "launches": 1}}})
        contexts: list = []
        with mock.patch.object(self.supervisor, "env", return_value=({}, "o/r")), \
                mock.patch.object(work_inbox, "own_prs", return_value=[]) as prs:
            with mock.patch.object(self.supervisor.next_work, "start",
                                   side_effect=lambda *args: contexts.append(args[3])):
                self.tick()
            self.assertEqual(contexts[0]["retry"]["A-1"]["launches"], 1)
            self.answer("A-1")
            prs.side_effect = ValueError("offline")  # no PR list: never started on a guess
            self.assertIn("launched before", self.tick()["left"][0])
            self.assertEqual(self.launches, [])
            prs.side_effect = None
            self.tick()
        self.assertEqual(self.launches, [("A-1", "codex")])

    def test_why_a_suggested_ticket_did_not_start_is_logged_once_and_in_status(self) -> None:
        subprocess.run(["git", "-C", str(self.main), "branch", "dev/A-1-thing"], check=True)
        self.answer("A-1")
        self.tick()
        self.tick()
        self.assertEqual(autopilot.log_path(self.main).read_text().count("not started: A-1"), 1)
        self.assertIn("branch", autopilot.status(self.main)["next_work"]["not_started"][0])

    def test_full_slots_launch_nothing_and_ask_nothing(self) -> None:
        self.building = [{"ticket": "R-1"}, {"ticket": "R-2"}, {"ticket": "R-3"}]
        self.answer("A-1")
        self.assertEqual(self.tick()["free"], 0)
        self.assertEqual((self.launches, self.started), ([], []))

    def test_an_old_answer_is_asked_again(self) -> None:
        self.answer("A-1", at=time.time() - 3600)
        self.tick()
        self.assertEqual(self.launches, [])
        self.assertEqual(len(self.started), 1)

    def test_a_failed_next_work_is_retried_after_five_minutes(self) -> None:
        autopilot._write(self.supervisor.next_work.cache, {"error": "x", "error_at": time.time()})
        self.tick()
        self.assertEqual(self.started, [])
        autopilot._write(self.supervisor.next_work.cache, {"error": "x", "error_at": time.time() - 301})
        self.tick()
        self.assertEqual(len(self.started), 1)

    def test_the_daily_cap_and_the_failure_brake_stop_new_tickets(self) -> None:
        self.answer("A-1")
        today = {"tickets": {f"D-{n}": {"launched_at": time.time()} for n in range(2)}}
        work_inbox._write(work_inbox.state_path(self.main), today)
        self.assertIn("max_new_per_day", self.tick({"max_new_per_day": 2})["paused"])
        self.assertEqual(self.launches, [])
        self.supervisor.failures = autopilot.FAILURES_TO_PAUSE
        state: dict = {}
        report = self.supervisor.tickets(state, autopilot.settings(self.main), {})
        self.assertIn("failed", report["paused"])
        self.assertIn("resume", state["tickets_paused"]["why"])

    def test_a_session_that_ends_at_once_without_a_run_counts_as_a_failure(self) -> None:
        work_inbox._write(work_inbox.state_path(self.main), {"tickets": {"A-7": {"launched_at": time.time() - 60}}})
        self.answer()
        self.tick()
        self.tick()
        self.assertEqual(self.supervisor.failures, 1)


class StartStopTest(AppTest):
    def test_a_second_autopilot_is_refused_and_names_the_running_agent(self) -> None:
        autopilot.update_state(self.main, pid=os.getpid(), agent="claude")
        with mock.patch.object(autopilot, "_command_of",
                               return_value=f"python3 android-workflow autopilot run --target {self.main} --agent claude"):
            same = autopilot.start(self.main, agent="claude")
            other = autopilot.start(self.main, agent="codex")
        self.assertEqual(same["status"], "running")
        self.assertIn("already runs", same["next"])
        self.assertIn("already runs with claude", other["next"])

    def test_a_reused_pid_is_not_the_supervisor(self) -> None:
        autopilot.update_state(self.main, pid=os.getpid(), agent="claude")
        self.assertIsNone(autopilot.supervisor_pid(self.main))  # this test process is not `autopilot run`

    def test_start_checks_before_it_runs_anything(self) -> None:
        with mock.patch.object(autopilot, "skills_home", return_value=Path(self.tmp.name) / "none"):
            result = autopilot.start(self.main, agent="codex")
        self.assertEqual(result["status"], "blocked")
        self.assertTrue(any("next-work skill" in problem for problem in result["problems"]))
        self.assertFalse(autopilot.state_path(self.main).exists())

    def test_dry_run_names_the_supervisor_command_and_the_agent(self) -> None:
        home = Path(self.tmp.name) / "skills"
        for skill in autopilot.SKILLS:
            (home / skill).mkdir(parents=True)
            (home / skill / "SKILL.md").write_text("x")
        with mock.patch.object(autopilot, "skills_home", return_value=home), \
                mock.patch.object(autopilot.shutil, "which", return_value="/bin/x"):
            result = autopilot.start(self.main, agent="codex", dry_run=True)
        self.assertEqual(result["status"], "dry_run")
        self.assertEqual(result["command"][-2:], ["--agent", "codex"])
        self.assertIn("run", result["command"])

    def test_pause_resume_and_stop_write_the_state_the_loop_reads(self) -> None:
        autopilot.pause(self.main, True)
        self.assertTrue(autopilot._read(autopilot.state_path(self.main))["paused"])
        autopilot.update_state(self.main, tickets_paused={"why": "x"})
        autopilot.resume(self.main)
        state = autopilot._read(autopilot.state_path(self.main))
        self.assertIsNone(state["paused"])
        self.assertIsNone(state["tickets_paused"])
        self.assertEqual(autopilot.stop(self.main)["status"], "not_running")
        self.assertTrue(autopilot._read(autopilot.state_path(self.main))["stop"])

    def test_status_reads_only_files(self) -> None:
        with mock.patch("android_workflow.watch.github_env", side_effect=AssertionError("no GitHub in status")):
            result = autopilot.status(self.main)
        self.assertFalse(result["running"])
        self.assertEqual(result["limits"]["max_in_progress"], 3)

    def test_status_lists_the_prs_the_supervisor_follows_without_a_tab(self) -> None:
        autopilot.update_state(self.main, last_pass={"at": 1.0, "watches": {
            "own": {"7": {"action": "wait"}, "8": {"action": "ready", "tell": "PR #8 is ready to merge"}},
            "reviews": {"9": {"action": "replies", "launch": "launched"}}}})
        result = autopilot.status(self.main)
        self.assertEqual(result["watch_tabs"], [])
        self.assertEqual(result["following"], [
            {"pr": 7, "side": "own", "action": "wait"},
            {"pr": 8, "side": "own", "action": "ready", "tell": "PR #8 is ready to merge"},
            {"pr": 9, "side": "reviews", "action": "replies", "launch": "launched"}])


class PassTest(AppTest):
    def test_a_source_that_fails_never_stops_the_others_and_paused_launches_nothing(self) -> None:
        supervisor = autopilot.Supervisor(self.main, "claude")
        with mock.patch.object(supervisor, "watches", side_effect=OSError("offline")), \
                mock.patch.object(supervisor, "reviews", return_value={"launched": []}) as reviews, \
                mock.patch.object(supervisor, "tickets", return_value={"launched": []}) as tickets:
            result = supervisor.once()
            self.assertIn("offline", result["watches"]["error"])
            reviews.assert_called_once()
            tickets.assert_called_once()
            autopilot.pause(self.main, True)
            self.assertTrue(supervisor.once()["paused"])
            self.assertEqual(reviews.call_count, 1)
        self.assertIn("watches failed", autopilot.log_path(self.main).read_text())

    def test_by_default_each_pr_keeps_its_own_watch_session(self) -> None:
        supervisor = autopilot.Supervisor(self.main, "claude")
        with mock.patch.object(supervisor, "watches", return_value={"launched": []}) as watches, \
                mock.patch.object(supervisor, "follow") as follow, \
                mock.patch.object(supervisor, "reviews", return_value={"launched": []}), \
                mock.patch.object(supervisor, "tickets", return_value={"launched": []}):
            supervisor.once()
        watches.assert_called_once()
        follow.assert_not_called()

    def test_follow_supervisor_follows_prs_in_the_supervisor(self) -> None:
        self.configure({"autopilot": {"follow": "supervisor"}})
        supervisor = autopilot.Supervisor(self.main, "claude")
        with mock.patch.object(supervisor, "watches") as watches, \
                mock.patch.object(supervisor, "follow", return_value={}) as follow, \
                mock.patch.object(supervisor, "reviews", return_value={"launched": []}), \
                mock.patch.object(supervisor, "tickets", return_value={"launched": []}):
            supervisor.once()
        follow.assert_called_once()
        watches.assert_not_called()


if __name__ == "__main__":
    unittest.main()

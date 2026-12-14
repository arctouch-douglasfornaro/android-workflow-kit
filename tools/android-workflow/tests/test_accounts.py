from __future__ import annotations

import os

os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))

import contextlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import accounts
from android_workflow.cli import main
from android_workflow.flows import accounts_named
from android_workflow.paths import run_dir
from test_decide import FAKE_ADB, FAKE_MAESTRO, cli
from test_workflow import AndroidProject, fake_gradle_project

PASSWORD = "s3cret-Pa55-plus"
USER = "plus-tester@example.test"
KINDS = {"accounts": {"default": "free", "types": {"free": "No subscription: sees the paywall",
                                                   "plus": "Paid: no ads"}}}

# Records what the login run got (argv, and whether the values came through the environment), then
# behaves like the fake maestro. A `_login*.yaml` prints the typed values, as Maestro's own output may.
LOGIN_WRAPPER = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
here = Path(sys.argv[0]).resolve().parent
flows = [arg for arg in sys.argv[1:] if arg.endswith(".yaml")]
if len(flows) == 1 and Path(flows[0]).name.startswith("_login"):
    user, password = os.environ.get("MAESTRO_AW_USER", ""), os.environ.get("MAESTRO_AW_PASSWORD", "")
    with (here / "logins.jsonl").open("a") as log:
        log.write(json.dumps({"argv": sys.argv[1:], "user": user, "flow": Path(flows[0]).name,
                              "password_in_env": bool(password)}) + "\n")
    out = sys.argv[sys.argv.index("--test-output-dir") + 1]
    Path(out).mkdir(parents=True, exist_ok=True)
    (Path(out) / "typed.png").write_text(user)
    logs = os.environ.get("FAKE_MAESTRO_LOGS")
    if logs:  # Maestro's own copy, wherever --test-output-dir points
        own = Path(logs) / "2026-12-02_120000"
        own.mkdir(parents=True, exist_ok=True)
        (own / "maestro.log").write_text(f"inputText {user}\ninputText {password}\n")
        (own / "screenshot.png").write_text(user)
    print(f"Input text {user}\nInput text {password}")
    if (here / "login-fails").exists():
        print("Assertion is false: id notes_list")
        sys.exit(1)
    sys.exit(0)
os.execv(sys.executable, [sys.executable, str(here / "maestro-real"), *sys.argv[1:]])
"""


class AccountFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="aw-acc-")) / "my-app"
        self.root.mkdir()
        self.home = Path(tempfile.mkdtemp(prefix="aw-acc-home-"))
        patcher = mock.patch.dict(os.environ, {accounts.ACCOUNTS_HOME_ENV: str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_kinds_are_the_projects_own_names(self) -> None:
        self.assertEqual(accounts.settings({"accounts": ["admin", "viewer"]})["types"], {"admin": "", "viewer": ""})
        self.assertEqual(accounts.settings({"accounts": {"types": ["only"]}})["default"], "only")
        self.assertEqual(accounts.settings(KINDS)["default"], "free")
        self.assertEqual(accounts.key("school-admin", "USER"), "AW_ACCOUNT_SCHOOL_ADMIN_USER")

    def test_init_writes_empty_keys_outside_the_repo_private_and_never_touches_a_value(self) -> None:
        result = accounts.init(self.root, KINDS)
        path = Path(result["file"])
        self.assertEqual(path, self.home / "my-app" / "accounts.env")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(result["added"], ["AW_ACCOUNT_FREE_USER", "AW_ACCOUNT_FREE_PASSWORD",
                                           "AW_ACCOUNT_PLUS_USER", "AW_ACCOUNT_PLUS_PASSWORD"])
        self.assertIn("# plus: Paid: no ads", path.read_text())
        self.assertEqual((result["ready"], result["missing"]), ([], ["free", "plus"]))
        path.write_text(path.read_text().replace("AW_ACCOUNT_PLUS_USER=", f"AW_ACCOUNT_PLUS_USER={USER}")
                        .replace("AW_ACCOUNT_PLUS_PASSWORD=", f"AW_ACCOUNT_PLUS_PASSWORD='{PASSWORD}'"))
        teacher = {"accounts": {"types": {**KINDS["accounts"]["types"], "teacher": "Creates classes"}}}
        again = accounts.init(self.root, teacher)
        self.assertEqual((again["status"], again["added"]),
                         ("extended", ["AW_ACCOUNT_TEACHER_USER", "AW_ACCOUNT_TEACHER_PASSWORD"]))
        self.assertIn(f"AW_ACCOUNT_PLUS_PASSWORD='{PASSWORD}'", path.read_text())
        self.assertEqual(again["ready"], ["plus"])
        self.assertEqual(accounts.credentials(self.root, teacher, "plus"), (USER, PASSWORD))
        self.assertNotIn(PASSWORD, json.dumps(again) + json.dumps(accounts.check(self.root, teacher)))

    def test_the_plan_names_an_account_with_no_credentials_and_the_developer_hears_it_once(self) -> None:
        from android_workflow import decide

        cache = self.root / ".ai/workflow/_cache"
        cache.mkdir(parents=True)
        (cache / "project-config.json").write_text(json.dumps({"device": KINDS}))
        path = Path(accounts.init(self.root, KINDS)["file"])
        path.write_text(f"AW_ACCOUNT_PLUS_USER={USER}\nAW_ACCOUNT_PLUS_PASSWORD={PASSWORD}\n"
                        "AW_ACCOUNT_FREE_USER=\nAW_ACCOUNT_FREE_PASSWORD=\n")
        run = self.root / "run"
        run.mkdir()
        (run / "plan.md").write_text("1. As `plus`: Capture `list-noads`\n2. account: free. Capture `list-ad`\n")
        with mock.patch("android_workflow.alerts.notify", return_value=True) as notify:
            first = decide._plan_accounts_missing(self.root, run)
            again = decide._plan_accounts_missing(self.root, run)
        self.assertEqual(first["kinds"], ["free"])  # plus has its values
        self.assertIn("AW_ACCOUNT_FREE_USER/_PASSWORD", first["tell"])
        self.assertEqual(again, first)
        self.assertEqual(notify.call_count, 1)
        (run / "plan.md").write_text("Capture `list-noads` as account: plus\n")
        self.assertIsNone(decide._plan_accounts_missing(self.root, run))

    def test_check_says_what_is_left_and_never_a_value(self) -> None:
        report = accounts.check(self.root, KINDS)
        self.assertEqual((report["status"], report["exists"]), ("incomplete", False))
        self.assertIn("accounts init", report["next"])
        self.assertEqual(accounts.check(self.root, {})["status"], "no_accounts")
        path = Path(accounts.init(self.root, KINDS)["file"])
        path.write_text(f"AW_ACCOUNT_FREE_USER=a\nAW_ACCOUNT_FREE_PASSWORD={PASSWORD}\n"
                        f"AW_ACCOUNT_PLUS_USER=b\nAW_ACCOUNT_PLUS_PASSWORD=op://Team/plus/password\n")
        os.chmod(path, 0o644)
        report = accounts.check(self.root, KINDS)
        self.assertEqual(report["ready"], ["free", "plus"])
        self.assertIn("chmod 600", report["warning"])
        self.assertIn("_login.yaml", report["next"])  # the values are there; the app's login is not yet
        (self.root / ".ai/flows").mkdir(parents=True)
        (self.root / ".ai/flows/_login.yaml").write_text("- launchApp\n")
        self.assertEqual(accounts.check(self.root, KINDS)["status"], "ready")
        self.assertEqual(accounts.check(self.root, {**KINDS, "login": {"command": "./login.sh"}})["login"],
                         {"command": True})
        self.assertNotIn(PASSWORD, json.dumps(accounts.check(self.root, KINDS)))

    def test_a_1password_reference_is_read_only_at_login(self) -> None:
        bin_dir = Path(tempfile.mkdtemp(prefix="aw-op-"))
        (bin_dir / "op").write_text("#!/bin/sh\n[ \"$1\" = read ] && [ \"$2\" = op://Team/plus/password ] && "
                                    f"echo '{PASSWORD}' && exit 0\nexit 1\n")
        os.chmod(bin_dir / "op", 0o755)
        path = Path(accounts.init(self.root, KINDS)["file"])
        path.write_text("AW_ACCOUNT_PLUS_USER=b\nAW_ACCOUNT_PLUS_PASSWORD=op://Team/plus/password\n")
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            self.assertEqual(accounts.credentials(self.root, KINDS, "plus"), ("b", PASSWORD))
        with mock.patch.object(accounts.shutil, "which", lambda _name: None):
            with self.assertRaises(accounts.Missing):
                accounts.credentials(self.root, KINDS, "plus")

    def test_an_unknown_kind_or_an_empty_value_is_missing_never_another_account(self) -> None:
        accounts.init(self.root, KINDS)
        for kind in ("teacher", "free"):
            with self.subTest(kind=kind), self.assertRaises(accounts.Missing):
                accounts.credentials(self.root, KINDS, kind)

    def test_a_flow_names_its_account_or_takes_the_default_when_the_app_requires_one(self) -> None:
        flow = self.root / "a.yaml"
        flow.write_text("appId: x\n---\n# aw-account: Plus\n- launchApp\n")
        self.assertEqual(accounts.account_of(flow, KINDS), "plus")
        flow.write_text("appId: x\n---\n- launchApp\n")
        self.assertIsNone(accounts.account_of(flow, KINDS))
        required = {"accounts": {**KINDS["accounts"], "required": True}}
        self.assertEqual(accounts.account_of(flow, required), "free")
        flow.write_text("# aw-account: none\n- launchApp\n")
        self.assertIsNone(accounts.account_of(flow, required))  # the login screen itself

    def test_clear_state_in_a_flow_or_its_helper_is_seen(self) -> None:
        (self.root / "_nav.yaml").write_text("- launchApp:\n    clearState: true\n")
        flow = self.root / "a.yaml"
        flow.write_text("- runFlow: _nav.yaml\n")
        self.assertTrue(accounts.clears_state(flow))
        (self.root / "_nav.yaml").write_text("- launchApp:\n    stopApp: true\n")
        self.assertFalse(accounts.clears_state(flow))

    def test_the_plan_names_the_account_per_capture(self) -> None:
        lines = ["Device recipe:", "1. account: `plus`. Open the list, capture `list-plus-badge`.",
                 "2. As account: free, capture `list-no-badge` and `list-free-ads`.", "3. Capture `other-shot`."]
        self.assertEqual(accounts_named(lines, ["list-plus-badge", "list-no-badge", "list-free-ads", "other-shot"]),
                         {"list-plus-badge": "plus", "list-no-badge": "free", "list-free-ads": "free",
                          "other-shot": "free"})


class LoginTests(unittest.TestCase):
    """`ensure` against a fake Maestro and adb: the values travel in the environment, are masked in what is
    kept, and the login's folder (a screenshot of the typed email) is gone."""

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="aw-login-")) / "my-app"
        (self.root / ".ai/flows").mkdir(parents=True)
        (self.root / ".ai/flows/_login.yaml").write_text("- inputText: ${MAESTRO_AW_USER}\n")
        self.bin = Path(tempfile.mkdtemp(prefix="aw-login-bin-"))
        (self.bin / "maestro-real").write_text(FAKE_MAESTRO)
        (self.bin / "maestro").write_text(LOGIN_WRAPPER)
        (self.bin / "adb").write_text(FAKE_ADB)
        for name in ("maestro", "maestro-real", "adb"):
            os.chmod(self.bin / name, 0o755)
        state = Path(tempfile.mkdtemp(prefix="aw-login-state-"))
        patcher = mock.patch.dict(os.environ, {accounts.ACCOUNTS_HOME_ENV: str(self.bin / "home"),
                                               "ANDROID_WORKFLOW_STATE_HOME": str(state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        path = Path(accounts.init(self.root, KINDS)["file"])
        path.write_text(f"AW_ACCOUNT_PLUS_USER={USER}\nAW_ACCOUNT_PLUS_PASSWORD={PASSWORD}\n")

    def ensure(self, kind: str = "plus", config: dict | None = None, **extra) -> dict:
        return accounts.ensure(self.root, "emu-1", kind, {**KINDS, "application_id": "com.x", **(config or {})},
                               str(self.bin / "maestro"), str(self.bin / "adb"), **extra)

    def logins(self) -> list[dict]:
        path = self.bin / "logins.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []

    def test_the_values_go_by_environment_and_never_into_what_is_kept(self) -> None:
        temp_before = set(Path(tempfile.gettempdir()).glob("aw-login-*"))
        done = self.ensure()
        self.assertEqual((done["status"], done["account"]), ("logged_in", "plus"))
        login = self.logins()[0]
        self.assertEqual((login["user"], login["password_in_env"], login["flow"]), (USER, True, "_login.yaml"))
        self.assertFalse(any(PASSWORD in arg or USER in arg for arg in login["argv"]))
        self.assertNotIn(PASSWORD, json.dumps(done))
        self.assertEqual(set(Path(tempfile.gettempdir()).glob("aw-login-*")) - temp_before, set())
        state = (Path(os.environ["ANDROID_WORKFLOW_STATE_HOME"]) / accounts.STATE_FILE).read_text()
        self.assertNotIn(PASSWORD, state)
        self.assertNotIn(USER, state)

    def test_maestros_own_log_of_the_login_is_masked_and_another_runs_log_is_left_alone(self) -> None:
        logs = Path(tempfile.mkdtemp(prefix="aw-maestro-tests-"))
        other = logs / "2026-12-02_110000"
        other.mkdir()
        (other / "maestro.log").write_text("another run\n")
        (other / "shot.png").write_text("x")
        with mock.patch("android_workflow.replay.MAESTRO_LOGS", logs), \
                mock.patch.dict(os.environ, {"FAKE_MAESTRO_LOGS": str(logs)}):
            self.assertEqual(self.ensure()["status"], "logged_in")
        own = logs / "2026-12-02_120000"
        self.assertEqual((own / "maestro.log").read_text(), "inputText <user>\ninputText <password>\n")
        self.assertFalse((own / "screenshot.png").exists())
        self.assertTrue((other / "shot.png").exists())
        self.assertEqual((other / "maestro.log").read_text(), "another run\n")

    def test_the_same_install_since_boot_keeps_its_login_and_another_kind_logs_in_again(self) -> None:
        self.ensure()
        self.assertEqual(self.ensure()["status"], "kept")
        self.assertEqual(len(self.logins()), 1)
        self.assertEqual(self.ensure(force=True)["status"], "logged_in")
        with mock.patch.object(accounts, "_install_mark", lambda *_a: {"boot": "rebooted", "installed": "",
                                                                       "package": "com.x"}):
            self.assertFalse(accounts.logged_in("adb", "emu-1", "com.x", "plus"))
        Path(accounts.env_file(self.root, KINDS)).write_text(
            f"AW_ACCOUNT_PLUS_USER={USER}\nAW_ACCOUNT_PLUS_PASSWORD={PASSWORD}\n"
            "AW_ACCOUNT_FREE_USER=free@example.test\nAW_ACCOUNT_FREE_PASSWORD=free-pass-123\n")
        self.assertEqual(self.ensure("free")["status"], "logged_in")
        self.assertEqual(self.ensure("plus")["status"], "logged_in")

    def test_a_failed_login_is_masked_and_forgets_the_device(self) -> None:
        (self.bin / "login-fails").touch()
        done = self.ensure()
        self.assertEqual(done["status"], "failed")
        self.assertIn("Input text <user>", done["log_tail"])
        self.assertIn("Input text <password>", done["log_tail"])
        self.assertNotIn(PASSWORD, json.dumps(done))
        self.assertIn("repair the login", done["next"])
        self.assertFalse(accounts.logged_in(str(self.bin / "adb"), "emu-1", "com.x", "plus"))

    def test_missing_values_or_no_login_flow_block_with_the_way_out(self) -> None:
        self.assertEqual(self.ensure("free")["status"], "missing")
        self.assertIn("BLOCKED", self.ensure("free")["next"])
        (self.root / ".ai/flows/_login.yaml").unlink()
        self.assertEqual(self.ensure()["status"], "no_login")
        self.assertEqual(self.logins(), [])

    def test_a_kind_with_its_own_flow_uses_it(self) -> None:
        (self.root / ".ai/flows/_login-plus.yaml").write_text("- inputText: ${MAESTRO_AW_USER}\n")
        self.ensure()
        self.assertEqual(self.logins()[0]["flow"], "_login-plus.yaml")

    def test_a_login_command_gets_the_values_in_its_environment(self) -> None:
        seen = self.bin / "seen"
        command = f"test \"$AW_PASSWORD\" = '{PASSWORD}' && echo \"$AW_ACCOUNT $ANDROID_SERIAL $AW_PACKAGE\" > {seen}"
        done = self.ensure(config={"login": {"command": command}})
        self.assertEqual(done["status"], "logged_in")
        self.assertEqual(seen.read_text().split(), ["plus", "emu-1", "com.x"])


class ReplayAccountTests(unittest.TestCase):
    """The replay logs each flow's account in before it runs: one batch per account."""

    def setUp(self) -> None:
        self.project = AndroidProject()
        self.root = self.project.__enter__()
        self.addCleanup(self.project.__exit__, None, None, None)
        fake_gradle_project(self.root, {})
        (self.root / ".ai").mkdir(exist_ok=True)
        (self.root / ".ai/android-workflow.json").write_text(json.dumps({"device": KINDS}))
        cli("start", "--target", str(self.root), "--id", "R-1", "--title", "Change ProfileScreen", "--level", "express")
        self.bin = self.root / "fakebin"
        self.bin.mkdir()
        (self.bin / "maestro-real").write_text(FAKE_MAESTRO)
        (self.bin / "maestro").write_text(LOGIN_WRAPPER)
        (self.bin / "adb").write_text(FAKE_ADB)
        for name in ("maestro", "maestro-real", "adb"):
            os.chmod(self.bin / name, 0o755)
        state = Path(tempfile.mkdtemp(prefix="aw-acc-state-"))
        patcher = mock.patch.dict(os.environ, {"PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                                               accounts.ACCOUNTS_HOME_ENV: str(self.bin / "home"),
                                               "ANDROID_WORKFLOW_STATE_HOME": str(state)})
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.root / ".ai/flows").mkdir()
        (self.root / ".ai/flows/_login.yaml").write_text("- inputText: ${MAESTRO_AW_USER}\n")
        self.flows = run_dir(self.root) / "media/flows"
        self.flows.mkdir(parents=True)
        (run_dir(self.root) / "media/before").mkdir(parents=True)

    def fill(self) -> None:
        accounts.init(self.root, KINDS)
        accounts.env_file(self.root, KINDS).write_text(
            f"AW_ACCOUNT_PLUS_USER={USER}\nAW_ACCOUNT_PLUS_PASSWORD={PASSWORD}\n"
            "AW_ACCOUNT_FREE_USER=free@example.test\nAW_ACCOUNT_FREE_PASSWORD=free-pass-123\n")

    def replay(self, *extra: str) -> tuple[dict, int]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["device", "replay", "--target", str(self.root), "--serial", "emu-1", *extra])
        text = out.getvalue()
        return json.loads(text[text.index("{"):]), code

    def run_files(self) -> str:
        texts = []
        for path in run_dir(self.root).rglob("*"):
            if path.is_file():
                texts.append(path.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(texts)

    def test_each_account_logs_in_once_before_its_own_batch(self) -> None:
        self.fill()
        for name, kind in (("a", "plus"), ("b", "plus"), ("c", "free"), ("d", None)):
            header = f"# aw-account: {kind}\n" if kind else ""
            (self.flows / f"{name}.yaml").write_text(f"appId: x\n---\n{header}- takeScreenshot: {name}-shot\n")
        result, code = self.replay()
        self.assertEqual((result["status"], code), ("replayed", 0))
        self.assertEqual([login["flow"] for login in self.logins()], ["_login.yaml", "_login.yaml"])
        self.assertEqual([login["user"] for login in self.logins()], [USER, "free@example.test"])
        batches = (self.bin / "maestro-batches.log").read_text().split("\n")
        self.assertEqual(sorted(line for line in batches if line), ["a b"])  # free and none: one flow each, alone
        self.assertEqual([(item["account"], item["status"]) for item in result["accounts"]],
                         [("plus", "logged_in"), ("free", "logged_in")])
        everything = self.run_files() + json.dumps(result)
        self.assertNotIn(PASSWORD, everything)
        self.assertNotIn("free-pass-123", everything)
        second, _ = self.replay("--fresh")
        self.assertEqual(len(self.logins()), 4)  # free was the last one in: plus logs in again, then free
        self.assertEqual(second["status"], "replayed")

    def logins(self) -> list[dict]:
        path = self.bin / "logins.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []

    def test_a_missing_account_fails_only_its_flows_and_says_how_to_fill_it(self) -> None:
        accounts.init(self.root, KINDS)
        (self.flows / "a.yaml").write_text("appId: x\n---\n# aw-account: plus\n- takeScreenshot: a-shot\n")
        (self.flows / "b.yaml").write_text("appId: x\n---\n- takeScreenshot: b-shot\n")
        result, _ = self.replay()
        by_flow = {item["flow"]: item for item in result["flows"]}
        self.assertEqual((by_flow["a.yaml"]["status"], by_flow["a.yaml"]["cause"]), ("failed", "account"))
        self.assertEqual(by_flow["b.yaml"]["status"], "passed")
        self.assertEqual(result["account"], ["a.yaml"])
        self.assertNotIn("failed", result)  # not the change's failure
        self.assertIn("AW_ACCOUNT_PLUS_USER", result["next"])
        self.assertIn("BLOCKED", result["next"])

    def test_a_script_that_drives_a_flow_logs_in_the_flows_account(self) -> None:
        # A measured run's gfxinfo `.sh` replaces its yaml in the replay: the yaml's account still logs in first.
        self.fill()
        (self.flows / "a.yaml").write_text("appId: x\n---\n# aw-account: free\n- takeScreenshot: a-shot\n")
        (self.flows / "a.sh").write_text('#!/bin/sh\n"$AW_MAESTRO" --device "$AW_SERIAL" test '
                                         '--test-output-dir "$AW_OUT" "$AW_FLOW"\n')
        os.chmod(self.flows / "a.sh", 0o755)
        result, _ = self.replay()
        self.assertEqual([item["flow"] for item in result["flows"]], ["a.sh"])
        self.assertEqual([login["user"] for login in self.logins()], ["free@example.test"])
        self.assertEqual([(item["account"], item["status"]) for item in result["accounts"]], [("free", "logged_in")])

    def test_a_flow_that_clears_the_app_data_is_refused_before_the_login(self) -> None:
        self.fill()
        (self.flows / "a.yaml").write_text(
            "appId: x\n---\n# aw-account: plus\n- launchApp:\n    clearState: true\n- takeScreenshot: a-shot\n")
        result, _ = self.replay()
        flow = result["flows"][0]
        self.assertEqual((flow["status"], flow["cause"], flow["attempts"]), ("failed", "flow", 0))
        self.assertIn("clearState", flow["reason"])
        self.assertEqual(self.logins(), [])

    def test_start_tells_the_developer_which_accounts_are_not_ready(self) -> None:
        result = cli("start", "--target", str(self.root), "--id", "R-2", "--title", "Another", "--level", "express",
                     "--take-over")
        self.assertEqual(result["accounts"]["missing"], ["free", "plus"])
        self.fill()
        again = cli("start", "--target", str(self.root), "--id", "R-3", "--title", "Third", "--level", "express",
                    "--take-over")
        self.assertNotIn("accounts", again)


if __name__ == "__main__":
    unittest.main()

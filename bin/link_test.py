"""link.sh and the launchers, run for real on a copy of the kit with a temporary HOME.

Run: python3 bin/link_test.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]


class KitCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # macOS temp folders sit behind a link (/var → /private/var); link.sh records real paths.
        self.home = Path(temporary.name).resolve() / "home"
        self.home.mkdir()
        self.ai = self.home / ".ai"

    def copy_kit(self, *parts: str) -> Path:
        kit = self.home.joinpath(*parts)
        shutil.copytree(KIT, kit, symlinks=True, ignore=shutil.ignore_patterns(".git", "evals", "tests", "__pycache__"))
        return kit

    def run_in_home(self, *command: object, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(item) for item in command], text=True, capture_output=True, stdin=subprocess.DEVNULL,
                              cwd=self.home, env={**os.environ, "HOME": str(self.home), **env})

    def cli_usage(self, kit: Path) -> str:
        done = self.run_in_home(sys.executable, kit / "bin" / "android-workflow", "options", "--help")
        return done.stdout if done.returncode == 0 else f"exit {done.returncode}: {done.stderr}"


class LauncherTests(KitCopyTest):
    def test_the_cli_runs_from_any_folder_before_link_sh(self) -> None:
        self.assertIn("usage: android-workflow options", self.cli_usage(self.copy_kit("My Projects", "the kit")))

    def test_a_second_copy_runs_its_own_code(self) -> None:
        self.copy_kit(".ai")
        second = self.copy_kit("second")
        package = second / "tools" / "android-workflow" / "android_workflow"
        (package / "cli.py").write_text("print('second copy')\n", encoding="utf-8")
        self.assertEqual(self.cli_usage(second), "second copy\n")
        (package / "live_feed.py").write_text("def statusline_main():\n    print('second bar')\n", encoding="utf-8")
        self.assertEqual(self.run_in_home(sys.executable, second / "bin" / "aw-statusline").stdout, "second bar\n")


class LinkTests(KitCopyTest):
    def link(self, kit: Path) -> subprocess.CompletedProcess:
        return self.run_in_home("bash", kit / "link.sh")

    def snapshot(self) -> dict:
        """What the HOME holds: where each link points and each file's text (the backups and kit copies left out)."""
        found = {}
        for folder in [self.home, *(self.home / name for name in (".claude", ".codex", ".cursor", ".gemini", ".agents", ".copilot"))]:
            for path in sorted(folder.glob("*") if folder == self.home else folder.rglob("*")):
                name = path.relative_to(self.home).as_posix()
                found[name] = os.readlink(path) if path.is_symlink() else path.read_text() if path.is_file() else "folder"
        found.pop(".ai-backup", None)
        return found

    def assert_installed(self, kit: Path) -> None:
        self.assertTrue(self.ai.samefile(kit))
        skill = self.home / ".claude" / "skills" / "android-workflow"
        self.assertEqual(os.readlink(skill), str(self.ai / ".claude" / "skills" / "android-workflow"))
        for host in (".claude", ".codex", ".cursor", ".gemini", ".agents"):
            links = [path for path in (self.home / host).glob("*/*") if path.is_symlink()]
            self.assertTrue(links, host)
            self.assertEqual([path for path in links if not path.exists()], [])
        copies = sorted((self.home / ".copilot" / "agents").glob("*"))
        self.assertEqual([path.name for path in copies], sorted(path.name for path in (kit / ".copilot/agents").glob("*")))
        self.assertEqual([path for path in copies if path.is_symlink()], [])
        self.assertIn("usage: android-workflow options", self.cli_usage(self.ai))

    def assert_refused(self, kit: Path, *expected: str) -> None:
        before = self.snapshot()
        done = self.link(kit)
        self.assertEqual(done.returncode, 1)
        for text in (*expected, "Nothing was changed"):
            self.assertIn(text, done.stderr)
        self.assertEqual(self.snapshot(), before)

    def test_a_kit_in_any_folder_gets_the_ai_link(self) -> None:
        kit = self.copy_kit("My Projects", "the kit")  # the copy has no .git
        done = self.link(kit)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(os.readlink(self.ai), str(kit))
        self.assert_installed(kit)

    def test_running_it_again_changes_nothing(self) -> None:
        kit = self.copy_kit("kit")
        self.link(kit)
        before = self.snapshot()
        for script_folder in (kit, self.ai):
            self.assertEqual(self.link(script_folder).returncode, 0)
            self.assertEqual(self.snapshot(), before)

    def test_the_copilot_copies_follow_the_kit_and_a_file_of_the_users_is_kept(self) -> None:
        kit = self.copy_kit("kit")
        agents = self.home / ".copilot" / "agents"
        agents.mkdir(parents=True)
        (agents / "aw-planner.md").write_text("my own planner")
        (agents / "mine.md").write_text("my own agent")
        self.link(kit)
        planner = kit / ".copilot" / "agents" / "aw-planner.md"
        self.assertEqual((agents / "aw-planner.md").read_text(), planner.read_text())
        [backup] = (self.home / ".ai-backup").glob("*/.copilot/agents/aw-planner.md")
        self.assertEqual(backup.read_text(), "my own planner")
        planner.write_text(planner.read_text().replace("claude-opus", "other-model"))
        (kit / ".copilot" / "agents" / "aw-media.md").unlink()
        self.link(kit)
        self.assertEqual((agents / "aw-planner.md").read_text(), planner.read_text())
        self.assertFalse((agents / "aw-media.md").exists())
        self.assertEqual((agents / "mine.md").read_text(), "my own agent")
        self.assertEqual(len(list((self.home / ".ai-backup").glob("*/.copilot"))), 1)

    def test_a_relative_path_installs_that_kit_with_cdpath_exported(self) -> None:
        kit = self.copy_kit("kit")
        self.copy_kit("elsewhere", "kit")
        for cdpath in (".", str(self.home / "elsewhere")):
            done = self.run_in_home("bash", "kit/link.sh", CDPATH=cdpath)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assert_installed(kit)

    def test_the_first_install_backs_up_every_original(self) -> None:
        originals = {".claude/settings.json": '{"model": "opus"}', ".codex/config.toml": 'model = "mine"\n',
                     ".claude/skills/android-workflow/SKILL.md": "an older copy"}
        for name, text in originals.items():
            (self.home / name).parent.mkdir(parents=True, exist_ok=True)
            (self.home / name).write_text(text)
        kit = self.copy_kit("kit")
        for _ in range(2):
            self.assertEqual(self.link(kit).returncode, 0)
            [backup] = (self.home / ".ai-backup").iterdir()
            self.assertEqual({name: (backup / name).read_text() for name in originals}, originals)

    def test_a_kit_cloned_to_ai_stays_a_folder(self) -> None:
        kit = self.copy_kit(".ai")
        self.assertEqual(self.link(kit).returncode, 0)
        self.assertFalse(self.ai.is_symlink())
        self.assert_installed(kit)

    def test_a_moved_kit_works_again_from_its_new_folder(self) -> None:
        kit = self.copy_kit("kit")
        self.link(kit)
        moved = kit.rename(self.home / "moved kit")
        done = self.link(moved)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"~/.ai pointed to {kit}", done.stdout)
        self.assert_installed(moved)

    def test_with_two_copies_the_last_one_linked_is_used(self) -> None:
        first, second = self.copy_kit("first"), self.copy_kit("second")
        self.link(first)
        self.assertIn(f"~/.ai pointed to {first}", self.link(second).stdout)
        self.assert_installed(second)
        self.assertTrue((first / "link.sh").is_file())

    def test_a_copy_that_is_the_ai_folder_is_never_replaced(self) -> None:
        self.copy_kit(".ai")
        self.assert_refused(self.copy_kit("second"), "another copy of the kit", "~/.ai/link.sh")
        self.assertFalse(self.ai.is_symlink())

    def test_an_ai_that_is_something_else_is_left_alone(self) -> None:
        kit = self.copy_kit("kit")
        other = self.home / "other"
        other.mkdir()
        for make in (self.ai.mkdir, lambda: self.ai.write_text("notes"), lambda: self.ai.symlink_to(other)):
            make()
            self.assert_refused(kit, "is not this kit", "mv ~/.ai ~/.ai-other", "Run this link.sh again")
            self.ai.rmdir() if self.ai.is_dir() and not self.ai.is_symlink() else self.ai.unlink()

    def test_an_incomplete_copy_is_refused(self) -> None:
        kit = self.copy_kit("kit")
        shutil.rmtree(kit / ".codex")
        self.assert_refused(kit, "incomplete", ".codex")

    def test_a_copy_that_lost_its_links_is_refused(self) -> None:
        kit = self.copy_kit("kit")
        skill = kit / ".claude" / "skills" / "android-workflow"
        skill.unlink()
        skill.write_text("../../skills/android-workflow")  # what a copy tool without links leaves
        self.assert_refused(kit, "incomplete", ".claude/skills/android-workflow")


class HookTests(KitCopyTest):
    def setUp(self) -> None:
        super().setUp()
        self.settings = self.home / ".claude" / "settings.json"
        self.kit = self.copy_kit("kit")

    def link(self) -> list:
        """The PreToolUse commands after link.sh."""
        done = self.run_in_home("bash", self.kit / "link.sh")
        self.assertEqual(done.returncode, 0, done.stderr)
        entries = json.loads(self.settings.read_text())["hooks"]["PreToolUse"]
        return [hook["command"] for entry in entries for hook in entry["hooks"]]

    def hook_exit(self, command: str, bash: str) -> int:
        event = {"tool_name": "Bash", "agent_type": "aw-device", "tool_input": {"command": bash}}
        return subprocess.run(["sh", "-c", command], input=json.dumps(event), text=True, capture_output=True,
                              env={**os.environ, "HOME": str(self.home)}).returncode

    def test_the_hook_refuses_only_while_the_kit_is_there(self) -> None:
        [command] = self.link()
        self.assertEqual(self.hook_exit(command, "pkill -f gradlew"), 2)
        self.assertEqual(self.hook_exit(command, "ls"), 0)
        self.kit.rename(self.home / "moved")
        self.assertEqual(self.hook_exit(command, "ls"), 0)

    @unittest.skipIf(os.geteuid() == 0, "root reads every file")
    def test_the_hook_passes_when_the_kit_cannot_be_read(self) -> None:
        [command] = self.link()
        script = self.kit / "bin" / "aw_bash_guard.py"
        script.chmod(0)  # as macOS does to an app without access to the folder: the file is there, reading it fails
        self.assertEqual(self.hook_exit(command, "ls"), 0)
        script.chmod(0o755)
        self.assertEqual(self.hook_exit(command, "pkill -f gradlew"), 2)

    def test_each_earlier_hook_is_replaced_once_and_the_rest_is_kept(self) -> None:
        [current] = self.link()
        script = "~/.ai/bin/aw_bash_guard.py"
        for old in (f"python3 {script}", f"test ! -f {script} || python3 {script}"):
            self.assertNotEqual(current, old)
            self.settings.write_text(json.dumps({
                "permissions": {"allow": ["Bash(ls:*)"]}, "model": "opus", "hooks": {"PreToolUse": [
                    {"matcher": "Bash", "hooks": [{"type": "command", "command": "true"},
                                                  {"type": "command", "command": old, "timeout": 5}]}]}}))
            self.assertEqual(self.link(), ["true", current], old)
            self.assertEqual(self.link(), ["true", current], old)
            data = json.loads(self.settings.read_text())
            self.assertEqual(data["model"], "opus")
            self.assertIn("Bash(ls:*)", data["permissions"]["allow"])

    def test_a_guard_hook_the_developer_changed_is_left_alone(self) -> None:
        self.settings.parent.mkdir()
        mine = "python3 ~/.ai/bin/aw_bash_guard.py 2>>~/guard.log"
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": mine}]}]}}))
        self.assertEqual(self.link(), [mine])


if __name__ == "__main__":
    unittest.main()

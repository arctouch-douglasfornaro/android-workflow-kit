"""A ticket given as text: the question about its number, the id it gets, and the whole text reaching the run."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import unittest
from unittest import mock

import test_decide  # first: it sets the throwaway folders every import reads

from android_workflow import driver, pasted_ticket
from android_workflow.cli import main
from android_workflow.review import jira_keys
from test_copilot import VSCODE, shell

cli = test_decide.cli

TEXT = """**Archive lists the newest note first**

Today `notes_archive` shows them in any order, and $HOME or $(whoami) in a title breaks "nothing".
""" + "\n".join(f"- step {n}: the price is ${n}.00" for n in range(400))


class PastedCase(unittest.TestCase):
    setUp_run, tearDown = test_decide.RunTests.setUp, test_decide.RunTests.tearDown

    def setUp(self) -> None:
        self.setUp_run()
        self.folder = self.root / ".ai" / "workflow"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.file = self.folder / "pasted-ticket.md"

    def paste(self, *extra: str, text: str = TEXT, env: dict | None = None) -> dict:
        self.file.write_text(text, encoding="utf-8")
        with shell(**(env or VSCODE)):
            return cli("run", "--target", self.target, "--description-file", str(self.file), *extra)

    def refused(self, command: str, *args: str) -> str:
        """The error of a command that has to fail."""
        said = io.StringIO()
        with shell(**VSCODE), contextlib.redirect_stderr(said), contextlib.redirect_stdout(io.StringIO()):
            self.assertNotEqual(main([command, "--target", self.target, *args]), 0)
        return said.getvalue()

    def runs(self) -> list[str]:
        return [path.parent.name for path in self.folder.glob("*/run-state.json")]


class NumberTests(PastedCase):
    def test_a_text_with_no_number_gets_one_question_on_every_host_and_starts_nothing(self) -> None:
        for env in (VSCODE, {"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}):
            with mock.patch.object(driver, "alive", side_effect=AssertionError("went on to the driver")):
                answer = self.paste(env=env)
            self.assertEqual(answer["status"], "ask_ticket_number", env)
            self.assertIn("can go on without one", answer["question"]["question"])
            self.assertEqual(answer["question"]["options"], ["No number"])
            self.assertIn("--no-id", answer["then"])
            self.assertTrue(self.file.is_file(), "the same command runs again with the answer")
        self.assertEqual(self.runs(), [])

    def test_a_key_further_on_in_the_text_or_in_the_branch_is_offered_never_taken(self) -> None:
        subprocess.run(["git", "checkout", "-qb", "me/XYZ-7-other"], cwd=self.root, check=True)
        answer = self.paste(text="Sort the archive\n\nLike ABC-12 did for the list. UTF-8 text.")
        self.assertEqual(answer["question"]["options"],
                         ["ABC-12 (named in the text)", "XYZ-7 (this checkout's branch)", "No number"])

    def test_the_key_the_text_starts_with_is_its_number(self) -> None:
        answer = self.paste(text="## [ABC-12] Sort the archive\n\nNewest first, unlike XYZ-7.")
        self.assertEqual((answer["status"], answer["id"], answer["title"]), ("llm", "ABC-12", "Sort the archive"))

    def test_a_version_written_like_a_key_is_asked_and_stays_in_the_title(self) -> None:
        text = "API-34 devices crash when the archive opens"
        self.assertEqual(self.paste(text=text)["question"]["options"], ["API-34 (named in the text)", "No number"])
        self.assertEqual(self.paste("--no-id", text=text)["title"], text)
        self.assertEqual(self.paste("--id", "ABC-1", text=text)["title"], text)
        self.assertEqual(self.paste("--id", "API-34", text=text)["title"], "devices crash when the archive opens")
        self.assertEqual(pasted_ticket.title_of("UTF-8 names are broken", "LOCAL-1"), "UTF-8 names are broken")

    def test_no_number_gives_a_local_id_and_two_tickets_of_the_same_minute_stay_apart(self) -> None:
        first, second = self.paste("--no-id"), self.paste("--no-id", text="Another request")
        for answer in (first, second):
            self.assertRegex(answer["id"], r"^LOCAL-\d{8}$")
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(first["title"], "Archive lists the newest note first")
        with open(first["description_file"], encoding="utf-8") as kept:
            self.assertEqual(kept.read().strip(), TEXT.strip())
        self.assertFalse(self.file.exists(), "the next pasted ticket writes a new file")
        self.assertEqual(jira_keys(first["id"]), [])

    def test_no_number_wins_over_a_key_in_the_text(self) -> None:
        self.assertTrue(self.paste("--no-id", text="ABC-12 is not its number")["id"].startswith("LOCAL-"))

    def test_the_number_the_developer_gives_is_used_whatever_its_format(self) -> None:
        self.assertEqual(self.paste("--id", "#45")["id"], "#45")

    def test_an_empty_or_missing_text_is_refused(self) -> None:
        self.file.write_text(" \n", encoding="utf-8")
        missing = self.folder / "missing.md"
        self.assertIn("is empty", self.refused("run", "--description-file", str(self.file)))
        self.assertIn("missing.md", self.refused("run", "--description-file", str(missing)))
        self.assertIn("--description-file", self.refused("run", "--no-id"))

    def test_a_ticket_with_an_id_and_no_text_is_as_before(self) -> None:
        with shell(**VSCODE):
            answer = cli("run", "--target", self.target, "--id", "ABC-1", "--title", "T")
        self.assertEqual(answer["status"], "llm")
        self.assertNotIn("description_file", answer)

    def test_a_long_first_line_is_cut_at_a_word(self) -> None:
        title = pasted_ticket.title_of("# " + "archive " * 40, None)
        self.assertLessEqual(len(title), pasted_ticket.TITLE_LIMIT)
        self.assertTrue(title.endswith("archive"))


class WholeTextTests(PastedCase):
    def begin(self) -> tuple[dict, dict]:
        answer = self.paste("--no-id")
        with shell(**VSCODE):
            return answer, cli("start", "--target", self.target, "--id", answer["id"], "--title", answer["title"],
                               "--description-file", answer["description_file"])

    def test_the_run_holds_the_whole_text_and_reads_no_tracker(self) -> None:
        answer, started = self.begin()
        run = self.folder / answer["id"]
        self.assertGreater(len(TEXT), 8000)
        self.assertIn(TEXT, (run / "ticket-source.md").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((run / "ticket-spec.json").read_text())["ticket"]["description"], TEXT)
        self.assertIsNone(started["ticket_source"]["tracker"])
        self.assertIn("read no tracker", started["ticket_source"]["how"])

    def test_continuing_needs_only_the_id(self) -> None:
        answer, _ = self.begin()
        with shell(**VSCODE):
            cli("start", "--target", self.target, "--id", answer["id"])
        ticket = json.loads((self.folder / answer["id"] / "ticket-spec.json").read_text())["ticket"]
        self.assertEqual((ticket["title"], ticket["description"]), (answer["title"], TEXT))

    def test_a_new_id_with_no_title_is_still_refused(self) -> None:
        self.assertIn("--title", self.refused("start", "--id", "ABC-9"))

    def prestart(self, **given) -> list[str]:
        calls: list[list[str]] = []

        def fake(args, timeout=0):
            calls.append(args)
            return 0, {}

        with mock.patch.object(driver, "fetch_ticket", side_effect=AssertionError("read a tracker")):
            driver.prestart(self.root, "LOCAL-1", "Title", cli=fake, host=driver.Host(self.root), say=lambda _: None, **given)
        return next(args for args in calls if args[0] == "start")

    def test_the_driver_passes_the_file_on_and_never_looks_for_a_local_id_in_a_tracker(self) -> None:
        with self.assertRaises(driver.Stop) as stopped:
            self.prestart()
        self.assertIn("--description-file", stopped.exception.why)
        file = self.folder / "text.md"
        file.write_text(TEXT, encoding="utf-8")
        start = self.prestart(description_file=file)
        self.assertEqual(start[start.index("--description-file") + 1], str(file))
        self.assertIn(TEXT, (self.folder / "LOCAL-1" / "ticket-source.md").read_text(encoding="utf-8"))

    def test_the_background_driver_gets_the_file(self) -> None:
        launched: list[list[str]] = []
        popen = subprocess.Popen

        def record(argv, *args, **options):
            if "--serve" not in argv:
                return popen(argv, *args, **options)
            launched.append(argv)
            return mock.Mock(pid=1)

        with mock.patch("subprocess.Popen", side_effect=record), mock.patch.object(driver, "installed", return_value=True):
            self.assertEqual(self.paste("--no-id", "--detach", env={"CLAUDECODE": "1"})["status"], "started")
        argv = launched[0]
        kept = argv[argv.index("--description-file") + 1]
        self.assertRegex(kept, r"pasted-LOCAL-\d+\.md$")
        self.assertRegex(argv[argv.index("--id") + 1], r"^LOCAL-")

    def test_a_start_that_was_blocked_says_how_to_go_again_on_the_same_ticket(self) -> None:
        launched: list[list[str]] = []
        popen = subprocess.Popen

        def blocked(argv, *args, **options):
            if "--serve" not in argv:
                return popen(argv, *args, **options)
            launched.append(argv)
            ticket = argv[argv.index("--id") + 1]
            (self.folder / f"driver-{ticket}.json").write_text(json.dumps({"ended": "blocked", "why": "Setup"}))
            return mock.Mock(pid=1)

        claude = {"CLAUDECODE": "1"}
        with mock.patch("subprocess.Popen", side_effect=blocked), mock.patch.object(driver, "installed", return_value=True):
            first = self.paste("--no-id", env=claude)
            self.assertEqual(first["ended"], "blocked")
            self.assertIn("--description-file", first["then"])
            with shell(**claude):
                again = cli("run", "--target", self.target, "--id", first["id"], "--description-file", first["description_file"])
        self.assertEqual((again["id"], again["description_file"]), (first["id"], first["description_file"]))
        for flag in ("--id", "--title", "--description-file"):
            self.assertEqual(*[argv[argv.index(flag) + 1] for argv in launched], flag)
        with open(first["description_file"], encoding="utf-8") as kept:
            self.assertEqual(kept.read().strip(), TEXT.strip())


if __name__ == "__main__":
    unittest.main()

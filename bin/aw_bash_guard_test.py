import io
import json
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aw_bash_guard  # noqa: E402


def event(command: str, background: bool = False, agent: str = "aw-implementer") -> dict:
    return {"tool_name": "Bash", "agent_type": agent,
            "tool_input": {"command": command, "run_in_background": background}}


class GuardTests(unittest.TestCase):
    def test_a_background_wait_loop_is_refused(self) -> None:
        for command in ("until [ -s /tmp/x.output ]; do sleep 5; done; tail -40 /tmp/x.output",
                        "while [ ! -f out.xml ]; do\n  sleep 10\ndone"):
            self.assertIn("background loop", aw_bash_guard.verdict(event(command, background=True)) or "")

    def test_a_foreground_loop_and_a_plain_background_command_pass(self) -> None:
        self.assertIsNone(aw_bash_guard.verdict(event("until [ -f a ]; do sleep 1; done")))
        self.assertIsNone(aw_bash_guard.verdict(event("./gradlew :app:testDebugUnitTest > g.log 2>&1", background=True)))
        self.assertIsNone(aw_bash_guard.verdict(event("python3 ~/.ai/bin/android-workflow pr wait --target T", background=True)))

    def test_pgrep_and_pkill_with_f_are_refused_anywhere(self) -> None:
        for command in ('while pgrep -f "android-workflow gate" >/dev/null; do sleep 10; done',
                        "pkill -f gradlew", "pgrep -fl GradleWrapperMain"):
            self.assertIn("pgrep -f", aw_bash_guard.verdict(event(command)) or "")
        self.assertIsNone(aw_bash_guard.verdict(event("pgrep java")))

    def test_only_the_workflow_agents_are_checked(self) -> None:
        self.assertIsNone(aw_bash_guard.verdict(event("pkill -f gradlew", agent="general-purpose")))
        self.assertIsNone(aw_bash_guard.verdict({"tool_name": "Bash", "tool_input": {"command": "pkill -f x"}}))
        self.assertIsNone(aw_bash_guard.verdict({**event("pkill -f x"), "tool_name": "Read"}))

    def test_main_blocks_with_exit_2_and_passes_bad_input(self) -> None:
        stdin, err = sys.stdin, io.StringIO()
        try:
            sys.stdin = io.StringIO(json.dumps(event("pkill -f gradlew")))
            with redirect_stderr(err):
                self.assertEqual(aw_bash_guard.main(), 2)
            self.assertIn("Refused", err.getvalue())
            sys.stdin = io.StringIO("not json")
            self.assertEqual(aw_bash_guard.main(), 0)
        finally:
            sys.stdin = stdin


if __name__ == "__main__":
    unittest.main()

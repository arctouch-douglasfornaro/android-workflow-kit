"""A ticket driven from a GitHub Copilot chat: which host it is and who
runs the loop."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import driver
from android_workflow.cli import agent_host

HOST_KEYS = ("CLAUDECODE", "CURSOR_AGENT", "CURSOR_TRACE_ID", "GEMINI_CLI", "AI_AGENT", "ANDROID_WORKFLOW_HOST",
             "ANDROID_WORKFLOW_DRIVER_HOST", "ANDROID_WORKFLOW_ORCHESTRATOR_MODE", "ANTIGRAVITY_AGENT")
VSCODE = {"AI_AGENT": "github_copilot_vscode_agent", "COPILOT_CLI": "1", "COPILOT_AGENT_SESSION_ID": "chat-1"}


def shell(**values: str):
    """The environment of a command an agent runs: only `values` say which agent it is."""
    kept = {key: value for key, value in os.environ.items()
            if key not in HOST_KEYS and not key.startswith(("CODEX_", "COPILOT_", "GEMINI_", "ANTIGRAVITY"))}
    return mock.patch.dict(os.environ, {**kept, **values}, clear=True)


class HostTests(unittest.TestCase):
    def host(self, **values: str) -> str | None:
        with shell(**values):
            return agent_host()

    def test_a_copilot_chat_is_recognized_in_vs_code_and_in_copilot_cli(self) -> None:
        self.assertEqual(self.host(**VSCODE), "copilot")
        self.assertEqual(self.host(COPILOT_CLI="1"), "copilot")
        self.assertEqual(self.host(COPILOT_AGENT_SESSION_ID="x"), "copilot")
        self.assertEqual(self.host(AI_AGENT="github_copilot_vscode_agent"), "copilot")
        self.assertIsNone(self.host(COPILOT_HOME="/home/dev/.copilot"))  # a setting, not a chat

    def test_claude_and_codex_inside_vs_code_are_not_copilot(self) -> None:
        self.assertEqual(self.host(CLAUDECODE="1", **VSCODE), "claude")
        self.assertEqual(self.host(CODEX_THREAD_ID="t", **VSCODE), "codex")
        self.assertEqual(self.host(CODEX_CI="1", AI_AGENT="github_copilot_vscode_agent"), "codex")

    def test_an_api_key_of_the_developer_does_not_hide_copilot_and_still_names_codex_alone(self) -> None:
        self.assertEqual(self.host(CODEX_API_KEY="k", **VSCODE), "copilot")
        self.assertEqual(self.host(CODEX_API_KEY="k"), "codex")

    def test_the_forced_host_wins(self) -> None:
        self.assertEqual(self.host(ANDROID_WORKFLOW_HOST="cursor", **VSCODE), "cursor")
        self.assertEqual(self.host(ANDROID_WORKFLOW_HOST="copilot"), "copilot")


class ModeTests(unittest.TestCase):
    def mode(self, configured: dict | None = None, host: str | None = None, **values: str) -> str:
        with shell(**values), mock.patch.object(driver, "config", return_value=configured or {}):
            return driver.mode(Path("/app"), host)

    def test_only_a_copilot_chat_runs_the_loop_itself_by_default(self) -> None:
        self.assertEqual(self.mode(**VSCODE), "llm")
        for values in ({}, {"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}, {"CURSOR_AGENT": "1"}):
            self.assertEqual(self.mode(**values), "driver", values)

    def test_what_the_developer_configured_wins(self) -> None:
        self.assertEqual(self.mode({"mode": "driver"}, **VSCODE), "driver")
        self.assertEqual(self.mode({"mode": "llm"}, CLAUDECODE="1"), "llm")
        self.assertEqual(self.mode(ANDROID_WORKFLOW_ORCHESTRATOR_MODE="driver", **VSCODE), "driver")
        self.assertEqual(self.mode(host="codex", **VSCODE), "driver")
        self.assertEqual(self.mode(ANDROID_WORKFLOW_DRIVER_HOST="claude", **VSCODE), "driver")
        with self.assertRaisesRegex(ValueError, "auto, driver or llm"):
            self.mode({"mode": "other"})


if __name__ == "__main__":
    unittest.main()

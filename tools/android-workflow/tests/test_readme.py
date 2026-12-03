"""The CLI README documents every command the parser accepts and every key of DEFAULT_CONFIG."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"

import argparse
import re
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import cli

README = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")


def _subcommands() -> list[str]:
    """The parser's top-level commands, read from the parser itself rather than from the source text."""
    names: list[str] = []
    real = argparse._SubParsersAction.add_parser

    def spy(self, name, **kwargs):
        if self.dest == "command":
            names.append(name)
        return real(self, name, **kwargs)

    with mock.patch.object(argparse._SubParsersAction, "add_parser", spy), \
            mock.patch.object(argparse.ArgumentParser, "parse_args", side_effect=SystemExit(0)):
        try:
            cli.main(["--help"])
        except SystemExit:
            pass
    return names


def _leaves(config: dict, prefix: str = "") -> list[str]:
    keys: list[str] = []
    for key, value in config.items():
        path = f"{prefix}.{key}" if prefix else key
        keys += _leaves(value, path) if isinstance(value, dict) and value else [path]
    return keys


class ReadmeTests(unittest.TestCase):
    def test_every_command_has_a_row(self):
        table = README.split("## Commands", 1)[1].split("\n## ", 1)[0]
        rows = " ".join(line.split("|")[1] for line in table.splitlines() if line.startswith("| `"))
        documented = set(re.findall(r"`([a-z][a-z-]*)", rows))
        names = _subcommands()
        self.assertGreater(len(names), 20)
        self.assertEqual([], [name for name in names if name not in documented])

    def test_every_default_config_key_is_documented(self):
        missing = []
        for key in _leaves(cli.DEFAULT_CONFIG):
            head, _, last = key.rpartition(".")
            # `module_commands.compile` may be written once as `module_commands.compile` / `.unit_tests`.
            if f"`{key}`" not in README and not (head and f"`{head}." in README and f"`.{last}`" in README):
                missing.append(key)
        self.assertEqual([], missing)


if __name__ == "__main__":
    unittest.main()

"""The Android CLI probe: commands and subcommands read from the CLI's help, cached per binary."""

from __future__ import annotations

import os
import stat
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import android_cli

ROOT_HELP = """Usage: android [-Vhv] [--sdk=PARAM] [COMMAND]
  -h, --help       Shows the help message for the specified command
Commands:
  help        Shows the help information for a specified command
  layout      Returns the layout tree of an app
  preview     Renders Jetpack Compose @Preview functions to PNG images and
              optionally exports component tree JSON files
  screen      Captures and inspects the screen of a connected Android device or
              emulator
"""
PREVIEW_HELP = """Usage: android preview [-h] [COMMAND]
Options:
  -h, --help       Shows the help message for the specified command
Commands:
  list     Lists available Jetpack Compose @Preview functions in a target
  render   Builds a target and renders its Jetpack Compose @Preview functions to
           PNG images
"""
LAYOUT_HELP = """Usage: android layout [-dhp] [--device=PARAM]
Options:
      --flat          Returns a flat list instead of a tree
"""


def _fake_cli(folder: Path, root_for_screen: bool) -> Path:
    """An `android` script that answers --help like the real CLI (1.1 prints the root help for `screen`)."""
    (folder / "root.txt").write_text(ROOT_HELP)
    (folder / "preview.txt").write_text(PREVIEW_HELP)
    (folder / "layout.txt").write_text(LAYOUT_HELP)
    screen = "root.txt" if root_for_screen else "layout.txt"
    script = folder / "android"
    script.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        d="{folder}"
        case "$1" in
          --version) echo "1.1.1234"; exit 0;;
          --help) cat "$d/root.txt"; exit 0;;
          preview) cat "$d/preview.txt"; exit 0;;
          layout) cat "$d/layout.txt"; exit 0;;
          screen) cat "$d/{screen}"; exit 0;;
        esac
        exit 2
    """))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


class AndroidCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-cli-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.state = self.tmp / "state"
        patches = [mock.patch.dict(os.environ, {"ANDROID_WORKFLOW_STATE_HOME": str(self.state),
                                                "PATH": f"{self.bin}{os.pathsep}/usr/bin:/bin"})]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_not_installed(self):
        result = android_cli.info()
        self.assertFalse(result["installed"])
        self.assertFalse(android_cli.has("screen", "capture"))

    def test_reads_commands_and_subcommands(self):
        _fake_cli(self.bin, root_for_screen=False)
        result = android_cli.info()
        self.assertEqual("1.1.1234", result["version"])
        self.assertEqual(["list", "render"], result["commands"]["preview"])
        self.assertEqual([], result["commands"]["layout"])
        self.assertNotIn("help", result["commands"])
        self.assertTrue(android_cli.has("preview", "render"))
        self.assertFalse(android_cli.has("profiler"))

    def test_root_help_fallback_is_not_a_subcommand_list(self):
        _fake_cli(self.bin, root_for_screen=True)
        self.assertEqual([], android_cli.info()["commands"]["screen"])

    def test_cache_is_reused_until_the_binary_changes(self):
        script = _fake_cli(self.bin, root_for_screen=False)
        self.assertFalse(android_cli.info()["cached"])
        self.assertTrue(android_cli.info()["cached"])
        script.write_text(script.read_text() + "\n# updated\n")
        self.assertFalse(android_cli.info()["cached"])
        self.assertFalse(android_cli.info(refresh=True)["cached"])


if __name__ == "__main__":
    unittest.main()

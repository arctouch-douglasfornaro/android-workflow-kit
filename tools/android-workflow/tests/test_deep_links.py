from __future__ import annotations

import os

os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))

import tempfile
import unittest
from pathlib import Path

from android_workflow import deep_links
from android_workflow.flows import scaffold
from android_workflow.replay import launch_then_link
import test_decide
from test_parallel_runs import own_tests

MAP = """# Feature map

## Surfaces

| Surface | Entry | How to reach | Deep link | Selectors | Prerequisites | Source |
|---|---|---|---|---|---|---|
| Notes list | MainActivity | 1. Cold launch → `notes_list` visible | | `notes_list`, `note_row` | none | `app/Main.kt:1` |
| Note detail | NoteDetailActivity | 1. Cold launch → `notes_list` 2. tap the first `note_row` | `notes://note/1` (`adb shell am start -a android.intent.action.VIEW -d notes://note/1`) | `note_detail`, `note_detail_title` | note 1 | `app/Detail.kt:1` |
| Profile | ProfileActivity | 1. deep link | https://example.com/user/{username} | `profile_header` | signed in | `app/Profile.kt:1` |
| Paywall | PaywallActivity | 1. deep link | https://example.com/upgrade | `paywall_title` | free account | `app/Paywall.kt:1` |
"""

TAPPING = """appId: com.notes.app.debug
---
# aw-ac: AC1
- launchApp:
    stopApp: true
- tapOn:
    id: "note_row"
    index: 0
- extendedWaitUntil:
    visible:
      id: "note_detail"
    timeout: 15000
- startRecording: note-detail-edited
- tapOn: "Edit"
- stopRecording
"""


def write_map(home: Path) -> None:
    (home / ".ai").mkdir(parents=True, exist_ok=True)
    (home / ".ai" / "feature-map.md").write_text(MAP, encoding="utf-8")


class DeepLinkCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="aw-links-"))
        write_map(self.home)
        self.surfaces = deep_links.linked_surfaces(self.home)

    def test_the_map_lists_only_surfaces_with_a_link_and_which_ones_a_flow_may_open(self) -> None:
        by_name = {row["surface"]: row for row in self.surfaces}
        self.assertEqual(sorted(by_name), ["Note detail", "Paywall", "Profile"])
        self.assertEqual(by_name["Note detail"]["link"], "notes://note/1")  # not the adb command after it
        self.assertEqual(by_name["Note detail"]["selectors"], ["note_detail", "note_detail_title"])
        self.assertTrue(by_name["Note detail"]["rewritable"])
        self.assertFalse(by_name["Paywall"]["rewritable"])  # https may open the browser
        self.assertFalse(by_name["Profile"]["rewritable"])  # placeholder

    def test_a_flow_that_taps_to_a_linked_screen_starts_from_the_link(self) -> None:
        result = deep_links.check(TAPPING, self.surfaces)
        assert result is not None
        self.assertTrue(result["rewritten"])
        self.assertEqual((result["surface"], result["link"]), ("Note detail", "notes://note/1"))
        self.assertEqual(result["replaced"], ["tapOn"])
        text = result["text"]
        self.assertTrue(text.startswith("appId: com.notes.app.debug\n---\n# aw-ac: AC1\n- launchApp:\n    stopApp: true\n"))
        self.assertNotIn("note_row", text.split("openLink", 1)[1])  # no tap left before the screen
        # the first screen is waited on (the tapped selector) before the link, the screen after it
        self.assertLess(text.index('id: "note_row"'), text.index('- openLink: "notes://note/1"'))
        self.assertLess(text.index("openLink"), text.index('id: "note_detail"'))
        self.assertIn("- startRecording: note-detail-edited\n- tapOn: \"Edit\"\n- stopRecording\n", text)
        self.assertEqual(deep_links.check(text, self.surfaces), None)  # once is enough
        flow = self.home / "rewritten.yaml"
        flow.write_text(text, encoding="utf-8")
        self.assertIsNone(launch_then_link(flow))  # the replay does not refuse it

    def test_a_wait_the_flow_already_has_on_the_first_screen_is_kept(self) -> None:
        flow = TAPPING.replace("- tapOn:\n", "- extendedWaitUntil:\n    visible:\n      id: notes_list\n"
                               "    timeout: 30000\n- tapOn:\n", 1)
        result = deep_links.check(flow, self.surfaces)
        assert result is not None
        self.assertEqual(result["replaced"], ["extendedWaitUntil", "tapOn"])
        self.assertEqual(result["text"].count("notes_list"), 1)
        self.assertNotIn('id: "note_row"', result["text"])

    def test_an_assert_on_arrival_gets_a_wait_before_it(self) -> None:
        flow = ("appId: x\n---\n- launchApp\n- tapOn: \"First note\"\n- assertVisible:\n    id: note_detail_title\n"
                "- takeScreenshot: detail\n")
        text = deep_links.check(flow, self.surfaces)["text"]  # type: ignore[index]
        self.assertIn('- extendedWaitUntil:\n    visible:\n      text: "First note"', text)
        self.assertIn('- openLink: "notes://note/1"\n- extendedWaitUntil:\n    visible:\n      id: "note_detail_title"', text)
        self.assertIn("- assertVisible:\n    id: note_detail_title\n- takeScreenshot: detail", text)

    def test_flows_left_alone(self) -> None:
        cases = {
            "already a link": TAPPING.replace("- tapOn:\n    id: \"note_row\"\n    index: 0\n",
                                              "- openLink: notes://note/1\n"),
            "no tap before the screen": "appId: x\n---\n- launchApp\n- extendedWaitUntil:\n    visible:\n      id: note_detail\n",
            "a capture while navigating": "appId: x\n---\n- launchApp\n- takeScreenshot: home\n- tapOn: Note\n"
                                          "- assertVisible:\n    id: note_detail\n",
            "a screen without a link": "appId: x\n---\n- launchApp\n- tapOn: Settings\n- assertVisible:\n    id: notes_list\n",
            "the taps are the AC": "# aw-taps: AC2 is that tapping a row opens it\n" + TAPPING,
            "no launch in this file": "appId: x\n---\n- runFlow: _nav.yaml\n- tapOn: Note\n- assertVisible:\n    id: note_detail\n",
        }
        for name, flow in cases.items():
            with self.subTest(name):
                self.assertIsNone(deep_links.check(flow, self.surfaces))

    def test_a_link_the_cli_cannot_open_is_reported_and_the_flow_kept(self) -> None:
        for selector, reason in (("paywall_title", "http(s)"), ("profile_header", "placeholder")):
            with self.subTest(selector):
                flow = f"appId: x\n---\n- launchApp\n- tapOn: Upgrade\n- assertVisible:\n    id: {selector}\n"
                result = deep_links.check(flow, self.surfaces)
                assert result is not None
                self.assertFalse(result["rewritten"])
                self.assertIn(reason, result["reason"])
                self.assertNotIn("text", result)

    def test_prefer_rewrites_helpers_too_and_reports_each_flow(self) -> None:
        folder = self.home / "flows"
        folder.mkdir()
        (folder / "_nav.yaml").write_text(TAPPING, encoding="utf-8")
        (folder / "settings.yaml").write_text("appId: x\n---\n- runFlow: _nav.yaml\n", encoding="utf-8")
        found = deep_links.prefer(folder, self.home)
        self.assertEqual([(item["flow"], item["rewritten"]) for item in found], [("_nav.yaml", True)])
        self.assertIn("openLink", (folder / "_nav.yaml").read_text(encoding="utf-8"))
        self.assertEqual(deep_links.prefer(folder, self.home), [])
        self.assertEqual(deep_links.prefer(folder, self.home / "no-map"), [])


@own_tests
class ScaffoldDeepLinkTests(test_decide.RunTests):
    def plan(self, recipe: str) -> None:
        self.start("--level", "express")
        (self.rundir / "plan.md").write_text(f"## Plan\n\nNavigation recipe:\n{recipe}\n\n## Tests\n", encoding="utf-8")

    def test_a_recipe_to_a_linked_surface_starts_the_nav_from_the_link(self) -> None:
        write_map(self.root)
        self.plan("1. Open the Note detail.\n2. Capture `note-detail-edited`.")
        scaffold(self.root, {"device": {"application_id": "com.notes.app.debug"}})
        nav = (self.rundir / "media/flows/_nav.yaml").read_text(encoding="utf-8")
        self.assertIn('- openLink: "notes://note/1"\n- extendedWaitUntil:\n    visible:\n      id: "note_detail"', nav)
        self.assertNotIn("TODO", nav)  # nothing left for the agent to fill
        self.assertIn('- extendedWaitUntil:\n    visible:\n      id: "notes_list"\n    timeout: 30000\n- openLink', nav)

    def test_the_first_screen_falls_back_to_the_cold_launch_row(self) -> None:
        write_map(self.root)
        text = (self.root / ".ai/feature-map.md").read_text(encoding="utf-8")
        text = text.replace("1. Cold launch → `notes_list` 2. tap the first `note_row`", "1. Cold launch 2. tap the first row")
        text = text.replace("| Notes list | MainActivity | 1. Cold launch → `notes_list` visible |",
                            "| Notes list | MainActivity | Cold launch |")
        (self.root / ".ai/feature-map.md").write_text(text, encoding="utf-8")
        self.assertEqual(deep_links.linked_surfaces(self.root)[0]["first_screen"], "notes_list")

    def test_an_https_link_is_named_but_not_opened(self) -> None:
        write_map(self.root)
        self.plan("1. Open the Paywall.\n2. Capture `paywall-shown`.")
        scaffold(self.root, {})
        nav = (self.rundir / "media/flows/_nav.yaml").read_text(encoding="utf-8")
        self.assertNotIn("- openLink", nav)
        self.assertIn("https://example.com/upgrade", nav)
        self.assertIn("# TODO 1. Open the Paywall.", nav)

    def test_without_a_map_the_nav_is_the_recipe(self) -> None:
        self.plan("1. Open the Note detail.\n2. Capture `note-detail-edited`.")
        scaffold(self.root, {})
        nav = (self.rundir / "media/flows/_nav.yaml").read_text(encoding="utf-8")
        self.assertNotIn("openLink:", nav)
        self.assertIn("# TODO 1. Open the Note detail.", nav)


if __name__ == "__main__":
    unittest.main()

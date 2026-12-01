"""Video evidence: the capture decided per AC, flows recorded by the emulator and cut by Maestro's step
times, the device's look restored, clips shown as players in the PR."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
os.environ["ANDROID_WORKFLOW_NO_OPEN"] = "1"

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from android_workflow import pr_media, video

FFMPEG = video.ffmpeg_path()


def clip(path: Path, seconds: float, size: str = "320x640") -> Path:
    """A synthetic recording (a moving test pattern) like the emulator console writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size={size}:rate=10",
                    "-c:v", "libvpx-vp9", "-b:v", "200k", str(path)], check=True, timeout=120)
    return path


def duration(path: Path) -> float:
    probe = Path(FFMPEG).with_name("ffprobe")
    return float(subprocess.run([str(probe), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                                 str(path)], capture_output=True, text=True).stdout.strip())


class DecisionTests(unittest.TestCase):
    def test_behavior_is_video_the_look_of_a_state_is_still_events_are_events(self) -> None:
        cases = {
            "Tapping Save shows a confirmation toast": "video",
            "Ao tocar em Salvar, a lista volta para o topo": "video",
            "Offline, the error banner offers Retry and retrying loads the list": "video",
            "The title uses the brand color": "still",
            "O ícone de favorito tem 24dp": "still",
            "Logs the analytics event set_created once": "events",
            "Plays the pronunciation audio": "events",
            "The feature works as described": "video",  # on doubt, a clip
            "Opening note 1 shows Edited on Nov 14, 2023 under the title": "still",  # a state, once open
            "Tapping a note opens its detail": "video",
            "The Clear button shows only while the field has text": "video",
        }
        for text, kind in cases.items():
            self.assertEqual(video.infer_evidence(text), kind, text)
        self.assertEqual(video.infer_evidence("Tapping Save shows a toast", "render"), "none")
        self.assertEqual(video.infer_evidence("anything", "unit"), "none")

    def test_the_planner_marks_win_and_a_behavior_marked_still_warns(self) -> None:
        spec = {"acceptance_criteria": ["Tapping Save closes the sheet", "The title is bold"],
                "evidence": ["still", "still"]}
        plan = video.evidence_plan(spec)
        self.assertEqual(plan["by_ac"], {"AC1": "still", "AC2": "still"})
        self.assertFalse(plan["inferred"])
        self.assertEqual(len(plan["warnings"]), 1)
        self.assertIn("AC1", plan["warnings"][0])
        state = video.evidence_plan({"acceptance_criteria": ["Opening a done task shows Completed under the title"],
                                     "evidence": ["still"]})
        self.assertNotIn("warnings", state)  # one state reached by opening it: no warning
        inferred = video.evidence_plan({"acceptance_criteria": spec["acceptance_criteria"], "proofs": ["device", "render"]})
        self.assertEqual((inferred["by_ac"], inferred["video_ac"]), ({"AC1": "video", "AC2": "none"}, ["AC1"]))


class FlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="aw-video-"))

    def test_prepare_turns_recording_steps_into_markers_next_to_the_flow(self) -> None:
        flow = self.dir / "save-happy.yaml"
        flow.write_text("appId: x\n---\n# aw-ac: AC1\n- runFlow: _nav.yaml\n- startRecording: save-happy\n"
                        "- tapOn: \"Save\"\n- stopRecording\n- assertVisible: \"Saved\"\n", encoding="utf-8")
        prepared = video.prepare(flow)
        self.assertEqual(prepared, self.dir / "_aw-rec-save-happy.yaml")  # `_`: never a flow of its own
        text = prepared.read_text(encoding="utf-8")
        self.assertIn("- evalScript: ${'aw-rec start save-happy'}", text)
        self.assertIn("- evalScript: ${'aw-rec stop'}", text)
        self.assertNotIn("startRecording", text)
        self.assertIn("- runFlow: _nav.yaml", text)  # helpers still resolve from the same folder
        self.assertEqual(video.original_name(prepared), "save-happy.yaml")
        mapped = self.dir / "m.yaml"
        mapped.write_text("appId: x\n---\n- startRecording:\n    path: clips/m-clip.mp4\n- tapOn: a\n- stopRecording\n",
                          encoding="utf-8")
        self.assertIn("aw-rec start m-clip", video.prepare(mapped).read_text(encoding="utf-8"))
        still = self.dir / "s.yaml"
        still.write_text("appId: x\n---\n- takeScreenshot: s\n", encoding="utf-8")
        self.assertIsNone(video.prepare(still))
        video.clean_prepared(self.dir)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["m.yaml", "s.yaml", "save-happy.yaml"])

    def test_marks_read_maestro_step_times_and_an_open_clip_ends_at_the_last_step(self) -> None:
        folder = self.dir / "out" / "2026-12-01_1" / "flow"
        folder.mkdir(parents=True)

        def step(kind: str, at: int, script: str | None = None) -> dict:
            body = {"scriptString": script} if script else {}
            return {"command": {kind: body}, "metadata": {"status": "COMPLETED", "timestamp": at, "duration": 100}}

        (folder / "commands.json").write_text(json.dumps([
            step("evalScriptCommand", 10_000, "${'aw-rec start a'}"), step("tapOnElementCommand", 11_000),
            step("evalScriptCommand", 12_000, "${'aw-rec stop'}"),
            step("evalScriptCommand", 13_000, "${'aw-rec start b'}"), step("assertConditionCommand", 15_000),
        ]), encoding="utf-8")
        found = video.marks(self.dir / "out")
        self.assertEqual([(c["name"], c["start"], c["stop"]) for c in found], [("a", 10.0, 12.0), ("b", 13.0, None)])
        self.assertAlmostEqual(found[1]["end"], 15.1)

    def test_aw_ac_names_the_ac_and_ignores_the_placeholder(self) -> None:
        flow = self.dir / "f.yaml"
        flow.write_text("# aw-ac: AC1, ac3\n", encoding="utf-8")
        self.assertEqual(video.flow_acs(flow), ["AC1", "AC3"])
        flow.write_text("# aw-ac: TODO the AC this clip proves (e.g. AC1, AC3)\n", encoding="utf-8")
        self.assertEqual(video.flow_acs(flow), [])

    def test_missing_and_unmapped_video_ac(self) -> None:
        flows, after = self.dir / "flows", self.dir / "after"
        flows.mkdir()
        after.mkdir()
        recorded = flows / "save.yaml"
        recorded.write_text("# aw-ac: AC1\n- startRecording: save\n- stopRecording\n", encoding="utf-8")
        stills = flows / "list.yaml"
        stills.write_text("# aw-ac: AC2\n- takeScreenshot: list\n", encoding="utf-8")
        plan = {"video_ac": ["AC1", "AC2", "AC3"]}
        declared = {"save.yaml": ["save"], "list.yaml": ["list"]}
        result = video.missing_videos(plan, [recorded, stills], declared, after)
        self.assertEqual([(m["flow"], m["ac"]) for m in result["video_missing"]], [("save.yaml", "AC1"), ("list.yaml", "AC2")])
        self.assertIn("records nothing", result["video_missing"][1]["why"])
        self.assertEqual(result["video_unmapped"], ["AC3"])
        (after / "save.mp4").write_bytes(b"x")
        result = video.missing_videos(plan, [recorded, stills], declared, after)
        self.assertEqual([m["flow"] for m in result["video_missing"]], ["list.yaml"])
        self.assertEqual(video.missing_videos({"video_ac": []}, [recorded], declared, after), {})


class LookTests(unittest.TestCase):
    def test_demo_mode_and_touches_are_restored_as_they_were(self) -> None:
        calls: list[list[str]] = []
        values = {("system", "show_touches"): "0", ("global", "sysui_demo_allowed"): "null"}

        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            calls.append(command[3:])
            out = values.get((command[6], command[7]), "") if command[4:6] == ["settings", "get"] else ""
            return subprocess.CompletedProcess(command, 0, out, "")

        with mock.patch.object(video, "_adb", return_value="adb"), mock.patch("subprocess.run", side_effect=run), \
                mock.patch("time.sleep"):
            with video.DeviceLook("emulator-5554", {}):
                pass
        flat = [" ".join(c) for c in calls]
        self.assertIn("shell settings put system show_touches 1", flat)
        self.assertTrue(any("com.android.systemui.demo -e command clock -e hhmm 1200" in c for c in flat))
        self.assertIn("shell settings put system show_touches 0", flat)  # back to what it was
        self.assertIn("shell settings delete global sysui_demo_allowed", flat)  # it did not exist
        self.assertTrue(any(c.endswith("-e command exit") for c in flat))

    def test_config_turns_either_off(self) -> None:
        with mock.patch("subprocess.run") as run:
            video.DeviceLook("emulator-5554", {"demo_mode": False, "show_touches": False}).apply().restore()
        run.assert_not_called()

    def test_host_recording_only_on_an_emulator_with_ffmpeg(self) -> None:
        with mock.patch.object(video, "ffmpeg_path", return_value="/x/ffmpeg"):
            self.assertTrue(video.host_recording("emulator-5554", {}))
            self.assertFalse(video.host_recording("R5CT1234", {}))
            self.assertFalse(video.host_recording("emulator-5554", {"host_recording": False}))
        with mock.patch.object(video, "ffmpeg_path", return_value=None):
            self.assertFalse(video.host_recording("emulator-5554", {}))


@unittest.skipUnless(FFMPEG, "ffmpeg is not installed")
class CutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="aw-cut-"))

    def test_a_clip_is_cut_by_time_and_joined_across_segments(self) -> None:
        t0 = time.time()
        first = clip(self.dir / "segment-001.webm", 4)
        second = clip(self.dir / "segment-002.webm", 4)
        segments = [(t0, first), (t0 + 4, second)]
        one = self.dir / "one.mp4"
        self.assertTrue(video.cut(segments, t0 + 1, t0 + 2, one))
        self.assertAlmostEqual(duration(one), 1 + video.LEAD_SECONDS + video.TAIL_SECONDS, delta=0.35)
        both = self.dir / "both.mp4"
        self.assertTrue(video.cut(segments, t0 + 3, t0 + 6, both))  # no length limit: segments are joined
        self.assertAlmostEqual(duration(both), 3 + video.LEAD_SECONDS + video.TAIL_SECONDS, delta=0.5)
        self.assertFalse(video.cut(segments, t0 + 2, t0 + 1, self.dir / "none.mp4"))

    def test_clips_for_keeps_the_failure_video(self) -> None:
        t0 = time.time()
        segment = clip(self.dir / "rec" / "segment-001.webm", 5)
        folder = self.dir / "flow"
        (folder / "x").mkdir(parents=True)
        (folder / "x" / "commands.json").write_text(json.dumps([
            {"command": {"evalScriptCommand": {"scriptString": "${'aw-rec start save'}"}},
             "metadata": {"timestamp": int((t0 + 1) * 1000), "duration": 10}},
            {"command": {"tapOnElementCommand": {}}, "metadata": {"timestamp": int((t0 + 2) * 1000), "duration": 500}},
        ]), encoding="utf-8")
        made = video.clips_for(folder, [(t0, segment)], passed=False)
        self.assertEqual([Path(p).name for p in made["clips"]], ["save.mp4"])
        self.assertEqual([Path(p).name for p in made["failures"]], ["failure-save.mp4"])

    def test_taps_from_the_maestro_log_are_drawn_in_the_clip(self) -> None:
        from datetime import datetime

        folder = self.dir / "flow" / "2026-12-01_1"
        folder.mkdir(parents=True)
        now = datetime.now().replace(microsecond=0)
        stamp = now.strftime("%H:%M:%S") + ".250"
        log = folder / "maestro.log"
        log.write_text(f"{stamp} [ INFO] maestro.Maestro.hierarchyBasedTap-ogj28Uc: Tapping at (100, 200) using "
                       "hierarchy based logic for wait\n", encoding="utf-8")
        found = video.touches(self.dir / "flow")
        self.assertEqual([(x, y) for _, x, y in found], [(100, 200)])
        self.assertAlmostEqual(found[0][0], now.timestamp() + 0.25, delta=0.01)
        t0 = time.time()
        segment = clip(self.dir / "seg.webm", 3)
        plain, drawn = self.dir / "plain.mp4", self.dir / "drawn.mp4"
        self.assertTrue(video.cut([(t0, segment)], t0 + 0.5, t0 + 2, plain))
        self.assertTrue(video.cut([(t0, segment)], t0 + 0.5, t0 + 2, drawn, [(t0 + 1, 100, 200)]))
        self.assertNotEqual(plain.read_bytes(), drawn.read_bytes())

    def test_contact_sheet(self) -> None:
        source = clip(self.dir / "c.webm", 3)
        sheet = self.dir / "sheet.png"
        made = video.contact_sheet(source, sheet)
        self.assertTrue(sheet.is_file())
        self.assertEqual(made["frames"], 6)


class PlayerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="aw-player-"))
        for relative in ("before/save.mp4", "after/save.mp4", "after/list.png"):
            path = self.dir / "media" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(relative.encode())
        self.body = "### Screenshots\n\nScreen | Before | After\n---|---|---\n"

    def test_an_uploaded_clip_is_a_player_in_its_cell(self) -> None:
        text, _ = pr_media.apply(self.dir, self.body, {"surfaces": ["ui"]}, upload=True)
        self.assertIn("[save after (video)](media/after/save.mp4)", text)  # first: gh --attach uploads it
        # gh wrote one clip as a link and the other as a bare URL
        live = text.replace("media/before/save.mp4", "https://github.com/user-attachments/assets/b-1") \
            .replace("[save after (video)](media/after/save.mp4)", "https://github.com/user-attachments/assets/a-1")
        self.assertEqual(set(pr_media.record(self.dir, live)), {"before/save.mp4", "after/save.mp4"})
        inline = pr_media.videos_inline(self.dir, live)
        self.assertIn('save | <video src="https://github.com/user-attachments/assets/b-1" controls></video> | '
                      '<video src="https://github.com/user-attachments/assets/a-1" controls></video>', inline)
        # the next deliver writes the players itself and keeps them as the workflow's own row
        again, _ = pr_media.apply(self.dir, inline, {"surfaces": ["ui"]}, upload=True)
        self.assertEqual(again.count("<video "), 2)
        self.assertEqual(again.count("save |"), 1)
        self.assertEqual(pr_media.videos_inline(self.dir, again), again)


if __name__ == "__main__":
    unittest.main()

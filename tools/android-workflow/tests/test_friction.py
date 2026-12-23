"""Friction: the agents' own gripes and the digest of what their transcript shows, carried into the retro."""

from __future__ import annotations

import os
import tempfile

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", tempfile.mkdtemp(prefix="aw-office-"))
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", tempfile.mkdtemp(prefix="aw-state-"))
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
os.environ["ANDROID_WORKFLOW_NO_USAGE"] = "1"

import itertools
import json
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from android_workflow import friction, retro, usage
from test_retro import App, write

IDS = itertools.count(1)


def iso(when: float) -> str:
    return datetime.fromtimestamp(when, timezone.utc).isoformat().replace("+00:00", "Z")


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Path(tempfile.mkdtemp(prefix="aw-retro-"))
        patcher = mock.patch.dict(os.environ, {retro.STORE_ENV: str(self.store)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = App()
        self.addCleanup(self.app.close)
        self.run_dir = self.app.development()

    def stored(self) -> dict:
        [path] = sorted((self.store / "runs").glob("*.json"))
        return json.loads(path.read_text(encoding="utf-8"))


class GripeTests(Base):
    def test_gripe_is_scrubbed_kept_and_becomes_a_signal(self) -> None:
        result = friction.gripe(self.app.root, "device", "instructions_unclear",
                                "aw-device.md never says how to reach ZebraCheckoutScreen for jane@example.com (ZN-42)",
                                step="navigating to the changed surface in Zebrapp",
                                fix="a line in aw-device.md: try the feature map route before exploring", cost_turns=6)
        self.assertEqual(result["status"], "kept")
        record = self.stored()
        [kept] = record["gripes"]
        for leaked in ("Zebra", "jane", "ZN-42"):
            self.assertNotIn(leaked, json.dumps(kept))
        self.assertEqual(kept["cost_turns"], 6)
        self.assertIn("gripe.device.instructions_unclear", record["signals"])
        files, agents = retro.targets_for("gripe.device.instructions_unclear")
        self.assertEqual(agents, ["aw-device"])

    def test_the_same_gripe_is_counted_and_limits_hold(self) -> None:
        friction.gripe(self.app.root, "planner", "tool_gap", "no command lists the modules")
        again = friction.gripe(self.app.root, "planner", "tool_gap", "No command lists the modules")
        self.assertEqual((again["status"], again["seen"]), ("counted", 2))
        for index in range(friction.MAX_PER_STAGE - 1):
            self.assertEqual(friction.gripe(self.app.root, "planner", "other", f"gripe {index}")["status"], "kept")
        self.assertEqual(friction.gripe(self.app.root, "planner", "other", "one more")["status"], "refused")
        self.assertEqual(friction.gripe(self.app.root, "reviewer", "other", "another stage")["status"], "kept")
        with self.assertRaises(ValueError):
            friction.gripe(self.app.root, "zebra", "other", "x")

    def test_report_shows_gripes_and_turns_lost(self) -> None:
        friction.gripe(self.app.root, "device", "tool_gap", "no wait command after a deep link", fix="add one",
                       cost_turns=4)
        data = retro.report(minimum=1)
        [entry] = [item for item in data["candidates"] if item["signal"] == "gripe.device.tool_gap"]
        self.assertEqual(entry["turns_lost"], 4)
        self.assertIn("(fix: add one)", entry["gripes"][0])


class DigestTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.home = Path(tempfile.mkdtemp(prefix="aw-claude-"))
        patcher = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home), "CODEX_HOME": str(self.home / "codex")})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("ANDROID_WORKFLOW_NO_USAGE", None)
        self.addCleanup(os.environ.__setitem__, "ANDROID_WORKFLOW_NO_USAGE", "1")
        usage._CACHE.clear()
        self.start = time.time() - 1000
        metrics = json.loads((self.run_dir / "stage-metrics.json").read_text(encoding="utf-8"))
        metrics["stages"]["T7"] = {"running_since": self.start}
        write(self.run_dir / "stage-metrics.json", metrics)

    def transcript(self, events: list[tuple[float, str, dict]]) -> None:
        folder = self.home / "projects" / "-app" / "session" / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"agent-a{next(IDS)}.jsonl"
        path.with_suffix(".meta.json").write_text(json.dumps({"agentType": "aw-device"}), encoding="utf-8")
        lines = [{"type": "user", "timestamp": iso(self.start + 1),
                  "message": {"role": "user", "content": f"RUN={self.run_dir.resolve()}"}}]
        for when, kind, block in events:
            role = "assistant" if kind == "use" else "user"
            lines.append({"type": role, "timestamp": iso(self.start + when),
                          "message": {"role": role, "content": [block],
                                      **({"usage": {"input_tokens": 10, "output_tokens": 5}} if role == "assistant" else {})}})
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    @staticmethod
    def use(tool_id: str, name: str, **arguments) -> dict:
        return {"type": "tool_use", "id": tool_id, "name": name, "input": arguments}

    @staticmethod
    def result(tool_id: str, text: str = "ok", error: bool = False) -> dict:
        return {"type": "tool_result", "tool_use_id": tool_id, "content": text, **({"is_error": True} if error else {})}

    def test_digest_counts_errors_repeats_rereads_and_waits(self) -> None:
        events = []
        for index in range(4):  # the same failing command four times
            events += [(10 + index * 10, "use", self.use(f"b{index}", "Bash", command="maestro test flow.yaml")),
                       (12 + index * 10, "result", self.result(f"b{index}", "Exit code 1 timeout", error=True))]
        for index in range(3):
            events += [(60 + index, "use", self.use(f"r{index}", "Read", file_path="/kit/aw-device.md")),
                       (60.5 + index, "result", self.result(f"r{index}"))]
        events += [(100, "use", self.use("w", "Bash", command="adb wait-for-device")), (400, "result", self.result("w")),
                   (410, "use", self.use("d", "Bash", command="rm -rf build")),
                   (411, "result", self.result("d", "Permission to use Bash has been denied.", error=True))]
        self.transcript(events)
        result = friction.digest(self.app.root, "device")
        self.assertEqual(result["status"], "ok")
        counts = result["counts"]
        self.assertEqual((counts["tool_errors"], counts["repeated_commands"], counts["reread_files"],
                          counts["long_waits"], counts["denied"]), (5, 3, 1, 1, 1))
        self.assertIn("4× maestro test flow.yaml", result["details"]["repeated_commands"])
        self.assertIn("tool_errors", result["next"])
        # Kept once per round even when the round's `completed` digests it again.
        friction.auto_digest(self.app.root, self.run_dir, "T7", self.start)
        retro.capture(self.app.root, agent_dir=self.run_dir)
        record = self.stored()
        self.assertEqual(record["friction"]["device"]["tool_errors"], 5)
        self.assertEqual(record["friction"]["device"]["rounds"], 1)
        self.assertNotIn("maestro", json.dumps(record))  # only counts reach the record
        for signal in ("friction.device.tool_errors", "friction.device.repeated_commands", "friction.device.denied"):
            self.assertIn(signal, record["signals"])
        self.assertNotIn("friction.device.long_waits", record["signals"])  # one wait is under the threshold

    def test_no_transcript_is_unavailable(self) -> None:
        self.assertEqual(friction.digest(self.app.root, "device")["status"], "unavailable")
        with self.assertRaises(ValueError):
            friction.digest(self.app.root, "gate")

    def test_the_gripe_rules_come_back_with_and_without_a_transcript(self) -> None:
        self.transcript([(10, "use", self.use("a", "Bash", command="ls")), (11, "result", self.result("a"))])
        found = friction.digest(self.app.root, "device")
        self.assertEqual(found["status"], "ok")
        for stage in ("device", "implementer", "media"):  # the last two have no transcript
            rules = (found if stage == "device" else friction.digest(self.app.root, stage))["gripe_rules"]
            self.assertIn(f"--target {self.app.root} --stage {stage} --cause", rules["command"])
            for cause in retro.NOTE_CAUSES:
                self.assertIn(cause, rules["command"])
            self.assertIn("stale feature-map row", rules["keep_one_when"])
            self.assertIn("at most 3", rules["keep_one_when"])
            self.assertIn("never the app", rules["write_about"])
            self.assertIn("more generically once", rules["write_about"])
            self.assertIn("your own slip", rules["not_a_gripe"])
            self.assertIn("Gripes: none", rules["report"])

    def test_every_agent_points_to_the_rules_of_its_own_stage(self) -> None:
        agents = Path(__file__).resolve().parents[3] / "skills/android-workflow/agents"
        for path in agents.glob("aw-*.md"):
            stage = path.stem[len("aw-"):].replace("-", "_")
            text = path.read_text(encoding="utf-8")
            self.assertIn(f"`CLI retro digest --target TARGET --stage {stage}", text, path.name)
            self.assertIn("gripe_rules", friction.digest(self.app.root, stage), path.name)

    def test_codex_calls_skip_the_forked_history(self) -> None:
        path = self.home / "rollout.jsonl"
        lines = [
            {"type": "session_meta", "ordinal": 0, "payload": {"subagent_history_start_ordinal": 2}},
            {"type": "response_item", "ordinal": 1, "timestamp": iso(self.start + 5),
             "payload": {"type": "function_call", "call_id": "p", "name": "exec_command", "arguments": '{"cmd": "x"}'}},
            {"type": "response_item", "ordinal": 2, "timestamp": iso(self.start + 6),
             "payload": {"type": "function_call", "call_id": "c", "name": "exec_command", "arguments": '{"cmd": "gradle"}'}},
            {"type": "response_item", "ordinal": 3, "timestamp": iso(self.start + 7),
             "payload": {"type": "function_call_output", "call_id": "c", "output": "Process exited with code 1"}},
        ]
        path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        calls = friction._calls_codex(path, self.start)
        self.assertEqual([(call["what"], call["error"]) for call in calls], [("gradle", True)])


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import os

# Commands start the office watcher for a live run; tests never leave background processes behind.
os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
# The one office every app publishes to: a throwaway folder, never the developer's own.
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
# The developer's own emulator may be connected; tests never ask adb.
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
# Machine-wide state (build slots, device leases, base checkouts): a throwaway folder, never the developer's.
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
# Nothing a command captures at its end (`retro.auto_capture`) reads this machine: not the developer's
# transcripts (seconds per capture, and their data) nor `pmset -g log`. Tests of those set their own.
os.environ.setdefault("CLAUDE_CONFIG_DIR", __import__("tempfile").mkdtemp(prefix="aw-claude-"))
os.environ.setdefault("CODEX_HOME", __import__("tempfile").mkdtemp(prefix="aw-codex-"))
os.environ.setdefault("AW_HOST_SLEEP", "0")

import json
import re
import shutil
import subprocess
import tempfile
from unittest import mock
import unittest
from pathlib import Path

from android_workflow import office
from android_workflow.cli import (
    bootstrap,
    build_project_config,
    configure,
    find_pr_template,
    finish_run,
    infer_surfaces,
    main,
    read_json,
    resume,
    route_for,
    run,
    strip_agent_attribution,
    source_fingerprint,
    validate_artifact,
)
from android_workflow.paths import KIT_ROOT, SKILL_DIR, cache_dir, run_dir


def artifacts(root: Path, ticket_id: str) -> Path:
    return run_dir(root, ticket_id)


def approve_review(root: Path) -> int:
    (run_dir(root) / "review.json").write_text(
        json.dumps({"schema_version": 1, "status": "approved", "blocking": [], "concerns": [], "suggestions": []}),
        encoding="utf-8",
    )
    return main(["log", "--target", str(root), "--stage", "T6", "--status", "completed", "--note", "approved"])


def pass_gate(root: Path) -> None:
    """A green gate for the current source, for tests about what happens after the gate."""
    path = run_dir(root) / "gate-report.json"
    report = read_json(path)
    report.update({"status": "passed", "fingerprint": source_fingerprint(root)})
    path.write_text(json.dumps(report), encoding="utf-8")


def finish_verified(root: Path, **kwargs: object) -> dict:
    pass_gate(root)
    return finish_run(root, **kwargs)


def implement(root: Path, body: str = "fun empty() = Unit\n") -> str:
    relative = "app/src/main/java/com/example/ProfileScreen.kt"
    (root / relative).write_text(f"package com.example\nclass ProfileScreen\n{body}", encoding="utf-8")
    (run_dir(root) / "implementation-notes.md").write_text(
        "# Decisions\n\nEmpty state helper.\n\n# Trade-offs\n\n# Out of scope\n\n# Assumptions\n",
        encoding="utf-8",
    )
    main(["log", "--target", str(root), "--stage", "T4", "--status", "completed", "--file", relative])
    return relative

_TMP = Path(__file__).resolve().parent / "_tmp"


class AndroidProject:
    def __enter__(self) -> Path:
        _TMP.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=_TMP)
        root = Path(self.temp.name)
        (root / "settings.gradle.kts").write_text(
            'include(":app", ":core:domain")\n', encoding="utf-8"
        )
        (root / "gradle/wrapper").mkdir(parents=True)
        (root / "gradle/wrapper/gradle-wrapper.properties").write_text(
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.10-bin.zip\n",
            encoding="utf-8",
        )
        (root / "app/src/main/java/com/example").mkdir(parents=True)
        (root / "app/src/test/java/com/example").mkdir(parents=True)
        (root / "app/build.gradle.kts").write_text(
            """
            plugins {
              id("com.android.application") version "8.7.0"
              id("org.jetbrains.kotlin.android") version "2.0.20"
            }
            android { compileSdk = 35; defaultConfig { minSdk = 24; targetSdk = 35 } }
            dependencies { implementation(project(":core:domain")) }
            """,
            encoding="utf-8",
        )
        (root / "core/domain").mkdir(parents=True)
        (root / "core/domain/build.gradle.kts").write_text("", encoding="utf-8")
        (root / "app/src/main/java/com/example/ProfileScreen.kt").write_text(
            "package com.example\nclass ProfileScreen\n", encoding="utf-8"
        )
        (root / "app/src/test/java/com/example/ProfileScreenTest.kt").write_text(
            "package com.example\nclass ProfileScreenTest\n", encoding="utf-8"
        )
        return root

    def __exit__(self, *_: object) -> None:
        self.temp.cleanup()


class DetectionTests(unittest.TestCase):
    def test_detects_versions_modules_graph_and_tests(self) -> None:
        with AndroidProject() as root:
            config = build_project_config(root)

        detected = config["detected"]
        self.assertEqual(detected["versions"]["gradle"], "8.10")
        self.assertEqual(detected["versions"]["agp"], "8.7.0")
        self.assertEqual(detected["versions"]["kotlin"], "2.0.20")
        self.assertEqual(detected["modules"], [":app", ":core:domain"])
        self.assertEqual(detected["module_graph"][":app"], [":core:domain"])
        self.assertEqual(detected["tests"]["unit_roots"], ["app/src/test"])

    def test_overrides_replace_detected_defaults_without_losing_siblings(self) -> None:
        with AndroidProject() as root:
            overrides = root / "overrides.json"
            overrides.write_text(
                json.dumps({"commands": {"build": "./gradlew customBuild"}, "device": {"application_id": "com.example"}}),
                encoding="utf-8",
            )
            config = configure(root, overrides)

        self.assertEqual(config["commands"]["build"], "./gradlew customBuild")
        self.assertEqual(config["commands"]["unit_tests"], "./gradlew testDebugUnitTest")
        self.assertEqual(config["device"]["application_id"], "com.example")


class SchemaTests(unittest.TestCase):
    def test_missing_required_field_is_reported(self) -> None:
        schema = SKILL_DIR / "artifacts.schema.json"
        errors = validate_artifact("ticket-spec.json", {"schema_version": 1}, schema)
        self.assertIn("missing required field: ticket", errors)

class RoutingTests(unittest.TestCase):
    def test_plan_and_device_are_conditional(self) -> None:
        simple = route_for("feature", "low", "low", ["domain"])
        risky_ui = route_for("bug", "low", "low", ["ui"])
        self.assertNotIn("T3", simple)
        self.assertNotIn("T7", simple)
        self.assertIn("T3", risky_ui)
        self.assertIn("T7", risky_ui)

    def test_bug_without_reproduction_stops_in_plan(self) -> None:
        with AndroidProject() as root:
            state = run(root, {"id": "BUG-1", "title": "Profile crash", "type": "bug"})

        self.assertEqual(state["status"], "escalated")
        self.assertEqual(state["stages"]["T3"]["reason"], "bug_reproduction_missing")

    def test_run_localizes_once_and_stops_for_the_host(self) -> None:
        with AndroidProject() as root:
            state = run(
                root,
                {
                    "id": "APP-1",
                    "title": "Change ProfileScreen",
                    "type": "feature",
                    "acceptance_criteria": ["Profile is updated"],
                },
            )
            change_set = read_json(artifacts(root, "APP-1") / "change-set-map.json")
            log = (artifacts(root, "APP-1") / "stage-log.md").read_text(encoding="utf-8")
            schema = SKILL_DIR / "artifacts.schema.json"
            spec_errors = validate_artifact(
                "ticket-spec.json", read_json(artifacts(root, "APP-1") / "ticket-spec.json"), schema,
            )

        self.assertEqual(state["status"], "awaiting_host")
        self.assertEqual(state["current_stage"], "T4")
        self.assertEqual(state["stages"]["T4"]["reason"], "host_must_implement")
        self.assertEqual(change_set["candidate_files"][0]["path"], "app/src/main/java/com/example/ProfileScreen.kt")
        self.assertIn("| Implementer | awaiting_host |", log)
        self.assertNotIn("(T4)", log)
        self.assertEqual(spec_errors, [])

    def test_business_question_pauses_and_resume_uses_answer(self) -> None:
        with AndroidProject() as root:
            state = run(
                root,
                {
                    "id": "APP-2",
                    "title": "Apply eligibility",
                    "type": "feature",
                    "business_questions": [
                        {"id": "eligibility", "question": "What is the eligibility rule?"}
                    ],
                },
            )
            self.assertEqual(state["status"], "paused")
            self.assertEqual(state["pending_question"]["id"], "eligibility")

            resumed = resume(root, "eligibility", "Users with an active contract")
            persisted = read_json(artifacts(root, "APP-2") / "run-state.json")
            persisted_spec = read_json(artifacts(root, "APP-2") / "ticket-spec.json")

        self.assertEqual(resumed["status"], "awaiting_host")
        self.assertEqual(persisted["answers"]["eligibility"], "Users with an active contract")
        self.assertEqual(
            persisted_spec["business_questions"][0]["answer"], "Users with an active contract"
        )

    def test_answers_go_to_their_own_question_in_any_order_and_can_be_corrected(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "APP-3", "title": "Apply eligibility", "type": "feature", "business_questions": [
                {"id": "q1", "question": "Which users?"}, {"id": "q2", "question": "Which screen?"}]})
            second = resume(root, "q2", "Note list")
            self.assertEqual(second["last_answer"], {"id": "q2", "question": "Which screen?", "answer": "Note list"})
            self.assertEqual(second["pending_question"]["id"], "q1")
            with self.assertRaises(ValueError):
                resume(root, "q2", "Home")  # already answered
            corrected = resume(root, "q2", "Home", correct=True)
            self.assertEqual(corrected["answers"]["q2"], "Home")
            done = resume(root, "q1", "Admins")
        self.assertEqual(done["status"], "awaiting_host")
        self.assertEqual(done["answers"], {"q1": "Admins", "q2": "Home"})


class HostDrivenTests(unittest.TestCase):
    def test_finish_rejects_stub_without_source_diff(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "APP-5", "title": "Change ProfileScreen", "type": "chore"})
            with self.assertRaises(ValueError) as raised:
                finish_verified(root)
        self.assertIn("Implementer incomplete", str(raised.exception))

    def test_host_implements_then_finish(self) -> None:
        with AndroidProject() as root:
            state = run(root, {"id": "APP-6", "title": "Change ProfileScreen", "type": "chore"})
            self.assertEqual(state["status"], "awaiting_host")
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text("package com.example\nclass ProfileScreen\nfun empty() = Unit\n", encoding="utf-8")
            (artifacts(root, "APP-6") / "implementation-notes.md").write_text(
                "# Decisions\n\nEmpty state helper.\n\n# Trade-offs\n\n# Out of scope\n\n# Assumptions\n",
                encoding="utf-8",
            )
            relative = "app/src/main/java/com/example/ProfileScreen.kt"
            log_code = main(
                ["log", "--target", str(root), "--stage", "T4", "--status", "completed", "--file", relative]
            )
            approve_review(root)
            pass_gate(root)
            code = main(["finish", "--target", str(root)])
            finished = read_json(artifacts(root, "APP-6") / "run-state.json")
            log = (artifacts(root, "APP-6") / "stage-log.md").read_text(encoding="utf-8")
            pr_body = (artifacts(root, "APP-6") / "pr-description.md").read_text(encoding="utf-8")

        self.assertEqual(log_code, 0)
        self.assertEqual(code, 0)
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["stages"]["T4"]["status"], "completed")
        self.assertIn("ProfileScreen.kt", "".join(finished["stages"]["T4"]["files"]))
        self.assertIn("| Implementer | completed |", log)
        self.assertNotRegex(log, r"\bT\d\b")
        self.assertIn("Change ProfileScreen", pr_body)
        self.assertNotIn("Verification not performed", pr_body)
        self.assertNotIn("Reviewer notes", pr_body)

    def test_every_host_points_at_the_source_of_truth(self) -> None:
        try:
            from tomllib import loads as load_toml  # Python 3.11+ also checks the TOML syntax
        except ImportError:
            def load_toml(text: str) -> dict:
                values = {key: json.loads(value) for key, value in re.findall(r'^(\w+) = (".*")$', text, re.M)}
                values["developer_instructions"] = text.split("'''")[1]
                return values

        roles = {}
        for path in sorted((SKILL_DIR / "agents").glob("aw-*.md")):
            header = path.read_text(encoding="utf-8").split("---\n")[1]
            meta = {}
            for line in header.splitlines():
                key, value = line.split(":", 1)
                value = value.strip()
                meta[key] = json.loads(value) if value.startswith('"') else value
            roles[meta["name"]] = meta
        self.assertEqual(set(roles), {"aw-setup", "aw-planner", "aw-tech-lead", "aw-implementer", "aw-reviewer", "aw-device", "aw-delivery", "aw-pr-watcher", "aw-media"})
        models = {"strong": "opus", "standard": "sonnet", "fast": "haiku"}
        efforts = {"strong": "high", "standard": "medium", "fast": "low"}
        codex_models = {"strong": "gpt-6.1-sol", "standard": "gpt-6.1-terra", "fast": "gpt-6-luna"}
        for host in (".claude", ".cursor", ".gemini"):
            extra = {"aw-conductor"} if host == ".claude" else set()  # the conductor runs on Claude Code only
            self.assertEqual({path.stem for path in (KIT_ROOT / host / "agents").glob("*.md")}, set(roles) | extra, host)
        conductor = (KIT_ROOT / ".claude/agents/aw-conductor.md").read_text(encoding="utf-8")
        self.assertIn("~/.ai/skills/android-workflow/conductor.md", conductor)
        self.assertNotIn("Agent", conductor.split("tools:", 1)[1].splitlines()[0])  # it never spawns
        self.assertEqual({path.stem for path in (KIT_ROOT / ".codex/agents").glob("*.toml")}, set(roles))
        for name, meta in roles.items():
            source = f"~/.ai/skills/android-workflow/agents/{name}.md"
            for host in (".claude", ".cursor", ".gemini"):
                text = (KIT_ROOT / host / "agents" / f"{name}.md").read_text(encoding="utf-8")
                self.assertIn(f"name: {name}\n", text)
                self.assertIn(f"description: {json.dumps(meta['description'], ensure_ascii=False)}\n", text, (host, name))
                self.assertIn(source, text)
            claude = (KIT_ROOT / ".claude/agents" / f"{name}.md").read_text(encoding="utf-8")
            self.assertIn(f"model: {models[meta['tier']]}\n", claude)
            self.assertIn(f"tools: {meta['tools']}\n", claude)
            self.assertIn("kind: local", (KIT_ROOT / ".gemini/agents" / f"{name}.md").read_text(encoding="utf-8"))
            codex = load_toml((KIT_ROOT / ".codex/agents" / f"{name}.toml").read_text(encoding="utf-8"))
            self.assertEqual((codex["name"], codex["description"]), (name, meta["description"]))
            self.assertEqual(codex["model_reasoning_effort"], efforts[meta["tier"]])
            # The Reviewer runs on the newest Sol, the model the panel's second Reviewer uses on Codex too.
            expected = "gpt-6.2-sol" if name == "aw-reviewer" else codex_models[meta["tier"]]
            self.assertEqual(codex["model"], expected, name)
            self.assertIn(source, codex["developer_instructions"])
        for host in (".claude", ".codex", ".cursor", ".gemini", ".agents"):
            for skill in ("android-workflow", "android-review", "device-driving"):
                link = KIT_ROOT / host / "skills" / skill
                self.assertTrue(link.is_symlink(), (host, skill))
                self.assertEqual(link.resolve(), (KIT_ROOT / "skills" / skill).resolve())
                self.assertTrue((link / "SKILL.md").is_file())

    def test_role_frontmatter_is_valid_yaml_scalars(self) -> None:
        for path in sorted((SKILL_DIR / "agents").glob("aw-*.md")):
            header = path.read_text(encoding="utf-8").split("---\n")[1]
            for line in header.splitlines():
                key, value = line.split(":", 1)
                value = value.strip()
                if ": " in value or value.startswith(("'", "{", "[")):
                    self.assertTrue(value.startswith('"'), (path.name, key))
                    json.loads(value)


class RunLayoutTests(unittest.TestCase):
    def test_bootstrap_writes_cache_and_gitignore(self) -> None:
        with AndroidProject() as root:
            bootstrap(root)
            ignore = (root / ".gitignore").read_text(encoding="utf-8")
            self.assertTrue((cache_dir(root) / "env.json").exists())
            self.assertTrue((cache_dir(root) / "repo-map.json").exists())
            self.assertIn(".ai/workflow/", ignore)

    def test_starting_a_ticket_again_drops_the_previous_verdicts(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "R-1", "title": "Change ProfileScreen", "type": "chore"})
            path = run_dir(root) / "gate-report.json"
            path.write_text(json.dumps({**read_json(path), "status": "failed"}), encoding="utf-8")
            approve_review(root)
            implement(root)  # an approved review of the same source is kept; see test_run_speedups
            state = run_dir(root) / "run-state.json"  # finished: starting it again is a new run
            state.write_text(json.dumps({**read_json(state), "status": "completed"}), encoding="utf-8")
            run(root, {"id": "R-1", "title": "Change ProfileScreen", "type": "chore"})
            gate = read_json(run_dir(root) / "gate-report.json")
            review = read_json(run_dir(root) / "review.json")
        self.assertEqual(gate["status"], "not_run")
        self.assertEqual(review["status"], "not_run")

    def test_second_ticket_keeps_first_run(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "APP-1", "title": "One", "type": "chore"})
            run(root, {"id": "APP-2", "title": "Two", "type": "chore"})
            first = read_json(artifacts(root, "APP-1") / "ticket-spec.json")
            second = read_json(artifacts(root, "APP-2") / "ticket-spec.json")
            pointer = read_json(root / ".ai/workflow/current.json")
        self.assertEqual(first["ticket"]["id"], "APP-1")
        self.assertEqual(second["ticket"]["id"], "APP-2")
        self.assertEqual(pointer["ticket_id"], "APP-2")

    def test_clean_removes_one_ticket(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "APP-1", "title": "One", "type": "chore"})
            run(root, {"id": "APP-2", "title": "Two", "type": "chore"})
            code = main(["clean", "--target", str(root), "--ticket", "APP-1"])
            self.assertEqual(code, 0)
            self.assertFalse(artifacts(root, "APP-1").exists())
            self.assertTrue((artifacts(root, "APP-2") / "ticket-spec.json").exists())

    def test_clean_without_a_ticket_removes_every_run(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "APP-1", "title": "One", "type": "chore"})
            run(root, {"id": "APP-2", "title": "Two", "type": "chore"})
            code = main(["clean", "--target", str(root)])
            self.assertEqual(code, 0)
            self.assertFalse(artifacts(root, "APP-1").exists())
            self.assertFalse(artifacts(root, "APP-2").exists())
            self.assertFalse((root / ".ai/workflow/current.json").exists())

    def test_locate_skips_idea_and_weak_words(self) -> None:
        with AndroidProject() as root:
            (root / "generated").mkdir()
            (root / "generated/workspace.xml").write_text(
                "<project>notification shows note title</project>\n",
                encoding="utf-8",
            )
            (root / "app/src/main/java/com/example/Notifications.kt").write_text(
                "package com.example\nclass Notifications\n",
                encoding="utf-8",
            )
            (root / "app/src/main/java/com/example/Opener.kt").write_text(
                "package com.example\n// when the user opens this\nclass Opener\n",
                encoding="utf-8",
            )
            run(
                root,
                {
                    "id": "N-1",
                    "title": "Notification shows the note title when the user is away",
                    "type": "chore",
                },
            )
            change_set = read_json(artifacts(root, "N-1") / "change-set-map.json")
            spec = read_json(artifacts(root, "N-1") / "ticket-spec.json")
            paths = [item["path"] for item in change_set["candidate_files"]]
            self.assertNotIn("generated/workspace.xml", paths)
            self.assertFalse(any("Opener.kt" in path for path in paths))
            self.assertTrue(any("Notifications.kt" in path for path in paths))
            self.assertLessEqual(len(paths), 12)
            self.assertIn("notifications", spec["surfaces"])
            self.assertIn("T7", spec["route"])

    def test_locate_searches_for_a_word_that_can_name_a_file(self) -> None:
        for number, (title, name) in enumerate((
            ("Plus shows twice", "PlusBadge"), ("Smarter search is slow", "SmarterSearch"),
        )):
            with self.subTest(title=title), AndroidProject() as root:
                (root / f"app/src/main/java/com/example/{name}.kt").write_text(
                    f"package com.example\nclass {name}\n", encoding="utf-8"
                )
                run(root, {"id": f"N-{number}", "title": title, "type": "bug"})
                change_set = read_json(artifacts(root, f"N-{number}") / "change-set-map.json")
                word = title.split()[0].lower()
                found = {Path(item["path"]).stem: item["matched_terms"] for item in change_set["candidate_files"]}
                self.assertIn(word, found.get(name, []))

    def test_a_common_word_of_the_title_does_not_cost_a_look_only_change_its_express_level(self) -> None:
        for number, title in enumerate(("Small color change in ProfileHeader", "Correct the ProfileHeader color")):
            with self.subTest(title=title), AndroidProject() as root:
                source = root / "app/src/main/java/com/example"
                (source / "ProfileHeader.kt").write_text("package com.example\nclass ProfileHeader\n", encoding="utf-8")
                for card in range(4):
                    (source / f"Card{card}.kt").write_text(
                        "package com.example\n// correct\nval style = typography.bodySmall\n", encoding="utf-8")
                run(root, {"id": f"N-{number}", "title": title, "type": "chore", "risk": "low", "complexity": "low"})
                change_set = read_json(artifacts(root, f"N-{number}") / "change-set-map.json")
                self.assertEqual([Path(item["path"]).stem for item in change_set["candidate_files"]], ["ProfileHeader"])
                self.assertEqual(read_json(artifacts(root, f"N-{number}") / "ticket-spec.json")["level"], "express")

    def test_a_ticket_that_names_only_an_analytics_vendor_is_analytics_work(self) -> None:
        for vendor in ("Amplitude", "Mixpanel", "PostHog", "AppsFlyer", "mParticle", "RudderStack", "CleverTap",
                       "Countly", "Matomo"):
            with self.subTest(vendor=vendor):
                self.assertEqual(infer_surfaces({"title": f"Send the note's length to {vendor}"}), ["analytics"])
        for title in ("Show a segment of the list", "Firebase login fails", "Adjust the heap size"):
            with self.subTest(title=title):
                self.assertNotIn("analytics", infer_surfaces({"title": title}))

    def test_finish_keeps_host_pr_body(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "APP-7", "title": "Change ProfileScreen", "type": "chore"})
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text("package com.example\nclass ProfileScreen\nfun empty() = Unit\n", encoding="utf-8")
            folder = artifacts(root, "APP-7")
            (folder / "implementation-notes.md").write_text(
                "# Decisions\n\nEmpty state helper.\n\n# Trade-offs\n\n# Out of scope\n\n# Assumptions\n",
                encoding="utf-8",
            )
            (folder / "pr-description.md").write_text(
                "# Summary\n\nReal summary\n\n# Why\n\nBecause the note title was stale.\n\n"
                "# What changed\n\n- NoteScheduler owns the notification text.\n\n"
                "# Verification performed\n\n- Host tests.\n\n# Verification not performed\n\n- iOS device.\n\n"
                "# Visual evidence\n\nSee device-report.md.\n\n# Risks and assumptions\n\n- UTC dates only.\n\n"
                "# Reviewer notes\n\n- Check timezone tests.\n",
                encoding="utf-8",
            )
            relative = "app/src/main/java/com/example/ProfileScreen.kt"
            main(["log", "--target", str(root), "--stage", "T4", "--status", "completed", "--file", relative])
            approve_review(root)
            pass_gate(root)
            code = main(["finish", "--target", str(root)])
            body = (folder / "pr-description.md").read_text(encoding="utf-8")
            self.assertEqual(code, 0)
            self.assertIn("NoteScheduler owns the notification text", body)
            self.assertNotIn("See the diff and `implementation-notes.md`", body)

    def test_finish_keeps_short_host_body_without_invented_headings(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "APP-10", "title": "Change ProfileScreen", "type": "chore"})
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text("package com.example\nclass ProfileScreen\nfun empty() = Unit\n", encoding="utf-8")
            folder = artifacts(root, "APP-10")
            (folder / "implementation-notes.md").write_text(
                "# Decisions\n\nEmpty state helper.\n\n# Trade-offs\n\n# Out of scope\n\n# Assumptions\n",
                encoding="utf-8",
            )
            (folder / "pr-description.md").write_text(
                "Empty profile shows guidance instead of a blank list.\n",
                encoding="utf-8",
            )
            relative = "app/src/main/java/com/example/ProfileScreen.kt"
            main(["log", "--target", str(root), "--stage", "T4", "--status", "completed", "--file", relative])
            approve_review(root)
            pass_gate(root)
            code = main(["finish", "--target", str(root)])
            body = (folder / "pr-description.md").read_text(encoding="utf-8")
            self.assertEqual(code, 0)
            self.assertIn("Empty profile shows guidance", body)
            self.assertNotIn("# Summary", body)
            self.assertNotIn("Verification performed", body)

    def test_finish_keeps_repo_pr_template_headings(self) -> None:
        with AndroidProject() as root:
            (root / ".github").mkdir()
            (root / ".github/PULL_REQUEST_TEMPLATE.md").write_text(
                "## What\n\n\n## Test plan\n\n- [ ] Unit tests\n",
                encoding="utf-8",
            )
            run(root, {"id": "APP-11", "title": "Change ProfileScreen", "type": "chore"})
            spec = read_json(artifacts(root, "APP-11") / "ticket-spec.json")
            self.assertEqual(spec["pr_template"], ".github/PULL_REQUEST_TEMPLATE.md")
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text("package com.example\nclass ProfileScreen\nfun empty() = Unit\n", encoding="utf-8")
            folder = artifacts(root, "APP-11")
            (folder / "implementation-notes.md").write_text(
                "# Decisions\n\nEmpty state helper.\n\n# Trade-offs\n\n# Out of scope\n\n# Assumptions\n",
                encoding="utf-8",
            )
            (folder / "pr-description.md").write_text(
                "## What\n\nEmpty profile shows guidance.\n\n## Test plan\n\n- [x] Unit tests\n",
                encoding="utf-8",
            )
            relative = "app/src/main/java/com/example/ProfileScreen.kt"
            main(["log", "--target", str(root), "--stage", "T4", "--status", "completed", "--file", relative])
            approve_review(root)
            pass_gate(root)
            code = main(["finish", "--target", str(root)])
            body = (folder / "pr-description.md").read_text(encoding="utf-8")
            self.assertEqual(code, 0)
            self.assertIn("## What", body)
            self.assertIn("## Test plan", body)
            self.assertNotIn("# Why", body)
            self.assertNotIn("Reviewer notes", body)

    def test_finds_github_pr_template(self) -> None:
        with AndroidProject() as root:
            (root / ".github").mkdir()
            (root / ".github/PULL_REQUEST_TEMPLATE.md").write_text("## What\n", encoding="utf-8")
            self.assertEqual(find_pr_template(root), ".github/PULL_REQUEST_TEMPLATE.md")

    def test_finish_strips_agent_attribution_from_host_pr_body(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "APP-9", "title": "Change ProfileScreen", "type": "chore"})
            screen = root / "app/src/main/java/com/example/ProfileScreen.kt"
            screen.write_text("package com.example\nclass ProfileScreen\nfun empty() = Unit\n", encoding="utf-8")
            folder = artifacts(root, "APP-9")
            (folder / "implementation-notes.md").write_text(
                "# Decisions\n\nEmpty state helper.\n\n# Trade-offs\n\n# Out of scope\n\n# Assumptions\n",
                encoding="utf-8",
            )
            (folder / "pr-description.md").write_text(
                "# Summary\n\nReal summary\n\n# Why\n\nBecause the note title was stale.\n\n"
                "# What changed\n\n- NoteScheduler owns the notification text.\n\n"
                "# Verification performed\n\n- Host tests.\n\n# Verification not performed\n\n- iOS device.\n\n"
                "# Visual evidence\n\nSee device-report.md.\n\n# Risks and assumptions\n\n- UTC dates only.\n\n"
                "# Reviewer notes\n\n- Check timezone tests.\n\n"
                "Made with Cloud Code\n"
                "Co-Authored-By: Cloud Code <cloudcode@google.com>\n"
                "🤖 Generated with Claude Code\n",
                encoding="utf-8",
            )
            relative = "app/src/main/java/com/example/ProfileScreen.kt"
            main(["log", "--target", str(root), "--stage", "T4", "--status", "completed", "--file", relative])
            approve_review(root)
            pass_gate(root)
            code = main(["finish", "--target", str(root)])
            body = (folder / "pr-description.md").read_text(encoding="utf-8")
            self.assertEqual(code, 0)
            self.assertIn("NoteScheduler owns the notification text", body)
            self.assertNotIn("Cloud Code", body)
            self.assertNotIn("Co-Authored-By", body)
            self.assertNotIn("Generated with", body)
            self.assertNotIn("Claude Code", body)


class AttributionTests(unittest.TestCase):
    def test_strips_agent_footers_keeps_product_prose(self) -> None:
        text = (
            "NoteScheduler owns the notification text.\n"
            "The enum file is generated with buildSrc.\n"
            "Made with Cloud Code\n"
            "Co-Authored-By: Gemini <gemini@google.com>\n"
            "Co-Authored-By: Jane Doe <jane@example.com>\n"
            "Generated with [Claude Code](https://claude.com/claude-code)\n"
        )
        out = strip_agent_attribution(text)
        self.assertIn("NoteScheduler owns the notification text", out)
        self.assertIn("generated with buildSrc", out)
        self.assertIn("Jane Doe", out)
        self.assertNotIn("Cloud Code", out)
        self.assertNotIn("Gemini", out)
        self.assertNotIn("Claude Code", out)


class ProjectAttributionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="aw-attr-"))
        (self.root / ".ai").mkdir()
        self.env = {key: os.environ.pop(key) for key in list(os.environ)
                    if key in {"ANDROID_WORKFLOW_HOST", "AI_AGENT", "CLAUDECODE"} or key.startswith("CODEX_")}

    def tearDown(self) -> None:
        os.environ.pop("ANDROID_WORKFLOW_HOST", None)
        os.environ.update(self.env)
        shutil.rmtree(self.root, ignore_errors=True)

    def config(self, value: object) -> None:
        (self.root / ".ai" / "android-workflow.json").write_text(json.dumps({"attribution": value}), encoding="utf-8")

    def test_off_by_default_and_strips_agent_lines(self) -> None:
        from android_workflow.cli import attribution, with_footer, with_trailer

        os.environ["ANDROID_WORKFLOW_HOST"] = "claude"
        credit = attribution(self.root)
        self.assertFalse(credit["enabled"])
        self.assertEqual("Body\n", with_footer("Body\n\n🤖 Generated with [Claude Code](https://x)\n", credit["footer"]))
        self.assertEqual("APP-1: Fix\n", with_trailer("APP-1: Fix\n\nCo-Authored-By: Claude <a@b>\n", ""))

    def test_enabled_uses_the_host_line_once(self) -> None:
        from android_workflow.cli import attribution, with_footer, with_trailer

        self.config(True)
        os.environ["ANDROID_WORKFLOW_HOST"] = "claude"
        credit = attribution(self.root)
        body = with_footer("Body\n\n🤖 Generated with [Claude Code](https://old)\n", credit["footer"])
        self.assertEqual(1, body.count("Generated with"))
        self.assertEqual("Body\n\n🤖 Generated with Claude Code\n", body)  # no link
        message = with_trailer("APP-1: Fix\n\nCo-Authored-By: Gemini <g@g>\n", credit["trailer"])
        self.assertNotIn("Gemini", message)
        self.assertTrue(message.rstrip().endswith("Co-Authored-By: Claude <noreply@anthropic.com>"))
        os.environ["ANDROID_WORKFLOW_HOST"] = "codex"
        self.assertIn("Codex", attribution(self.root)["footer"])
        self.assertEqual("", attribution(self.root)["trailer"])

    def test_a_worktree_without_the_key_follows_the_main_checkout(self) -> None:
        from android_workflow.cli import attribution

        self.config(True)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.email=a@b", "-c", "user.name=a",
                        "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        worktree = self.root.parent / f"{self.root.name}-wt"
        subprocess.run(["git", "-C", str(self.root), "worktree", "add", "-q", str(worktree)], check=True)
        try:
            (worktree / ".ai").mkdir()
            (worktree / ".ai" / "android-workflow.json").write_text("{}", encoding="utf-8")
            os.environ["ANDROID_WORKFLOW_HOST"] = "claude"
            self.assertTrue(attribution(worktree)["enabled"])
            (worktree / ".ai" / "android-workflow.json").write_text(json.dumps({"attribution": False}), encoding="utf-8")
            self.assertFalse(attribution(worktree)["enabled"])
        finally:
            shutil.rmtree(worktree, ignore_errors=True)

    def test_custom_text_and_per_surface_switches(self) -> None:
        from android_workflow.cli import attribution

        self.config({"enabled": True, "text": "Made with AI assistance", "commit_trailer": "", "review": False})
        credit = attribution(self.root)
        self.assertEqual("Made with AI assistance", credit["footer"])
        self.assertEqual("", credit["trailer"])
        self.assertTrue(credit["pull_request"])
        self.assertFalse(credit["review"])

    def test_review_footer_is_posted_and_part_of_the_draft_id(self) -> None:
        from android_workflow.review import _draft_id, _review_body

        value = {"head": "abc", "event": "APPROVE", "body": "Looks good.", "comments": []}
        plain = _draft_id(value)
        value["footer"] = "🤖 Generated with Claude Code"
        self.assertNotEqual(plain, _draft_id(value))
        self.assertEqual("Looks good.\n\n" + value["footer"], _review_body(value))


class EvidenceTests(unittest.TestCase):
    PNG = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
        "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
    )

    def test_ingest_and_compare_before_with_after(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "OPS-1", "title": "Reminder", "type": "chore"})
            shot = root / "shade.png"
            shot.write_bytes(self.PNG)
            ingest = main(
                [
                    "evidence", "ingest", "--target", str(root),
                    "--phase", "before", "--name", "shade", "--file", str(shot),
                ]
            )
            after = main(
                [
                    "evidence", "ingest", "--target", str(root),
                    "--phase", "after", "--name", "shade", "--file", str(shot),
                ]
            )
            compare = main(
                ["evidence", "compare", "--target", str(root)]
            )
            before = artifacts(root, "OPS-1") / "media/before/shade.png"
            table = (artifacts(root, "OPS-1") / "media/compare.md").read_text(encoding="utf-8")
            self.assertEqual(ingest, 0)
            self.assertEqual(after, 0)
            self.assertEqual(compare, 0)
            self.assertTrue(before.is_file())
            self.assertIn("media/before/shade.png", table)
            self.assertIn("media/after/shade.png", table)

    def test_capture_writes_into_ticket_media(self) -> None:
        with AndroidProject() as root:
            fake = root / "fake-adb"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                f"PNG = bytes.fromhex({self.PNG.hex()!r})\n"
                "if 'devices' in sys.argv:\n"
                "    print('List of devices attached')\n"
                "    print('emulator-5554\\tdevice')\n"
                "    raise SystemExit(0)\n"
                "if 'screencap' in sys.argv:\n"
                "    sys.stdout.buffer.write(PNG)\n"
                "    raise SystemExit(0)\n"
                "raise SystemExit(1)\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            overrides = root / "overrides.json"
            overrides.write_text(json.dumps({"tools": {"adb": str(fake)}}), encoding="utf-8")
            configure(root, overrides)
            run(root, {"id": "APP-8", "title": "Change ProfileScreen", "type": "chore"})
            code = main(
                [
                    "evidence", "capture", "--target", str(root),
                    "--phase", "before", "--name", "home",
                ]
            )
            shot = artifacts(root, "APP-8") / "media/before/home.png"
            self.assertEqual(code, 0)
            self.assertTrue(shot.is_file())
            self.assertTrue(shot.read_bytes().startswith(b"\x89PNG"))


class VerificationTests(unittest.TestCase):
    def test_finish_requires_an_approved_review(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "V-1", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            with self.assertRaises(ValueError) as raised:
                finish_verified(root)
        self.assertIn("review.json is not approved", str(raised.exception))

    def test_approved_review_with_blocking_findings_is_not_approved(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "V-2", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            (run_dir(root) / "review.json").write_text(
                json.dumps({"schema_version": 1, "status": "approved", "blocking": [{"id": "B1"}],
                            "concerns": [], "suggestions": []}),
                encoding="utf-8",
            )
            main(["log", "--target", str(root), "--stage", "T6", "--status", "completed"])
            with self.assertRaises(ValueError) as raised:
                finish_verified(root)
        self.assertIn("not approved", str(raised.exception))

    def test_edit_after_review_makes_it_stale(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "V-3", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            approve_review(root)
            implement(root, "fun empty() = 1\n")
            with self.assertRaises(ValueError) as raised:
                finish_verified(root)
        self.assertIn("review is missing or stale", str(raised.exception))

    def test_edit_after_green_gate_makes_it_stale(self) -> None:
        true = shutil.which("true") or "/usr/bin/true"
        with AndroidProject() as root:
            overrides = root / "overrides.json"
            overrides.write_text(json.dumps({
                "commands": {"build": true, "unit_tests": true, "android_lint": true},
                "module_commands": {"compile": true, "unit_tests": true, "android_lint": true},
            }), encoding="utf-8")
            # Its own repository: inside the kit's, the gate would scan the kit's branch for secrets.
            git = ["git", "-C", str(root)]
            subprocess.run([*git, "init", "-q"], check=True)
            subprocess.run([*git, "add", "-A"], check=True)
            subprocess.run([*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"], check=True)
            configure(root, overrides)
            run(root, {"id": "V-4", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            self.assertEqual(main(["gate", "--target", str(root)]), 0)
            implement(root, "fun empty() = 2\n")
            approve_review(root)
            with self.assertRaises(ValueError) as raised:
                finish_run(root)
        self.assertIn("gate is stale", str(raised.exception))

    def test_required_device_blocks_finish_unless_skipped_with_reason(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "V-5", "title": "Change ProfileScreen button", "type": "chore"})
            implement(root)
            approve_review(root)
            with self.assertRaises(ValueError) as raised:
                finish_verified(root)
            state = finish_verified(root, skip_device="no device connected")
        self.assertIn("device-report.md is not PASS", str(raised.exception))
        self.assertEqual(state["stages"]["T7"]["reason"], "no device connected")

    def test_visual_ticket_needs_after_media(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "V-6", "title": "Change ProfileScreen button", "type": "chore"})
            implement(root)
            approve_review(root)
            (run_dir(root) / "device-report.md").write_text(
                "# Status\n\nPASS\n\n# Device\n\nPixel 8, API 35\n\n# Scenarios\n\n"
                + "- AC1: expected button, observed button.\n" * 12
                + "\n# Evidence\n\n- media/after/profile.png\n\n# Not verified\n\n- None.\n"
                + "\nMaestro: unavailable — the test machine has no Maestro\n",
                encoding="utf-8",
            )
            main(["log", "--target", str(root), "--stage", "T7", "--status", "completed"])
            with self.assertRaises(ValueError) as raised:
                finish_verified(root)
            after = run_dir(root) / "media/after"
            after.mkdir(parents=True, exist_ok=True)  # the Device round's end left its fingerprint marker
            (after / "profile.png").write_bytes(b"png")
            state = finish_verified(root)
        self.assertIn("no media/after evidence", str(raised.exception))
        self.assertEqual(state["status"], "completed")

    def test_unresolved_checks_refuse_finish_and_point_at_draft(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "V-7", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            approve_review(root)
            path = run_dir(root) / "gate-report.json"
            path.write_text(json.dumps({**read_json(path), "status": "failed"}), encoding="utf-8")
            with self.assertRaises(ValueError) as raised:
                finish_run(root)
            state = finish_run(root, draft="gate still red after two fixes")
            log = (run_dir(root) / "stage-log.md").read_text(encoding="utf-8")
        self.assertIn("--draft", str(raised.exception))
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["draft"]["reason"], "gate still red after two fixes")
        self.assertIn("quality gate is failing; see gate-report.json", state["draft"]["issues"])
        self.assertFalse(state["stages"]["T8"]["ready_for_review"])
        self.assertIn("| Delivery | draft |", log)

    def test_draft_without_open_issues_is_a_normal_finish(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "V-8", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            approve_review(root)
            state = finish_verified(root, draft="just in case")
        self.assertIsNone(state["draft"])
        self.assertTrue(state["stages"]["T8"]["ready_for_review"])

    def test_draft_still_needs_the_implementation(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "V-9", "title": "Change ProfileScreen", "type": "chore"})
            with self.assertRaises(ValueError) as raised:
                finish_run(root, draft="stopped")
        self.assertIn("Implementer incomplete", str(raised.exception))

    def test_surfaces_are_inferred_from_english_and_portuguese(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "S-1", "title": "Add a retry button to the profile screen"})
            run(root, {"id": "S-2", "title": "Adicionar botão na tela de perfil"})
            english = read_json(artifacts(root, "S-1") / "ticket-spec.json")
            portuguese = read_json(artifacts(root, "S-2") / "ticket-spec.json")
        for spec in (english, portuguese):
            self.assertIn("ui", spec["surfaces"])
            self.assertIn("T7", spec["route"])

    def test_update_spec_recomputes_route(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "U-1", "title": "Change ProfileScreen", "type": "chore"})
            code = main(["update-spec", "--target", str(root), "--surfaces", "navigation",
                         "--acceptance", "Back returns to Home|Title is shown", "--risk", "medium"])
            spec = read_json(run_dir(root) / "ticket-spec.json")
        self.assertEqual(code, 0)
        self.assertIn("T7", spec["route"])
        self.assertIn("T3", spec["route"])
        self.assertEqual(len(spec["acceptance_criteria"]), 2)

    def test_gate_uses_modules_the_implementer_touched(self) -> None:
        from android_workflow.cli import gate_commands, gate_modules

        with AndroidProject() as root:
            run(root, {"id": "G-1", "title": "Change ProfileScreen", "type": "chore"})
            domain = root / "core/domain/src/main/java/Rule.kt"
            domain.parent.mkdir(parents=True)
            domain.write_text("class Rule\n", encoding="utf-8")
            (run_dir(root) / "implementation-notes.md").write_text("# Decisions\n\nRule.\n", encoding="utf-8")
            main(["log", "--target", str(root), "--stage", "T4", "--status", "completed",
                  "--file", "core/domain/src/main/java/Rule.kt"])
            change_set = read_json(run_dir(root) / "change-set-map.json")
            modules = gate_modules(root, change_set)
            config = read_json(cache_dir(root) / "project-config.json")
            commands = gate_commands(config, change_set, True, modules)
        self.assertEqual(modules, [":core:domain"])
        self.assertTrue(commands[0].endswith(":core:domain:compileDebugKotlin"))
        self.assertTrue(commands[-1].endswith(":core:domain:lintDebug"))
        self.assertFalse(any("assembleDebug" in command for command in commands))


class SetupTests(unittest.TestCase):
    def test_formatter_is_found_in_version_catalog_and_reaches_the_gate(self) -> None:
        from android_workflow.cli import gate_commands

        with AndroidProject() as root:
            (root / "gradle/libs.versions.toml").write_text(
                '[plugins]\nkotlinter = { id = "org.jmailen.kotlinter", version = "4.4.1" }\n', encoding="utf-8"
            )
            config = configure(root)
            commands = gate_commands(config, {"affected_modules": [":app"], "public_api_changed": False}, False)
        self.assertEqual(config["commands"]["format_check"], "gradle lintKotlin")
        self.assertEqual(config["commands"]["format_apply"], "gradle formatKotlin")
        self.assertEqual(commands[0], "gradle lintKotlin")

    def test_formatter_in_convention_plugin_source(self) -> None:
        from android_workflow.cli import detect_quality_tools

        with AndroidProject() as root:
            plugin = root / "build-logic/convention/src/main/kotlin/QualityPlugin.kt"
            plugin.parent.mkdir(parents=True)
            plugin.write_text('pluginManager.apply("com.diffplug.spotless")\n'
                              'pluginManager.apply("io.gitlab.arturbosch.detekt")\n', encoding="utf-8")
            quality = detect_quality_tools(root)
        self.assertEqual(quality["formatter"], "spotless")
        self.assertTrue(quality["format_check"].endswith("spotlessCheck"))
        self.assertTrue(quality["detekt"].endswith("detekt"))

    def test_versions_resolve_catalog_aliases_and_sdk_constants(self) -> None:
        from android_workflow.cli import detect_versions

        with AndroidProject() as root:
            (root / "gradle/libs.versions.toml").write_text(
                '[versions]\nandroidGradlePluginVersion = "9.4.0"\nkotlinVersion = "2.4.20"\n', encoding="utf-8"
            )
            (root / "build.gradle.kts").write_text('extra["COMPILE_SDK_VERSION"] = 37\n', encoding="utf-8")
            (root / "app/build.gradle.kts").write_text(
                "android { compileSdk = COMPILE_SDK_VERSION; defaultConfig { minSdk = MIN_SDK } }\n", encoding="utf-8"
            )
            (root / "gradle.properties").write_text("MIN_SDK=26\n", encoding="utf-8")
            versions = detect_versions(root)
        self.assertEqual(versions["agp"], "9.4.0")
        self.assertEqual(versions["kotlin"], "2.4.20")
        self.assertEqual(versions["compile_sdk"], "37")
        self.assertEqual(versions["min_sdk"], "26")

    def test_jvm_modules_use_variantless_tasks(self) -> None:
        from android_workflow.cli import gate_commands

        with AndroidProject() as root:
            (root / "core/domain/build.gradle.kts").write_text('plugins { kotlin("jvm") }\n', encoding="utf-8")
            config = configure(root)
            commands = gate_commands(config, {"affected_modules": [":app", ":core:domain"],
                                              "public_api_changed": False}, False)
        self.assertEqual(config["jvm_modules"], [":core:domain"])
        self.assertIn("./gradlew :core:domain:compileKotlin", commands)
        self.assertIn("./gradlew :core:domain:test", commands)
        self.assertIn("./gradlew :app:compileDebugKotlin", commands)
        self.assertFalse(any(":core:domain:lintDebug" in command for command in commands))

    def test_step_blocked_by_a_waived_lint_failure_runs_again_without_it(self) -> None:
        from android_workflow import cli

        lib, app = "./gradlew :lib:lintDebug", "./gradlew :app:lintDebug"
        calls: list[tuple[list[str], list[str] | None]] = []

        def batch(program, commands, root, timeout, log_path, exclude=None):
            calls.append((list(commands), exclude))
            if exclude is None:
                return [{"command": lib, "outcome": "failed", "failed_tasks": [":lib:lintDebug"]},
                        {"command": app, "outcome": "not_run"}], []
            return [{"command": app, "outcome": "passed"}], []

        def waive(target, config, steps):
            for step in steps:
                if step["outcome"] == "failed":
                    step["outcome"] = "waived"
            return []

        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(cli, "run_gradle_batch", side_effect=batch), \
                mock.patch.object(cli, "apply_lint_scope", side_effect=waive), \
                mock.patch.object(cli, "untracked_baselines", return_value=set()), \
                mock.patch.object(cli, "settle_lint_baselines", return_value=[]):
            steps, _ = cli.run_gate_unit(Path(folder), {"execution": {"command_timeout_seconds": 60}},
                                         [lib, app], Path(folder) / "gate.log", {})
        self.assertEqual([step["outcome"] for step in steps], ["waived", "passed"])
        self.assertEqual(calls[1], ([app], [":lib:lintDebug"]))

    def test_android_test_modules_compile_their_own_variant_and_skip_tests_and_lint(self) -> None:
        from android_workflow.cli import gate_commands

        with AndroidProject() as root:
            (root / "baselineprofile").mkdir()
            (root / "baselineprofile/build.gradle.kts").write_text(
                'plugins {\n    id("com.android.test")\n    alias(libs.plugins.androidx.baselineprofile)\n}\n',
                encoding="utf-8")
            (root / "benchmark").mkdir()
            (root / "benchmark/build.gradle.kts").write_text(
                'plugins {\n    alias(libs.plugins.android.test)\n}\n', encoding="utf-8")
            config = configure(root)
            commands = gate_commands(config, {"affected_modules": [":app", ":baselineprofile", ":benchmark"],
                                              "public_api_changed": False}, False)
        self.assertIn("./gradlew :baselineprofile:compileNonMinifiedReleaseKotlin", commands)
        self.assertIn("./gradlew :benchmark:compileDebugKotlin", commands)
        self.assertIn("./gradlew :app:testDebugUnitTest", commands)
        for module in (":baselineprofile", ":benchmark"):
            self.assertFalse(any(f"{module}:testDebugUnitTest" in c or f"{module}:lintDebug" in c for c in commands))
        self.assertFalse(any(":baselineprofile:compileDebugKotlin" in c for c in commands))

    def test_jvm_convention_plugin_alias_is_jvm(self) -> None:
        from android_workflow.cli import detect_jvm_modules

        with AndroidProject() as root:
            (root / "core/domain/build.gradle.kts").write_text(
                "plugins {\n    alias(libs.plugins.acme.jvm.library)\n}\n", encoding="utf-8"
            )
            (root / "app/build.gradle.kts").write_text(
                "plugins {\n    alias(libs.plugins.acme.android.application)\n}\n", encoding="utf-8"
            )
            self.assertEqual(detect_jvm_modules(root, [":app", ":core:domain"]), [":core:domain"])

    def test_module_with_apply_from_stays_android(self) -> None:
        from android_workflow.cli import detect_jvm_modules

        with AndroidProject() as root:
            (root / "core/domain/build.gradle").write_text(
                "apply plugin: 'kotlin'\napply from: '../gradle/android-library.gradle'\n", encoding="utf-8"
            )
            self.assertEqual(detect_jvm_modules(root, [":core:domain"]), [])

    def test_mentioning_ktlint_is_not_a_ktlint_plugin(self) -> None:
        from android_workflow.cli import detect_quality_tools

        with AndroidProject() as root:
            (root / "build.gradle.kts").write_text("// TODO: add ktlint later\n", encoding="utf-8")
            quality = detect_quality_tools(root)
        self.assertIsNone(quality["format_check"])

    def test_setup_reports_flavors_and_empty_profile_until_resolved(self) -> None:
        from android_workflow.cli import run_setup

        with AndroidProject() as root:
            (root / "app/build.gradle.kts").write_text(
                'android { productFlavors { create("prod") { }; create("staging") { } } }\n', encoding="utf-8"
            )
            result = run_setup(root)
            joined = " ".join(result["reasons"])
            with self.assertRaises(ValueError):
                run_setup(root, accept=True)
        self.assertEqual(result["status"], "needs_setup_agent")
        self.assertIn("prod, staging", joined)
        self.assertIn("Code patterns", joined)

    def test_setup_lists_the_kit_options_the_project_has_not_answered_without_blocking(self) -> None:
        from android_workflow import options
        from android_workflow.cli import run_setup

        with AndroidProject() as root:
            first = run_setup(root)
            options.answer(root, set_values=["review.post_mode=default"], decline=["pr.reviewers"])
            second = run_setup(root)
        self.assertEqual([o["key"] for o in first["new_options"]], ["pr.reviewers", "review.post_mode"])
        self.assertFalse(any(step["step"] == "options" for step in first["missing_steps"]))  # never blocks
        self.assertNotIn("new_options", second)

    def test_durable_overrides_survive_clean_and_redetection(self) -> None:
        with AndroidProject() as root:
            overrides = root / "o.json"
            overrides.write_text(json.dumps({"module_commands": {"unit_tests": "./gradlew {module}:testProdDebugUnitTest"}}),
                                 encoding="utf-8")
            configure(root, overrides)
            main(["clean", "--target", str(root)])
            run(root, {"id": "D-1", "title": "Change ProfileScreen", "type": "chore"})
            config = read_json(cache_dir(root) / "project-config.json")
        self.assertEqual(config["module_commands"]["unit_tests"], "./gradlew {module}:testProdDebugUnitTest")

    def test_run_files_are_excluded_without_touching_gitignore(self) -> None:
        import subprocess

        from android_workflow.paths import ensure_gitignore

        with AndroidProject() as root:
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            ensure_gitignore(root)
            exclude = (root / ".git/info/exclude").read_text(encoding="utf-8")
            status = subprocess.run(["git", "-C", str(root), "status", "--porcelain"], text=True,
                                    capture_output=True, check=True).stdout
        self.assertIn(".ai/workflow/", exclude)
        self.assertIn(".ai/project-profile.md", exclude)
        self.assertFalse((root / ".gitignore").exists())
        self.assertNotIn(".gitignore", status)


FAKE_GRADLEW = r"""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

cwd = Path.cwd()
config = json.loads((cwd / "fake-gradle.json").read_text()) if (cwd / "fake-gradle.json").exists() else {}
with (cwd / "gradle-calls.log").open("a") as handle:
    handle.write(" ".join(sys.argv[1:]) + "\n")
tasks = [arg for arg in sys.argv[1:] if not arg.startswith("-")]
for task in tasks:
    if task in config.get("missing", []):
        name = task.rpartition(":")[2]
        print("FAILURE: Build failed with an exception.\n\n* What went wrong:")
        print(f"Cannot locate tasks that match '{task}' as task '{name}' not found in project '{task.rpartition(':')[0]}'.")
        print("\n* Try:\n> Run gradle tasks\n\nBUILD FAILED in 1s")
        sys.exit(1)
blocks = []
for task in tasks:
    kind = config.get("tasks", {}).get(task, "pass")
    if kind == "pass":
        print(f"> Task {task}")
        continue
    if kind == "baseline_continue":
        baseline = cwd / task.strip(":").split(":")[0] / "lint-baseline.xml"
        baseline.write_text("<issues/>\n")
        print(f"> Task {task}")
        continue
    print(f"> Task {task} FAILED")
    if kind == "baseline":
        baseline = cwd / task.strip(":").split(":")[0] / "lint-baseline.xml"
        baseline.write_text("<issues/>\n")
        print(f"Created baseline file {baseline}")
        print("Also breaking the build in case this was not intentional.")
        blocks.append((task, ["> Aborting build since new baseline file was created"]))
    elif kind == "lint_inline":
        issues = config.get("lint_issues", [])
        blocks.append((task, [
            "> Lint found errors in the project; aborting build.",
            *issues,
        ]))
    elif kind == "lint":
        report = cwd / "build" / (task.replace(":", "_") + "-lint.txt")
        report.parent.mkdir(parents=True, exist_ok=True)
        issues = config.get("lint_issues", [])
        report.write_text("".join(f"{cwd}/{issue}\n" for issue in issues) + config.get("lint_summary", ""))
        blocks.append((task, [
            "> Lint found errors in the project; aborting build.",
            f"  Lint found {len(issues)} errors. First failure:",
            "  The full lint text report is located at:",
            f"    {report}",
        ]))
    elif kind in ("infra", "infra_once"):
        marker = cwd / "build" / "infra-failed-once"
        if kind == "infra_once" and marker.exists():
            print(f"> Task {task}")
            continue
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("1")
        blocks.append((task, ["> Timeout waiting to lock file hash cache (/x/.gradle/8.9/fileHashes). It is "
                              "currently in use by another Gradle instance."]))
    else:
        blocks.append((task, ["> There were failing tests."]))
if not blocks:
    print("\nBUILD SUCCESSFUL in 1s")
    sys.exit(0)
print(f"\nFAILURE: Build completed with {len(blocks)} failures.")
for index, (task, lines) in enumerate(blocks, 1):
    print(f"\n{index}: Task failed with an exception.\n-----------\n* What went wrong:")
    print(f"Execution failed for task '{task}'.")
    print("\n".join(lines))
    print("\n* Try:\n> Run with --stacktrace option to get the stack trace.")
    print("=" * 78)
print("\nBUILD FAILED in 2s")
sys.exit(1)
"""


def fake_gradle_project(root: Path, fake: dict, formatter: bool = False) -> None:
    import os
    import subprocess

    gradlew = root / "gradlew"
    gradlew.write_text(FAKE_GRADLEW, encoding="utf-8")
    os.chmod(gradlew, 0o755)
    (root / "fake-gradle.json").write_text(json.dumps(fake), encoding="utf-8")
    (root / ".gitignore").write_text("build/\ngradle-calls.log\n", encoding="utf-8")
    overrides = {"commands": {"format_check": "./gradlew lintKotlin" if formatter else ""}}
    (root / ".ai").mkdir(exist_ok=True)
    (root / ".ai/android-workflow.json").write_text(json.dumps(overrides), encoding="utf-8")
    git = ["git", "-C", str(root)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"], check=True)


def gradle_calls(root: Path) -> list[str]:
    path = root / "gradle-calls.log"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


class BatchedGateTests(unittest.TestCase):
    def gate(self, root: Path, fake: dict, formatter: bool = False, working_fake: dict | None = None) -> dict:
        fake_gradle_project(root, fake, formatter)
        run(root, {"id": "B-1", "title": "Change ProfileScreen", "type": "chore"})
        implement(root)
        if working_fake is not None:
            (root / "fake-gradle.json").write_text(json.dumps(working_fake), encoding="utf-8")
        self.code = main(["gate", "--target", str(root)])
        return read_json(run_dir(root) / "gate-report.json")

    def test_a_stale_feature_doc_fails_but_still_runs_the_build(self) -> None:
        with AndroidProject() as root:
            (root / "app/README.md").write_text("---\ncovers:\n  - app\n---\n# App\n", encoding="utf-8")
            fake_gradle_project(root, {})
            overrides = root / ".ai/android-workflow.json"
            overrides.write_text(json.dumps({**read_json(overrides), "feature_docs": {"glob": "*/README.md"}}), encoding="utf-8")
            run(root, {"id": "B-2", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            main(["gate", "--target", str(root)])
            report = read_json(run_dir(root) / "gate-report.json")
            calls = gradle_calls(root)
        outcomes = {step["command"]: step["outcome"] for step in report["steps"]}
        self.assertEqual(report["status"], "failed")
        self.assertEqual(outcomes["feature docs (*/README.md)"], "failed")
        self.assertTrue(calls, "compile/test/lint must still run when only the doc is stale")

    def test_a_gradle_lock_timeout_is_retried_once_and_passes(self) -> None:
        with AndroidProject() as root:
            report = self.gate(root, {"tasks": {":app:testDebugUnitTest": "infra_once"}})
            calls = gradle_calls(root)
            log = (run_dir(root) / "stage-log.md").read_text(encoding="utf-8")
        self.assertEqual((self.code, report["status"]), (0, "passed"))
        self.assertEqual(len(calls), 2)
        self.assertTrue(report["infra_retried"])
        self.assertIn("Gradle infrastructure failure, retried once", log)

    def test_a_gradle_failure_that_stays_is_never_a_fix_round(self) -> None:
        from android_workflow.decide import next_action

        with AndroidProject() as root:
            report = self.gate(root, {"tasks": {":app:testDebugUnitTest": "infra"}})
            approve_review(root)
            spec_path = run_dir(root) / "ticket-spec.json"
            spec_path.write_text(json.dumps({**read_json(spec_path), "level": "express", "level_source": "flag",
                                             "acceptance_criteria": ["a"]}), encoding="utf-8")
            answer = next_action(root, record=False)
        self.assertEqual(report["status"], "failed")
        self.assertIn("Timeout waiting to lock", report["infra"])
        self.assertEqual(report["red_streak"], 0)
        self.assertEqual(answer["next"], "ask_user")
        self.assertIn("again", answer["options"])

    def test_gradle_tasks_share_one_continue_invocation(self) -> None:
        with AndroidProject() as root:
            report = self.gate(root, {})
            calls = gradle_calls(root)
        self.assertEqual(self.code, 0)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(len(calls), 1)
        self.assertIn("--continue", calls[0])
        for task in (":app:compileDebugKotlin", ":app:testDebugUnitTest", ":app:lintDebug"):
            self.assertIn(task, calls[0])
        self.assertTrue(all(step["outcome"] == "passed" for step in report["steps"]))
        self.assertIsInstance(report["duration_seconds"], float)

    def test_each_command_gets_its_own_outcome(self) -> None:
        with AndroidProject() as root:
            report = self.gate(root, {"tasks": {":app:testDebugUnitTest": "fail"}})
        outcomes = {step["command"]: step["outcome"] for step in report["steps"]}
        self.assertEqual(self.code, 1)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(outcomes["./gradlew :app:testDebugUnitTest"], "failed")
        self.assertEqual(outcomes["./gradlew :app:compileDebugKotlin"], "passed")
        self.assertEqual(outcomes["./gradlew :app:lintDebug"], "passed")
        failed = next(step for step in report["steps"] if step["outcome"] == "failed")
        self.assertIn("Execution failed for task ':app:testDebugUnitTest'.", failed["output_excerpt"])

    def test_missing_lint_baseline_is_unverified_and_fails_the_gate(self) -> None:
        from android_workflow.cli import source_changes

        with AndroidProject() as root:
            report = self.gate(root, {"tasks": {":app:lintDebug": "baseline"}})
            baseline_exists = (root / "app/lint-baseline.xml").exists()
            changes = source_changes(root)
        lint = next(step for step in report["steps"] if step["command"].endswith(":app:lintDebug"))
        self.assertEqual(self.code, 1)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(lint["outcome"], "unverified")
        self.assertFalse(baseline_exists)
        self.assertNotIn("app/lint-baseline.xml", changes)
        self.assertTrue(any("lint baseline" in warning for warning in report["warnings"]))

    def test_baseline_written_without_abort_is_still_unverified(self) -> None:
        with AndroidProject() as root:
            report = self.gate(root, {"tasks": {":app:lintDebug": "baseline_continue"}})
            baseline_exists = (root / "app/lint-baseline.xml").exists()
        lint = next(step for step in report["steps"] if step["command"].endswith(":app:lintDebug"))
        self.assertEqual(self.code, 1)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(lint["outcome"], "unverified")
        self.assertFalse(baseline_exists)

    def test_tracked_baseline_is_never_deleted(self) -> None:
        import subprocess

        with AndroidProject() as root:
            (root / "app/lint-baseline.xml").write_text("<issues/>\n", encoding="utf-8")
            fake_gradle_project(root, {"tasks": {":app:lintDebug": "baseline"}})
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            run(root, {"id": "B-3", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            main(["gate", "--target", str(root)])
            baseline_exists = (root / "app/lint-baseline.xml").exists()
        self.assertTrue(baseline_exists)

    def test_new_untracked_baseline_is_not_a_source_change(self) -> None:
        from android_workflow.cli import source_changes

        with AndroidProject() as root:
            fake_gradle_project(root, {})
            run(root, {"id": "B-2", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            (root / "core/domain/lint-baseline.xml").write_text("<issues/>\n", encoding="utf-8")
            main(["log", "--target", str(root), "--stage", "T4", "--status", "completed",
                  "--file", "core/domain/lint-baseline.xml"])
            changes = source_changes(root)
        self.assertEqual(changes, ["app/src/main/java/com/example/ProfileScreen.kt"])

    def lint_step(self, report: dict) -> dict:
        return next(step for step in report["steps"] if step["command"].endswith(":app:lintDebug"))

    def test_lint_findings_only_in_untouched_files_are_waived_and_recorded(self) -> None:
        issue = "core/domain/src/Old.kt:3: Error: The result of blockingGet is not used [CheckResult]"
        fake = {"tasks": {":app:lintDebug": "lint"}, "lint_issues": [issue]}
        with AndroidProject() as root:
            report = self.gate(root, fake)
            cache_exists = (root / ".git/android-workflow/base-gate.json").exists()
            base_log = (run_dir(root) / "gate-base.log").exists()
            self.assertEqual(len(subprocess_lines(root, "worktree", "list")), 1)
            log = (run_dir(root) / "stage-log.md").read_text(encoding="utf-8")
        lint = self.lint_step(report)
        self.assertEqual(self.code, 0)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(lint["outcome"], "waived")
        self.assertEqual(lint["waiver"]["count"], 1)
        self.assertEqual(lint["waiver"]["files"], ["core/domain/src/Old.kt"])
        self.assertEqual(report["waivers"][0]["command"], "./gradlew :app:lintDebug")
        self.assertTrue(any("waived" in warning for warning in report["warnings"]))
        self.assertIn("waived", log)
        self.assertFalse(base_log)
        self.assertFalse(cache_exists)

    def test_inline_lint_finding_in_untouched_file_is_waived_without_report_path(self) -> None:
        issue = "core/domain/src/Old.kt:3: Error: Old problem [OldId]"
        fake = {"tasks": {":app:lintDebug": "lint_inline"}, "lint_issues": [issue]}
        with AndroidProject() as root:
            report = self.gate(root, fake)
        lint = self.lint_step(report)
        self.assertEqual(self.code, 0)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(lint["outcome"], "waived")
        self.assertEqual(lint["waiver"]["files"], ["core/domain/src/Old.kt"])

    def test_a_waived_gate_lets_finish_through(self) -> None:
        issue = "core/domain/src/Old.kt:3: Error: Old problem [OldId]"
        with AndroidProject() as root:
            self.gate(root, {"tasks": {":app:lintDebug": "lint"}, "lint_issues": [issue]})
            self.assertEqual(approve_review(root), 0)
            state = finish_run(root, skip_device="no device")
        self.assertEqual(state["status"], "completed")

    def test_lint_scope_all_restores_the_strict_policy(self) -> None:
        issue = "core/domain/src/Old.kt:3: Error: Old problem [OldId]"
        with AndroidProject() as root:
            fake_gradle_project(root, {"tasks": {":app:lintDebug": "lint"}, "lint_issues": [issue]})
            (root / ".ai/android-workflow.json").write_text(
                json.dumps({"quality_gates": {"lint_scope": "all"}}), encoding="utf-8")
            run(root, {"id": "B-9", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            code = main(["gate", "--target", str(root)])
            report = read_json(run_dir(root) / "gate-report.json")
        self.assertEqual(code, 1)
        self.assertEqual(self.lint_step(report)["outcome"], "failed")

    def test_findings_inside_and_outside_the_change_still_fail(self) -> None:
        old = "core/domain/src/Old.kt:3: Error: Old problem [OldId]"
        mine = "app/src/main/java/com/example/ProfileScreen.kt:9: Error: New problem [NewId]"
        fake = {"tasks": {":app:lintDebug": "lint"}, "lint_issues": [old, mine]}
        with AndroidProject() as root:
            report = self.gate(root, fake)
        lint = self.lint_step(report)
        self.assertEqual(self.code, 1)
        self.assertEqual(lint["outcome"], "failed")
        self.assertEqual(lint["diagnostic_count"], 2)
        self.assertEqual(lint["in_scope_findings"], 1)
        self.assertEqual(report["waivers"], [])

    def test_a_lint_failure_with_no_readable_findings_is_never_waived(self) -> None:
        with AndroidProject() as root:
            report = self.gate(root, {"tasks": {":app:lintDebug": "lint"}, "lint_issues": []})
        self.assertEqual(self.code, 1)
        self.assertEqual(self.lint_step(report)["outcome"], "failed")

    def test_lint_summary_larger_than_the_parsed_findings_is_never_waived(self) -> None:
        issue = "core/domain/src/Old.kt:3: Error: Old problem [OldId]"
        fake = {"tasks": {":app:lintDebug": "lint"}, "lint_issues": [issue], "lint_summary": "5 errors, 0 warnings\n"}
        with AndroidProject() as root:
            report = self.gate(root, fake)
        self.assertEqual(self.code, 1)
        self.assertEqual(self.lint_step(report)["outcome"], "failed")

    def test_gate_logs_are_kept_per_run(self) -> None:
        with AndroidProject() as root:
            first = self.gate(root, {"tasks": {":app:testDebugUnitTest": "fail"}})
            (root / "fake-gradle.json").write_text("{}", encoding="utf-8")
            main(["gate", "--target", str(root)])
            second = read_json(run_dir(root) / "gate-report.json")
            logs = sorted(path.name for path in run_dir(root).glob("gate-run*.log"))
        self.assertEqual((first["run"], second["run"]), (1, 2))
        self.assertEqual(len(logs), 2)
        self.assertNotEqual(first["steps"][0]["log"], second["steps"][0]["log"])
        self.assertEqual(second["prior_runs"][0]["steps"][0]["log"], first["steps"][0]["log"])

    def test_finding_in_a_changed_file_fails_without_base_comparison(self) -> None:
        issue = "app/src/main/java/com/example/ProfileScreen.kt:3: Error: Bad [SomeId]"
        with AndroidProject() as root:
            report = self.gate(root, {"tasks": {":app:lintDebug": "lint"}, "lint_issues": [issue]})
            base_log = (run_dir(root) / "gate-base.log").exists()
        self.assertEqual(report["status"], "failed")
        self.assertFalse(base_log)

    def test_formatter_is_scoped_and_falls_back_when_a_module_lacks_it(self) -> None:
        with AndroidProject() as root:
            report = self.gate(root, {"missing": [":app:lintKotlin"]}, formatter=True)
            calls = gradle_calls(root)
        self.assertEqual(self.code, 0)
        self.assertEqual(len(calls), 3)
        self.assertIn(":app:lintKotlin", calls[0].split())
        self.assertIn("lintKotlin", calls[1].split())
        self.assertNotIn(":app:lintKotlin", calls[1].split())
        self.assertIn(":app:compileDebugKotlin", calls[2].split())
        self.assertTrue(any("project-wide" in warning for warning in report["warnings"]))

    def test_format_check_runs_alone_first_when_nothing_can_fix_it(self) -> None:
        with AndroidProject() as root:
            self.gate(root, {}, formatter=True)
            calls = gradle_calls(root)
        self.assertEqual(len(calls), 2)
        self.assertIn(":app:lintKotlin", calls[0].split())
        self.assertNotIn(":app:compileDebugKotlin", calls[0].split())
        self.assertIn(":app:compileDebugKotlin", calls[1].split())
        self.assertNotIn("lintKotlin", calls[1].split())

    def test_a_failed_format_check_skips_the_slow_tasks(self) -> None:
        with AndroidProject() as root:
            report = self.gate(root, {"tasks": {":app:lintKotlin": "fail"}}, formatter=True)
            calls = gradle_calls(root)
        self.assertEqual(self.code, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual([step["command"] for step in report["steps"]], ["./gradlew :app:lintKotlin"])

    def test_formatter_that_can_fix_runs_before_the_check_in_the_touched_module(self) -> None:
        with AndroidProject() as root:
            fake_gradle_project(root, {}, formatter=True)
            overrides = json.loads((root / ".ai/android-workflow.json").read_text(encoding="utf-8"))
            overrides["commands"]["format_apply"] = "./gradlew formatKotlin"
            (root / ".ai/android-workflow.json").write_text(json.dumps(overrides), encoding="utf-8")
            run(root, {"id": "B-7", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            code = main(["gate", "--target", str(root)])
            calls = gradle_calls(root)
            report = read_json(run_dir(root) / "gate-report.json")
        self.assertEqual(code, 0)
        self.assertIn(":app:formatKotlin", calls[0].split())
        self.assertNotIn("lintKotlin", calls[0].split())
        self.assertIn(":app:lintKotlin", calls[1].split())
        self.assertIn(":app:compileDebugKotlin", calls[1].split())
        self.assertEqual(report["auto_format"]["formatted"], [])

    def test_auto_format_keeps_touched_files_and_restores_the_rest(self) -> None:
        import os
        import subprocess

        script = (
            "#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\n"
            "with open('gradle-calls.log', 'a') as h: h.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if any('formatKotlin' in a for a in sys.argv):\n"
            "    for name in ('app/src/main/java/com/example/ProfileScreen.kt', 'core/domain/Other.kt'):\n"
            "        p = Path(name); p.write_text(p.read_text() + '// formatted\\n')\n"
            "print('BUILD SUCCESSFUL')\n"
        )
        with AndroidProject() as root:
            (root / "core/domain/Other.kt").write_text("class Other\n", encoding="utf-8")
            fake_gradle_project(root, {}, formatter=True)
            gradlew = root / "gradlew"
            gradlew.write_text(script, encoding="utf-8")
            os.chmod(gradlew, 0o755)
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                            "commit", "-qm", "script"], check=True)
            overrides = json.loads((root / ".ai/android-workflow.json").read_text(encoding="utf-8"))
            overrides["commands"]["format_apply"] = "./gradlew formatKotlin"
            (root / ".ai/android-workflow.json").write_text(json.dumps(overrides), encoding="utf-8")
            run(root, {"id": "B-8", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            main(["gate", "--target", str(root)])
            report = read_json(run_dir(root) / "gate-report.json")
            mine = (root / "app/src/main/java/com/example/ProfileScreen.kt").read_text(encoding="utf-8")
            other = (root / "core/domain/Other.kt").read_text(encoding="utf-8")
        self.assertEqual(report["auto_format"]["formatted"], ["app/src/main/java/com/example/ProfileScreen.kt"])
        self.assertEqual(report["auto_format"]["restored_outside_change"], ["core/domain/Other.kt"])
        self.assertIn("// formatted", mine)
        self.assertNotIn("// formatted", other)

    def test_auto_format_can_be_turned_off(self) -> None:
        with AndroidProject() as root:
            fake_gradle_project(root, {}, formatter=True)
            (root / ".ai/android-workflow.json").write_text(json.dumps({
                "commands": {"format_check": "./gradlew lintKotlin", "format_apply": "./gradlew formatKotlin"},
                "quality_gates": {"auto_format": False},
            }), encoding="utf-8")
            run(root, {"id": "B-6", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            main(["gate", "--target", str(root)])
            calls = gradle_calls(root)
        self.assertFalse(any("formatKotlin" in call for call in calls))


def subprocess_lines(root: Path, *args: str) -> list[str]:
    import subprocess

    result = subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True, check=True)
    return [line for line in result.stdout.splitlines() if line]


class RunStateTests(unittest.TestCase):
    def test_host_logged_stages_move_an_escalated_run_forward(self) -> None:
        with AndroidProject() as root:
            fake_gradle_project(root, {"tasks": {":app:testDebugUnitTest": "fail"}})
            run(root, {"id": "S-1", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            main(["gate", "--target", str(root)])
            self.assertEqual(read_json(run_dir(root) / "run-state.json")["status"], "escalated")
            main(["log", "--target", str(root), "--stage", "Quality gate", "--status", "completed", "--note", "waived"])
            after_gate = read_json(run_dir(root) / "run-state.json")
            (run_dir(root) / "pr-description.md").write_text("### What changed\n\nThe empty state.\n", encoding="utf-8")
            main(["log", "--target", str(root), "--stage", "Delivery", "--status", "completed", "--note", "PR"])
            after_delivery = read_json(run_dir(root) / "run-state.json")
        self.assertEqual(after_gate["status"], "running")
        self.assertEqual(after_gate["current_stage"], "T6")
        self.assertEqual(after_delivery["status"], "completed")
        self.assertIsNone(after_delivery["current_stage"])

    def test_wait_seconds_are_kept_apart_from_work_time(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "S-2", "title": "Change ProfileScreen", "type": "chore"})
            (run_dir(root) / "review.json").write_text('{"schema_version": 1, "status": "approved"}', encoding="utf-8")
            main(["log", "--target", str(root), "--stage", "Reviewer", "--status", "completed",
                  "--seconds", "100", "--wait-seconds", "70"])
            entry = read_json(run_dir(root) / "stage-metrics.json")["stages"]["T6"]
        self.assertEqual(entry["wall_time_seconds"], 30)
        self.assertEqual(entry["human_wait_seconds"], 70)


class RoleNameTests(unittest.TestCase):
    def test_log_accepts_role_and_agent_names(self) -> None:
        from android_workflow.cli import resolve_stage

        self.assertEqual(resolve_stage("Implementer"), ("T4", "Implementer"))
        self.assertEqual(resolve_stage("aw-implementer"), ("T4", "Implementer"))
        self.assertEqual(resolve_stage("quality-gate"), ("T5", "Quality gate"))
        self.assertEqual(resolve_stage("reviewer"), ("T6", "Reviewer"))
        self.assertEqual(resolve_stage("T7"), ("T7", "Device"))
        for retired in ("Architect", "aw-tester"):
            with self.assertRaises(ValueError):
                resolve_stage(retired)

    def test_output_and_log_use_role_names(self) -> None:
        import contextlib
        import io

        with AndroidProject() as root:
            run(root, {"id": "R-1", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["log", "--target", str(root), "--stage", "aw-implementer", "--status", "completed",
                             "--note", "implementer: 2 tests"])
            printed = json.loads(out.getvalue())
            state = read_json(run_dir(root) / "run-state.json")
            log = (run_dir(root) / "stage-log.md").read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertEqual(printed["current_stage"], "Quality gate")
        self.assertIn("Implementer", printed["stages"])
        self.assertNotIn("T4", printed["stages"])
        self.assertIn("T4", state["stages"])
        self.assertIn("| Implementer | completed | host | implementer: 2 tests |", log)


class TelemetryTests(unittest.TestCase):
    def test_host_stages_accumulate_time_and_tokens_and_totals_are_recorded(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "M-1", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            main(["log", "--target", str(root), "--stage", "T4", "--status", "completed",
                  "--tokens", "100", "--seconds", "5"])
            main(["log", "--target", str(root), "--stage", "T4", "--status", "completed",
                  "--note", "fix round", "--tokens", "50", "--seconds", "2.5"])
            approve_review(root)
            finish_verified(root)
            metrics = read_json(run_dir(root) / "stage-metrics.json")
        stages = metrics["stages"]
        self.assertEqual(stages["T4"]["tokens"], 150)
        self.assertGreaterEqual(stages["T4"]["wall_time_seconds"], 7.5)
        self.assertEqual(stages["T4"]["attempts"], 3)
        self.assertIsNotNone(stages["T0"]["wall_time_seconds"])
        self.assertIsNotNone(stages["T1"]["wall_time_seconds"])
        self.assertIsNotNone(stages["T6"]["wall_time_seconds"])
        self.assertIsNone(stages["T6"]["tokens"])
        self.assertIsInstance(stages["T8"]["wall_time_seconds"], float)
        self.assertEqual(metrics["totals"]["tokens"], 150)
        self.assertIsNotNone(metrics["totals"]["wall_time_seconds"])

    def test_each_attempt_keeps_why_it_ran(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "M-9", "title": "Change ProfileScreen", "type": "chore"})
            plan = run_dir(root) / "plan.md"

            def planner(note: str) -> None:
                main(["log", "--target", str(root), "--stage", "Planner", "--status", "started"])
                plan.write_text(f"# Plan\n\n{note}\n\n- AC1: the profile screen shows the name\n", encoding="utf-8")
                main(["log", "--target", str(root), "--stage", "Planner", "--status", "completed", "--note", note])

            planner("NEEDS_INPUT: 1 question")
            planner("READY: 1 AC")  # after the developer's answer: a resume
            main(["log", "--target", str(root), "--stage", "Quality gate", "--status", "escalated"])
            main(["log", "--target", str(root), "--stage", "Quality gate", "--status", "completed"])
            planner("READY: 1 AC, rewritten")  # run again after a clean close
            stages = read_json(run_dir(root) / "stage-metrics.json")["stages"]
        # first: the CLI's own Planner step at `start`; continued: the Planner agent taking it over
        self.assertEqual(stages["T3"]["attempt_reasons"], {"first": 1, "continued": 1, "resumed": 1, "repeat": 1})
        self.assertEqual(stages["T5"]["attempt_reasons"], {"first": 1, "rework": 1})

    def test_attempt_reason_reads_how_the_last_round_closed(self) -> None:
        from android_workflow.cli import attempt_reason

        self.assertEqual(attempt_reason({}, "T3"), "first")
        self.assertEqual(attempt_reason({"attempts": 1, "last_close": {"status": "failed"}}, "T3", resumed=True), "rework")
        self.assertEqual(attempt_reason({"attempts": 1, "last_close": {"status": "completed"}}, "T3", refused=True), "rework")
        self.assertEqual(attempt_reason({"attempts": 1, "last_close": {"status": "completed", "actor": "cli"}}, "T8", "host"),
                         "continued")
        self.assertEqual(attempt_reason({"attempts": 1, "last_close": {"status": "completed"}}, "T6", "host"), "fix_round")
        self.assertEqual(attempt_reason({"attempts": 2, "last_close": {"status": "completed"}}, "T0", "host"), "repeat")

    def test_a_new_start_resets_metrics(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "M-2", "title": "Change ProfileScreen", "type": "chore"})
            main(["log", "--target", str(root), "--stage", "T6", "--status", "completed", "--tokens", "9"])
            run(root, {"id": "M-2", "title": "Change ProfileScreen", "type": "chore"})
            metrics = read_json(run_dir(root) / "stage-metrics.json")
        self.assertNotIn("T6", metrics["stages"])

    def test_repeated_start_does_not_duplicate_log_rows(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "M-3", "title": "Change ProfileScreen", "type": "chore"})
            run(root, {"id": "M-3", "title": "Change ProfileScreen", "type": "chore"})
            log = (run_dir(root) / "stage-log.md").read_text(encoding="utf-8")
        self.assertEqual(log.count("| Localizer |"), 1)
        self.assertEqual(log.count("| Implementer | awaiting_host |"), 1)

    def test_clean_stale_removes_only_idle_unfinished_runs(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "C-1", "title": "Change ProfileScreen", "type": "chore"})
            state_path = run_dir(root, "C-1") / "run-state.json"
            state = read_json(state_path)
            state["updated_at"] -= 48 * 3600
            state_path.write_text(json.dumps(state), encoding="utf-8")
            run(root, {"id": "C-2", "title": "Change ProfileScreen", "type": "chore"})
            code = main(["clean", "--target", str(root), "--stale"])
            remaining = {path.name for path in (root / ".ai/workflow").iterdir()}
        self.assertEqual(code, 0)
        self.assertNotIn("C-1", remaining)
        self.assertIn("C-2", remaining)


if __name__ == "__main__":
    unittest.main()


def office_data(root: Path, ticket: str | None = None) -> tuple[dict, str]:
    """A run's data as the one office has it (the app's current run by default), and its raw script."""
    from android_workflow import hub
    from android_workflow.paths import current_ticket_id

    script = (hub.hub_dir() / hub.run_src(hub.run_key(root, ticket or current_ticket_id(root)))).read_text(encoding="utf-8")
    return json.loads(re.search(r"window\.officeData\((.*)\);\n$", script, re.S).group(1)), script


def office_file(src: str) -> Path:
    """The file a page link points at: links are relative to the office folder."""
    from android_workflow import hub

    return (hub.hub_dir() / src).resolve()


def office_index() -> dict:
    from android_workflow import hub

    text = (hub.hub_dir() / hub.INDEX_JS).read_text(encoding="utf-8")
    return json.loads(re.search(r"window\.officeIndex\((.*)\);\n$", text, re.S).group(1))


class OfficeTests(unittest.TestCase):
    def test_every_command_keeps_the_office_page_current(self) -> None:
        with AndroidProject() as root:
            main(["start", "--target", str(root), "--id", "O-1", "--title", "Change ProfileScreen", "--type", "chore"])
            first, _ = office_data(root)
            implement(root)
            main(["log", "--target", str(root), "--stage", "Reviewer", "--status", "started",
                  "--note", "reading the diff </script><b>x</b>"])
            data, html = office_data(root)
        desks = {desk["role"]: desk for desk in data["desks"]}
        self.assertEqual(first["ticket"], "O-1")
        self.assertEqual(desks["Implementer"]["state"], "done")
        self.assertEqual(desks["Reviewer"]["state"], "working")
        self.assertIn("reading the diff", desks["Reviewer"]["note"])
        self.assertEqual(desks["Planner"]["state"], "skipped")
        self.assertNotIn("</script><b>", html)
        self.assertNotEqual(first["status"], "completed")  # live: the page keeps refreshing

    def test_started_is_a_marker_not_an_attempt(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "O-2", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            main(["log", "--target", str(root), "--stage", "Reviewer", "--status", "started"])
            started = read_json(run_dir(root) / "stage-metrics.json")["stages"]["T6"]
            approve_review(root)
            done = read_json(run_dir(root) / "stage-metrics.json")["stages"]["T6"]
        self.assertEqual(started["attempts"], 0)
        self.assertIsNone(started["wall_time_seconds"])
        self.assertEqual(done["attempts"], 1)
        self.assertIsNotNone(done["wall_time_seconds"])

    def test_office_command_and_a_finished_run_stops_refreshing(self) -> None:
        import contextlib
        import io

        with AndroidProject() as root:
            run(root, {"id": "O-3", "title": "Change ProfileScreen", "type": "chore"})
            implement(root)
            approve_review(root)
            finish_verified(root)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["office", "--target", str(root), "--no-open"])
            data, html = office_data(root)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["office"].endswith(".ai/workflow/office.html"))
        self.assertTrue(json.loads(out.getvalue())["hub"].endswith("office.html"))
        self.assertEqual(data["status"], "completed")
        self.assertEqual({desk["role"]: desk["state"] for desk in data["desks"]}["Reviewer"], "done")

    def test_each_desk_opens_what_that_agent_wrote(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "O-4", "title": "Change ProfileScreen", "type": "bug", "reproduction": "open profile"})
            (run_dir(root) / "plan.md").write_text("# Objective\n\nShow the empty state.\n", encoding="utf-8")
            implement(root)
            approve_review(root)
            (root / ".ai/project-profile.md").write_text("# Project profile\n\n## Code patterns\n", encoding="utf-8")
            main(["office", "--target", str(root), "--no-open"])
            data, _ = office_data(root)
        files = {role: {item["name"]: item for item in items} for role, items in data["artifacts"].items()}
        self.assertIn("Show the empty state.", files["Planner"]["plan.md"]["content"])
        self.assertEqual(office_file(files["Planner"]["plan.md"]["src"]), (root / ".ai/workflow/O-4/plan.md").resolve())
        self.assertIn("ticket-spec.json", files["Planner"])
        self.assertIn("Empty state helper.", files["Implementer"]["implementation-notes.md"]["content"])
        self.assertIn("approved", files["Reviewer"]["review.json"]["content"])
        self.assertIn("project-profile.md", files["Setup"])
        self.assertIn("stage-log.md", files["Orchestrator"])
        self.assertTrue(any(item["rel"] == "stage-log.md" for item in data["files"]))

    def test_the_office_lists_every_run_and_each_run_has_its_own_data(self) -> None:
        from android_workflow import hub

        with AndroidProject() as root:
            run(root, {"id": "H-1", "title": "First change", "type": "chore"})
            (run_dir(root) / "plan.md").write_text("# Objective\n\nFirst plan.\n", encoding="utf-8")
            run(root, {"id": "H-2", "title": "Second change", "type": "chore"})
            main(["office", "--target", str(root), "--no-open"])
            current, _ = office_data(root)
            past, _ = office_data(root, "H-1")
            index = office_index()
            own_page = (root / ".ai/workflow/H-1/office.html").read_text(encoding="utf-8")
        mine = [item for item in index["runs"] if item["app"] == hub.app_id(root)]
        self.assertEqual([item["ticket"] for item in mine], ["H-2", "H-1"])  # running first, then the latest
        self.assertEqual([item["live"] for item in mine], [True, False])
        self.assertEqual(mine[1]["src"], hub.run_src(hub.run_key(root, "H-1")))
        self.assertIn(mine[0]["project"], {item["id"] for item in index["projects"]})
        self.assertIn(f"#run={hub.run_key(root, 'H-1')}", own_page)
        self.assertTrue(current["live"])
        self.assertEqual(past["ticket"], "H-1")
        self.assertFalse(past["live"])
        plan = {item["name"]: item for item in past["artifacts"]["Planner"]}["plan.md"]
        self.assertEqual(office_file(plan["src"]), (root / ".ai/workflow/H-1/plan.md").resolve())
        self.assertIn("First plan.", plan["content"])
        self.assertNotIn("office.html", [item["rel"] for item in past["files"]])

    def test_before_and_after_pairs_reach_the_page_for_the_slider(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "S-9", "title": "Change ProfileScreen", "type": "chore"})
            shot = root / "shot.png"
            shot.write_bytes(EvidenceTests.PNG)
            for phase in ("before", "after"):
                main(["evidence", "ingest", "--target", str(root), "--phase", phase, "--name", "profile", "--file", str(shot)])
            data, html = office_data(root)
        self.assertEqual([item["name"] for item in data["media"]["before"]], ["profile"])
        self.assertEqual(data["media"]["after"][0]["kind"], "image")
        self.assertEqual(office_file(data["media"]["after"][0]["src"]), (root / ".ai/workflow/S-9/media/after/profile.png").resolve())
        self.assertIn("function compareView", office.PAGE)

    def test_office_knows_when_each_agent_worked(self) -> None:
        with AndroidProject() as root:
            run(root, {"id": "W-1", "title": "Change ProfileScreen", "type": "chore"})
            log = run_dir(root) / "stage-log.md"
            log.write_text(log.read_text(encoding="utf-8")
                           + "| 2026-10-01T10:00:00Z | Planner | started | host | plan |\n"
                           + "| 2026-10-01T10:02:00Z | Planner | completed | host | done |\n"
                           + "| 2026-10-01T10:03:00Z | Reviewer | started | host | review |\n", encoding="utf-8")
            state = read_json(run_dir(root) / "run-state.json")
            state["stages"]["T6"] = {"status": "started"}
            (run_dir(root) / "run-state.json").write_text(json.dumps(state), encoding="utf-8")
            main(["office", "--target", str(root), "--no-open"])
            data, _ = office_data(root)
        work = data["work"]
        planner = [interval for interval in work["Planner"] if interval[0] == 1790848800.0]
        self.assertEqual(planner, [[1790848800.0, 1790848920.0]])
        self.assertEqual(work["Reviewer"], [[1790848980.0, None]])
        self.assertIsNone(work["Orchestrator"][0][1])

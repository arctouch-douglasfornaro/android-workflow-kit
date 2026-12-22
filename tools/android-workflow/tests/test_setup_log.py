"""Setup is logged before the ticket's `start`: its record waits for that start, never the previous run."""

from __future__ import annotations

import os

os.environ["ANDROID_WORKFLOW_NO_WATCH"] = "1"
os.environ.setdefault("ANDROID_WORKFLOW_OFFICE_HOME", __import__("tempfile").mkdtemp(prefix="aw-office-"))
os.environ["ANDROID_WORKFLOW_NO_DEVICE_CHECK"] = "1"
# Machine-wide state (build slots, device leases, base checkouts): a throwaway folder, never the developer's.
os.environ.setdefault("ANDROID_WORKFLOW_STATE_HOME", __import__("tempfile").mkdtemp(prefix="aw-state-"))
# The developer\'s own autonomy config never reaches a test.
os.environ["ANDROID_WORKFLOW_CONFIG"] = "/nonexistent/android-workflow-config.json"
os.environ["ANDROID_WORKFLOW_NO_USAGE"] = "1"

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from android_workflow.cli import log_stage, open_pending_setup, pending_setup_path, read_json, run_dir
from test_live_team_emulator import GitProject, git, start


class SetupLogTests(unittest.TestCase):
    def test_setup_logged_before_start_joins_the_new_run_not_the_previous_one(self) -> None:
        with GitProject() as root:
            start(root, "OLD-1")
            old_log = (run_dir(root, "OLD-1") / "stage-log.md").read_text(encoding="utf-8")
            old_metrics = read_json(run_dir(root, "OLD-1") / "stage-metrics.json")
            open_pending_setup(root)  # what `CLI setup` does
            began = log_stage(root, "Setup", "started", "learning the project")
            done = log_stage(root, "Setup", "completed", "profile recorded", tokens=1200)
            start(root, "NEW-1")
            new_log = (run_dir(root, "NEW-1") / "stage-log.md").read_text(encoding="utf-8")
            new_metrics = read_json(run_dir(root, "NEW-1") / "stage-metrics.json")
            self.assertEqual((run_dir(root, "OLD-1") / "stage-log.md").read_text(encoding="utf-8"), old_log)
            self.assertEqual(read_json(run_dir(root, "OLD-1") / "stage-metrics.json"), old_metrics)
            self.assertFalse(pending_setup_path(root).exists())
        self.assertEqual([began["recorded"], done["recorded"]], ["pending", "pending"])
        self.assertNotIn("warnings", began)
        self.assertIn("learning the project", new_log)
        self.assertIn("profile recorded", new_log)
        self.assertEqual(new_metrics["stages"]["T0"]["tokens"], 1200)
        self.assertEqual(new_metrics["stages"]["T0"]["tokens_source"], "reported")

    def test_a_setup_still_working_at_start_closes_in_the_new_run(self) -> None:
        with GitProject() as root:
            open_pending_setup(root)  # no earlier run at all: this used to fail
            log_stage(root, "Setup", "started", "learning the project")
            start(root, "NEW-2")
            opened = read_json(run_dir(root) / "stage-metrics.json")["stages"]["T0"]
            log_stage(root, "Setup", "completed", "profile recorded", tokens=50)
            closed = read_json(run_dir(root) / "stage-metrics.json")["stages"]["T0"]
        self.assertIn("running_since", opened)
        self.assertNotIn("running_since", closed)
        self.assertEqual(closed["tokens"], 50)

    def test_setup_logs_after_start_go_to_the_current_run(self) -> None:
        with GitProject() as root:
            start(root, "CUR-1")
            result = log_stage(root, "Setup", "started", "again")
        self.assertNotIn("recorded", result)


PROFILE = """# Project profile

## Build commands
| Module | Plugin / variant | Compile | Unit tests | Lint | Evidence |
|---|---|---|---|---|---|
| :app | android app | ./gradlew :app:compileDebugKotlin | ./gradlew :app:testDebugUnitTest | ./gradlew :app:lintDebug | app/build.gradle.kts |

## Lint engine
| What | Value |
|---|---|
| Engine | none, checked |

## Tests
| What | Value |
|---|---|
| Libraries | junit4 |

## Code patterns
| Area | Pattern used here | Exemplar (path:line) |
|---|---|---|
| Screens | plain classes | app/src/main/java/com/example/ProfileScreen.kt |
"""


class SetupAdoptionTests(unittest.TestCase):
    """A worktree of a checkout already set up adopts that setup by itself: no Setup agent per worktree."""

    def setUp(self) -> None:
        from android_workflow import cli

        helper = Path(__file__).resolve().parents[3] / "bin" / "feature_setup.py"
        patcher = mock.patch.object(cli, "SETUP_HELPER", helper)
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_up_main(self, root: Path) -> None:
        from android_workflow.cli import run_setup

        run_setup(root)
        (root / ".ai/project-profile.md").write_text(PROFILE, encoding="utf-8")
        (root / ".ai/android-workflow.json").write_text(json.dumps({
            "device": {"application_id": "com.example"}, "commands": {"format_check": "none"}}), encoding="utf-8")
        self.assertEqual(run_setup(root, accept=True)["status"], "ready")

    def test_a_worktree_with_the_same_build_files_adopts_the_main_checkouts_setup(self) -> None:
        from android_workflow.cli import run_setup

        with GitProject() as root, tempfile.TemporaryDirectory() as other:
            self.set_up_main(root)
            worktree = Path(other).resolve() / "wt"
            git(root, "worktree", "add", "-q", str(worktree), "-b", "wt")
            result = run_setup(worktree)  # no --source-repo: the main worktree is found
            copied = (worktree / ".ai/project-profile.md").read_text(encoding="utf-8")
            overrides = json.loads((worktree / ".ai/android-workflow.json").read_text(encoding="utf-8"))
            again = run_setup(worktree)
        self.assertEqual(result["status"], "ready", result["reasons"])
        self.assertEqual(result["adopted_setup"], {"adopted": True, "from": str(root.resolve())})
        self.assertEqual(copied, PROFILE)
        self.assertEqual(overrides["device"]["application_id"], "com.example")
        self.assertEqual(again["status"], "ready")
        self.assertNotIn("adopted_setup", again)  # set up now: nothing to adopt

    def test_added_dependencies_and_version_bumps_still_adopt_the_setup(self) -> None:
        from android_workflow.cli import run_setup

        with GitProject() as root, tempfile.TemporaryDirectory() as other:
            self.set_up_main(root)
            worktree = Path(other).resolve() / "wt"
            git(root, "worktree", "add", "-q", str(worktree), "-b", "wt")
            build = worktree / "app/build.gradle.kts"
            build.write_text(build.read_text(encoding="utf-8")
                             + '\ndependencies {\n    implementation("com.example:lib:2.0")\n    testImplementation(libs.junit)\n}\n',
                             encoding="utf-8")
            catalog = worktree / "gradle/libs.versions.toml"
            catalog.parent.mkdir(parents=True, exist_ok=True)
            source_catalog = root / "gradle/libs.versions.toml"
            source_catalog.parent.mkdir(parents=True, exist_ok=True)
            source_catalog.write_text('[versions]\nkotlin = "2.0.0"\n[libraries]\na = "x:y:1"\n', encoding="utf-8")
            catalog.write_text('[versions]\nkotlin = "2.1.0"\n[libraries]\na = "x:y:2"\nb = "x:z:1"\n', encoding="utf-8")
            result = run_setup(worktree, source_repo=root)
        self.assertEqual(result["adopted_setup"], {"adopted": True, "from": str(root)}, result)

    def test_a_worktree_whose_build_files_differ_is_rechecked_by_code_with_no_agent(self) -> None:
        from android_workflow.cli import run_setup

        with GitProject() as root, tempfile.TemporaryDirectory() as other:
            self.set_up_main(root)
            main_files = {path: path.read_bytes() for path in (root / ".ai").rglob("*") if path.is_file()
                          and "workflow/L-" not in str(path)}
            worktree = Path(other).resolve() / "wt"
            git(root, "worktree", "add", "-q", str(worktree), "-b", "wt")
            (worktree / "app/build.gradle.kts").write_text(
                'plugins { id("com.android.application") }\nandroid { buildFeatures { compose = true } }\n',
                encoding="utf-8")
            result = run_setup(worktree, source_repo=root)
            after = {path: path.read_bytes() for path in main_files}
        self.assertEqual(result["status"], "ready", result["reasons"])
        self.assertEqual([spawn for spawn in result["spawn"] if spawn["blocking"]], [])
        self.assertTrue(result["adopted_setup"]["adopted"])
        self.assertEqual(result["rechecked_setup"]["why"], ["build_changed"])
        self.assertTrue(result["rechecked_setup"]["accepted"])
        self.assertEqual(after, main_files, "the main checkout's setup is never written by a worktree")

    def test_a_stale_main_checkout_is_accepted_again_by_code(self) -> None:
        from android_workflow.cli import run_setup

        with GitProject() as root:
            self.set_up_main(root)
            (root / "core/domain/build.gradle.kts").write_text('plugins { id("java-library") }\n', encoding="utf-8")
            result = run_setup(root)
            again = run_setup(root)
        self.assertEqual(result["status"], "ready", result["reasons"])
        self.assertTrue(result["rechecked_setup"]["accepted"])
        self.assertNotIn("rechecked_setup", again)

    def test_a_changed_application_id_goes_to_the_agent_as_that_fact_only(self) -> None:
        from android_workflow.cli import run_setup, setup_spawns

        with GitProject() as root:
            self.set_up_main(root)
            (root / "app/build.gradle.kts").write_text(
                'plugins { id("com.android.application") }\nandroid { defaultConfig { applicationId = "org.other" } }\n',
                encoding="utf-8")
            result = run_setup(root)
        self.assertEqual(result["status"], "needs_setup_agent")
        delta = next(step for step in result["missing_steps"] if step["step"] == "profile_delta")
        self.assertEqual(len(delta["facts_changed"]), 1)
        self.assertIn("application_id", delta["facts_changed"][0])
        self.assertEqual(result["spawn"][0]["tier"], "standard")
        self.assertEqual(setup_spawns([{"step": "profile", "blocking": True}])[0]["tier"], "strong")

    def test_a_cited_file_that_moved_is_pointed_at_its_new_place(self) -> None:
        from android_workflow.cli import run_setup

        with GitProject() as root:
            self.set_up_main(root)
            profile = root / ".ai/project-profile.md"
            profile.write_text(PROFILE + "| Old | legacy | `app/src/main/java/com/example/Old.kt:2` |\n"
                               "| Gone | removed | `app/src/main/java/com/example/Gone.kt:1` |\n", encoding="utf-8")
            (root / "app/src/main/java/com/example/Gone.kt").write_text("class Gone\n", encoding="utf-8")
            git(root, "add", "-A")
            self.assertEqual(run_setup(root, accept=True)["status"], "ready")
            (root / "app/src/main/java/com/example/legacy").mkdir()
            git(root, "mv", "app/src/main/java/com/example/Old.kt", "app/src/main/java/com/example/legacy/Old.kt")
            git(root, "rm", "-qf", "app/src/main/java/com/example/Gone.kt")
            result = run_setup(root)
            text = profile.read_text(encoding="utf-8")
        self.assertEqual(result["status"], "ready", result["reasons"])
        self.assertIn("`app/src/main/java/com/example/legacy/Old.kt:2`", text)
        self.assertNotIn("Gone.kt", text)
        self.assertEqual(result["rechecked_setup"]["dropped"], ["app/src/main/java/com/example/Gone.kt"])

    def test_rule_and_skill_documents_are_not_build_files(self) -> None:
        from android_workflow.cli import run_setup

        with GitProject() as root:
            self.set_up_main(root)
            (root / ".ai/skills/x").mkdir(parents=True)
            (root / ".ai/skills/x/SKILL.md").write_text("a checklist\n", encoding="utf-8")
            (root / ".ai/skills/x/rules.toml").write_text('title = "a checklist"\n', encoding="utf-8")
            (root / "AGENTS.md").write_text("rules\n", encoding="utf-8")
            result = run_setup(root)
        self.assertEqual(result["status"], "ready")
        self.assertNotIn("rechecked_setup", result, "nothing changed in the build: nothing to re-check")

    def test_a_source_never_accepted_is_not_adopted(self) -> None:
        from android_workflow.cli import run_setup

        with GitProject() as root, tempfile.TemporaryDirectory() as other:
            run_setup(root)
            worktree = Path(other).resolve() / "wt"
            git(root, "worktree", "add", "-q", str(worktree), "-b", "wt")
            result = run_setup(worktree, source_repo=root)
        self.assertFalse(result["adopted_setup"]["adopted"])
        self.assertEqual(result["spawn"][0]["tier"], "strong")

    def test_review_rechecks_the_effective_variant_and_only_routes_changed_facts(self) -> None:
        from android_workflow.cli import run_setup
        from android_workflow.paths import set_current

        with GitProject() as root, tempfile.TemporaryDirectory() as other:
            self.set_up_main(root)
            overrides = {"device": {"app_module": ":app", "application_id": "com.example.dev"},
                         "commands": {"format_check": "none", "install": "./gradlew :app:installDevDebug"},
                         "module_commands": {"unit_tests": "./gradlew {module}:testDevDebugUnitTest"}}
            path = root / ".ai/android-workflow.json"
            path.write_text(json.dumps(overrides), encoding="utf-8")
            worktree = Path(other).resolve() / "wt-review"
            git(root, "worktree", "add", "-q", str(worktree), "-b", "review")
            set_current(worktree, "PR-1")
            folder = run_dir(worktree)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "pr-context.json").write_text('{"own_pr": true}', encoding="utf-8")
            (worktree / "gradlew").touch()
            for name in ("app/build.gradle.kts", "settings.gradle.kts"):
                build = worktree / name
                with build.open("a", encoding="utf-8") as stream:
                    stream.write("\n// reviewed edit\n")
            model = {"tasks": {":app": ["installDevDebug", "testDevDebugUnitTest"]},
                     "applications": {":app": {"devDebug": "com.example.dev", "prodDebug": "com.example.prod"}}}
            with mock.patch("android_workflow.setup_recheck.gradle_inventory", return_value=model) as probe:
                first = run_setup(worktree, source_repo=root)
                again = run_setup(worktree, source_repo=root)
                self.assertEqual(probe.call_count, 1)
            self.assertEqual(first["status"], "ready")
            self.assertEqual(first["rechecked_setup"]["build_check"], "gradle")
            self.assertIsNone(first["probe"])
            self.assertEqual(read_json(pending_setup_path(worktree))["tokens"], 0)
            self.assertNotIn("rechecked_setup", again)

            with (worktree / "app/build.gradle.kts").open("a", encoding="utf-8") as stream:
                stream.write('\napplicationIdSuffix = ".changed"\n')
            model["applications"][":app"]["devDebug"] = "com.example.changed"
            model["tasks"][":app"].remove("testDevDebugUnitTest")
            with mock.patch("android_workflow.setup_recheck.gradle_inventory", return_value=model):
                delta = run_setup(worktree, source_repo=root)
            self.assertEqual(delta["spawn"][0]["tier"], "standard")
            self.assertTrue(Path(delta["probe"]).is_file())
            step = delta["missing_steps"][0]
            self.assertEqual(step["step"], "profile_delta")
            self.assertEqual(step["changed_build_files"], ["app/build.gradle.kts"])
            self.assertEqual([fact.split(":")[0] for fact in step["facts_changed"]], ["unit_tests", "application_id"])
            self.assertEqual(path.read_text(encoding="utf-8"), json.dumps(overrides))

    def test_review_of_other_authors_does_not_execute_gradle_to_recheck_setup(self) -> None:
        from android_workflow.cli import run_setup
        from android_workflow.paths import set_current

        with GitProject() as root:
            self.set_up_main(root)
            set_current(root, "PR-2")
            folder = run_dir(root)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "pr-context.json").write_text('{"own_pr": false}', encoding="utf-8")
            (root / "gradlew").touch()
            with mock.patch("android_workflow.setup_recheck.gradle_inventory") as probe:
                result = run_setup(root)
            probe.assert_not_called()
        self.assertEqual(result["rechecked_setup"]["build_check"], "source")


class ChangedFactsTests(unittest.TestCase):
    def test_a_formatter_or_variant_the_build_no_longer_has_is_named(self) -> None:
        from android_workflow.setup_recheck import changed_facts

        with tempfile.TemporaryDirectory() as root:
            recorded = {"commands": {"format_check": "./gradlew lintKotlin"},
                        "module_commands": {"unit_tests": "./gradlew {module}:testProdDebugUnitTest"}}
            same = {"quality": {"format_check": "./gradlew lintKotlin", "has_product_flavors": True,
                                "product_flavors": ["prod", "dev"]}}
            moved = {"quality": {"format_check": "./gradlew spotlessCheck", "has_product_flavors": True,
                                 "product_flavors": ["store"]}}
            self.assertEqual(changed_facts(Path(root), recorded, same), [])
            problems = changed_facts(Path(root), recorded, moved)
        self.assertEqual([line.split(":")[0] for line in problems], ["format_check", "variant"])

if __name__ == "__main__":
    unittest.main()

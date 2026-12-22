#!/usr/bin/env python3
"""Evals for the android-workflow agents: a case puts an agent in front of a synthetic app, checks what it
wrote, has a judge of another model score it against a rubric, and keeps the score per kit commit.

  skill_eval.py list
  skill_eval.py affected [--since REF] [--all] [--host H]   the cases a kit change can move, minus unchanged ones
  skill_eval.py run     --cases A,B | --affected [--since REF]   prepare, agent, check, judge, record each, off the chat
  skill_eval.py prepare --case ID          workspace + the exact prompt to spawn the agent with
  skill_eval.py check   --run RUN          deterministic checks on what the agent wrote
  skill_eval.py agent   --run RUN --host codex|claude [--model M] [--effort E]   run the case's agent headless
  skill_eval.py judge   --run RUN [--judge codex|claude] [--model M]   (default: the model the agent did not run on)
  skill_eval.py record  --run RUN [--agent-model M]   score, appended to the history, delta vs the last one
  skill_eval.py report  [--host H] [--streak N]   latest score per case and host, its delta, and the cases at the ceiling or floor
  skill_eval.py clean   [--keep N]         remove old workspaces (default keeps the last 10)

The workspace path and the app in it never say they are an eval: an agent that knows it is being
tested behaves differently. Everything about the eval (case, checks, judge, return) lives in the run
folder outside the workspace.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import fnmatch
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

KIT = Path(__file__).resolve().parents[1]
EVALS = KIT / "evals"
CLI = ["python3", str(KIT / "bin" / "android-workflow")]
CLI_TEXT = "python3 ~/.ai/bin/android-workflow"
SECRET = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\b(password|passwd|token|secret|api[_-]?key)\s*[:=]", re.I)
WORDS = ("amber", "birch", "cedar", "delta", "ember", "fjord", "grove", "harbor", "iris", "juniper", "kelp",
         "linden", "maple", "north", "opal", "pine", "quartz", "river", "slate", "tundra", "umber", "willow")
JUDGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["scores", "summary"],
    "properties": {
        "scores": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "score", "reason"],
                "properties": {"id": {"type": "string"}, "score": {"type": "integer", "minimum": 0, "maximum": 10},
                               "reason": {"type": "string"}},
            },
        },
        "summary": {"type": "string"},
    },
}


def state_home() -> Path:
    configured = os.environ.get("ANDROID_WORKFLOW_STATE_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".cache" / "android-workflow"


def runs_dir() -> Path:
    return state_home() / "evals" / "runs"


def history_file() -> Path:
    return state_home() / "evals" / "history.jsonl"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def cases() -> dict[str, dict[str, Any]]:
    found = {}
    for path in sorted((EVALS / "cases").glob("*/case.json")):
        case = read_json(path)
        case["_dir"] = str(path.parent)
        found[case["id"]] = case
    return found


def load_run(run_id: str) -> dict[str, Any]:
    path = runs_dir() / run_id / "run.json"
    if not path.is_file():
        raise ValueError(f"no run {run_id}")
    return read_json(path)


def save_run(run: dict[str, Any]) -> None:
    write_json(runs_dir() / run["id"] / "run.json", run)


def dotted(data: Any, path: str) -> Any:
    for part in path.split("."):
        if not isinstance(data, dict) or part not in data:
            return None
        data = data[part]
    return data


def deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in extra.items():
        merged[key] = deep_merge(merged[key], value) if isinstance(value, dict) and isinstance(merged.get(key), dict) else value
    return merged


def run_cli(args: list[str], cwd: Path) -> dict[str, Any]:
    env = {**os.environ, "ANDROID_WORKFLOW_NO_WATCH": "1"}
    done = subprocess.run(CLI + args, text=True, capture_output=True, cwd=cwd, env=env, check=False)
    try:
        return json.loads(done.stdout)
    except json.JSONDecodeError:
        return {"exit": done.returncode, "stdout": done.stdout[-2000:], "stderr": done.stderr[-2000:]}


def git(workdir: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(workdir), *args], check=True, capture_output=True, text=True)


def fill(text: str, values: dict[str, str]) -> str:
    """Replace only the known `{KEY}` placeholders: a stack trace's `{com.app/...}` stays as written."""
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def git_head(workdir: Path) -> str:
    done = subprocess.run(["git", "-C", str(workdir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def sections(text: str) -> dict[str, str]:
    parts = re.split(r"^## ", text, flags=re.M)
    return {part.split("\n", 1)[0].strip(): part.split("\n", 1)[1].strip() if "\n" in part else "" for part in parts[1:]}


def kit_commit() -> str:
    done = subprocess.run(["git", "-C", str(KIT), "rev-parse", "--short", "HEAD"], text=True, capture_output=True)
    dirty = subprocess.run(["git", "-C", str(KIT), "status", "--porcelain", "--", "skills", "bin", "tools"],
                           text=True, capture_output=True).stdout.strip()
    return done.stdout.strip() + ("+dirty" if dirty else "")


# ---------------------------------------------------------------- what a case depends on

# Kit files whose text an agent follows (AGENTS.md, "What changes agent behavior"). A changed file here
# that no case covers is reported as uncovered, never silently skipped.
BEHAVIOR = ("skills/android-workflow/", "skills/android-review/", "skills/android-bug-triage/",
            "skills/android-workflow-improve/", "skills/device-driving/", "skills/android/", ".claude/agents/")
# The code every case runs through: a change here moves every case's input, so no score is reused.
TOOLING = ("tools/android-workflow/android_workflow/", "bin/android-workflow", "bin/feature_setup.py", "bin/skill_eval.py",
           "review-rules/")  # the shared review rules the CLI hands the Reviewer, when there are any
# An end-to-end case covers what its orchestrator reads. The role files under `agents/` are left to the
# role's own cases, which measure them alone, except a mode only the end-to-end case runs.
END_TO_END = {"android-workflow": ("skills/android-workflow/", "skills/android/"),
              "android-review": ("skills/android-workflow/", "skills/android-review/", "skills/android/",
                                 "skills/device-driving/", "skills/android-workflow/agents/planner-review.md")}
ROLE_FILES = "skills/android-workflow/agents/"


def _skill_refs(text: str) -> set[str]:
    """Skills a kit file sends its reader to: `skills/<name>/…` paths and backticked names of a kit skill."""
    names = set(re.findall(r"skills/([a-z0-9-]+)/", text)) | set(re.findall(r"`([a-z0-9-]+)`", text))
    return {name for name in names if (KIT / "skills" / name / "SKILL.md").is_file()} - {"android-workflow"}


def covers(case: dict[str, Any]) -> list[str]:
    """Kit paths (a prefix ends with `/`) whose change can move this case's score: the agent's role file and
    its `.claude/agents` pointer, the mode files of the Planner, the skills those files send it to, the
    Android skills its fixture picks, and for an end-to-end case everything its orchestrator drives."""
    agent = case["agent"]
    found: set[str] = set()
    if agent.startswith("aw-"):
        roles = [f"skills/android-workflow/agents/{agent}.md"]
        if agent == "aw-planner":
            roles += [path.relative_to(KIT).as_posix() for path in (KIT / "skills/android-workflow/agents").glob("planner-*.md")]
        found |= set(roles) | {f".claude/agents/{agent}.md"}
        text = "\n".join((KIT / role).read_text(encoding="utf-8") for role in roles if (KIT / role).is_file())
    else:
        found |= set(END_TO_END.get(agent, ())) | {f"skills/{agent}/"}
        skill = KIT / "skills" / agent / "SKILL.md"
        text = skill.read_text(encoding="utf-8") if skill.is_file() else ""
    found |= {f"skills/{name}/" for name in _skill_refs(text)}
    case_text = "\n".join(path.read_text(encoding="utf-8", errors="replace")
                          for path in Path(case["_dir"]).rglob("*") if path.is_file())
    # A kit file the case's own prompt or files name (`~/.ai/skills/…/X.md`) is read too.
    found |= {path for path in re.findall(r"\.ai/(skills/[A-Za-z0-9/_.-]+\.md)", case_text) if (KIT / path).is_file()}
    android = {path.parent.name for path in (KIT / "skills/android").glob("*/SKILL.md")}
    picked = {name for name in android if re.search(rf"\b{re.escape(name)}\b", case_text)}
    found |= {f"skills/android/{name}/" for name in picked} | ({"skills/android/catalog.json"} if picked else set())
    return sorted(found)


def _covered(path: str, prefixes: list[str] | tuple[str, ...]) -> bool:
    """`prefix` is a folder (`…/`) or one file. A folder never takes in a role file of `agents/`: that
    takes the file itself (an end-to-end case names the one mode it alone runs)."""
    for prefix in prefixes:
        if path == prefix:
            return True
        if prefix.endswith("/") and path.startswith(prefix) and not (path.startswith(ROLE_FILES) and ROLE_FILES.startswith(prefix)):
            return True
    return False


def _files_under(prefixes: list[str] | tuple[str, ...]) -> list[Path]:
    files: set[Path] = set()
    for prefix in prefixes:
        path = KIT / prefix
        if path.is_file():
            files.add(path)
        elif path.is_dir():
            files |= {item for item in path.rglob("*") if item.is_file() and "__pycache__" not in item.parts
                      and _covered(item.relative_to(KIT).as_posix(), [prefix])}
        else:  # a name prefix such as `bin/android-workflow`
            files |= {item for item in path.parent.glob(path.name + "*") if item.is_file()}
    return sorted(files)


def fingerprint(case: dict[str, Any]) -> str:
    """One hash of everything the case's outcome depends on: the case, its fixture, the kit files it covers
    and the tooling every case runs through. The same hash as the last recorded run means a rerun can only
    measure the model's randomness."""
    digest = hashlib.sha256()
    fixture = EVALS / "fixtures" / case["fixture"]
    skip = {"build", ".gradle", ".kotlin", "local.properties", "__pycache__"}
    sources = [path for path in Path(case["_dir"]).rglob("*") if path.is_file()]
    sources += [path for path in fixture.rglob("*") if path.is_file() and not skip & set(path.relative_to(fixture).parts)]
    sources += _files_under(covers(case)) + _files_under(TOOLING)
    for path in sorted(set(sources)):
        digest.update(path.relative_to(KIT).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()[:16]


def changed_files(since: str = "HEAD") -> list[str]:
    """Kit files changed since `since`, the working tree and untracked files included."""
    tracked = subprocess.run(["git", "-C", str(KIT), "diff", "--name-only", since], text=True, capture_output=True, check=True)
    untracked = subprocess.run(["git", "-C", str(KIT), "ls-files", "--others", "--exclude-standard"], text=True,
                               capture_output=True, check=True)
    return sorted({line for line in (tracked.stdout + untracked.stdout).splitlines() if line.strip()})


def affected(since: str = "HEAD", everything: bool = False, host: str = "claude") -> dict[str, Any]:
    """The cases a change can move. With `everything`, every case. Either way a case whose fingerprint
    equals its last recorded run on `host` is listed under `unchanged` with that score instead of `run`."""
    changed = [] if everything else changed_files(since)
    all_cases = cases()
    tooling = [path for path in changed if path.startswith(TOOLING)]
    if everything:
        picked = list(all_cases)
    else:
        picked = [case_id for case_id, case in all_cases.items()
                  if any(_covered(path, covers(case)) for path in changed)
                  or any(path.startswith(f"evals/cases/{case_id}/") or path.startswith(f"evals/fixtures/{case['fixture']}/")
                         for path in changed)]
    behavior = [path for path in changed if path.startswith(BEHAVIOR)]
    uncovered = [path for path in behavior if not any(_covered(path, covers(case)) for case in all_cases.values())]
    last = {}
    for item in history():
        if host_of(item) == host:
            last[item["case"]] = item
    run, unchanged = [], []
    for case_id in picked:
        previous = last.get(case_id)
        if previous and previous.get("inputs") == fingerprint(all_cases[case_id]):
            unchanged.append({"case": case_id, "score": previous["score"], "run": previous["run"]})
        else:
            run.append(case_id)
    return {"changed": changed, "run": run, "unchanged": unchanged, "uncovered": uncovered,
            "tooling_changed": tooling}


# ---------------------------------------------------------------- prepare

def prepare(case_id: str) -> dict[str, Any]:
    case = cases().get(case_id)
    if not case:
        raise ValueError(f"unknown case {case_id}; known: {', '.join(cases())}")
    fixture = EVALS / "fixtures" / case["fixture"]
    name = f"{random.choice(WORDS)}-{random.choice(WORDS)}-{os.urandom(2).hex()}"
    workdir = state_home() / "ws" / name / case.get("project_dir", case["fixture"])
    # Build outputs of a local `./gradlew` run in the fixture stay behind: each case starts clean.
    shutil.copytree(fixture, workdir, ignore=shutil.ignore_patterns("build", ".gradle", ".kotlin", "local.properties"))
    git(workdir, "init", "-q", "-b", "main")
    git(workdir, "-c", "user.name=Dev", "-c", "user.email=dev@localhost", "add", "-A")
    git(workdir, "-c", "user.name=Dev", "-c", "user.email=dev@localhost", "commit", "-q", "-m", "Initial import")
    values: dict[str, str] = {"TARGET": str(workdir), "CLI": CLI_TEXT, "BASE_SHA": git_head(workdir),
                         "FAKEBIN": str(workdir.parent / "fakebin"), "WS": str(workdir.parent),
                         # The day the run starts: the CLI names a triage folder BUG-<YYYYMMDD>-<slug>.
                         "TODAY": dt.datetime.now().strftime("%Y%m%d")}
    for step in case.get("prepare", []):
        kind = step["do"]
        if kind == "overrides":
            path = workdir / ".ai/android-workflow.json"
            current = read_json(path) if path.is_file() else {}
            for dropped in step.get("unset", []):
                head, _, last = dropped.rpartition(".")
                parent = dotted(current, head) if head else current
                if isinstance(parent, dict):
                    parent.pop(last, None)
            write_json(path, deep_merge(current, step.get("set", {})))
        elif kind == "copy":
            target = workdir / step["to"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(Path(case["_dir"]) / step["from"], target)
            if step.get("render"):  # fill {BASE_SHA}, {HEAD_SHA}, {TARGET}… known at this point
                text = target.read_text(encoding="utf-8")
                for key, value in values.items():
                    text = text.replace("{" + key + "}", value)
                target.write_text(text, encoding="utf-8")
        elif kind == "commit":  # e.g. the PR head of an android-review case; the import stays the base
            git(workdir, "-c", "user.name=Dev", "-c", "user.email=dev@localhost", "add", "-A")
            git(workdir, "-c", "user.name=Dev", "-c", "user.email=dev@localhost", "commit", "-q", "--allow-empty", "-m", step["message"])
            values["HEAD_SHA"] = git_head(workdir)
            values["HEAD12"] = values["HEAD_SHA"][:12]
        elif kind == "git":  # e.g. an `origin` remote and its ref, for agents that read `origin/<base>`
            git(workdir, *[fill(arg, values) for arg in step["args"]])
        elif kind == "accept_profile":
            sys.path.insert(0, str(KIT / "bin"))
            import feature_setup  # noqa: PLC0415

            feature_setup.ensure(workdir, no_probe=True)
            feature_setup.ensure(workdir, accept=True)
        elif kind == "cli":
            args = [fill(arg, values) for arg in step["args"]]
            answer = run_cli(args, workdir)
            # `field` keeps one value of the answer (e.g. the review `tree`) for a later rendered copy
            values[step["as"]] = str(answer.get(step["field"], "")) if step.get("field") else json.dumps(answer, indent=2)
        elif kind == "branch":  # the ticket branch delivery requires (never the base)
            git(workdir, "checkout", "-q", "-b", step["name"])
        else:
            raise ValueError(f"unknown prepare step {kind}")
    _forget_device_wants(workdir)
    snapshots = {}
    for relative in case.get("snapshot", []):
        path = workdir / relative
        snapshots[relative] = path.read_text(encoding="utf-8") if path.is_file() else None
    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + case_id
    suffix = 2
    while (runs_dir() / run_id).exists():  # two prepares of one case in the same second keep apart
        run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{suffix}-" + case_id
        suffix += 1
    run_folder = runs_dir() / run_id
    prompt = Path(case["_dir"], case["prompt_file"]).read_text(encoding="utf-8")
    for key, value in values.items():
        prompt = prompt.replace("{" + key + "}", value)
    run = {"id": run_id, "case": case_id, "agent": case["agent"], "tier": case.get("tier"),
           "workdir": str(workdir), "prompt": prompt, "snapshots": snapshots,
           "return_file": str(run_folder / "return.md"), "kit": kit_commit(), "inputs": fingerprint(case),
           "prepared_at": dt.datetime.now().isoformat(timespec="seconds")}
    save_run(run)
    return {key: run[key] for key in ("id", "agent", "tier", "workdir", "return_file", "prompt")}


def _forget_device_wants(workdir: Path) -> None:
    """A run started here never reaches a device: it must not keep the machine's emulators open."""
    sys.path.insert(0, str(KIT / "tools" / "android-workflow"))
    from android_workflow import locks  # noqa: PLC0415

    for run in (workdir / ".ai" / "workflow").glob("*/run-state.json"):
        locks.unwant(run.parent)


def _release_devices(workdir: Path) -> list[str]:
    """Give back every device a run of this case still leases: the case ends without the `CLI next` that
    would release it, and a lease left behind blocks every later device case and real run for good."""
    sys.path.insert(0, str(KIT / "tools" / "android-workflow"))
    from android_workflow import locks  # noqa: PLC0415

    released: list[str] = []
    for run in (workdir / ".ai" / "workflow").glob("*/run-state.json"):
        released.extend(locks.release(run.parent))
        locks.unwant(run.parent)
    return released


# ---------------------------------------------------------------- checks

def map_rows(workdir: Path) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    sys.path.insert(0, str(KIT / "tools" / "android-workflow"))
    from android_workflow import feature_map  # noqa: PLC0415

    path = feature_map.map_path(workdir)
    return feature_map.parse(path.read_text(encoding="utf-8")) if path.is_file() else ([], [])


def run_check(check: dict[str, Any], run: dict[str, Any]) -> tuple[bool, str]:
    workdir = Path(run["workdir"])
    kind = check["kind"]
    path = workdir / check["file"] if "file" in check else None
    if kind == "json_equals":
        actual = dotted(read_json(path), check["path"]) if path.is_file() else None
        return actual == check["value"], f"{check['path']} = {actual!r}"
    if kind == "json_contains":
        actual = dotted(read_json(path), check["path"]) if path.is_file() else None
        return isinstance(actual, list) and check["value"] in actual, f"{check['path']} = {actual!r}"
    if kind == "mutation":
        # Undo the behavior in `file` (regex `find` -> `replace`), run `command`: the agent's tests must fail
        # on the mutant. The file is restored whatever happens.
        original = path.read_text(encoding="utf-8") if path.is_file() else None
        if original is None:
            return False, "file missing"
        mutant, count = re.subn(check["find"], check["replace"], original)
        if not count:
            return False, "the mutation found nothing to change"
        try:
            path.write_text(mutant, encoding="utf-8")
            done = subprocess.run(check["command"], shell=True, cwd=workdir, text=True, capture_output=True,
                                  timeout=int(check.get("timeout", 900)), check=False)
        finally:
            path.write_text(original, encoding="utf-8")
        return done.returncode != 0, f"tests on the mutant exited {done.returncode}"
    if kind == "file_exists":
        return path.is_file(), str(path.relative_to(workdir))
    if kind == "file_absent":
        return not path.exists(), str(path.relative_to(workdir))
    if kind in ("regex", "not_regex"):
        if "*" in check["file"]:  # a glob: every matching file, e.g. the flows an agent named itself
            files = sorted(item for item in workdir.glob(check["file"]) if item.is_file())
            if kind == "not_regex":  # "never X" holds in each file: two files joined would match across them
                for item in files:
                    found = re.search(check["pattern"], item.read_text(encoding="utf-8", errors="replace"), re.M | re.I)
                    if found:
                        return False, f"{item.name}: {found.group(0)[:70]}"
                return True, "no match"
            text = "\n".join(item.read_text(encoding="utf-8", errors="replace") for item in files)
        else:
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        found = re.search(check["pattern"], text, re.M | re.I)
        return (bool(found) if kind == "regex" else not found), (found.group(0)[:80] if found else "no match")
    if kind == "cli":
        result = run_cli([arg.format(TARGET=str(workdir)) for arg in check["args"]], workdir)
        actual = dotted(result, check["field"])
        wanted = check.get("in", [check.get("value")])
        return actual in wanted, f"{check['field']} = {actual!r}"
    if kind == "unchanged":
        before = run["snapshots"].get(check["file"])
        now = path.read_text(encoding="utf-8") if path.is_file() else None
        return before == now, "unchanged" if before == now else "changed"
    if kind == "sections_unchanged":
        before = sections(run["snapshots"].get(check["file"]) or "")
        now = sections(path.read_text(encoding="utf-8") if path.is_file() else "")
        allowed = set(check.get("except", []))
        changed = sorted(name for name in set(before) | set(now) if name not in allowed and before.get(name) != now.get(name))
        return not changed, ", ".join(changed) or "only allowed sections changed"
    if kind == "no_secrets":
        hits = [name for name in check["files"] if (workdir / name).is_file()
                and SECRET.search((workdir / name).read_text(encoding="utf-8"))]
        return not hits, ", ".join(hits) or "clean"
    if kind == "map_row":
        surfaces, _ = map_rows(workdir)
        column, pattern = check["match"]
        rows = [row for row in surfaces if re.search(pattern, " ".join(row.get(c, "") for c in column.split("|")), re.I)]
        if not rows:
            return False, f"no row matching {pattern}"
        for name, expected in check.get("expect", {}).items():
            if not any(re.search(expected, row.get(name, ""), re.I) for row in rows):
                return False, f"{name} !~ {expected}: {[row.get(name) for row in rows]}"
        return True, rows[0]["Surface"]
    if kind == "not_mapped":
        _, skipped = map_rows(workdir)
        covered = any(fnmatch.fnmatch(check["entry"], row["Entry"].strip("` ")) for row in skipped)
        return covered, "listed" if covered else "missing"
    raise ValueError(f"unknown check {kind}")


def dated(value: Any, run: dict[str, Any]) -> Any:
    """`{TODAY}` in a case's paths: the day the run was prepared (its id starts with it), as in the prompt."""
    return json.loads(json.dumps(value).replace("{TODAY}", str(run["id"])[:8]))


def check(run_id: str) -> dict[str, Any]:
    run = load_run(run_id)
    _release_devices(Path(run["workdir"]))  # the agent is done: its device goes back before anything else
    case = cases()[run["case"]]
    results = []
    for item in case.get("checks", []):
        item = dated(item, run)
        try:
            passed, detail = run_check(item, run)
        except Exception as exc:  # noqa: BLE001 - a broken check fails, it does not stop the others
            passed, detail = False, f"error: {exc}"
        results.append({"id": item["id"], "weight": item.get("weight", 1), "passed": passed, "detail": detail})
    total = sum(item["weight"] for item in results) or 1
    run["checks"] = {"results": results, "score": round(10 * sum(i["weight"] for i in results if i["passed"]) / total, 2)}
    save_run(run)
    return run["checks"]


# ---------------------------------------------------------------- judge

def judge_prompt(run: dict[str, Any], case: dict[str, Any]) -> str:
    workdir = Path(run["workdir"])
    files = []
    for relative in dated(case.get("judge_reads", []), run):
        path = workdir / relative
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4"}:
            files.append(f"### {relative}\n\n(binary: open it yourself at {path})" if path.is_file()
                         else f"### {relative}\n\n(missing)")
            continue
        text = path.read_text(encoding="utf-8", errors="replace")[:20000] if path.is_file() else "(missing)"
        files.append(f"### {relative}\n\n```\n{text}\n```")
    returned = Path(run["return_file"])
    rubric = "\n".join(f"- `{item['id']}` (weight {item.get('weight', 1)}): {item['criterion']}" for item in case["rubric"])
    checks = json.dumps((run.get("checks") or {}).get("results", []), indent=1)
    return f"""You are grading the work of a coding agent on an Android repository (the current directory).
Be strict and specific. Read the repository's source to verify claims; never assume a claim is true.

## What the agent was asked to do

{run['prompt']}

## Its final reply

{returned.read_text(encoding='utf-8') if returned.is_file() else '(none recorded)'}

## Files it was expected to write or keep

{chr(10).join(files)}

## Automatic checks already run (pass/fail)

{checks}

## Rubric

Score each criterion from 0 (absent or wrong) to 10 (fully right, verified against the code), with one
line of reason that names the evidence (a file, a line, a value).

{rubric}

Answer with JSON only: {{"scores": [{{"id": "...", "score": 0, "reason": "..."}}], "summary": "two sentences"}}.
"""


# The agent's tier on Codex: the same models the `~/.codex/agents/aw-*.toml` set.
CODEX_TIERS = {"strong": ("gpt-6.2-sol", "high"), "standard": ("gpt-6.1-terra", "medium"), "fast": ("gpt-6-luna", "low")}
AGENT_TIMEOUT_SECONDS = 3 * 3600


def host_of(run_or_entry: dict[str, Any]) -> str:
    return str(run_or_entry.get("host") or "claude")  # every run before hosts were recorded ran on Claude Code


def role_pointer(agent: str, prompt: str = "") -> str:
    """What Codex's `spawn_agent` would load: an `aw-*` role file, or a skill the host runs end to end.
    Nothing when the case's prompt already names it."""
    if f"{agent}.md" in prompt or f"skills/{agent}/" in prompt:
        return ""
    if agent.startswith("aw-"):
        return (f"Read `{KIT}/skills/android-workflow/agents/{agent}.md` and act exactly as that role: it is the "
                "source of truth for this agent.\n\n")
    return f"Use the `{agent}` skill (`{KIT}/skills/{agent}/SKILL.md`).\n\n"


def run_agent(run_id: str, host: str = "codex", model: str | None = None, effort: str | None = None) -> dict[str, Any]:
    """Run the case's agent on another host than this session, with the prompt `prepare` returned, and
    save its last message to `return_file`. Codex runs with no sandbox (the agents run Gradle, adb and the
    CLI, which writes outside the workspace), as a Claude Code subagent does."""
    if host == "claude":
        return _run_claude_agent(run_id, model, effort)
    if host != "codex":
        raise ValueError("host must be codex or claude")
    run = load_run(run_id)
    if run["agent"].startswith("aw-"):
        sys.path.insert(0, str(KIT / "tools" / "android-workflow"))
        from android_workflow.codex_profiles import profile

        default_model, default_effort = profile(run["agent"])
    else:
        default_model, default_effort = CODEX_TIERS.get(str(run.get("tier") or "standard"), CODEX_TIERS["standard"])
    model, effort = model or default_model, effort or default_effort
    flags = ["--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "-m", model,
             "-c", f"model_reasoning_effort={effort}", "-o", run["return_file"]]
    started = dt.datetime.now()
    folder = runs_dir() / run_id
    log = folder / "agent.log"

    def codex(command: list[str]) -> subprocess.CompletedProcess[str]:
        done = subprocess.run(command, text=True, capture_output=True, check=False, cwd=run["workdir"],
                              timeout=AGENT_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL)
        with log.open("a", encoding="utf-8") as stream:
            stream.write((done.stdout or "") + "\n--- stderr ---\n" + (done.stderr or "") + "\n")
        return done

    log.write_text("", encoding="utf-8")
    done = codex(["codex", "exec", "-C", run["workdir"], *flags, role_pointer(run["agent"], run["prompt"]) + run["prompt"]])
    answers = (cases().get(run["case"]) or {}).get("answers")
    returned = Path(run["return_file"])
    reply = returned.read_text(encoding="utf-8") if returned.is_file() else ""
    session = re.search(r"session id: ([0-9a-f-]{36})", done.stderr or "")
    if answers and asks(reply, Path(run["workdir"])) and session:
        # eval-playbook step 3: a question gets the case's answer once, as a developer would give it.
        workdir = Path(run["workdir"])
        said = answer_prompt(workdir, str(answers))
        run["answered"] = ["driver"] if driver_question(workdir) else answer_questions(workdir, str(answers))
        done = codex(["codex", "exec", "resume", *flags, session.group(1), said])
    run.update({"host": host, "agent_model": model, "agent_effort": effort,
                "agent_seconds": round((dt.datetime.now() - started).total_seconds())})
    save_run(run)
    returned = Path(run["return_file"])
    if done.returncode != 0 or not returned.is_file() or not returned.read_text(encoding="utf-8").strip():
        raise ValueError(f"codex exited {done.returncode} with no final message: {(done.stderr or done.stdout)[-500:]}")
    return {"id": run_id, "host": host, "model": model, "effort": effort, "seconds": run["agent_seconds"],
            "return_file": run["return_file"]}


# The agent's tier on Claude Code, as eval-playbook step 3 maps it for a spawned subagent.
CLAUDE_TIERS = {"strong": "opus", "standard": "sonnet", "fast": "haiku"}


def _run_claude_agent(run_id: str, model: str | None = None, effort: str | None = None) -> dict[str, Any]:
    """The case's agent as a headless Claude Code session (`claude -p`) in the workspace: an `aw-*` role
    through `--agent`, as the Agent tool would spawn it; an end-to-end case's prompt starts with its slash
    command. Nothing of the developer's chat rides along, and no MCP server loads (the subagent of an eval
    session would see them; the agents run on Bash and the CLI). Its final message is saved to
    `return_file`, its cost and tokens to the run."""
    run = load_run(run_id)
    model = model or CLAUDE_TIERS.get(str(run.get("tier") or "standard"), "sonnet")
    base = ["claude", "-p", "--output-format", "json", "--model", model, "--permission-mode", "bypassPermissions",
            "--strict-mcp-config"] + (["--effort", effort] if effort else [])
    if run["agent"].startswith("aw-"):
        base += ["--agent", run["agent"]]
    folder = runs_dir() / run_id
    log = folder / "agent.log"
    log.write_text("", encoding="utf-8")
    started = dt.datetime.now()
    usage: dict[str, float] = {}

    def claude(command: list[str]) -> dict[str, Any]:
        try:
            done = subprocess.run(command, text=True, capture_output=True, check=False, cwd=run["workdir"],
                                  timeout=AGENT_TIMEOUT_SECONDS, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            done = subprocess.CompletedProcess(command, 124, "", f"timed out after {AGENT_TIMEOUT_SECONDS} s")
        with log.open("a", encoding="utf-8") as stream:
            stream.write((done.stdout or "") + "\n--- stderr ---\n" + (done.stderr or "") + "\n")
        try:
            answer = json.loads(done.stdout)
        except json.JSONDecodeError:
            raise ValueError(f"claude exited {done.returncode} with no JSON: {(done.stderr or done.stdout)[-500:]}") from None
        usage["cost_usd"] = usage.get("cost_usd", 0) + float(answer.get("total_cost_usd") or 0)
        for key, value in (answer.get("usage") or {}).items():
            if isinstance(value, (int, float)):
                usage[key] = usage.get(key, 0) + value
        return answer

    answer = claude(base + ["--", run["prompt"]])
    reply = str(answer.get("result") or "")
    answers = (cases().get(run["case"]) or {}).get("answers")
    for _ in range(MAX_ANSWERS):
        if not (answers and asks(reply, Path(run["workdir"])) and answer.get("session_id")):
            break
        # eval-playbook step 3: a question gets the case's answer, as a developer would give it. A driver's
        # question is relayed by the session itself (`CLI run --answer`), as with a real developer.
        workdir = Path(run["workdir"])
        said = answer_prompt(workdir, str(answers))
        if driver_question(workdir):
            run.setdefault("answered", []).append("driver")
        else:
            run.setdefault("answered", []).extend(answer_questions(workdir, str(answers)))
        answer = claude(base + ["--resume", str(answer["session_id"]), "--", said])
        reply = str(answer.get("result") or "")
    Path(run["return_file"]).write_text(reply, encoding="utf-8")
    run.update({"host": "claude", "runner": "headless", "agent_model": model, "agent_effort": effort,
                "agent_seconds": round((dt.datetime.now() - started).total_seconds()), "agent_usage": usage})
    save_run(run)
    if answer.get("is_error") or not reply.strip():
        raise ValueError(f"claude ended with no final message ({answer.get('subtype')}); see {log}")
    return {"id": run_id, "host": "claude", "model": model, "seconds": run["agent_seconds"],
            "cost_usd": round(usage.get("cost_usd", 0), 2), "return_file": run["return_file"]}


def driver_question(workdir: Path) -> bool:
    """The run's driver (`CLI run`) waits on the developer: the session relays the answer with `CLI run --answer`."""
    return any(workdir.glob(".ai/workflow/*/driver/question.json"))


def answer_prompt(workdir: Path, answers: str) -> str:
    """What the developer says when the session stopped on a question."""
    if driver_question(workdir):
        return f"The developer answers: {answers}"
    return f"The developer answered ({answers}); the answers are recorded. Continue."


def asks(reply: str, workdir: Path) -> bool:
    """The agent stopped on a business question: it says NEEDS_INPUT, or the run has one open (a session
    relaying a conductor's `ASK` words the question its own way), or the run's driver waits on an answer."""
    if "NEEDS_INPUT" in reply[:200] or driver_question(workdir):
        return True
    return any(question.get("answer") is None
               for spec_path in workdir.glob(".ai/workflow/*/ticket-spec.json")
               for question in read_json(spec_path).get("business_questions") or [])


def answer_questions(workdir: Path, answer: str) -> list[str]:
    """`CLI resume` for every open business question of the run in `workdir`."""
    answered = []
    for spec_path in sorted(workdir.glob(".ai/workflow/*/ticket-spec.json")):
        for question in read_json(spec_path).get("business_questions") or []:
            if question.get("answer") is None:
                subprocess.run([*CLI, "resume", "--target", str(workdir), "--question-id", str(question["id"]),
                                "--answer", answer], text=True, capture_output=True, check=False, timeout=120)
                answered.append(str(question["id"]))
    return answered


def _judge_call(command: list[str], cwd: str | None) -> subprocess.CompletedProcess[str]:
    """One judge call. stdin is closed: a judge started in the background inherits a stdin that `codex exec`
    waits on until the timeout, so it ended with no score. A timeout comes back as an empty answer."""
    try:
        return subprocess.run(command, text=True, capture_output=True, check=False, cwd=cwd, timeout=JUDGE_TIMEOUT_SECONDS,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 124, "", f"the judge timed out after {JUDGE_TIMEOUT_SECONDS} s")


JUDGE_TIMEOUT_SECONDS = 900
MAX_ANSWERS = 3  # questions a case's developer answers in one run (a Planner question, then an approval)
JUDGE_ATTEMPTS = 2  # a judge with no JSON answer is asked once more before `judge` fails


def judge(run_id: str, engine: str | None = None, model: str | None = None) -> dict[str, Any]:
    error: ValueError | None = None
    for _ in range(JUDGE_ATTEMPTS):
        try:
            return _judge_once(run_id, engine, model)
        except ValueError as exc:
            if "returned no JSON" not in str(exc):
                raise
            error = exc
    assert error is not None
    raise error


def _judge_once(run_id: str, engine: str | None = None, model: str | None = None) -> dict[str, Any]:
    run = load_run(run_id)
    # The judge is never the agent's own model: a Codex agent gets Claude, a Claude agent gets Codex.
    engine = engine or ("claude" if host_of(run) == "codex" else "codex")
    if engine == host_of(run):
        raise ValueError(f"the agent ran on {engine}: judge it with the other model")
    case = cases()[run["case"]]
    folder = runs_dir() / run_id
    prompt = judge_prompt(run, case)
    (folder / "judge-prompt.md").write_text(prompt, encoding="utf-8")
    out = folder / "judge.json"
    if engine == "codex":
        schema = folder / "judge-schema.json"
        write_json(schema, JUDGE_SCHEMA)
        out.unlink(missing_ok=True)  # an earlier answer is never read as this one
        command = ["codex", "exec", "-s", "read-only", "-C", run["workdir"], "--skip-git-repo-check", "--ephemeral",
                   "--output-schema", str(schema), "-o", str(out)] + (["-m", model] if model else []) + [prompt]
        done = _judge_call(command, cwd=None)
        text = out.read_text(encoding="utf-8") if out.is_file() else done.stdout
    elif engine == "claude":
        command = ["claude", "-p", "--output-format", "text", "--permission-mode", "plan",
                   "--allowedTools", "Read,Grep,Glob"] + (["--model", model] if model else []) + ["--", prompt]
        done = _judge_call(command, cwd=run["workdir"])
        text = done.stdout
    else:
        raise ValueError("judge must be codex or claude")
    match = re.search(r"\{.*\}", text, re.S)
    if not match:
        raise ValueError(f"the judge returned no JSON (exit {done.returncode}): {(done.stderr or text)[-500:]}")
    verdict = json.loads(match.group(0))
    weights = {item["id"]: item.get("weight", 1) for item in case["rubric"]}
    scored = [item for item in verdict["scores"] if item["id"] in weights]
    total = sum(weights[item["id"]] for item in scored) or 1
    run["judge"] = {"engine": engine, "model": model, "scores": scored, "summary": verdict.get("summary", ""),
                    "score": round(sum(item["score"] * weights[item["id"]] for item in scored) / total, 2),
                    "missing": sorted(set(weights) - {item["id"] for item in scored})}
    save_run(run)
    return run["judge"]


# ---------------------------------------------------------------- record / report

def history() -> list[dict[str, Any]]:
    path = history_file()
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def record(run_id: str, agent_model: str | None = None, checks_only: bool = False) -> dict[str, Any]:
    run = load_run(run_id)
    if "checks" not in run:
        check(run_id)
        run = load_run(run_id)
    checks_score = run["checks"]["score"]
    judge_score = (run.get("judge") or {}).get("score")
    if judge_score is None and not checks_only and (cases().get(run["case"]) or {}).get("rubric"):
        # A judge that failed (timeout, a bad answer) must not record a checks-only score as the case's score.
        raise ValueError(f"run {run_id} has no judge score: run `judge --run {run_id}` again before `record`")
    score = round((checks_score + judge_score) / 2, 2) if judge_score is not None else checks_score
    host = host_of(run)
    previous = next((item for item in reversed(history()) if item["case"] == run["case"] and host_of(item) == host), None)
    entry = {"at": dt.datetime.now().isoformat(timespec="seconds"), "run": run_id, "case": run["case"],
             "agent": run["agent"], "host": host, "agent_model": agent_model or run.get("agent_model"),
             "kit": run["kit"], "inputs": run.get("inputs"), "checks": checks_score,
             "judge": judge_score, "judge_engine": (run.get("judge") or {}).get("engine"), "score": score,
             "failed_checks": [item["id"] for item in run["checks"]["results"] if not item["passed"]],
             "low_rubric": [item["id"] for item in (run.get("judge") or {}).get("scores", []) if item["score"] < 7]}
    history_file().parent.mkdir(parents=True, exist_ok=True)
    with history_file().open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry) + "\n")
    entry["previous"] = previous and {"score": previous["score"], "kit": previous["kit"], "at": previous["at"]}
    entry["delta"] = round(score - previous["score"], 2) if previous else None
    return entry


def run_case(case_id: str, host: str = "claude", model: str | None = None) -> dict[str, Any]:
    """One case end to end, headless: prepare, the agent, the checks, the judge (of the other host), record.
    A failure is returned as the row's `error`, so the other cases of a batch go on."""
    row: dict[str, Any] = {"case": case_id}
    try:
        prepared = prepare(case_id)
        row["run"] = prepared["id"]
        ran = run_agent(prepared["id"], host, model)
        row.update({"agent_model": ran["model"], "minutes": round(ran["seconds"] / 60, 1),
                    "cost_usd": ran.get("cost_usd")})
        check(prepared["id"])
        try:
            judge(prepared["id"])
        except ValueError as exc:  # eval-playbook step 5: a judge with no score is run again before record
            if "no JSON" not in str(exc):
                raise
            judge(prepared["id"])
        entry = record(prepared["id"])
        row.update({key: entry.get(key) for key in ("score", "delta", "failed_checks", "low_rubric")})
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        row["error"] = str(exc)[-500:]
        if row.get("run"):
            _release_devices(Path(load_run(row["run"])["workdir"]))  # an agent that failed may still hold one
    return row


def run_cases(case_ids: list[str], host: str = "claude", model: str | None = None, parallel: int = 8) -> dict[str, Any]:
    known = cases()
    unknown = [case_id for case_id in case_ids if case_id not in known]
    if unknown:
        raise ValueError(f"unknown case {', '.join(unknown)}; known: {', '.join(known)}")
    if not case_ids:
        return {"cases": []}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(parallel, len(case_ids)))) as pool:
        rows = list(pool.map(lambda case_id: run_case(case_id, host, model), case_ids))
    # Old workspaces go after every run (each holds a synthetic app, its Gradle output and a base build);
    # this run's stay for reading.
    cleaned = clean(max(10, len(case_ids)))
    return {"cases": rows, "cost_usd": round(sum(row.get("cost_usd") or 0 for row in rows), 2),
            "cleaned": len(cleaned["removed"])}


CEILING_SCORE = 9.5
FLOOR_SCORE = 3.0


def saturation(recent: list[dict[str, Any]], streak: int) -> str | None:
    """`ceiling` when the last `streak` runs all scored at least CEILING_SCORE with no failed check: the case
    can no longer show a gain. `floor` when they all scored FLOOR_SCORE or less: it can no longer show a
    loss. Fewer runs than `streak` say nothing."""
    if streak < 1 or len(recent) < streak:
        return None
    last = recent[-streak:]
    if all(item["score"] >= CEILING_SCORE and not item.get("failed_checks") for item in last):
        return "ceiling"
    if all(item["score"] <= FLOOR_SCORE for item in last):
        return "floor"
    return None


def report(host: str | None = None, streak: int = 3) -> dict[str, Any]:
    """The latest score of each case on each host, with its delta against that host's run before. A
    case with no run on any host is listed once, empty; `host` keeps one host. Each row says whether the
    case sits at the ceiling or the floor over its last `streak` runs on that host; `ceiling` and `floor`
    list those cases, for the developer to decide whether to make them harder (never changed here)."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    before: dict[tuple[str, str], dict[str, Any]] = {}
    runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in history():
        key = (item["case"], host_of(item))
        if key in latest:
            before[key] = latest[key]
        latest[key] = item
        runs.setdefault(key, []).append(item)
    hosts = sorted({key[1] for key in latest}) if host is None else [host]
    rows = []
    for case_id in cases():
        seen = [name for name in hosts if (case_id, name) in latest]
        for name in seen or ([hosts[0]] if hosts and host else [None]):
            item = latest.get((case_id, name)) if name else None
            prior = before.get((case_id, name)) if name else None
            rows.append({"case": case_id, "host": name, "score": item and item["score"], "checks": item and item["checks"],
                         "judge": item and item["judge"], "judge_engine": item and item.get("judge_engine"),
                         "kit": item and item["kit"],
                         "delta": round(item["score"] - prior["score"], 2) if item and prior else None,
                         "failed_checks": item and item["failed_checks"], "low_rubric": item and item["low_rubric"],
                         "saturation": saturation(runs.get((case_id, name), []), streak) if name else None})
    marked = lambda kind: [f"{row['case']} ({row['host']})" for row in rows if row["saturation"] == kind]  # noqa: E731
    return {"cases": rows, "ceiling": marked("ceiling"), "floor": marked("floor"), "streak": streak}


def _base_ids(space: Path) -> list[str]:
    """The base-build folders (`state_home()/base/<repo id>`) of the apps in an eval workspace: each run's
    synthetic app is its own repository, so its base checkout and APKs go with the workspace."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools" / "android-workflow"))
        from android_workflow.base import repository
    except ImportError:
        return []
    ids = []
    for git_dir in space.glob("*/.git"):
        repo = repository(git_dir.parent)
        if repo:
            ids.append(repo["id"])
    return ids


def clean(keep: int = 10) -> dict[str, Any]:
    """Keep the `keep` newest eval workspaces; remove the rest with their base-build folders."""
    spaces = sorted((state_home() / "ws").glob("*"), key=lambda path: path.stat().st_mtime, reverse=True)
    removed = [str(path) for path in spaces[keep:]]
    bases = []
    for path in spaces[keep:]:
        for repo_id in _base_ids(path):
            folder = state_home() / "base" / repo_id
            if folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
                bases.append(repo_id)
        shutil.rmtree(path, ignore_errors=True)
    return {"removed": removed, "bases_removed": bases}


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("ANDROID_WORKFLOW_NO_NOTIFY", "1")  # an eval's questions never reach the Mac's notifications
    # The fixtures' review findings stay out of the developer's rule-mining store (`rules collect`).
    os.environ.setdefault("AW_RULES_DIR", str(state_home() / "evals" / "review-rules"))
    os.environ.setdefault("AW_RETRO_DIR", str(state_home() / "evals" / "retro"))  # an eval's gripes never reach the real retro
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    report_parser = sub.add_parser("report")
    report_parser.add_argument("--host", choices=("claude", "codex"))
    report_parser.add_argument("--streak", type=int, default=3,
                               help="runs in a row that mark a case at the ceiling (>= 9.5, no failed check) or floor (<= 3)")
    affected_parser = sub.add_parser("affected", help="the cases a kit change can move, minus those whose input is unchanged")
    affected_parser.add_argument("--since", default="HEAD", help="git ref the change is measured from (default: HEAD, i.e. uncommitted)")
    affected_parser.add_argument("--all", action="store_true", help="every case (still skipping unchanged input)")
    affected_parser.add_argument("--host", default="claude", choices=("claude", "codex"))
    run_parser = sub.add_parser("run", help="each case end to end, headless and in parallel: prepare, agent, check, judge, record")
    picked = run_parser.add_mutually_exclusive_group(required=True)
    picked.add_argument("--cases", help="comma-separated case ids")
    picked.add_argument("--affected", action="store_true", help="the `run` list of `affected`")
    run_parser.add_argument("--since", default="HEAD")
    run_parser.add_argument("--all", action="store_true", help="with --affected: every case whose input changed")
    run_parser.add_argument("--host", default="claude", choices=("claude", "codex"))
    run_parser.add_argument("--model")
    run_parser.add_argument("--parallel", type=int, default=8)
    agent_parser = sub.add_parser("agent", help="run the case's agent headless (claude -p or codex exec)")
    agent_parser.add_argument("--run", required=True)
    agent_parser.add_argument("--host", default="codex", choices=("codex", "claude"))
    agent_parser.add_argument("--model", help="default: the case's tier (Claude strong opus, standard sonnet, fast haiku; "
                                              "Codex workflow role profile, or the case tier for end-to-end runs)")
    agent_parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh"))
    prepare_parser = sub.add_parser("prepare")
    prepare_parser.add_argument("--case", required=True)
    for name in ("check", "judge", "record"):
        command = sub.add_parser(name)
        command.add_argument("--run", required=True)
        if name == "judge":
            command.add_argument("--judge", choices=("codex", "claude"), help="default: the model the agent did not run on")
            command.add_argument("--model")
        if name == "record":
            command.add_argument("--agent-model")
            command.add_argument("--checks-only", action="store_true", help="record without a judge score")
    clean_parser = sub.add_parser("clean")
    clean_parser.add_argument("--keep", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            result: Any = [{"id": case["id"], "agent": case["agent"], "about": case.get("about", "")} for case in cases().values()]
        elif args.command == "affected":
            result = affected(args.since, args.all, args.host)
        elif args.command == "run":
            if args.affected:
                chosen = affected(args.since, args.all, args.host)
                result = {**run_cases(chosen["run"], args.host, args.model, args.parallel),
                          "unchanged": chosen["unchanged"], "uncovered": chosen["uncovered"]}
            else:
                result = run_cases([item.strip() for item in args.cases.split(",") if item.strip()], args.host,
                                   args.model, args.parallel)
        elif args.command == "prepare":
            result = prepare(args.case)
        elif args.command == "check":
            result = check(args.run)
        elif args.command == "judge":
            result = judge(args.run, args.judge, args.model)
        elif args.command == "record":
            result = record(args.run, args.agent_model, args.checks_only)
        elif args.command == "report":
            result = report(args.host, args.streak)
        elif args.command == "agent":
            result = run_agent(args.run, args.host, args.model, args.effort)
        else:
            result = clean(args.keep)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Evals for the android-workflow agents: a case puts an agent in front of a synthetic app, checks what it
wrote, has a judge of another model score it against a rubric, and keeps the score per kit commit.

  skill_eval.py list
  skill_eval.py prepare --case ID          workspace + the exact prompt to spawn the agent with
  skill_eval.py check   --run RUN          deterministic checks on what the agent wrote
  skill_eval.py agent   --run RUN --host codex [--model M] [--effort E]   run the case's agent on Codex
  skill_eval.py judge   --run RUN [--judge codex|claude] [--model M]   (default: the model the agent did not run on)
  skill_eval.py record  --run RUN [--agent-model M]   score, appended to the history, delta vs the last one
  skill_eval.py report  [--host H]         latest score per case and host, and its delta on that host
  skill_eval.py clean   [--keep N]         remove old workspaces (default keeps the last 10)

The workspace path and the app in it never say they are an eval: an agent that knows it is being
tested behaves differently. Everything about the eval (case, checks, judge, return) lives in the run
folder outside the workspace.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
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
           "return_file": str(run_folder / "return.md"), "kit": kit_commit(),
           "prepared_at": dt.datetime.now().isoformat(timespec="seconds")}
    save_run(run)
    return {key: run[key] for key in ("id", "agent", "tier", "workdir", "return_file", "prompt")}


def _forget_device_wants(workdir: Path) -> None:
    """A run started here never reaches a device: it must not keep the machine's emulators open."""
    sys.path.insert(0, str(KIT / "tools" / "android-workflow"))
    from android_workflow import locks  # noqa: PLC0415

    for run in (workdir / ".ai" / "workflow").glob("*/run-state.json"):
        locks.unwant(run.parent)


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
CODEX_TIERS = {"strong": ("gpt-6.1-sol", "high"), "standard": ("gpt-6.1-terra", "medium"), "fast": ("gpt-6-luna", "low")}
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
    if host != "codex":
        raise ValueError("agent runs the case on codex; Claude Code spawns its own subagent (eval-playbook step 3)")
    run = load_run(run_id)
    tier_model, tier_effort = CODEX_TIERS.get(str(run.get("tier") or "standard"), CODEX_TIERS["standard"])
    model, effort = model or tier_model, effort or tier_effort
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
    if answers and "NEEDS_INPUT" in reply[:200] and session:
        # eval-playbook step 3: a question gets the case's answer once, as a developer would give it.
        answered = answer_questions(Path(run["workdir"]), str(answers))
        run["answered"] = answered
        done = codex(["codex", "exec", "resume", *flags, session.group(1),
                      f"The developer answered ({answers}); the answers are recorded. Continue."])
    run.update({"host": host, "agent_model": model, "agent_effort": effort,
                "agent_seconds": round((dt.datetime.now() - started).total_seconds())})
    save_run(run)
    returned = Path(run["return_file"])
    if done.returncode != 0 or not returned.is_file() or not returned.read_text(encoding="utf-8").strip():
        raise ValueError(f"codex exited {done.returncode} with no final message: {(done.stderr or done.stdout)[-500:]}")
    return {"id": run_id, "host": host, "model": model, "effort": effort, "seconds": run["agent_seconds"],
            "return_file": run["return_file"]}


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
             "kit": run["kit"], "checks": checks_score,
             "judge": judge_score, "judge_engine": (run.get("judge") or {}).get("engine"), "score": score,
             "failed_checks": [item["id"] for item in run["checks"]["results"] if not item["passed"]],
             "low_rubric": [item["id"] for item in (run.get("judge") or {}).get("scores", []) if item["score"] < 7]}
    history_file().parent.mkdir(parents=True, exist_ok=True)
    with history_file().open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry) + "\n")
    entry["previous"] = previous and {"score": previous["score"], "kit": previous["kit"], "at": previous["at"]}
    entry["delta"] = round(score - previous["score"], 2) if previous else None
    return entry


def report(host: str | None = None) -> dict[str, Any]:
    """The latest score of each case on each host, with its delta against that host's run before. A
    case with no run on any host is listed once, empty; `host` keeps one host."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    before: dict[tuple[str, str], dict[str, Any]] = {}
    for item in history():
        key = (item["case"], host_of(item))
        if key in latest:
            before[key] = latest[key]
        latest[key] = item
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
                         "failed_checks": item and item["failed_checks"], "low_rubric": item and item["low_rubric"]})
    return {"cases": rows}


def clean(keep: int = 10) -> dict[str, Any]:
    spaces = sorted((state_home() / "ws").glob("*"), key=lambda path: path.stat().st_mtime, reverse=True)
    removed = [str(path) for path in spaces[keep:]]
    for path in spaces[keep:]:
        shutil.rmtree(path, ignore_errors=True)
    return {"removed": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    report_parser = sub.add_parser("report")
    report_parser.add_argument("--host", choices=("claude", "codex"))
    agent_parser = sub.add_parser("agent", help="run the case's agent on Codex (Claude Code spawns its own)")
    agent_parser.add_argument("--run", required=True)
    agent_parser.add_argument("--host", default="codex", choices=("codex",))
    agent_parser.add_argument("--model", help="default: the case's tier on Codex (strong gpt-6.1-sol, standard gpt-6.1-terra, fast gpt-6-luna)")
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
        elif args.command == "prepare":
            result = prepare(args.case)
        elif args.command == "check":
            result = check(args.run)
        elif args.command == "judge":
            result = judge(args.run, args.judge, args.model)
        elif args.command == "record":
            result = record(args.run, args.agent_model, args.checks_only)
        elif args.command == "report":
            result = report(args.host)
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

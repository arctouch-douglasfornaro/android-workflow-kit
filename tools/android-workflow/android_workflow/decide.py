"""Decisions the run's files already answer, made by code instead of the orchestrator's model.

`choose_level` picks express, standard or full from the ticket spec. `next_action` reads the run
(state, verdicts, fingerprints, round counts) and returns the one thing to do now. Both are
deterministic: the same files always give the same answer, and every answer carries a `why`.
When the files cannot settle a question, the answer is the safe one (run the Planner, a single
Implementer, a draft PR), never a guess that skips a check.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from android_workflow import autonomy, copilot
from android_workflow.panel import SECOND_RUNNING
from android_workflow.paths import run_dir

LEVELS = ("express", "standard", "full")
FULL_SURFACES = frozenset({"lifecycle", "room_migration", "workmanager"})
# Ticket words that make a change high risk, English and Portuguese.
FULL_WORDS = frozenset({
    "payment", "payments", "billing", "purchase", "purchases", "subscription", "subscriptions",
    "auth", "authentication", "login", "logout", "signin", "oauth", "password",
    "pagamento", "pagamentos", "assinatura", "assinaturas", "compra", "compras", "autenticação",
    "autenticacao", "senha",
})
EXPRESS_TYPES = frozenset({"chore", "feature"})
EXPRESS_MAX_FILES = 2
# A look-only change: a color, a text, a size, an icon. English and Portuguese, like FULL_WORDS.
COSMETIC_WORDS = frozenset({
    "color", "colour", "colors", "colours", "cor", "cores", "tint", "text", "texto", "textos", "copy", "string",
    "strings", "label", "labels", "rótulo", "wording", "typo", "title", "título", "padding", "margin", "margins",
    "spacing", "espaçamento", "margem", "icon", "icons", "ícone", "ícones", "font", "fonte", "typography",
    "tipografia", "size", "tamanho", "radius", "corner", "border", "borda", "background", "fundo", "alignment",
    "alinhamento", "elevation", "shadow", "sombra", "style", "estilo", "theme", "tema", "dimen", "drawable",
})
# Words that mean behavior, not look: the change needs a plan and a real device check.
BEHAVIOR_WORDS = frozenset({
    "when", "quando", "if", "after", "depois", "before", "antes", "loading", "carregando", "state", "estado",
    "click", "clicking", "tap", "tapping", "toque", "clicar", "navigate", "navigation", "navegar", "show",
    "shows", "hide", "hides", "mostrar", "esconder", "exibir", "ocultar", "only", "apenas", "unless", "until",
    "offline", "retry", "event", "evento", "analytics", "sync",
})
TEAM_MIN_PARTS = 2
TEAM_MIN_FILES = 4
GATE_MAX_FIXES = 2      # the third red gate opens a draft PR
REVIEW_MAX_FIXES = 1    # still blocking after one fix round: draft
DEVICE_MAX_FAILS = 2    # the second device FAIL: draft
BEFORE_BUDGET_SECONDS = 600  # the Device `before` agent stops here: the Implementer is working meanwhile
AFTER_BUDGET_SECONDS = 300   # the Device `after` agent: replay, judge, a few hand-driven checks
EXPRESS_AFTER_SECONDS = 180  # express: one capture of the changed screen
DEVICE_BUDGET_MINUTES = 0    # device time per run (a review: per round); 0 = no limit, else past it no device round starts
DEVICE_BUDGET_GRACE_SECONDS = 300  # a round already running past the budget finishes the check in hand within this
REVIEW_DEVICE_MAX_ROUNDS = 2  # a review: the device round and one more, never a third
DECISIONS_FILE = "decisions.jsonl"
BOOTING = "booting"  # how a `wait_device` for a device starting for this run begins its `why`
REDECIDE = "redecide"  # internal: the state changed under `next`; decide again on it
DEVICE_WAIT_MAX_SECONDS = 900  # `device.wait_max_seconds`: past this, `wait_device` becomes `ask_user`
DELTA_STRONG_LINES = 40  # a fix round adding this many lines of app code gets a strong-tier delta review
APP_CODE_SUFFIXES = (".kt", ".java")


# --- level -------------------------------------------------------------------------------------

def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-zà-ÿ]+", text.lower()))


def choose_level(spec: dict[str, Any], change_set: dict[str, Any] | None = None) -> dict[str, Any]:
    """`full` or `standard` from the rules, and whether `express` is allowed.

    The rules are code; only "is this a ≤3-file change on a named screen" needs reading the ticket,
    so the CLI never picks express by itself: it says when express is allowed, and refuses it
    otherwise (a bug, an open question, risk or complexity above low, a risky surface or word).
    """
    ticket = spec.get("ticket") or {}
    text = f"{ticket.get('title') or ''} {ticket.get('description') or ''}"
    surfaces = set(spec.get("surfaces") or [])
    risk, complexity = str(spec.get("risk") or "low"), str(spec.get("complexity") or "low")
    full = []
    if risk == "high":
        full.append("risk high")
    if complexity == "high":
        full.append("complexity high")
    if surfaces & FULL_SURFACES:
        full.append("surface " + ",".join(sorted(surfaces & FULL_SURFACES)))
    words = _words(text) & FULL_WORDS
    if words:
        full.append("ticket mentions " + ",".join(sorted(words)))
    if full:
        return {"level": "full", "reasons": full, "express_allowed": False}
    blockers = []
    if spec.get("type") == "bug":
        blockers.append("a bug: the Planner checks the reproduction")
    elif spec.get("type") not in EXPRESS_TYPES:
        blockers.append(f"type {spec.get('type')}")
    if spec.get("business_questions"):
        blockers.append("an open business question")
    if risk != "low" or complexity != "low":
        blockers.append(f"risk {risk}, complexity {complexity}")
    if blockers:
        return {"level": "standard", "reasons": blockers, "express_allowed": False}
    words = _words(text)
    files = [item.get("path") for item in (change_set or {}).get("candidate_files") or [] if isinstance(item, dict)]
    source_files = [path for path in files if path and "/src/test" not in path and "/src/androidTest" not in path]
    if change_set is not None and words & COSMETIC_WORDS and not words & BEHAVIOR_WORDS \
            and 0 < len(source_files) <= EXPRESS_MAX_FILES:
        # Picked by code: a look-only change on at most two files needs no plan, no new test and a light check.
        return {"level": "express", "express_allowed": True, "express_auto": True,
                "reasons": [f"look-only change ({', '.join(sorted(words & COSMETIC_WORDS))}) on "
                            f"{len(source_files)} file(s), low risk"]}
    return {"level": "standard", "reasons": [f"{spec.get('type')}, low risk"], "express_allowed": True}


RANK = {level: index for index, level in enumerate(LEVELS)}


def apply_level(spec: dict[str, Any], change_set: dict[str, Any] | None = None, explicit: str | None = None,
                planner: bool = False) -> dict[str, Any]:
    """Write the level into the spec. The developer's `--level` wins. Otherwise the rules only ever
    raise it: to `full` when a risky surface or word appears, out of express when express is no
    longer allowed (a bug, a question); a Planner may not set a level below what the rules give."""
    chosen = choose_level(spec, change_set)
    spec["express_allowed"] = chosen["express_allowed"]
    if explicit:
        if planner and RANK[explicit] < RANK[chosen["level"]] and not (explicit == "express" and chosen["express_allowed"]):
            raise ValueError(f"level {explicit} is below what the rules give ({chosen['level']}: "
                             + "; ".join(chosen["reasons"]) + ")")
        if planner and explicit == "express" and not chosen["express_allowed"]:
            raise ValueError("express is not allowed for this ticket: " + "; ".join(chosen["reasons"]))
        spec.update({"level": explicit, "level_reasons": ["set by the Planner" if planner else "--level"],
                     "level_source": "planner" if planner else "flag"})
        return spec
    current = spec.get("level")
    if spec.get("level_source") == "flag" and current in RANK:
        return spec
    raise_to = None
    if chosen.get("express_auto") and current in (None, "standard") and spec.get("level_source") in (None, "cli") \
            and not spec.get("planner_updated"):
        raise_to = "express"
    elif chosen["level"] == "full" and current != "full":
        raise_to = "full"
    elif current == "express" and not chosen["express_allowed"]:
        raise_to = "standard"
    elif current not in RANK:
        raise_to = chosen["level"]
    if raise_to:
        spec.update({"level": raise_to, "level_reasons": chosen["reasons"], "level_source": "cli"})
    return spec


# --- run state helpers -----------------------------------------------------------------------

def _only_tests(target: Path, agent_dir: Path, state: dict[str, Any]) -> bool:
    from android_workflow.cli import round_only_tests

    return bool(round_only_tests(target, agent_dir, state))


def _is_app_code(path: str) -> bool:
    return path.endswith(APP_CODE_SUFFIXES) and not re.search(r"(^|/)src/(test|androidTest|testFixtures)\w*/", path)


def _new_app_code(target: Path, reviewed: Any, current: Any) -> str | None:
    """Why the delta since the last review needs a strong reviewer: a new app source file, or at least
    `DELTA_STRONG_LINES` added lines of app code. None for a small fix, or when git cannot say."""
    if not isinstance(reviewed, str) or not isinstance(current, str) or not reviewed or not current:
        return None
    from android_workflow.cli import git_lines

    added_files = git_lines(target, "diff", "--name-only", "--no-renames", "--diff-filter=A", reviewed, current)
    numstat = git_lines(target, "diff", "--numstat", "--no-renames", reviewed, current)
    if added_files is None or numstat is None:
        return None
    new_files = [path for path in added_files if _is_app_code(path)]
    if new_files:
        return "the fix adds " + ", ".join(Path(path).name for path in new_files[:3]) + (" and more" if len(new_files) > 3 else "")
    lines = 0
    for row in numstat:
        parts = row.split("\t", 2)
        if len(parts) == 3 and parts[0].isdigit() and _is_app_code(parts[2]):
            lines += int(parts[0])
    return f"the fix adds {lines} lines of app code" if lines >= DELTA_STRONG_LINES else None


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def verdict_history(stage_state: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in stage_state.get("history") or [] if isinstance(item, dict)]


def failed_rounds(stage_state: dict[str, Any], bad: set[str], current: str | None, fingerprint: str | None) -> int:
    """Distinct sources with a bad verdict since the last good one (a green verdict resets the count)."""
    seen: set[Any] = set()
    for item in verdict_history(stage_state):
        if item.get("verdict") in bad:
            seen.add(item.get("fingerprint"))
        else:
            seen.clear()
    if current in bad and fingerprint:
        seen.add(fingerprint)
    return len(seen) or (1 if current in bad else 0)


def gate_reds(gate: dict[str, Any]) -> int:
    """Red gates in a row (the gate records its streak; older reports fall back to their failed runs)."""
    if isinstance(gate.get("red_streak"), int):
        return int(gate["red_streak"])
    prior = [item for item in gate.get("prior_runs") or [] if item.get("status") == "failed"]
    return len(prior) + (1 if gate.get("status") == "failed" else 0)


def gate_failures(gate: dict[str, Any]) -> list[str]:
    from android_workflow.cli import step_passes

    failed = [step for step in gate.get("steps") or [] if not step_passes(step)]
    ids = [f"G{index}" for index, _ in enumerate(failed, 1)]
    if (gate.get("secret_scan") or {}).get("status") == "failed":
        ids.append("G-secrets")
    if (gate.get("review_rules") or {}).get("status") == "failed":
        ids.append("G-rules")
    return ids or (["G1"] if gate.get("status") == "failed" else [])


def failing_checks(gate: dict[str, Any], review: dict[str, Any] | None) -> list[str]:
    """A stable name for each check that fails now, the same across rounds (gate step numbers shift):
    `gate:<failed tasks or command>`, `gate:secrets`, `gate:rules`, `review:<finding id>`."""
    from android_workflow.cli import step_passes

    keys: list[str] = []
    if gate.get("status") == "failed":
        for step in gate.get("steps") or []:
            if not step_passes(step):
                keys.append("gate:" + (",".join(sorted(step.get("failed_tasks") or [])) or str(step.get("command") or "")))
        if (gate.get("secret_scan") or {}).get("status") == "failed":
            keys.append("gate:secrets")
        if (gate.get("review_rules") or {}).get("status") == "failed":
            keys.append("gate:rules")
    keys.extend(f"review:{item.get('id')}" for item in review_blocking(review or {}) if item.get("id"))
    return list(dict.fromkeys(keys))


PREMISE_SECTION = "## Premise"
PREMISE_FIELDS = ("Assumption", "Would refute it", "Result")


def review_blocking(review: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in review.get("blocking") or [] if isinstance(item, dict)]


def parallel_plan(spec: dict[str, Any], plan_text: str) -> tuple[int, int]:
    """(parts, files) of the Planner's Parallel work. Recorded by `update-spec`, else read from plan.md."""
    if isinstance(spec.get("parallel_parts"), int):
        return int(spec["parallel_parts"]), int(spec.get("parallel_files") or 0)
    line = next((row for row in plan_text.splitlines() if "parallel work" in row.lower()), "")
    if not line or "single" in line.lower():
        return 1, 0
    return 1, 0  # free text the code cannot count: one Implementer (the safe choice)


def visual(spec: dict[str, Any]) -> bool:
    if isinstance(spec.get("visual"), bool):
        return bool(spec["visual"])
    return "ui" in (spec.get("surfaces") or [])


def owner_of(path: str, owners: dict[str, str]) -> str | None:
    clean = path.split(":", 1)[0].strip().lstrip("./")
    for file, slice_id in owners.items():
        if clean == file or clean.endswith("/" + file) or file.endswith("/" + clean):
            return slice_id
    return None


# --- the next action -------------------------------------------------------------------------

def _process_alive(pid: Any) -> bool:
    """True when `pid` runs, or when there is no pid to check (an older record: trust its status)."""
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return True
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _answer(next_step: str, why: str, **fields: Any) -> dict[str, Any]:
    return {"next": next_step, "why": why, **{key: value for key, value in fields.items() if value not in (None, [], {})}}


def _returned(stage: str, note: str, then: str = "CLI next --target TARGET") -> str:
    """The host's step when the agent it waits for already returned: agents never log their own
    `completed`, and a stage never logged leaves `next` waiting forever."""
    shown = f'"{stage}"' if " " in stage else stage
    command = then.split(" --target TARGET")[0]
    if command in {"CLI next", "CLI review next", "CLI triage next"}:
        # One call: `--returned` logs the `completed` as `CLI log` would and answers the next step.
        return f'{then} --returned {shown} --note "{note}" --tokens N'
    return f'CLI log --target TARGET --stage {shown} --status completed --note "{note}", then {then}'


ACCOUNTS_NOTICE_FILE = "accounts-notice.json"


def _plan_accounts_missing(target: Path, agent_dir: Path) -> dict[str, Any] | None:
    """The account kinds plan.md's captures name (`account: free`) with no credentials on this machine, told
    while the Implementer works: found only when the Device logs in, they stopped a run for half an hour.
    The developer gets one macOS notification per set of kinds; the answer carries them on every call."""
    from android_workflow import accounts
    from android_workflow.flows import ACCOUNT_IN_PLAN

    try:
        named = {kind.lower() for kind in ACCOUNT_IN_PLAN.findall((agent_dir / "plan.md").read_text(encoding="utf-8"))}
    except OSError:
        return None
    named.discard(accounts.NONE)
    if not named:
        return None
    try:
        from android_workflow.cli import cache_dir, read_json

        config_path = cache_dir(target) / "project-config.json"
        device = accounts.overlay(target, (read_json(config_path) if config_path.is_file() else {}).get("device") or {})
        report = accounts.check(target, device)
    except Exception:  # noqa: BLE001 - a notice, never a reason for `next` to fail
        return None
    kinds = sorted(kind for kind in named if kind in report.get("missing", []) or kind not in report.get("types", []))
    if not kinds:
        return None
    keys = ", ".join(f"{accounts.key(kind, 'USER')}/_PASSWORD" for kind in kinds)
    notice = {"kinds": kinds, "file": report.get("file"),
              "tell": f"the device check logs in as {', '.join(kinds)}: fill in {keys} in {report.get('file')} "
                      "now, while the Implementer works (`CLI accounts check --target TARGET` says when it is ready)"}
    record = agent_dir / ACCOUNTS_NOTICE_FILE
    if _read(record).get("kinds") != kinds:
        from android_workflow.alerts import notify

        notify(target, agent_dir.name, notice["tell"])
        try:
            record.write_text(json.dumps({"kinds": kinds, "at": round(time.time(), 3)}) + "\n", encoding="utf-8")
        except OSError:
            pass
    return notice


def _spawn(agent: str, why: str, **fields: Any) -> dict[str, Any]:
    return _answer("spawn", why, agent=agent, **fields)


def _capture_plan(spec: dict[str, Any]) -> dict[str, Any]:
    """Each AC's device capture for the Device agent (`video.evidence_plan`): video unless it is the look
    of one state (`still`), nothing to see (`events`) or proved off the device (`none`)."""
    from android_workflow.video import evidence_plan

    plan = evidence_plan(spec)
    return {"by_ac": plan["by_ac"], "inferred": plan["inferred"],
            "rule": "a video AC is a flow with `# aw-ac: ACn` that wraps the behavior in startRecording / "
                    "stopRecording; a still AC takes one takeScreenshot; an events AC uses `# aw-events`"}


def _draft(why: str, state: dict[str, Any] | None = None) -> dict[str, Any]:
    if state and state.get("finished_fingerprint"):
        # A PR feedback round: the PR already exists. Push nothing; the developer decides.
        return _answer("ask_user", why + " (PR round)", question="push nothing: tell the developer what is still open",
                       then="CLI pr wait --target TARGET")
    return _answer("finish", why, command=f'CLI finish --target TARGET --draft "{why}"', draft=why)


def next_action(target: Path, no_device: bool = False, record: bool = True, no_watch: bool = False,
                level: str | None = None) -> dict[str, Any]:
    """The one thing the orchestrator does now. With `record`, it is appended to `decisions.jsonl`
    and the stage it hands to an agent is logged as started (once). `level` records the
    orchestrator's express/standard choice when the rules left it open."""
    agent_dir = run_dir(target)
    if not (agent_dir / "run-state.json").is_file():
        return _answer("start", "no run for this ticket yet", command="CLI start --target TARGET --id ID --title \"…\"")
    if level and record:
        choose(target, agent_dir, level)
    answer = _decide(target, agent_dir, no_device, no_watch, record)
    note_build_wait(target, answer)
    if record:
        settle_device(agent_dir, answer)
        _record(target, agent_dir, answer)
    return answer


RETURNED_STAGES = frozenset({"T3", "T4", "T4L", "T6", "T7", "T8"})  # the agents `next` hands a stage to
WAIT_LIMIT_SECONDS = 570.0  # under the 10-minute command limit of the hosts' shell tools
WAIT_POLL_SECONDS = 5.0


def log_returned(target: Path, stage: str, note: str = "", tokens: int | None = None, seconds: float | None = None,
                 files: list[str] | None = None) -> dict[str, Any]:
    """`next --returned STAGE`: log the `completed` of the agent that just returned, exactly as `CLI log`
    would, so the host's next step comes in the same call. Only a stage `next` handed out and still
    running: anything else is refused before it is logged, and a refusal of `log` itself (a missing or
    stale file) stops here too, so `next` never answers past a stage that was not recorded."""
    from android_workflow.cli import OPENING_STATUSES, load_state, log_stage, resolve_stage

    stage_id, role = resolve_stage(stage)
    if stage_id not in RETURNED_STAGES:
        raise ValueError(f"--returned is for an agent `next` handed a stage to; log {role} with CLI log")
    status = ((load_state(target).get("stages") or {}).get(stage_id) or {}).get("status")
    if status not in OPENING_STATUSES:
        raise ValueError(f"{role} is not running (its stage is {status or 'not started'}): `next` was not "
                         "waiting for it, so nothing was logged")
    result = log_stage(target, stage, "completed", note, "host", list(files or []), tokens, seconds)
    logged: dict[str, Any] = {"stage": role, "status": "completed"}
    if result.get("warnings"):
        logged["warnings"] = result["warnings"]
    return logged


GATE_RUNNING = "the gate is running"


def watchable(answer: dict[str, Any]) -> bool:
    """A wait the CLI can see end by itself: a gate or a base build already running, or an emulator already
    booting for this run. An agent at work ends with the host's own notice, and a build or device that still has to
    be started needs the answer's `command` (or its `also`): `--wait` returns those at once."""
    why = str(answer.get("why") or "")
    if answer.get("also"):
        return False  # commands to start now (an emulator): the host runs them first
    if answer.get("next") == "wait_prebuild":
        return "still running" in why
    if answer.get("next") == "wait" and why.startswith((GATE_RUNNING, SECOND_RUNNING)):  # the gate may be queued: `note_build_wait`
        return True
    return answer.get("next") == "wait_device" and why.startswith(BOOTING)


def answer_after(target: Path, decide: Any, returned: dict[str, Any] | None = None,
                 wait: float | None = None, conductor: str | None = None) -> dict[str, Any]:
    """`next`, `review next` and `triage next` with `--returned` and `--wait`. `decide(record)` is the
    workflow's own `next_action`; what it decides does not change, only how the return is logged and
    where the wait happens. `wait`: while the answer is a wait the CLI can watch, look again every few
    seconds without recording, until it changes or the time runs out; then answer once, recorded.
    `conductor`: the id of the driver of this run (`conductor.py`); a run another one
    drives is refused before anything is logged."""
    from android_workflow import conductor as conductors

    conductors.claim(target, conductor)
    logged = log_returned(target, **returned) if returned else None
    if wait:
        deadline = time.monotonic() + min(float(wait), WAIT_LIMIT_SECONDS)
        started = time.monotonic()
        while watchable(decide(False)) and time.monotonic() < deadline:
            time.sleep(max(min(WAIT_POLL_SECONDS, deadline - time.monotonic()), 0))
        answer = decide(True)
        waited = round(time.monotonic() - started)
        if waited >= WAIT_POLL_SECONDS:
            answer["waited_seconds"] = waited
    else:
        answer = decide(True)
    conductors.settle(target, conductor, answer)
    return {"returned": logged, **answer} if logged else answer


DEVICE_STEPS = frozenset({"wait_device", "replay_before"})


def uses_device(answer: dict[str, Any]) -> bool:
    """The answer puts this run on its device now: a Device agent to spawn or still working, a replay, or a
    device it waits for while it boots. Anything else (planning, code, gate, review, delivery, a question)
    needs no device."""
    if answer.get("next") in DEVICE_STEPS or answer.get("agent") == "aw-device":
        return True
    command = str(answer.get("command") or "")
    return "--serial" in command or command.startswith("CLI device ")


def _catch_up_base(target: Path, agent_dir: Path) -> None:
    """After the Planner, before any code: move the checkout to the base branch's tip when the plan names
    a file that changed there since today's base (`daily_base.catch_up`, once per run). Never blocks."""
    from android_workflow import daily_base

    try:
        daily_base.catch_up(target, agent_dir)
    except (OSError, ValueError, RuntimeError):
        pass


WAIT_STEPS = frozenset({"wait", "wait_prebuild", "wait_device"})


def note_build_wait(target: Path, answer: dict[str, Any]) -> None:
    """A wait while a build of this checkout (or, for `wait_prebuild`, a base build) is queued for a build
    slot says so in `why` and `build_wait`: the run waits for the machine's build queue, not for an agent
    or a device."""
    if answer.get("next") not in WAIT_STEPS:
        return
    from android_workflow.locks import build_wait, slot_holders, slot_queue, wait_text

    try:
        wait = build_wait(target)
        if not wait and answer.get("next") == "wait_prebuild":
            queue = slot_queue()
            base = next((entry for entry in queue if str(entry.get("label") or "").startswith("base build ")), None)
            if base:
                wait = {"position": base["position"], "label": base.get("label"), "waited_seconds": base["waited_seconds"],
                        "ahead": [str(entry.get("label")) for entry in queue[: base["position"] - 1]],
                        "holders": [str(item.get("label")) for item in slot_holders()]}
    except OSError:
        return
    if wait:
        answer["build_wait"] = wait
        answer["why"] = f"{answer.get('why')}; {wait_text(wait)}"


def settle_device(agent_dir: Path, answer: dict[str, Any]) -> None:
    """A run holds a device only while it is on it. Between the `before` and the `after`, during a fix
    round, the review, the delivery or a question, its lease goes back to the machine, so another run's
    Device starts now instead of waiting for this run to finish; the emulator stays open (the run still
    wants one) and the next device step leases a free one again, this one first when it is free."""
    if uses_device(answer):
        return
    from android_workflow.locks import held_by, release

    try:
        if held_by(agent_dir):
            released = release(agent_dir)  # a device command still running keeps its part until it exits
            if released:
                answer["released_device"] = released
    except OSError:
        pass


def choose(target: Path, agent_dir: Path, level: str) -> None:
    from android_workflow.cli import run_lock

    with run_lock(target):
        _choose(agent_dir, level)


def _choose(agent_dir: Path, level: str) -> None:
    from android_workflow.cli import append_stage_log, write_json

    path = agent_dir / "ticket-spec.json"
    spec = _read(path)
    if level not in LEVELS:
        raise ValueError(f"level must be one of {', '.join(LEVELS)}")
    if level == "express" and not spec.get("express_allowed"):
        raise ValueError("express is not allowed for this ticket: " + "; ".join(spec.get("level_reasons") or []))
    if RANK.get(level, 0) < RANK.get(str(spec.get("level")), 0) and level != "express":
        raise ValueError(f"the rules already set level {spec.get('level')}; it is never lowered")
    spec.update({"level": level, "level_reasons": ["chosen by the orchestrator"], "level_source": "orchestrator"})
    write_json(path, spec)
    append_stage_log(agent_dir, "T1", "completed", "host", f"level {level}")


def _decide(target: Path, agent_dir: Path, no_device: bool, no_watch: bool = False, record: bool = True) -> dict[str, Any]:
    from android_workflow.cli import (
        implementation_errors,
        leave_reproduction_gate,
        load_state,
        read_json,
        recorded_verdict,
        run_lock,
        source_fingerprint,
    )

    with run_lock(target):
        state = load_state(target)
        spec_path = agent_dir / "ticket-spec.json"
        if state.get("status") == "escalated" and state.get("current_stage") == "T3":
            try:
                spec = read_json(spec_path)
            except (OSError, ValueError) as error:
                raise ValueError(f"cannot read {spec_path}: {error}") from error
            leave_reproduction_gate(target, state, spec, record)  # saved after the run stopped for it
        else:
            spec = _read(spec_path)
    stages = state.get("stages") or {}
    no_device = no_device or bool(state.get("no_device"))  # `start --no-device`: the developer's flag, recorded
    if state.get("status") == "paused" and state.get("pending_question"):
        question = state["pending_question"]
        if record and _take_default(target, question):
            return _decide(target, agent_dir, no_device, no_watch, record)
        return _answer("ask_user", "a business question is open", question=question,
                       then=f'CLI resume --target TARGET --question-id {question.get("id")} --answer "…"')
    if state.get("status") == "escalated" and state.get("current_stage") == "T3":
        return _answer("ask_user", "a bug needs a reproduction before planning, and this run has none saved "
                                   "(`reproduction` in RUN/ticket-spec.json)",
                       question="Which steps show the bug, and what happens?",
                       how="when the ticket's text or a device run has them, save those without asking: they do not count "
                           "until they are saved",
                       then='CLI update-spec --target TARGET --reproduction "…", then next')

    missing = missing_artifact_step(target, agent_dir, stages, record)
    if missing and missing.get("next") == "closed":  # the device was closed: decide again on the new state
        return _decide(target, agent_dir, no_device, no_watch, record)
    if missing:
        return missing
    if state.get("status") == "completed":
        delivery = _read(agent_dir / "delivery.json")
        if not delivery and (stages.get("T8") or {}).get("status") == "started":
            return _answer("wait", "Delivery is writing the PR description and opening the PR", agent="aw-delivery",
                           if_returned=_returned("Delivery", "<its first line>"))
        if not delivery and autonomy.get(target, "open_pr") == "ask" and not (state.get("approved") or {}).get("deliver"):
            return _answer("ask_user", "the run passed; autonomy open_pr=ask waits for the developer's OK",
                           question="The run is done (see the stage log and the office). Open the PR"
                                    + (" as a draft" if (state.get("draft") or {}).get("issues") else "") + "?",
                           options={"open": "CLI approve --target TARGET deliver, then CLI next --target TARGET",
                                    "hold": "stop here; the developer opens it later with the same two commands"})
        if not delivery:
            return _spawn("aw-delivery", "finish passed; the PR body and the PR are next", stage="Delivery",
                          note="writing the PR description")
        stop = ["CLI emulator --target TARGET --stop"] if "T7" in (spec.get("route") or []) else []
        pr = delivery.get("pr") or {}
        if pr.get("missing"):
            return _answer("done", f"the change is committed and pushed, and the PR is not open: {pr['missing']}", pr=pr,
                           then="tell the developer `why` as it is. Once that is fixed, `CLI deliver --target TARGET` "
                                "opens the PR from the pushed branch, then CLI next --target TARGET", also=stop)
        if delivery.get("pr") and not no_watch and not _read(agent_dir / "pr-watch.json").get("cleanup_done"):
            return _answer("watch", "the PR is open", command="CLI pr wait --target TARGET", also=stop)
        return _answer("done", "the run is delivered", command="CLI status --target TARGET", also=stop)

    if not no_device and "T7" not in (spec.get("route") or []):
        spec = _device_from_diff(target, agent_dir, spec, record)

    from android_workflow import render

    # How the visible AC are proved (device, JVM renders, or both): decided by code once the Planner
    # set the proofs; with no render probe on record it is always the device, as before.
    proof = render.route(target, spec, state)
    rendered_only = proof["mode"] == "render"
    if record and not no_device and not rendered_only and "T7" in (spec.get("route") or []):
        _want_device(agent_dir)
    level = str(spec.get("level") or "standard")
    planner = stages.get("T3") or {}
    if level == "express" and not spec.get("planner_updated") and not spec.get("acceptance_criteria"):
        return _answer("update_spec", "express skips the Planner: record the AC and surfaces from the ticket text",
                       command='CLI update-spec --target TARGET --acceptance "a|b" --surfaces ui --proofs "render|render"',
                       how="one AC per visible change, worded as what the screen shows; `--proofs` one per AC: "
                           "`render` for what a composable shows (the render runs when the module supports it, else "
                           "one device capture), `unit` for a logic AC",
                       then="CLI next --target TARGET")
    planner_done = (bool(spec.get("planner_updated")) or planner.get("note") is not None and planner.get("status") == "completed") \
        and planner.get("status") != "started" and not spec.get("replan")
    if level != "express" and not planner_done:
        if planner.get("status") == "started":
            return _answer("wait", "the Planner is working", agent="aw-planner",
                           if_returned=_returned("Planner", "<n> AC"))
        if spec.get("replan"):
            answered = [q for q in spec.get("business_questions") or [] if q.get("answer") is not None]
            return _spawn("aw-planner", "the developer answered the Planner's questions: finish the plan with them",
                          stage="Planner", level=level, answers=answered, resume=True,
                          note="finish the plan with the developer's answers")
        return _spawn("aw-planner", f"level {level}: plan before code", stage="Planner", level=level,
                      note="turn the ticket into verifiable AC and confirm the change set",
                      also=_background(spec, no_device) + ([
                          f"CLI render probe --target TARGET --module {module} (background: a static AC can then be "
                          "rendered on the JVM instead of driven on the device)"
                          for module in render.probes_wanted(target, agent_dir, spec)]))

    implementer = stages.get("T4") or {}
    lead = stages.get("T4L") or {}
    if level != "express" and not implementer.get("status") and record:
        _catch_up_base(target, agent_dir)
    team = _read(agent_dir / "team-plan.json")
    if implementer.get("status") == "integrating" or (implementer.get("slices") and lead.get("status") != "completed"
                                                       and all((item or {}).get("status") == "completed"
                                                               for item in implementer["slices"].values())
                                                       and not implementer.get("integrated")):
        if lead.get("status") == "started":
            return _answer("wait", "the Tech Lead is integrating", agent="aw-tech-lead",
                           if_returned=_returned("Tech Lead", "<summary>"))
        return _spawn("aw-tech-lead", "every slice is done: integrate them before the gate", stage="Tech Lead",
                      mode="integrate", note="integrate the slices")
    working = [sid for sid, item in (implementer.get("slices") or {}).items() if (item or {}).get("status") == "started"]
    if implementer.get("status") == "started" or working:
        device = _device_before(target, agent_dir, spec, state, no_device or rendered_only, record)
        if device:
            return device
        done = not working and not implementation_errors(target)
        return _answer("wait", "the Implementer is working" + (f" ({', '.join(working)})" if working else "")
                       + ("; its notes look complete" if done else ""), agent="aw-implementer",
                       # A returned agent whose `completed` was never logged leaves `next` waiting forever.
                       if_returned=_returned("Implementer", "<summary>") if done else None)
    if lead.get("status") == "started":
        return _answer("wait", "the Tech Lead is working", agent="aw-tech-lead",
                       if_returned=_returned("Tech Lead", "<n> slices"))

    if implementer.get("status") == "stopped" and not str(implementer.get("note") or "").startswith(FIX_NOTE):
        return _spawn("aw-implementer", "the Implementer's session stopped before it was done: finish the change",
                      stage="Implementer", level=level, note="finish the change",
                      read=["plan.md", "implementation-notes.md", "the diff"])
    errors = implementation_errors(target)
    if errors and implementer.get("status") != "completed":
        parts, files = parallel_plan(spec, (agent_dir / "plan.md").read_text(encoding="utf-8") if (agent_dir / "plan.md").is_file() else "")
        if level != "express" and not copilot.active() and parts >= TEAM_MIN_PARTS and files >= TEAM_MIN_FILES and not team:
            return _spawn("aw-tech-lead", f"{parts} independent parts, {files} files: split for parallel Implementers",
                          stage="Tech Lead", mode="split", note="split the plan into slices", then="CLI team --target TARGET")
        if team and len(team.get("slices") or []) >= 2 and not implementer.get("slices"):
            ids = [item.get("id") for item in team["slices"] if isinstance(item, dict)]
            return _spawn("aw-implementer", "the team plan is ready: one Implementer per slice, in the same turn",
                          stage="Implementer", slices=ids, level=level, note="build its slice")
        missing = _plan_accounts_missing(target, agent_dir)
        return _spawn("aw-implementer", "write the change and the tests that prove it", stage="Implementer", level=level,
                      note="implement the change and its unit tests",
                      also=_background(spec, no_device or rendered_only, implementer=True, target=target),
                      **({"accounts": missing} if missing else {}))
    if errors:
        return _spawn("aw-implementer", "the Implementer reported done but " + "; ".join(errors), stage="Implementer",
                      level=level, note="finish the change")

    fingerprint = source_fingerprint(target)
    gate = _read(agent_dir / "gate-report.json")
    review = _read(agent_dir / "review.json")
    review_state = stages.get("T6") or {}
    review_verdict = recorded_verdict(agent_dir, "T6")
    gate_now = gate.get("status") in {"passed", "failed", "blocked"} and gate.get("fingerprint") == fingerprint
    review_now = review_verdict in {"approved", "changes_requested"} and review_state.get("fingerprint") == fingerprint
    if not review_now and review_verdict == "approved" and review_state.get("fingerprint"):
        kept = _keep_review_if_formatting_only(target, agent_dir, state, record)
        if kept:
            review_now = True
    gate_stage = stages.get("T5") or {}
    gate_running = gate_stage.get("status") == "running" and _process_alive(gate_stage.get("pid"))
    if gate_stage.get("status") == "running" and not gate_running and record:
        # Killed without a word (SIGKILL, a closed terminal, a host timeout): never "wait" for it forever.
        from android_workflow.cli import mark_gate_interrupted

        mark_gate_interrupted(target)
    reviewer_running = review_state.get("status") == "started"
    if gate_now and gate.get("status") == "blocked":
        return _draft("the quality gate is blocked: " + str(gate.get("reason") or "see gate-report.json"), state)
    if not gate_now or not review_now:
        todo = []
        if not gate_now and not gate_running:
            todo.append("gate")
        if not review_now and not reviewer_running:
            todo.append("reviewer")
        if not todo and not reviewer_running and copilot.active():  # no driver or background notice ends this wait
            return _answer("wait", GATE_RUNNING, command="CLI next --target TARGET --wait")
        if not todo:
            return _answer("wait", "the gate and the Reviewer are running",
                           if_returned=_returned("Reviewer", "<status>, N blocking") if reviewer_running else None)
        delta = bool(review_state.get("reviewed_tree")) and review_verdict in {"approved", "changes_requested"}
        tree = None
        if "reviewer" in todo:
            from android_workflow.cli import snapshot_tree

            try:
                tree = snapshot_tree(target)  # the Reviewer writes it into review.json as `reviewed_tree`
            except Exception:  # noqa: BLE001 - no git: the round's `started` tree is checked instead
                tree = None
        # New app code in a fix round is code no strong review has read yet: a standard-tier delta missed it.
        new_code = _new_app_code(target, review_state.get("reviewed_tree"), tree) if delta and "reviewer" in todo else None
        panel = _panel_choice(target, agent_dir, state, record) if "reviewer" in todo and not delta else None
        second = None
        if panel and panel.get("size") == 2:
            from android_workflow.panel import remote, second_spawn

            second = remote(target, agent_dir, {**second_spawn(panel["reason"], escalated=False), "mode": "full",
                                                "tree": tree}, write=record)
        return _answer(
            "checks", "the change has no gate and review for its current source yet", run=todo,
            command="CLI gate --target TARGET" if "gate" in todo else None,
            agent="aw-reviewer" if "reviewer" in todo else None,
            mode=("delta" if delta else "full") if "reviewer" in todo else None,
            tier=("strong" if new_code else "standard" if delta or level == "express" else None)
            if "reviewer" in todo else None,
            fixed=[item.get("id") for item in review_blocking(review)] if delta and "reviewer" in todo else None,
            stage="Reviewer" if "reviewer" in todo else None,
            tree=tree,
            note=(("delta review of the fix" + (f" (strong tier: {new_code})" if new_code else "")) if delta
                  else "independent review of the diff") if "reviewer" in todo else None,
            focus=_first_focus() if second else None,
            second=second,
            panel=panel.get("reason") if panel else None,
            also=["CLI device build --target TARGET (background: the APK the Device installs, built before it "
                  "takes a device)"] if "gate" in todo and "T7" in (spec.get("route") or []) and not no_device
            and not rendered_only and not _only_tests(target, agent_dir, state) else None,
        )

    pending = _panel_step(target, agent_dir, state, review, record)
    if pending:
        return pending
    if state.get("panel"):  # a second review may have just been merged into review.json
        review = _read(agent_dir / "review.json")
        review_verdict = recorded_verdict(agent_dir, "T6")

    findings: list[str] = []
    gate_failed = gate.get("status") == "failed"
    review_failed = review_verdict == "changes_requested"
    if gate_failed and (gate.get("disk_full") or gate.get("infra")) and autonomy.get(target, "infra") == "draft":
        return _draft("the quality gate could not run: " + str(gate.get("disk_full") or gate.get("infra")), state)
    if gate_failed and gate.get("disk_full"):
        # Not the change, and no fix round or Gradle retry helps: the developer frees space.
        return _answer("ask_user", "the gate could not run: " + str(gate["disk_full"]),
                       question=f"{gate['disk_full']}. Free some space (e.g. `CLI cleanup --target MAIN`, "
                                "`./gradlew --stop`, old emulators), then run the gate again?",
                       options={"again": "CLI gate --target TARGET, then CLI next --target TARGET",
                                "cleanup": "CLI cleanup --target MAIN --base, then CLI gate --target TARGET"})
    if gate_failed and gate.get("infra"):
        # Gradle failed by itself, twice (the gate already retried): the code is not at fault, no fix round.
        return _answer("ask_user", "the gate failed twice for a Gradle infrastructure reason: " + str(gate["infra"]),
                       question="Gradle itself failed (not the change). Run the gate again, stop the Gradle daemons "
                                "first, or open a draft PR?",
                       options={"again": "CLI gate --target TARGET, then CLI next --target TARGET",
                                "stop_daemons": "./gradlew --stop in TARGET, then CLI gate --target TARGET",
                                "draft": 'CLI finish --target TARGET --draft "the gate could not run: Gradle failed"'})
    if gate_failed and gate_reds(gate) > GATE_MAX_FIXES:
        return _draft(f"the quality gate is still red after {GATE_MAX_FIXES} fix rounds", state)
    review_rounds = failed_rounds(review_state, {"changes_requested"}, review_verdict, review_state.get("fingerprint"))
    if review_failed and review_rounds > REVIEW_MAX_FIXES and not (
            review_rounds <= REVIEW_MAX_FIXES + 1
            and _only_new_findings(agent_dir, review, float(state.get("created_at") or 0))):
        return _draft(f"the review still blocks after {REVIEW_MAX_FIXES} fix round", state)
    if gate_failed:
        findings.extend(gate_failures(gate))
    if review_failed:
        findings.extend(str(item.get("id")) for item in review_blocking(review) if item.get("id"))
    if gate_failed or review_failed:
        if _fixed_before(agent_dir, fingerprint, _handed_since(state)):
            # The Implementer found nothing to change (a stale build, a crashed tool): the gate gets one more
            # run on this same source before a draft. The marker keeps the red streak it was set at, so the
            # rerun is asked until it happens and a new red on the same source ends in the draft below.
            marker = f"{fingerprint}:{int(gate.get('red_streak') or 0)}"
            rerun_of = str(state.get("gate_rerun") or "")
            if gate_failed and not review_failed and (not rerun_of.startswith(f"{fingerprint}:") or rerun_of == marker):
                if record and rerun_of != marker:
                    _mark_state(target, "gate_rerun", marker)
                return _answer("checks", "a fix round found nothing to change in the code: the gate runs once more",
                               run=["gate"], command="CLI gate --target TARGET")
            return _draft("a fix round ended without changing the code", state)
        return _fix_round(agent_dir, team, findings, review, "the gate or the review found problems", fingerprint,
                          sources=[name for name, bad in (("gate-report.json", gate_failed), ("review.json", review_failed)) if bad],
                          checks=failing_checks(gate, review if review_failed else None),
                          since=_handed_since(state))

    route = spec.get("route") or []
    if "T7" in route and rendered_only:
        # Static UI only: JVM renders prove it and `CLI render verdict` writes the device report.
        texts = [str((spec.get("ticket") or {}).get("title") or ""), str((spec.get("ticket") or {}).get("description") or "")]
        pending = render.design_step(target, texts) or render.step(target, proof, record)
        if pending:
            return pending
        state = load_state(target)
        stages = state.get("stages") or {}
    if "T7" in route:
        device_state = stages.get("T7") or {}
        device_verdict = recorded_verdict(agent_dir, "T7")
        device_now = device_state.get("fingerprint") == fingerprint and device_verdict in {"pass", "fail", "blocked", "partial"}
        if not device_now and device_state.get("status") != "started":
            from android_workflow.cli import pr_round_device_changes, round_only_tests

            if pr_round_device_changes(agent_dir, state) == []:
                # A PR round whose changes alter nothing on screen: no Device agent, no question.
                return _answer("finish", "PR round: no change has `device: true`, nothing to verify on the device",
                               command='CLI finish --target TARGET --keep-device "<why nothing visible changed>"')
            tests = round_only_tests(target, agent_dir, state)
            if tests:
                # Test sources are not in the APK: the device would replay the build it already checked.
                kept = f"the round changes only tests ({len(tests)} file(s))"
                return _answer("finish", kept + ": nothing new to verify on the device",
                               command=f'CLI finish --target TARGET --keep-device "{kept}"')
        if device_now and device_verdict in {"pass", "partial"}:
            late = _late_before(target, agent_dir, spec, state, record)
            if late:
                return late
        if device_now and device_verdict in {"pass", "partial"} and proof["mode"] == "both":
            waiting_render = _render_for_both(target, agent_dir, spec, proof, team, review, fingerprint, state, record)
            if waiting_render:
                return waiting_render
        if device_now and device_verdict == "pass":
            return _finish(spec)
        stop = device_stop(target, agent_dir)
        if device_now and device_verdict in {"partial", "blocked"}:
            from android_workflow.cli import UNREACHABLE_SKIP, device_unreachable

            unreachable = device_unreachable(target, agent_dir)
            if unreachable:
                # The kit's rule: a surface navigation cannot reach skips the device, no question.
                if device_verdict == "partial":
                    accepted = f"{UNREACHABLE_SKIP}: {unreachable}".replace('"', "'")
                    return _answer("finish", "every check passed; the rest of the device check is unreachable: " + unreachable,
                                   command=f'CLI finish --target TARGET --accept-partial "{accepted}"')
                return _finish(spec, skip=f"{UNREACHABLE_SKIP}: {unreachable}".replace('"', "'"))
        again = device_now and device_verdict == "partial" and device_again_asked(agent_dir, state)
        if device_now and device_verdict == "partial" and not again:
            if state.get("finished_fingerprint") and state.get("device_partial"):
                accepted = str(state["device_partial"]).replace('"', "'")
                return _answer("finish", "the device check is partial again; the developer accepted it in an earlier round",
                               command=f'CLI finish --target TARGET --accept-partial "{accepted}"')
            decided = auto_partial(target, agent_dir, spec, proof, state)
            if decided:
                return decided
            if state.get("finished_fingerprint"):  # a PR round: the developer decides, nothing is pushed yet
                return _answer("ask_user", "the device check is partial (PR round)", question=PARTIAL_QUESTION,
                               options=_partial_options(again=not stop), then="CLI next --target TARGET")
            return _answer("ask_user", "the device check is partial: some AC were not verified on the device"
                           + _critical_note(spec, target), question=PARTIAL_QUESTION, options=_partial_options(again=not stop))
        if device_now and device_verdict == "blocked":
            return _draft("the device check is blocked: see device-report.md", state)
        fails = failed_rounds(device_state, {"fail"}, device_verdict if device_now else None, fingerprint)
        if device_now and state.get("device_rerun") == fingerprint and device_state.get("status") == "started":
            return _answer("wait", "the Device agent is replaying again after device errors", agent="aw-device",
                           if_returned=_returned("Device", "<verdict>"))
        rerun = replay_not_the_change(agent_dir, fingerprint) if device_now and device_verdict == "fail" else None
        if rerun and state.get("device_rerun") == fingerprint:
            return _draft(f"the device failed twice on this source on device errors, not on the change ({rerun})", state)
        if rerun and not stop:
            # Maestro's driver or adb failed every flow: a fix round would change code that nothing showed broken.
            if record:
                _mark_state(target, "device_rerun", fingerprint)
        elif device_now and device_verdict == "fail":
            if fails >= DEVICE_MAX_FAILS:
                return _draft(f"the device check failed {fails} times", state)
            if stop:
                return _draft(f"the device check failed and {stop}", state)
            if _fixed_before(agent_dir, fingerprint, _handed_since(state)):
                return _draft("a fix round ended without changing the code", state)
            return _fix_round(agent_dir, team, ["D1"], review, "the device check failed", fingerprint,
                              sources=["device-report.md"], checks=["device"], since=_handed_since(state))
        if device_state.get("status") == "started" and not rerun:
            return _answer("wait", "the Device agent is working", agent="aw-device",
                           if_returned=_returned("Device", "<verdict>"))
        if no_device:
            if proof["mode"] == "both":
                waiting_render = _render_for_both(target, agent_dir, spec, proof, team, review, fingerprint, state, record)
                if waiting_render:
                    return waiting_render
            return _finish(spec, skip="the developer asked for --no-device", no_device=True,
                           recorded=bool(state.get("no_device")))
        if stop:
            if not record:
                return _draft(f"no more device rounds: {stop}", state)
            if close_device(target, agent_dir, stop) == "partial":
                decided = auto_partial(target, agent_dir, spec, proof, state)
                if decided:
                    return decided
                return _answer("ask_user", f"no more device rounds ({stop}): the device check is partial"
                               + _critical_note(spec, target), question=PARTIAL_QUESTION, options=_partial_options(again=False))
            return _draft(f"the device check is blocked: {stop}; see device-report.md", state)
        serial, waiting, reason = _device_for(target, agent_dir, record)
        if waiting is not None and waiting.get("next") == "ask_user":
            return waiting  # create an AVD that renders frames on the GPU? (`_avd_offer`)
        if waiting is not None:
            renders = render.route(target, spec, {**state, "render": {**(state.get("render") or {}), "prefer": "render"}})
            bounded = _bounded_wait(target, agent_dir, waiting, renders["mode"] == "render", record)
            if bounded.get("next") == REDECIDE:
                return _decide(target, agent_dir, no_device, no_watch, record)
            return bounded
        if serial:
            spawn = _spawn("aw-device", "the change passed the gate and the review: verify it on the device",
                           stage="Device", mode="after", serial=serial,
                           replay=_replay_hint(agent_dir),
                           scaffold=None if flows_saved(agent_dir) else "CLI device scaffold --target TARGET",
                           budget_seconds=EXPRESS_AFTER_SECONDS if level == "express" else AFTER_BUDGET_SECONDS,
                           evidence=_capture_plan(spec),
                           note=f"after, again: {rerun}; replay once more and judge only what it shows"
                           if rerun else "after, again (the developer asked): verify only the items device-report.md lists "
                           "under Not verified and Anomalies, keep what already passed" if again
                           else "after, express: one capture per AC (a clip for a video AC, else a still)"
                           if level == "express" else "after: verify the AC on the device")
            if proof["mode"] == "both" and render.verdict_now(target) is None:
                # The states the device cannot reach are rendered meanwhile: no wall time added.
                together = render.step(target, proof, record)
                if together and together.get("next") == "spawn":
                    spawn["with_agent"] = {key: together[key] for key in together if key not in {"next", "then"}}
                    if proof.get("render_ac"):
                        spawn["render_ac"] = proof["render_ac"]
            return spawn
        fallback = render.fallback(target, spec, state, f"no device: {reason}")
        if fallback and render.verdict_now(target) is None:
            return render.step(target, fallback, record)  # its verdict becomes the device report
        return _finish(spec, skip=f"no device: {reason}")
    return _finish(spec)


def _render_for_both(target: Path, agent_dir: Path, spec: dict[str, Any], proof: dict[str, Any], team: dict[str, Any],
                     review: dict[str, Any], fingerprint: str, state: dict[str, Any], record: bool) -> dict[str, Any] | None:
    """`both`: the device passed; the renders of what it cannot reach must be judged too. A failing render
    is a fix round like a failing device; a partial one is disclosed in the PR, never blocking."""
    from android_workflow import render

    current = render.verdict_now(target)
    if current is None:
        return render.step(target, proof, record)
    if current == "fail":
        if _fixed_before(agent_dir, fingerprint, _handed_since(state)):
            return _draft("a fix round ended without changing the code", state)
        return _fix_round(agent_dir, team, ["R1"], review, "a JVM render shows an AC unmet", fingerprint,
                          sources=[render.REVIEW_FILE], checks=["render"], since=_handed_since(state))
    return None


def _want_device(agent_dir: Path) -> None:
    """Tell the machine this run has a Device stage ahead, so a free emulator stays open for it."""
    from android_workflow.locks import want

    try:
        want(agent_dir)
    except OSError:
        pass


def _finish(spec: dict[str, Any], skip: str | None = None, no_device: bool = False, recorded: bool = True) -> dict[str, Any]:
    if no_device:
        # `finish --no-device` needs the developer's flag on record (`start --no-device`) or their own words.
        said = "" if recorded else ' --developer-said "<the developer\'s words asking to skip the device, verbatim>"'
        return _answer("finish", "every check passed", command="CLI finish --target TARGET --no-device" + said)
    if skip:
        return _answer("finish", "every check passed; " + skip, command=f'CLI finish --target TARGET --skip-device "{skip}"')
    return _answer("finish", "every check passed", command="CLI finish --target TARGET")


def _fixed_before(agent_dir: Path, fingerprint: str, since: float = 0) -> bool:
    """A fix round of this run was already handed out for exactly this source: it came back without
    a change. Decisions from before this run's `start` do not count."""
    try:
        lines = (agent_dir / DECISIONS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if item.get("fix_of") == fingerprint and float(item.get("at") or 0) >= since:
            return True
    return False


def _only_new_findings(agent_dir: Path, review: dict[str, Any], since: float = 0) -> bool:
    """Every blocking finding is one no fix round of this run was handed (a delta review keeps the IDs
    of what is still open): the fixes worked and the delta found something else, so one more round."""
    current = {str(item.get("id")) for item in review_blocking(review) if item.get("id")}
    if not current:
        return False
    handed: set[str] = set()
    try:
        lines = (agent_dir / DECISIONS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if item.get("fix_of") and float(item.get("at") or 0) >= since:
            handed.update(str(value) for value in item.get("ids") or [])
    return bool(handed) and not current & handed


def _last_fix_checks(agent_dir: Path, since: float = 0) -> list[str]:
    """The checks the last fix round of this run was handed (none before this run's `start`)."""
    last: list[str] = []
    try:
        lines = (agent_dir / DECISIONS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return last
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if item.get("fix_of") and float(item.get("at") or 0) >= since:
            last = [str(value) for value in item.get("checks") or []]
    return last


def _premise(agent_dir: Path, checks: list[str], since: float) -> dict[str, Any] | None:
    """Two rounds in a row failed the same check (the change, then a fix of it): the next fix tests the
    assumption they shared before it edits, instead of a third try on the same idea."""
    repeated = [key for key in checks if key in set(_last_fix_checks(agent_dir, since))]
    if not repeated:
        return None
    return {"checks": repeated,
            "write": f"RUN/implementation-notes.md `{PREMISE_SECTION}`, before any edit: "
                     + "; ".join(f"`- {field}:`" for field in PREMISE_FIELDS)
                     + " (the assumption both earlier attempts shared, the observation that would prove it wrong, "
                       "and what running that observation showed)"}


FIX_NOTE = "fix round: "


def _handed_since(state: dict[str, Any]) -> float:
    """Fix rounds handed out before this do not count: an earlier run's, or one whose session died (`copilot.release`)."""
    return max(float(state.get("created_at") or 0), float(state.get("round_restarted_at") or 0))


def _fix_round(agent_dir: Path, team: dict[str, Any], findings: list[str], review: dict[str, Any], why: str,
               fingerprint: str, sources: list[str], checks: list[str] | None = None,
               since: float = 0) -> dict[str, Any]:
    from android_workflow.team import owners as plan_owners

    premise = _premise(agent_dir, checks or [], since)
    if premise:
        why += f"; {', '.join(premise['checks'])} failed two rounds in a row: test the premise first"

    if team and len(team.get("slices") or []) >= 2:
        owners = plan_owners(team)
        routed: dict[str, list[str]] = {}
        for item in review_blocking(review):
            if str(item.get("id")) in findings:
                where = str(item.get("file") or item.get("location") or "")
                routed.setdefault(owner_of(where, owners) or "Tech Lead", []).append(str(item["id"]))
        rest = [item for item in findings if not any(item in ids for ids in routed.values())]
        if rest:
            routed.setdefault("Tech Lead", []).extend(rest)
        # fix_of/ids as for one Implementer: a team round that changes nothing then ends in a draft, not a loop.
        return _answer("fix", why, agent="aw-implementer", routes=routed, read=sources, stage="Implementer",
                       note=FIX_NOTE + ", ".join(findings), ids=findings, fix_of=fingerprint, checks=checks,
                       premise=premise)
    return _spawn("aw-implementer", why, mode="fix", ids=findings, read=sources, stage="Implementer",
                  note=FIX_NOTE + ", ".join(findings), resume=True, fix_of=fingerprint, checks=checks,
                  premise=premise)


def _device_from_diff(target: Path, agent_dir: Path, spec: dict[str, Any], record: bool) -> dict[str, Any]:
    """Put the Device back on a route that lost it while the diff changes what a user sees.

    The Planner's surfaces decide the route, and a wrong one (a typo, `domain` on a screen change) used to
    finish the run with the device `not_required` and nothing said. Only the developer's --no-device skips
    a device the change needs."""
    from android_workflow.cli import append_stage_log, device_visible_changes, write_json

    files = device_visible_changes(target)
    if not files:
        return spec
    route = list(spec.get("route") or [])
    at = route.index("T8") if "T8" in route else len(route)
    surfaces = [item for item in spec.get("surfaces") or [] if item != "domain"]
    spec = {**spec, "route": [*route[:at], "T7", *route[at:]],
            "surfaces": surfaces if "ui" in surfaces else ["ui", *surfaces], "device_from_diff": files[:10]}
    if record:
        write_json(agent_dir / "ticket-spec.json", spec)
        shown = ", ".join(files[:3]) + (f" and {len(files) - 3} more" if len(files) > 3 else "")
        append_stage_log(agent_dir, "T7", "required", "cli",
                         f"the surfaces left the device out, but the diff changes what a user sees ({shown})")
    return spec


def base_cached(target: Path) -> bool:
    """The base commit's APK is already built (another run, an earlier ticket): a `before` costs no build."""
    from android_workflow.base import base_commit, cached, repository

    try:
        repo, sha = repository(target), base_commit(target)
        return bool(repo and sha and cached(repo["id"], sha))
    except Exception:  # noqa: BLE001 - no git or no cache: not cached
        return False


def _background(spec: dict[str, Any], no_device: bool, implementer: bool = False,
                target: Path | None = None) -> list[str]:
    if "T7" not in (spec.get("route") or []) or no_device:
        return []
    # A change with nothing to see starts no base build: it writes its flows in `after` (or in `before`
    # when another run's base build is already cached) and leaves the build slot to the gates. Express
    # builds no base either: its `before` comes only from a base APK already in the cache.
    express = spec.get("level") == "express"
    prebuild = visual(spec) and (not express or (target is not None and base_cached(target)))
    steps = ["CLI emulator --target TARGET", *(["CLI prebuild --target TARGET"] if prebuild else [])]
    if implementer:
        steps.append("CLI next --target TARGET (in the same turn: it says whether to capture the device `before`)")
    return steps


def _device_before(target: Path, agent_dir: Path, spec: dict[str, Any], state: dict[str, Any], no_device: bool,
                   record: bool = True) -> dict[str, Any] | None:
    """While the Implementer works: the Device `before` run, once, when a real base build exists.

    It captures the current screen (a visual change) and, whatever the change, writes the Maestro flows the
    `after` run replays by code. The Implementer edits meanwhile, and the gate and the review need no device,
    so this time comes out of the wait before `after`, not out of the run."""
    if no_device or "T7" not in (spec.get("route") or []) or state.get("device_before"):
        return None
    if any((agent_dir / "media" / "before").glob("*")) if (agent_dir / "media" / "before").is_dir() else False:
        return None
    if flows_saved(agent_dir):
        return None
    from android_workflow.prebuild import current_status

    build = current_status(target)
    if build.get("stale_sha") and record:
        from android_workflow.prebuild import start_prebuild

        build = start_prebuild(target)  # the base moved after the Planner: build (or reuse) the new one
    if build.get("status") == "running":
        # Bounded: the Implementer may return first, and then the run moves on (the late before
        # replays the flows on the base APK once it exists).
        return _answer("wait_prebuild", "the base build is still running; the before capture needs it",
                       command="CLI prebuild --target TARGET --wait --timeout 600", then="CLI next --target TARGET")
    if build.get("status") != "passed":
        return _skip_before(target, f"no base APK (prebuild {build.get('status')})", record)
    serial, waiting, reason = _device_for(target, agent_dir, record)
    if waiting is not None and waiting.get("next") == "ask_user":
        return waiting  # create an AVD that renders frames on the GPU? (`_avd_offer`)
    if waiting is not None:
        # Booting for this run: wait for it (bounded). Every device busy: the late `before` (after the `after`) covers it.
        if not waiting["why"].startswith(BOOTING) or _waited_too_long(target, agent_dir):
            return None
        return waiting
    if not serial:
        return _skip_before(target, f"no device ({reason})", record)
    if record:
        _mark_before(target, "spawned")
    capture = visual(spec)
    return _spawn("aw-device", "a base APK and a device are ready: "
                  + ("capture the before state and write the flows the after run replays" if capture
                     else "write the flows the after run replays"),
                  stage="Device", mode="before", serial=serial, capture=capture, evidence=_capture_plan(spec),
                  budget_seconds=BEFORE_BUDGET_SECONDS, scaffold="CLI device scaffold --target TARGET",
                  done='CLI log --target TARGET --stage Device --status flows_ready --note "<n> flow(s) saved"',
                  note="before: capture the current screen and write the flows" if capture else "before: write the flows")


def critical(spec: dict[str, Any], extra: Any = ()) -> str | None:
    """Why a change needs the developer to decide a partial device check, or None: high risk, or the
    ticket is about payments or sign-in (FULL_WORDS), or a word of `autonomy.critical_words` (`extra`)."""
    if str(spec.get("risk") or "") == "high":
        return "risk high"
    text = " ".join([str(spec.get("title") or ""), *(str(item) for item in spec.get("acceptance_criteria") or [])])
    words = sorted(_words(text) & (FULL_WORDS | {str(word).lower() for word in extra or ()}))
    return "the ticket is about " + ", ".join(words) if words else None


def _critical_note(spec: dict[str, Any], target: Path | None = None) -> str:
    why = critical(spec, autonomy.get(target, "critical_words") if target else ())
    return f" ({why}: the developer decides)" if why else ""


def auto_partial(target: Path, agent_dir: Path, spec: dict[str, Any], proof: dict[str, Any],
                 state: dict[str, Any]) -> dict[str, Any] | None:
    """A PARTIAL device check decided by code, with no question, unless the change is critical.

    Every AC passed on the device, or is proved another way (a passing JVM render, a `unit` proof): the PR
    opens ready for review and says what the device did not verify. Some AC are proved by nothing: the
    PR opens as a draft naming them. A PR round only takes the first (nothing is pushed without the
    developer otherwise). None: ask the developer."""
    if "review_files" in spec:  # reviewing someone else's PR has its own rule
        return None
    policy = autonomy.effective(target)
    if policy["partial_device"] == "ask":
        return None
    why_critical = critical(spec, policy["critical_words"])
    if why_critical:
        if policy["critical"] == "draft" and not state.get("finished_fingerprint"):
            return _draft(f"device check partial on a critical change ({why_critical}): the developer reviews it", state)
        return None
    from android_workflow import render
    from android_workflow.cli import device_report_anomalies
    from android_workflow.review import device_not_verified, device_scenarios

    path = agent_dir / "device-report.md"
    report = path.read_text(encoding="utf-8") if path.is_file() else ""
    criteria = list(spec.get("acceptance_criteria") or [])
    ids = [str(item).upper() for item in spec.get("ac_ids") or []] or [f"AC{index}" for index in range(1, len(criteria) + 1)]
    marks = render.proofs(spec) or list(proof.get("inferred") or [])
    covered = {ids[index] for index, mark in enumerate(marks[:len(ids)]) if mark == "unit"}
    covered |= state_gaps(target, report)
    if render.verdict_now(target) == "pass":
        covered |= {str(item).upper() for item in proof.get("render_ac") or []}
    verdicts = device_scenarios(report)
    open_ac = [ac for ac in ids if verdicts.get(ac) != "pass" and ac not in covered]
    if not ids or open_ac:
        if state.get("finished_fingerprint") or not ids:
            return None
        why = f"device check partial: {', '.join(open_ac)} not verified on the device"
        return _draft(why, state)
    items = [*device_not_verified(report, limit=5), *device_report_anomalies(report)][:5]
    accepted = ("decided by the CLI (no critical surface): every AC passed on the device"
                + (" or by its other proof" if covered else "")
                + ("; not verified: " + "; ".join(items) if items else "")).replace('"', "'")
    return _answer("finish", "the device check is partial but every AC is proved: the PR opens ready for review "
                   "and says what the device did not verify",
                   command=f'CLI finish --target TARGET --accept-partial "{accepted}"')


STATE_GAP_RE = re.compile(r"(?im)^\W*(AC\d+)\b[^\n]*?\bstate unreachable\b[^\n]*?\bunit tests?:\s*(.+)$")


def state_gaps(target: Path, report: str) -> set[str]:
    """AC the Device could not show because no account, data or forced scenario reached the state they
    need, each naming unit tests this change added or edited that prove it (`AC1: state unreachable: <state>;
    tried: <what>; unit tests: <Test.name>`). The kit's rule: the PR then opens ready for review and
    says so. A named test the change's test files do not contain proves nothing."""
    from android_workflow.cli import changed_paths

    found = {match.group(1).upper(): match.group(2) for match in STATE_GAP_RE.finditer(report or "")}
    if not found:
        return set()
    tests = ""
    for name in sorted(set(changed_paths(target)[0])):
        if re.search(r"(^|/)(test|androidTest)/", name) and (target / name).is_file():
            tests += (target / name).read_text(encoding="utf-8", errors="replace") + "\n"
    proved = set()
    for ac, named in found.items():
        words = {word.split(".")[-1].strip("`()") for word in re.split(r"[,;\s]+", named) if word.strip("`")}
        if any(len(word) > 3 and re.search(rf"\b{re.escape(word)}\b", tests) for word in words):
            proved.add(ac)
    return proved


PARTIAL_QUESTION = ("The device check is partial: device-report.md lists AC it could not verify (Not verified) or "
                    "something it could not explain (Anomalies). Open the PR ready for review with that disclosed, "
                    "open it as a draft, or run the Device again on what is open?")


def _partial_options(again: bool = True) -> dict[str, str]:
    options = {
        "ready": 'CLI finish --target TARGET --accept-partial "<what stays unverified, in one line>"',
        "draft": 'CLI finish --target TARGET --draft "device check partial: see device-report.md"',
        "again": "CLI device again --target TARGET, then CLI next --target TARGET",
    }
    if not again:
        options.pop("again")  # the device budget is spent: no more device rounds
    return options


def device_report_signature(agent_dir: Path) -> str:
    """The device report as it stands: a new Device round rewrites it, so a recorded "run it again" holds
    for this report only and the next partial one asks again."""
    path = agent_dir / "device-report.md"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16] if path.is_file() else ""


def device_again_asked(agent_dir: Path, state: dict[str, Any]) -> bool:
    """The developer chose `again` on this partial report (`CLI device again`): the next step is the Device."""
    sig = device_report_signature(agent_dir)
    return bool(sig) and state.get("device_again") == sig


def mark_device_again(target: Path, agent_dir: Path) -> dict[str, Any]:
    """`CLI device again`: the answer `again` to the partial-device question, as a state `next` reads, so the
    driver and a session both get the Device's spawn from `next` (with its serial, replay and capture plan)."""
    from android_workflow.cli import recorded_verdict

    if recorded_verdict(agent_dir, "T7") != "partial":
        raise ValueError("device again: the device check is not partial; nothing to run again")
    sig = device_report_signature(agent_dir)
    _mark_state(target, "device_again", sig)
    return {"status": "again", "report": sig, "next": "CLI next --target TARGET spawns the Device on the open items"}


def device_budget_seconds(target: Path) -> float:
    """`device.budget_minutes` in seconds; 0 (the default) means no limit."""
    from android_workflow.emulator import _overrides

    try:
        minutes = float(_overrides(target).get("budget_minutes") or DEVICE_BUDGET_MINUTES)
    except (TypeError, ValueError):
        minutes = float(DEVICE_BUDGET_MINUTES)
    return max(minutes, 0.0) * 60


def device_spent(agent_dir: Path) -> tuple[float, int]:
    """(seconds, rounds) the Device agent worked in this run (a review: this round), a round still open
    included: its `before` and `after` rounds as `stage-metrics.json` counts them."""
    entry = (_read(agent_dir / "stage-metrics.json").get("stages") or {}).get("T7") or {}
    seconds = float(entry.get("wall_time_seconds") or 0)
    if isinstance(entry.get("running_since"), (int, float)):
        seconds += max(time.time() - float(entry["running_since"]), 0)
    return seconds, int(entry.get("attempts") or 0)


def missing_artifact_step(target: Path, agent_dir: Path, stages: dict[str, Any], record: bool,
                          review: bool = False) -> dict[str, Any] | None:
    """An agent returned without writing its file and `log … completed` refused it: resume that agent,
    never wait. The Device agent is not resumed once the device budget (or a review's round cap) is spent:
    `close_device` writes the report from what was verified and the run moves on."""
    from android_workflow.cli import STAGE_ARTIFACTS, STAGE_ROLES

    for stage_id, (agent, names) in STAGE_ARTIFACTS.items():
        entry = stages.get(stage_id) or {}
        if entry.get("status") != "started" or not entry.get("missing_artifact"):
            continue
        if stage_id == "T7":
            stop = device_stop(target, agent_dir, review=review)
            if stop:
                if not record:
                    continue
                close_device(target, agent_dir, stop)
                return {"next": "closed", "why": stop}
        then = "CLI review next --target TARGET" if review else (
            f'CLI log --target TARGET --stage "{STAGE_ROLES[stage_id]}" --status completed --note "<summary>"')
        return _spawn(agent, entry["missing_artifact"], stage=STAGE_ROLES[stage_id], resume=True,
                      writes=[f"RUN/{names[0]}"], then=then)
    return None


def device_stop(target: Path, agent_dir: Path, review: bool = False, grace: float = 0) -> str | None:
    """Why no more device round starts, or None: the run spent `device.budget_minutes` (default 0, no
    limit) on the device, plus `grace` seconds for a round already running, or (a review) it already had
    `REVIEW_DEVICE_MAX_ROUNDS` device rounds."""
    seconds, rounds = device_spent(agent_dir)
    budget = device_budget_seconds(target)
    if budget > 0 and seconds >= budget + grace:
        return f"the device budget is spent ({int(seconds // 60)} of {int(budget // 60)} min, device.budget_minutes)"
    if review and rounds >= REVIEW_DEVICE_MAX_ROUNDS:
        return f"{rounds} device rounds already ran in this review round (at most {REVIEW_DEVICE_MAX_ROUNDS})"
    return None


def close_device(target: Path, agent_dir: Path, why: str) -> str:
    """No more device rounds: write device-report.md as PARTIAL (a flow of this very source passed in the
    last replay) or BLOCKED, with what was verified, and log the Device stage completed so the run moves
    on. Returns the verdict."""
    from android_workflow.cli import log_stage, source_fingerprint

    report = agent_dir / "device-report.md"
    kept = agent_dir / "device-report.previous.md"
    if report.is_file():
        report.replace(kept)  # an earlier round's report (or one with no verdict): kept beside it
    replayed = _read(agent_dir / "replay.json")
    current = replayed.get("phase") == "after" and replayed.get("fingerprint") == source_fingerprint(target)
    flows = [item for item in replayed.get("flows") or [] if isinstance(item, dict)]
    passed = [str(item.get("flow") or "?") for item in flows if current and item.get("status") == "passed"]
    verdict = "PARTIAL" if passed else "BLOCKED"
    verified = [f"- flow `{name}`: passed in the last replay of this source" for name in passed] or ["- nothing on this source"]
    lines = [f"## Status: {verdict}", "", f"No more device rounds: {why}. Written by `CLI next`, not by the "
             "Device agent" + (f"; the earlier report is `{kept.name}`" if kept.is_file() else "") + ".", "",
             "## Scenarios", *verified, "", "## Not verified",
             "- every device AC no flow above proves: the device time ran out", "", "## Anomalies", "None.", ""]
    report.write_text("\n".join(lines), encoding="utf-8")
    log_stage(target, "Device", "completed", f"{verdict}: {why}", actor="cli")
    return verdict.lower()


def _device_for(target: Path, agent_dir: Path, record: bool) -> tuple[str | None, dict[str, Any] | None, str]:
    """(serial, wait answer, reason): the device leased to this run for the rest of it, or the
    `wait_device` answer (`BOOTING` in its `why` when a device is starting for this run, not busy), or
    neither and the reason there is no device. A device nobody uses is reused; with every device taken, one more emulator
    starts for this run (`device.max_emulators`). Two runs never install their builds on one device."""
    from android_workflow.emulator import claim

    prefer = _read(agent_dir / DEVICE_FILE)
    try:
        current = claim(target, record=record, prefer=prefer)
    except Exception as error:  # noqa: BLE001 - no SDK: no device
        current = {"status": "unavailable", "reason": f"adb is not available ({error})"}
    if current.get("status") == "failed" and record:
        # Its device never booted: it was closed and released; lease or start another one now.
        failed = current
        try:
            current = claim(target, record=record, prefer=prefer)
        except Exception as error:  # noqa: BLE001
            current = {"status": "unavailable", "reason": f"adb is not available ({error})"}
        if current.get("status") in {"failed", "unavailable", "no_device"}:
            if autonomy.get(target, "infra") == "draft":
                from android_workflow.cli import load_state

                return None, _draft("no device boots for this run: " + str(failed.get("reason")), load_state(target)), ""
            return None, _answer("ask_user", "no device boots for this run: " + str(failed.get("reason")),
                                 question=f"{failed.get('reason')}; then {current.get('reason') or current.get('status')}. "
                                 "Fix the emulator (or connect a phone) and continue, or ship without the device check?",
                                 options={"retry": "CLI next --target TARGET",
                                          "skip": f'CLI finish --target TARGET --skip-device "{failed.get("reason")}"'}), ""
    state = current.get("status")
    if state in {"ready", "connected"}:
        offer = _avd_offer(target, agent_dir, current, record)
        if offer:
            return None, offer, ""
        if record:
            _remember_device(agent_dir, current)
        return str(current["serial"]), None, ""
    if state in {"booting", "would_start"}:
        what = (f"the emulator {current.get('serial')} ({current.get('avd')}) is booting for this run"
                if current.get("started_by_workflow") else "a connected device is still starting") \
            if state == "booting" else "no device is free: one more emulator starts for this run"
        return None, _answer("wait_device", BOOTING + ": " + what, command="CLI emulator --target TARGET --wait",
                             then="CLI next --target TARGET"), ""
    if state == "busy":
        holders = current.get("holders") or {}
        return None, _answer("wait_device", "every device is in use: " + (", ".join(
            f"{serial} ({label})" for serial, label in holders.items()) or str(current.get("reason"))),
            reason=current.get("reason"), command="CLI emulator --target TARGET --wait-free",
            then="CLI next --target TARGET"), ""
    if state == "unauthorized":
        return None, _answer("ask_user", "a phone waits for its USB-debugging prompt",
                             question="accept USB debugging on the phone", then="CLI next --target TARGET"), ""
    return None, None, str(current.get("reason") or state or "no device")


def device_to_read(target: Path, agent_dir: Path, record: bool, next_command: str,
                   skip: str) -> tuple[str | None, dict[str, Any] | None, str]:
    """`_device_for` for a PR review or a bug triage, which ship nothing: its answers name `next_command`, and
    `skip` where a ticket goes on without the device. Where a ticket would end in a draft PR, they go on without it."""
    serial, waiting, reason = _device_for(target, agent_dir, record)
    if waiting is None:
        return serial, None, reason
    if waiting.get("next") == "finish":
        return None, None, str(waiting["draft"])
    waiting["then"] = next_command
    if waiting.get("options"):
        waiting["options"] = {option: skip if "CLI finish" in str(command) else
                              str(command).replace("CLI next --target TARGET", next_command)
                              for option, command in waiting["options"].items()}
    return None, waiting, ""


def _avd_offer(target: Path, agent_dir: Path, current: dict[str, Any], record: bool) -> dict[str, Any] | None:
    """A performance ticket on a device whose frames count for nothing, and no AVD on the machine fits:
    the one question this flow asks, since a yes downloads and creates an AVD on the developer's machine.
    Default no (measure without frame numbers); the workflow never creates it without a yes, and a no (or
    `autonomy.questions = default`) is kept so it is never asked again in this run."""
    from android_workflow.emulator import decline_new_avd, run_need

    offer = (current.get("fit") or {}).get("create_avd")
    if not offer or (run_need(agent_dir) or {}).get("new_avd") == "declined":
        return None
    if autonomy.get(target, "questions") == "default":
        if record:
            decline_new_avd(agent_dir)
        return None
    commands = " && ".join(offer.get("commands") or [])
    if offer.get("kind") == "tablet":
        why = f"no tablet AVD for the AC that need a tablet screen: {current['fit'].get('reason')}"
        question = (f"Create the tablet AVD {offer.get('name')} ({offer.get('system_image')}) so the tablet AC can be "
                    "checked on a device? It downloads a system image of several GB. Default: no, those AC stay "
                    "unverified on the device.")
        without = "check the rest on the phone"
    else:
        why = f"no device renders frames on the GPU for this performance ticket: {current['fit'].get('reason')}"
        question = (f"Create the AVD {offer.get('name')} ({offer.get('system_image')}, GPU on) so frame "
                    "times can be measured? It downloads a system image of several GB. Default: no, "
                    "measure without frame numbers.")
        without = "measure without frame numbers"
    return _answer("ask_user", why, question=question,
                   default="no", create_avd=offer,
                   options={"no": f"CLI emulator --target TARGET --new-avd no ({without}), then CLI next --target TARGET (also "
                                  "when the developer does not answer)",
                            "yes": f"only on the developer's explicit yes: {commands}; then CLI next --target TARGET"})


DEVICE_FILE = "device.json"


def _remember_device(agent_dir: Path, current: dict[str, Any]) -> None:
    """The device this run used last (`device.json`): its next device step asks for it first, and a
    `before` captured on another model of device is captured again on the one the `after` gets."""
    from android_workflow.cli import write_json

    previous = _read(agent_dir / DEVICE_FILE)
    serial, avd = str(current.get("serial") or ""), current.get("avd")
    entry = {"serial": serial, "avd": avd, "at": round(time.time(), 3)}
    before = agent_dir / "media" / "before"
    if (previous.get("serial") and previous.get("serial") != serial and previous.get("avd") != avd
            and before.is_dir() and any(before.iterdir())):
        # The before shows another screen size: keep it aside; the late `before` replays the flows on
        # this device so the PR pairs like with like.
        aside = agent_dir / "media" / f"before-{previous.get('avd') or previous.get('serial')}"
        if not aside.exists():
            before.rename(aside)
            entry["before_moved"] = str(aside.name)
    write_json(agent_dir / DEVICE_FILE, entry)


def device_wait_max_seconds(target: Path) -> float:
    from android_workflow.emulator import _overrides

    try:
        return float(_overrides(target).get("wait_max_seconds") or DEVICE_WAIT_MAX_SECONDS)
    except (TypeError, ValueError, OSError):
        return float(DEVICE_WAIT_MAX_SECONDS)


def device_waiting_since(agent_dir: Path, log: str = DECISIONS_FILE) -> float | None:
    """When the current stretch of `wait_device` answers began: the trailing decisions that are only waits
    (`wait_device`, `wait`, `wait_prebuild`). Any other answer, an `ask_user` included, ends a stretch."""
    try:
        lines = (agent_dir / log).read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    since = None
    for line in reversed(lines):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if item.get("next") not in {"wait_device", "wait", "wait_prebuild"}:
            break
        if item.get("next") == "wait_device":
            since = float(item.get("at") or 0) or since
    return since


def _device_wait_remaining(target: Path, agent_dir: Path, log: str = DECISIONS_FILE) -> float:
    since = device_waiting_since(agent_dir, log)
    elapsed = max(0.0, time.time() - since) if since is not None else 0.0
    return device_wait_max_seconds(target) - elapsed


def _waited_too_long(target: Path, agent_dir: Path) -> bool:
    return _device_wait_remaining(target, agent_dir) <= 0


def _bounded_wait(target: Path, agent_dir: Path, waiting: dict[str, Any], renders: bool,
                  record: bool = True) -> dict[str, Any]:
    """`wait_device`, until it has lasted `device.wait_max_seconds`: then the developer decides, or, with
    `autonomy.device_wait = auto`, the CLI moves the visible AC to JVM renders (else a draft PR). The
    orchestrator never skips the device on its own (`finish --no-device` needs their words)."""
    if not _waited_too_long(target, agent_dir):
        return waiting
    minutes = round(device_wait_max_seconds(target) / 60)
    if autonomy.get(target, "device_wait") == "auto":
        from android_workflow.cli import append_stage_log, load_state

        if renders and not record:
            return _answer("wait_device", f"no device in {minutes} min: next moves the visible AC to JVM renders")
        if renders:
            from android_workflow import render

            render.prefer(target, "render")
            append_stage_log(run_dir(target), "T7", "render", "cli",
                             f"no device in {minutes} min: the visible AC go to JVM renders (autonomy device_wait=auto)")
            return {"next": REDECIDE}
        return _draft(f"no device became ready in {minutes} min: {waiting['why']}", load_state(target))
    options = {"wait": "CLI emulator --target TARGET --wait, then CLI next --target TARGET (another "
                       f"{minutes} min before asking again)"}
    if renders:
        options["render"] = "CLI render prefer --target TARGET --mode render, then CLI next --target TARGET " \
                            "(JVM renders prove the static AC; the rest stays unverified on a device)"
    options["skip"] = ('CLI finish --target TARGET --no-device --developer-said "<the developer\'s answer, verbatim>" '
                       "(the PR says the device was not verified)")
    return _answer("ask_user", f"waited more than {minutes} min for a device: {waiting['why']}",
                   question="No device became ready for this run. Keep waiting, prove the visible AC with JVM renders"
                            + ("" if renders else " (not available here: no render probe or AC proved by a render)")
                            + ", or skip the device check?", options=options)


def _late_before(target: Path, agent_dir: Path, spec: dict[str, Any], state: dict[str, Any],
                 record: bool, log: str = DECISIONS_FILE) -> dict[str, Any] | None:
    """The `before` the run could not take while the Implementer worked (no base APK yet, or the
    device was busy): the `after` round saved its flows, so the base APK replays them by code, with
    no agent. Visual changes only, once per run. `log`: where the caller records its decisions."""
    from android_workflow import copilot, device_jobs

    serial = device_jobs.replaying_before(agent_dir) if state.get("device_before") == "late: replaying" else None
    if serial:
        return _replay_before(serial)
    if not visual(spec) or not flows_saved(agent_dir) or (agent_dir / "replay-before.json").is_file():
        return None
    before = agent_dir / "media" / "before"
    if before.is_dir() and any(before.iterdir()):
        return None
    if str(state.get("device_before") or "").startswith(("late: replaying", "late: skipped")):
        return None  # tried once already
    from android_workflow.prebuild import current_status

    build = current_status(target)
    if spec.get("level") == "express" and build.get("status") != "passed" and not base_cached(target):
        if record:
            _mark_before(target, "late: skipped, express builds no base (no base APK in the cache)")
        return None
    if build.get("status") == "running":
        return _answer("wait_prebuild", "the base build is still running; the late before capture needs it",
                       command="CLI prebuild --target TARGET --wait --timeout 900", then="CLI next --target TARGET")
    if build.get("status") != "passed":
        # One rebuild, a failed build included: most failed base builds were the machine's (a stale cache,
        # another checkout's Gradle, a sleep), and a review without its base said "base replay missing".
        if state.get("device_before") == "late: building":
            why = str(build.get("reason") or "").strip().splitlines()
            if record:
                _mark_before(target, f"late: skipped, no base APK after a rebuild (prebuild {build.get('status')}"
                             + (f": {why[-1][:160]}" if why else "") + ")")
            return None
        if record:
            _mark_before(target, "late: building")
        return _answer("wait_prebuild", "no base APK yet: build the base for the late before capture"
                       + (" (the last base build failed: one rebuild)" if build.get("status") == "failed" else ""),
                       command="CLI prebuild --target TARGET --force --wait", then="CLI next --target TARGET")
    serial, waiting, reason = _device_for(target, agent_dir, record)
    if waiting is not None:
        if waiting["why"].startswith(BOOTING) or waiting["next"] == "ask_user":
            return waiting
        if waiting["next"] == "wait_device" and copilot.active():
            remaining = _device_wait_remaining(target, agent_dir, log)
            if remaining > 0:
                waiting["command"] += f" --timeout {min(remaining, copilot.WAIT_BLOCK):g}"
                return waiting
        reason = reason or waiting.get("reason") or waiting["why"]
    if not serial:
        if record:
            _mark_before(target, f"late: skipped, no device ({reason or 'every device is in use'})")
        return None
    if record:
        _mark_before(target, "late: replaying")
    return _replay_before(serial)


def _replay_before(serial: str) -> dict[str, Any]:
    return _answer("replay_before", "the after flows exist: replay them on the base APK for the before captures",
                   command=f"CLI device replay --target TARGET --serial {serial} --phase before --install-base",
                   then="CLI next --target TARGET")


def _skip_before(target: Path, reason: str, record: bool = True) -> None:
    if record:
        _mark_before(target, "skipped: " + reason)
    return None


def _mark_before(target: Path, value: str) -> None:
    _mark_state(target, "device_before", value)


def _take_default(target: Path, question: dict[str, Any]) -> bool:
    """`autonomy.questions = default`: answer the open question with the default it names, record it as an
    assumption the PR states, and say so. A question with no default still goes to the developer."""
    if autonomy.get(target, "questions") != "default":
        return False
    text = str(question.get("question") or "")
    value = autonomy.take_default(text)
    if not value:
        return False
    from android_workflow.cli import append_stage_log, load_state, resume, run_lock, save_state

    resume(target, str(question.get("id")), value)
    with run_lock(target):
        state = load_state(target)
        assumed = state.setdefault("assumed", [])
        assumed.append({"id": question.get("id"), "question": text, "answer": value})
        save_state(target, state)
    append_stage_log(run_dir(target), "T3", "assumed", "cli",
                     f"{question.get('id')}: took the default '{value}' (autonomy questions=default)")
    return True


def _mark_state(target: Path, key: str, value: str) -> None:
    from android_workflow.cli import load_state, run_lock, save_state

    with run_lock(target):
        state = load_state(target)
        state[key] = value
        save_state(target, state)


def _set_panel(target: Path, **fields: Any) -> dict[str, Any]:
    from android_workflow.cli import load_state, run_lock, save_state

    with run_lock(target):
        state = load_state(target)
        panel = {**(state.get("panel") or {}), **fields}
        copilot.stamp(panel, panel.get("second"))
        state["panel"] = panel
        save_state(target, state)
    return panel


def _first_focus() -> str:
    from android_workflow.panel import FOCUS

    return FOCUS["first"]


def _panel_choice(target: Path, agent_dir: Path, state: dict[str, Any], record: bool) -> dict[str, Any] | None:
    """The first full review's panel (1 or 2 Reviewers), decided once per run from the diff (`panel.decide`)."""
    if state.get("panel"):
        return None  # decided already: a later full review (a resumed or refused one) is the same single review
    from android_workflow import panel
    from android_workflow.base import base_commit
    from android_workflow.cli import append_stage_log

    base = base_commit(target)
    if not base:
        return None
    decision = panel.decide(target, base)
    if record:
        _set_panel(target, size=decision["size"], reason=decision["reason"], score=decision["score"],
                   signals=decision["signals"], mode=decision["mode"],
                   second="started" if decision["size"] == 2 else None)
        append_stage_log(agent_dir, "T6", "panel", "cli",
                         f"{decision['size']} reviewer(s): {decision['reason']}")
    return decision


def _panel_step(target: Path, agent_dir: Path, state: dict[str, Any], review: dict[str, Any],
                record: bool) -> dict[str, Any] | None:
    """After the first review: wait for and merge the second Reviewer, or call one (escalation)."""
    from android_workflow import panel as panel_rules
    from android_workflow.cli import append_stage_log

    panel = state.get("panel") or {}
    if not panel:
        return None
    tree = review.get("reviewed_tree") or ((state.get("stages") or {}).get("T6") or {}).get("reviewed_tree")
    if panel.get("second") == "started":
        if panel_rules.stale_second(agent_dir, tree):
            why = "the source changed during the second review: review this tree again"
            entry = panel_rules.remote(target, agent_dir, {
                **panel_rules.second_spawn(why, bool(panel.get("escalated"))), "mode": "full", "tree": tree,
            }, write=record, refresh=True)
            if record:
                append_stage_log(agent_dir, "T6", "panel", "cli", why)
            if copilot.active() and entry.get("command"):
                return _answer("wait", why, command=entry["command"], then="CLI next --target TARGET")
            return _spawn("aw-reviewer", why, **{key: value for key, value in entry.items() if key not in {"agent", "why"}})
        detached = panel_rules.detached(agent_dir)
        if detached:
            return _answer("wait", detached["why"], then="CLI next --target TARGET" if "command" in detached else None,
                           command=detached.get("command")
                           or f"CLI next --target TARGET --wait --timeout {copilot.WAIT_BLOCK}")
        failed = panel_rules.remote_failed(agent_dir)
        if not failed and (agent_dir / panel_rules.SECOND_FILE).is_file():
            if not record:
                return _answer("merge", "the second Reviewer is done: its findings join review.json")
            merged = panel_rules.merge_files(agent_dir, {k: v for k, v in panel.items() if k != "second"}, tree=tree)
            if merged is None:
                return _spawn("aw-reviewer", f"RUN/{panel_rules.SECOND_FILE} is not valid JSON: the second Reviewer "
                              "writes it again", role="second", resume=True, writes=f"RUN/{panel_rules.SECOND_FILE}")
            _set_panel(target, second="merged")
            append_stage_log(agent_dir, "T6", "merged", "cli", panel_rules.summary(merged))
            return None
        if failed:
            entry = panel_rules.remote(target, agent_dir, {**panel_rules.second_spawn(
                str(panel.get("escalated") or panel.get("reason")), bool(panel.get("escalated"))), "mode": "full",
                "tree": tree}, write=False)
            if record:
                panel_rules.mark_fallback(target, agent_dir)
            return _spawn("aw-reviewer", "the second Reviewer did not run as configured: spawn it here"
                          if copilot.active() else "the second Reviewer on another provider failed: spawn it here",
                          **{key: value for key, value in entry.items() if key not in {"agent", "why"}})
        return _answer("wait", "the second Reviewer is still reviewing", agent="aw-reviewer", role="second",
                       if_returned=f"resume the second Reviewer (role second) to write RUN/{panel_rules.SECOND_FILE}, "
                                   "then CLI next --target TARGET")
    if panel.get("second") == "stopped":  # its session died (`copilot.release`)
        failed = panel_rules.remote_failed(agent_dir)
        entry = panel_rules.remote(target, agent_dir, {**panel_rules.second_spawn(
            str(panel.get("escalated") or panel.get("reason")), bool(panel.get("escalated"))), "mode": "full",
            "tree": tree}, write=record)
        if record:
            _set_panel(target, second="started")
            if failed:
                panel_rules.mark_fallback(target, agent_dir)
        return _spawn("aw-reviewer", "the second Reviewer's session stopped: review again",
                      **{key: value for key, value in entry.items() if key not in {"agent", "why"}})
    if panel.get("size") == 1 and not panel.get("checked"):
        reason = panel_rules.escalation(review, str(panel.get("mode") or "auto"))
        if not record:
            return _answer("spawn", "escalate: " + reason, agent="aw-reviewer", role="second") if reason else None
        if not reason:
            _set_panel(target, checked=True)
            return None
        unverified = [str(item.get("area") if isinstance(item, dict) else item)
                      for item in review.get("unverified_risk") or []]
        _set_panel(target, checked=True, second="started", escalated=reason)
        append_stage_log(agent_dir, "T6", "panel", "cli", f"second reviewer: {reason}")
        spawn = {key: value for key, value in panel_rules.remote(target, agent_dir, {
                     **panel_rules.second_spawn(reason, escalated=True, unverified=unverified or None),
                     "tree": tree, "mode": "full"}).items()
                 if key not in {"agent", "why", "tree", "mode"}}
        return _spawn("aw-reviewer", "the first review asks for a second reviewer: " + reason, mode="full",
                      **spawn, tree=tree)
    return None


def replay_not_the_change(agent_dir: Path, fingerprint: str | None) -> str | None:
    """Why a Device FAIL of this source stands on the device rather than the change, or None: the last
    `after` replay of this source ran no flow to a pass and every flow it failed, failed on a device
    error (Maestro's driver, adb), with no step or crash failure. Then one more device round, not a fix."""
    replayed = _read(agent_dir / "replay.json")
    if replayed.get("phase") != "after" or not fingerprint or replayed.get("fingerprint") != fingerprint:
        return None
    flows = [item for item in replayed.get("flows") or [] if isinstance(item, dict)]
    failed = [item for item in flows if item.get("status") == "failed"]
    if not failed or any(item.get("cause") != "device" for item in failed) \
            or any(item.get("status") == "passed" and not item.get("reused") for item in flows):
        return None
    return f"{len(failed)} flow(s) failed on device errors (Maestro or adb) and none passed in the last replay"


def flows_saved(agent_dir: Path) -> bool:
    folder = agent_dir / "media" / "flows"
    return folder.is_dir() and any(path.suffix in {".yaml", ".yml", ".sh"} and not path.name.startswith("_")
                                   for path in folder.iterdir())


def _replay_hint(agent_dir: Path) -> str | None:
    return ("CLI device replay --target TARGET --serial SERIAL (installs the new build and re-runs the saved flows)"
            if flows_saved(agent_dir) else None)


def _keep_review_if_formatting_only(target: Path, agent_dir: Path, state: dict[str, Any], record: bool = True) -> bool:
    """An approved review stays valid when everything since it is whitespace (the gate's formatter)."""
    from android_workflow.cli import append_stage_log, git_lines, run_lock, save_state, snapshot_tree, source_fingerprint

    review = (state.get("stages") or {}).get("T6") or {}
    old = review.get("reviewed_tree")
    if not old:
        return False
    try:
        new = snapshot_tree(target)
    except Exception:  # noqa: BLE001
        return False
    if not new:
        return False
    if new == old:
        changed = []
    else:
        changed = git_lines(target, "diff", "-w", "--ignore-blank-lines", "--name-only", old, new)
        if changed is None:
            return False
    if changed:
        return False
    if not record:
        return True
    with run_lock(target):
        from android_workflow.cli import load_state

        fresh = load_state(target)
        entry = (fresh.get("stages") or {}).get("T6") or {}
        entry.update({"fingerprint": source_fingerprint(target), "reviewed_tree": new, "kept": "formatting-only change"})
        fresh["stages"]["T6"] = entry
        save_state(target, fresh)
        append_stage_log(agent_dir, "T6", "kept", "cli", "approved review kept: only formatting changed since")
    state["stages"]["T6"] = entry
    return True


def _record(target: Path, agent_dir: Path, answer: dict[str, Any]) -> None:
    line = {"at": round(time.time(), 3),
            **{key: answer[key] for key in ("next", "agent", "mode", "why", "fix_of", "ids", "checks", "premise")
               if key in answer}}
    from android_workflow.alerts import on_decision

    on_decision(target, agent_dir, answer)
    try:
        with (agent_dir / DECISIONS_FILE).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")
    except OSError:
        pass
    stage = answer.get("stage")
    if answer.get("next") not in {"spawn", "checks", "fix"} or not stage:
        return
    from android_workflow.cli import load_state, log_stage, resolve_stage

    stage_id = resolve_stage(stage)[0]
    current = ((load_state(target).get("stages") or {}).get(stage_id) or {}).get("status")
    if current in {"started", "running"}:
        return
    if answer.get("slices") or answer.get("routes"):
        return  # each slice logs its own start with --slice
    log_stage(target, stage, "started", str(answer.get("note") or answer.get("why") or ""), "cli")
    answer["logged"] = f"{stage} started"

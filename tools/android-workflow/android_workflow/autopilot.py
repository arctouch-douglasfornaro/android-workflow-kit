"""Autopilot: one command that keeps the developer's Android work moving on this machine.

`CLI autopilot start --target APP` (the `/android-autopilot` skill) starts a supervisor in the background and
returns. The supervisor is plain Python (no model in the loop); every `poll_seconds` it:

1. **Watches** every open PR of the developer that has no live watch (`pr_inbox`): one tab per PR running
   `/android-workflow <ID> --watch --pr N`. Watches take no slot.
2. **Reviews** the PRs that request the developer's review (`review_inbox`), at most `max_reviews` still
   reviewing at once; the review itself is the ordinary `/android-review N` with its own posting rules.
3. **Builds tickets**: while fewer than `max_in_progress` tickets are in progress (`work_inbox.in_progress`:
   a live session and no PR yet), it asks `/next-work --json --auto` (headless, in the same agent) which
   tickets can start beside the running ones and launches `/android-workflow <ID> "<title>" --worktree` for
   each, one tab per ticket. A ticket stops counting the moment its PR opens.

**One host for everything.** The agent that runs `start` (Claude Code or Codex, `review_inbox.detected_host`,
or `--agent`, or `autopilot.agent`) is recorded in `_cache/autopilot.json`; every tab and every headless
`next-work` the supervisor starts runs that agent, and each tab exports ANDROID_WORKFLOW_HOST so the sessions
it starts later (a watch handed to a new tab) stay on it. One supervisor per app: starting a second one,
from the same or the other agent, answers with the one already running.

**Brakes.** `pause` stops new launches (running tabs go on), `resume` lifts it, `stop` ends the supervisor
(never a tab). `max_new_per_day` caps new tickets; three launches in a row that fail (the tab did not open,
or the session ended within minutes with no run) pause ticket launches with the reason in `status`.
Questions and approvals still wait in each tab exactly as when the developer starts it by hand.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from android_workflow.paths import cache_dir

STATE_FILE = "autopilot.json"
LOG_FILE = "autopilot.log"
NEXT_WORK_FILE = "next-work.json"
NEXT_WORK_OUT = "next-work.out"
NEXT_WORK_CONTEXT = "next-work-context.json"
DEFAULTS: dict[str, Any] = {
    "agent": "auto",              # auto (the agent that runs `start`) | claude | codex
    "max_in_progress": 3,         # tickets being built at once (a ticket with an open PR does not count)
    "max_reviews": 2,             # review sessions still reviewing at once
    "watch_all_prs": True,        # every open PR of yours keeps a watch tab
    "poll_seconds": 120,          # seconds between passes
    "next_work_minutes": 15,      # a next-work answer is reused this long while slots stay free
    "next_work_model": "sonnet",  # Claude Code: the headless next-work's model (`inherit`: the CLI's default)
    "next_work_timeout_minutes": 15,
    "next_work_allowed_tools": [],  # Claude Code: tools the headless next-work may use besides the defaults
    "next_work_mcp": {},          # MCP servers handed to the headless next-work (`.mcp.json` shape, `${VAR}`)
    "max_new_per_day": 8,         # new tickets launched per day (0: no limit)
    "max_launches_per_ticket": 3,  # a ticket whose session ended with no PR starts again up to this total (1: never)
    "keep_awake": True,           # macOS: `caffeinate -i` while the supervisor runs
    "follow": "tabs",             # tabs: every PR is watched in its own agent session; the supervisor only opens
                                  # sessions. supervisor: it follows open PRs itself, a tab only for work (follow.py)
}
WATCH_RELAUNCH_SECONDS = 1800  # a watch tab that died is opened again at most every 30 min
EARLY_EXIT_SECONDS = 600       # a ticket session gone this soon with no run counts as a failed launch
FAILURES_TO_PAUSE = 3
SKILLS = ("android-workflow", "android-review", "next-work")
CLAUDE_TOOLS = ["Read", "Grep", "Glob", "Bash(gh *)", "Bash(git *)", "Bash(python3 ~/.ai/bin/android-workflow *)"]
# Only plain commands match the allowed patterns above, so the headless session is told to send them plain.
HEADLESS_NOTE = ("You run unattended: no one reads or answers you, and nothing may be written or posted. Run each "
                 "shell command alone, with no cd, export, pipes, ;, && or redirections: the working folder is "
                 "already the app's checkout and gh is on PATH. A tool you are denied is a missing source: name it "
                 "in sources.missing and go on. Your last message is the JSON object only.")


# --- files ------------------------------------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def main_of(target: Path) -> Path:
    from android_workflow.review_inbox import script_home

    return script_home(target.resolve())


def state_path(main: Path) -> Path:
    return cache_dir(main) / STATE_FILE


def log_path(main: Path) -> Path:
    return cache_dir(main) / LOG_FILE


def update_state(main: Path, **values: Any) -> dict[str, Any]:
    state = _read(state_path(main))
    state.update(values)
    _write(state_path(main), state)
    return state


def log(main: Path, message: str) -> None:
    path = log_path(main)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}\n")


def settings(main: Path) -> dict[str, Any]:
    """`autopilot` of the app's `.ai/android-workflow.json` over DEFAULTS, numbers clamped."""
    from android_workflow.cli import durable_overrides

    try:
        raw = durable_overrides(main).get("autopilot") or {}
    except (OSError, ValueError):
        raw = {}
    config = {**DEFAULTS, **{key: value for key, value in raw.items() if key in DEFAULTS}}
    for key, low in (("max_in_progress", 0), ("max_reviews", 0), ("poll_seconds", 30), ("next_work_minutes", 5),
                     ("next_work_timeout_minutes", 2), ("max_new_per_day", 0),
                     ("max_launches_per_ticket", 1)):
        try:
            config[key] = max(low, int(config[key]))
        except (TypeError, ValueError):
            config[key] = DEFAULTS[key]
    if not isinstance(config["next_work_allowed_tools"], list):
        config["next_work_allowed_tools"] = []
    if not isinstance(config["next_work_mcp"], dict):
        config["next_work_mcp"] = {}
    return config


# --- the supervisor process ----------------------------------------------------------------------


def _command_of(pid: int) -> str:
    return subprocess.run(["ps", "-p", str(pid), "-o", "command="], text=True, capture_output=True,
                          check=False).stdout.strip()


def supervisor_pid(main: Path) -> int | None:
    """The PID of this app's running supervisor, or None (a reused PID running something else is not it)."""
    pid = _read(state_path(main)).get("pid")
    if not isinstance(pid, int) or pid <= 1:
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        pass
    command = _command_of(pid)
    return pid if "autopilot" in command and " run" in command and str(main) in command else None


def resolve_host(main: Path, explicit: str | None) -> str:
    from android_workflow.review_inbox import AGENTS, detected_host, forced_host

    configured = str(settings(main).get("agent") or "auto").lower()
    for value in (explicit, None if configured == "auto" else configured, forced_host(), detected_host()):
        if value:
            value = value.lower()
            if value not in AGENTS:
                raise ValueError(f"autopilot runs Claude Code or Codex, not {value!r}")
            return value
    raise ValueError("cannot tell which agent runs this (Claude Code or Codex): pass --agent claude|codex")


def skills_home(agent: str) -> Path:
    if agent == "codex":
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "skills"
    return Path.home() / ".claude" / "skills"


def preflight(main: Path, agent: str) -> dict[str, Any]:
    """What `start` checks before it launches anything: problems stop it, notes are only shown."""
    from android_workflow.review_inbox import command_template, inbox_config

    problems: list[str] = []
    notes: list[str] = []
    if not (main / "settings.gradle").is_file() and not (main / "settings.gradle.kts").is_file():
        problems.append(f"{main} is not an Android app checkout (no settings.gradle)")
    if not shutil.which(agent):
        problems.append(f"`{agent}` is not on PATH")
    for skill in SKILLS:
        if not (skills_home(agent) / skill / "SKILL.md").is_file():
            problems.append(f"{agent} cannot see the {skill} skill: run ~/.ai/link.sh")
    if not shutil.which("gh"):
        problems.append("`gh` is not on PATH (GitHub is how PRs and reviews are found)")
    try:
        config = inbox_config(main, agent)
        notes.append(f"tabs open with: {config.get('command') or config.get('terminal')}; "
                     f"agent command: {command_template(config)}")
    except ValueError as error:
        problems.append(str(error))
    profile = main / ".ai" / "project-profile.md"
    if not profile.is_file():
        notes.append("no .ai/project-profile.md yet: the first ticket runs the Setup stage first")
    return {"problems": problems, "notes": notes}


def _keep_awake(pid: int) -> None:
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-w", str(pid)], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def cli_script() -> Path:
    return Path(__file__).resolve().parents[3] / "bin" / "android-workflow"


def start(target: Path, agent: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    from android_workflow.review_inbox import child_env

    main = main_of(target)
    running = supervisor_pid(main)
    if running:
        state = _read(state_path(main))
        same = not agent or agent == state.get("agent")
        return {"status": "running", "pid": running, "agent": state.get("agent"),
                "next": ("nothing: the autopilot already runs" if same else
                         f"the autopilot of this app already runs with {state.get('agent')}: "
                         f"`CLI autopilot stop --target {main}` first, then start it again from {agent}")}
    host = resolve_host(main, agent)
    checked = preflight(main, host)
    if checked["problems"]:
        return {"status": "blocked", "agent": host, **checked,
                "next": "fix each problem, then start the autopilot again"}
    config = settings(main)
    command = [sys.executable, str(cli_script()), "autopilot", "run", "--target", str(main), "--agent", host]
    if dry_run:
        return {"status": "dry_run", "agent": host, "command": command, "settings": config, **checked}
    log_path(main).parent.mkdir(parents=True, exist_ok=True)
    with log_path(main).open("a", encoding="utf-8") as out:
        process = subprocess.Popen(command, cwd=str(main), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                   env=child_env(host), start_new_session=True)
    previous = _read(state_path(main))
    update_state(main, pid=process.pid, agent=host, started_at=time.time(), paused=previous.get("paused"),
                 stop=False, target=str(main))
    if config["keep_awake"]:
        _keep_awake(process.pid)
    log(main, f"started pid {process.pid} with {host}")
    return {"status": "started", "pid": process.pid, "agent": host, "settings": {
        key: config[key] for key in ("max_in_progress", "max_reviews", "watch_all_prs", "poll_seconds")},
        **checked, "log": str(log_path(main)),
        "next": f"tell the developer it runs with {host}; `CLI autopilot status --target {main}` shows what it does"}


def stop(target: Path) -> dict[str, Any]:
    main = main_of(target)
    pid = supervisor_pid(main)
    update_state(main, stop=True, stopped_at=time.time())
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        log(main, f"stop asked (pid {pid})")
    return {"status": "stopped" if pid else "not_running", "next": "nothing: the tabs already open keep going"}


def pause(target: Path, on: bool) -> dict[str, Any]:
    main = main_of(target)
    update_state(main, paused={"at": time.time(), "why": "the developer paused it"} if on else None)
    log(main, "paused" if on else "resumed")
    return {"status": "paused" if on else "resumed", "running": bool(supervisor_pid(main))}


# --- next-work, headless ---------------------------------------------------------------------------


def local_context(main: Path, runs: dict[str, dict[str, Any]], open_prs: list[dict[str, Any]] | None,
                  again: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Step 1 of next-work, gathered here: the headless session may run no shell command it was not allowed,
    and these facts (what is already in progress) are what keeps it from suggesting a ticket twice."""
    def git(*args: str) -> list[str]:
        done = subprocess.run(["git", "-C", str(main), *args], text=True, capture_output=True, check=False, timeout=60)
        return [line for line in done.stdout.splitlines() if line.strip()]

    email = (git("config", "user.email") or [""])[0]
    return {
        "runs": {key: {"status": run.get("status"), "pr": run.get("pr")} for key, run in sorted(runs.items())},
        "branches": git("for-each-ref", "--sort=-committerdate", "--count=30", "--format=%(refname:short)", "refs/heads"),
        "retry": again or {},  # launched before, session gone, no PR: candidates even with a run or a branch
        "open_prs": open_prs,  # None: not read this pass (GitHub unreachable)
        "recent_commits": git("log", "--since=14 days ago", f"--author={email}", "--format=%s", "--all", "-n", "60")
        if email else [],
    }


def next_work_prompt(agent: str, main: Path, slots: int, running: list[str], context: Path | None = None) -> str:
    words = (f"/next-work --target {main} --max {max(slots, 1)} --auto --json "
             f"--running {','.join(running) if running else 'none'}" + (f" --context {context}" if context else ""))
    return words if agent == "claude" else f"Use the next-work skill: {words}"


MCP_ENV = "ANDROID_WORKFLOW_NEXT_WORK_MCP"
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:\|(origin))?\}")


def next_work_servers(config: dict[str, Any], env: Any) -> tuple[dict[str, Any], list[str]]:
    """The MCP servers the headless next-work gets, and why any was left out.

    A host hands its MCP servers (a task board, a tracker) only to the tabs it opens; the headless run
    the supervisor starts sees only what the agent itself registered. `autopilot.next_work_mcp` (or the
    `ANDROID_WORKFLOW_NEXT_WORK_MCP` JSON a launcher sets) names them in the `.mcp.json` shape. In `url`,
    `${VAR}` is the variable and `${VAR|origin}` its scheme://host:port, filled in here; every other
    `${VAR}` (a token in a header) is left for the agent to expand, so no secret lands in the command
    line. A server whose variable is unset is left out, with the reason."""
    raw: Any = env.get(MCP_ENV) or config.get("next_work_mcp") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}, [f"{MCP_ENV} is not JSON"]
    servers = (raw.get("mcpServers") if isinstance(raw, dict) and "mcpServers" in raw else raw) or {}
    chosen: dict[str, Any] = {}
    skipped: list[str] = []
    for name, server in (servers.items() if isinstance(servers, dict) else []):
        if not isinstance(server, dict):
            continue
        text = json.dumps(server)
        missing = sorted({match.group(1) for match in _VAR.finditer(text) if not env.get(match.group(1))})
        if missing:
            skipped.append(f"{name}: {', '.join(missing)} unset")
            continue

        def fill(match: re.Match[str]) -> str:
            value = str(env.get(match.group(1)))
            if match.group(2) == "origin":
                found = re.match(r"(https?://[^/]+)", value)
                return found.group(1) if found else value
            return value

        server = dict(server)
        if isinstance(server.get("url"), str):
            server["url"] = _VAR.sub(fill, server["url"])
        chosen[str(name)] = server
    return chosen, skipped


def _codex_mcp(servers: dict[str, Any]) -> list[str]:
    """`-c mcp_servers.<name>.…` overrides for `codex exec`: a command server as is; an HTTP one by its URL,
    with a `Bearer ${VAR}` header as `bearer_token_env_var` (Codex reads the token from the environment)."""
    args: list[str] = []
    for name, server in servers.items():
        prefix = f"mcp_servers.{name}"
        if server.get("command"):
            args += ["-c", f"{prefix}.command={json.dumps(server['command'])}"]
            if server.get("args"):
                args += ["-c", f"{prefix}.args={json.dumps(server['args'])}"]
        elif server.get("url"):
            args += ["-c", f"{prefix}.url={json.dumps(server['url'])}"]
            auth = str((server.get("headers") or {}).get("Authorization") or "")
            token = re.fullmatch(r"Bearer \$\{([A-Za-z_][A-Za-z0-9_]*)\}", auth.strip())
            if token:
                args += ["-c", f"{prefix}.bearer_token_env_var={json.dumps(token.group(1))}"]
    return args


def next_work_command(agent: str, main: Path, prompt: str, config: dict[str, Any], env: Any = None) -> list[str]:
    """Read-only headless run of the next-work skill in `agent`; its last message is the JSON answer."""
    servers, _ = next_work_servers(config, os.environ if env is None else env)
    if agent == "claude":
        tools = CLAUDE_TOOLS + [str(tool) for tool in config.get("next_work_allowed_tools") or []]
        chosen = str(config.get("next_work_model") or "inherit").strip()
        model = [] if chosen.lower() == "inherit" else ["--model", chosen]
        mcp = ["--mcp-config", json.dumps({"mcpServers": servers})] if servers else []
        return ["claude", "-p", prompt, *model, "--output-format", "json", "--permission-mode", "dontAsk",
                "--append-system-prompt", HEADLESS_NOTE, *mcp,
                "--allowedTools", *tools, "--disallowedTools", "Edit", "Write", "NotebookEdit"]
    out = cache_dir(main) / NEXT_WORK_OUT
    return ["codex", "exec", "-C", str(main), "--skip-git-repo-check", *_codex_mcp(servers), "-o", str(out),
            f"{prompt}\n\n{HEADLESS_NOTE}"]


def parse_answer(text: str) -> dict[str, Any] | None:
    """The JSON object in an agent's last message (bare, fenced, or after a line of text)."""
    text = (text or "").strip()
    try:
        outer = json.loads(text)
        if isinstance(outer, dict) and isinstance(outer.get("result"), str):  # claude -p --output-format json
            text = outer["result"].strip()
        elif isinstance(outer, dict) and "tickets" in outer:
            return outer
    except ValueError:
        pass
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidates = [fenced.group(1)] if fenced else []
    if "{" in text:
        candidates.append(text[text.index("{"): text.rindex("}") + 1])
    for chunk in candidates:
        try:
            value = json.loads(chunk)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("tickets"), list):
            return value
    return None


class NextWork:
    """One headless next-work at a time, started in the background and read on a later pass."""

    def __init__(self, main: Path, agent: str) -> None:
        self.main, self.agent = main, agent
        self.process: subprocess.Popen[str] | None = None
        self.started = 0.0
        self.stdout = cache_dir(main) / "next-work.stdout"

    @property
    def cache(self) -> Path:
        return cache_dir(self.main) / NEXT_WORK_FILE

    def answer(self) -> dict[str, Any]:
        return _read(self.cache)

    def busy(self) -> bool:
        return self.process is not None

    def start(self, slots: int, running: list[str], config: dict[str, Any],
              context: dict[str, Any] | None = None) -> None:
        from android_workflow.review_inbox import child_env

        path = None
        if context is not None:
            path = cache_dir(self.main) / NEXT_WORK_CONTEXT
            _write(path, context)
        prompt = next_work_prompt(self.agent, self.main, slots, running, path)
        command = next_work_command(self.agent, self.main, prompt, config)
        _, skipped = next_work_servers(config, os.environ)
        if skipped:
            log(self.main, "next-work MCP left out: " + "; ".join(skipped))
        (cache_dir(self.main) / NEXT_WORK_OUT).unlink(missing_ok=True)
        self.stdout.parent.mkdir(parents=True, exist_ok=True)
        with self.stdout.open("w", encoding="utf-8") as out:
            self.process = subprocess.Popen(command, cwd=str(self.main), stdin=subprocess.DEVNULL, stdout=out,
                                            stderr=subprocess.STDOUT, env=child_env(self.agent), text=True,
                                            start_new_session=True)
        self.started = time.time()
        log(self.main, f"next-work started ({self.agent}, slots {slots}, running {running or 'none'})")

    def poll(self, config: dict[str, Any]) -> str | None:
        """None while it runs; else what happened (`ok`, `failed: …`), with the answer cached on `ok`."""
        if not self.process:
            return None
        if self.process.poll() is None:
            if time.time() - self.started > config["next_work_timeout_minutes"] * 60:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=30)
                self.process = None
                return self._fail("timed out")
            return None
        code = self.process.returncode
        self.process = None
        out = cache_dir(self.main) / NEXT_WORK_OUT
        text = out.read_text(encoding="utf-8") if out.is_file() else ""
        if not text.strip():
            text = self.stdout.read_text(encoding="utf-8", errors="replace") if self.stdout.is_file() else ""
        answer = parse_answer(text)
        if not answer:
            return self._fail(f"exit {code}, no JSON answer: {text.strip()[-300:]}")
        answer.update({"at": time.time(), "agent": self.agent})
        _write(self.cache, answer)
        keys = [str(item.get("key")) for item in answer.get("tickets") or [] if isinstance(item, dict)]
        log(self.main, f"next-work answered: {', '.join(keys) or 'nothing to start'}")
        return "ok"

    def _fail(self, why: str) -> str:
        previous = self.answer()
        _write(self.cache, {**previous, "error": why, "error_at": time.time()})
        log(self.main, f"next-work failed: {why}")
        return f"failed: {why}"


def eligible(main: Path, answer: dict[str, Any], runs: dict[str, dict[str, Any]], again: Any = (),
             held: dict[str, str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Tickets of the answer the autopilot may start now (assigned to the developer, batch `now`, launchable)
    and one line per ticket it leaves for the developer. `again`, `held`: what `work_inbox.interrupted` said."""
    from android_workflow import work_inbox

    chosen, left = [], []
    for item in answer.get("tickets") or []:
        if not isinstance(item, dict):
            continue
        key = work_inbox.valid_key(item.get("key"))
        if not key:
            left.append(f"{item.get('key')!r}: not a ticket key")
            continue
        if item.get("assigned") is not True:
            left.append(f"{key}: not assigned to you, start it by hand")
            continue
        if str(item.get("batch") or "now") != "now":
            continue
        why = work_inbox.refusal(main, key, runs, again)
        if why:
            why = (held or {}).get(key) or why
            left.append(f"{key}: {why}")
            continue
        chosen.append({"key": key, "title": work_inbox.clean_title(item.get("title")), "why": item.get("why")})
    return chosen, left


# --- one pass ----------------------------------------------------------------------------------------


def launched_today(main: Path) -> int:
    from android_workflow import work_inbox

    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    tickets = _read(work_inbox.state_path(main)).get("tickets") or {}
    return sum(1 for entry in tickets.values() if (entry.get("launched_at") or 0) >= midnight)


def early_exits(main: Path, runs: dict[str, dict[str, Any]], now: float) -> list[tuple[str, float]]:
    """(ticket, launch time) of the tickets launched in the last EARLY_EXIT_SECONDS whose session is already gone with no run."""
    from android_workflow import work_inbox

    gone = []
    for key, entry in (_read(work_inbox.state_path(main)).get("tickets") or {}).items():
        launched = entry.get("launched_at") or 0
        if now - launched < EARLY_EXIT_SECONDS and key not in runs and not work_inbox.session_alive(main, key):
            gone.append((key, launched))
    return gone


class Supervisor:
    def __init__(self, main: Path, agent: str) -> None:
        self.main, self.agent = main, agent
        self.next_work = NextWork(main, agent)
        self.failures = 0
        self.counted_exits: set[tuple[str, float]] = set()
        self.github: dict[str, Any] = {}
        self.new_pause: dict[str, Any] | None = None
        self.my_prs: list[dict[str, Any]] | None = None

    def env(self) -> tuple[dict[str, str], str]:
        from android_workflow.watch import _remote, github_env

        if "env" not in self.github:
            self.github["repo"] = _remote(self.main)[1]
            self.github["env"] = github_env(self.main)
        return self.github["env"], self.github["repo"]

    # watches ---------------------------------------------------------------------------------------
    def follow(self, config: dict[str, Any], runs: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """`follow: supervisor`: read every followed PR once (ours and the ones we reviewed) and open a tab
        only for work an agent must do (follow.py)."""
        from android_workflow import follow, pr_inbox, work_inbox

        own: list[dict[str, Any]] = []
        if config["watch_all_prs"]:
            env, repo = self.env()
            mine = pr_inbox.search(env, repo)
            self.my_prs = [{"number": n, "title": pr.get("title"), "branch": pr.get("headRefName")}
                           for n, pr in sorted(mine.items())]
            rules = pr_inbox.config(self.main)
            for number, pr in sorted(mine.items()):
                if pr_inbox.skip_reason(pr, rules):
                    continue
                checkout = pr_inbox.checkout_for(self.main, pr["headRefName"])
                own.append({"number": number, "checkout": str(checkout) if checkout else None})
        building = {int(run["pr"]) for key, run in runs.items()
                    if str(run.get("pr") or "").isdigit() and work_inbox.session_alive(self.main, key)}
        report = follow.pass_once(self.main, self.agent, own, building)
        for kind, items in report.items():
            for number, item in items.items():
                if item.get("action") not in {"wait", "session", "handed_over"}:
                    log(self.main, f"follow {kind} PR #{number}: " + json.dumps(item, ensure_ascii=False)[:300])
        return report

    def watches(self, state: dict[str, Any], runs: dict[str, dict[str, Any]]) -> dict[str, Any]:
        from android_workflow import pr_inbox, work_inbox

        env, repo = self.env()
        mine = pr_inbox.search(env, repo)
        self.my_prs = [{"number": n, "title": pr.get("title"), "branch": pr.get("headRefName")} for n, pr in sorted(mine.items())]
        found = pr_inbox.scan(self.main, mine, pr_inbox.config(self.main), first=True)
        building = {run.get("pr") for key, run in runs.items() if run.get("pr") and work_inbox.session_alive(self.main, key)}
        recent = state.setdefault("watch_launches", {})
        launched, waiting = [], []
        for item in found["launch"]:
            number = int(item["pr"])
            if number in building:
                continue  # the ticket's own session watches the PR it opened
            if time.time() - float(recent.get(str(number)) or 0) < WATCH_RELAUNCH_SECONDS:
                waiting.append(number)
                continue
            try:
                result = pr_inbox.launch(self.main, number, agent=self.agent)
            except ValueError as error:
                result = {"status": "failed", "error": str(error)[:300]}
            recent[str(number)] = time.time()
            launched.append({"pr": number, "status": result.get("status"), "error": result.get("error")})
            log(self.main, f"watch PR #{number}: {result.get('status')} {result.get('error') or ''}".rstrip())
        return {"launched": launched, "watched": [r["pr"] for r in found["running"]], "retry_later": waiting,
                "skipped": [{"pr": s["pr"], "why": s["why"]} for s in found["skipped"]]}

    # reviews ---------------------------------------------------------------------------------------
    def reviews(self, config: dict[str, Any]) -> dict[str, Any]:
        from android_workflow import review_inbox

        env, repo = self.env()
        inbox = review_inbox.inbox_config(self.main, self.agent)
        inbox["max_parallel"] = config["max_reviews"]
        found = review_inbox.scan(self.main, review_inbox.search(env, repo, inbox), inbox)
        launched = []
        for item in found["launch"]:
            result = review_inbox.launch(self.main, str(item["pr"]), agent=self.agent)
            launched.append({"pr": item["pr"], "status": result.get("status"), "error": result.get("error")})
            log(self.main, f"review PR #{item['pr']}: {result.get('status')} {result.get('error') or ''}".rstrip())
        for item in found["skipped"]:
            log(self.main, f"review PR #{item['pr']} not started: {item['why']}")
        return {"launched": launched, "running": found["running"], "queued": [q["pr"] for q in found["queued"]],
                "skipped": [{"pr": s["pr"], "why": s["why"]} for s in found["skipped"]]}

    # tickets ---------------------------------------------------------------------------------------
    def interrupted(self, config: dict[str, Any], runs: dict[str, dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        """`work_inbox.interrupted`, or nothing to start again while GitHub cannot say which tickets have a PR."""
        from android_workflow import work_inbox

        if not _read(work_inbox.state_path(self.main)).get("tickets"):
            return {}, {}
        try:
            return work_inbox.interrupted(self.main, work_inbox.own_prs(self.env()[0], self.main), runs,
                                          config["max_launches_per_ticket"])
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            log(self.main, f"interrupted tickets not checked: {str(error)[:300]}")
            return {}, {}

    def tickets(self, state: dict[str, Any], config: dict[str, Any], runs: dict[str, dict[str, Any]]) -> dict[str, Any]:
        from android_workflow import work_inbox

        now = time.time()
        for key, launched in early_exits(self.main, runs, now):
            if (key, launched) not in self.counted_exits:
                self.counted_exits.add((key, launched))
                self.failures += 1
                log(self.main, f"{key}: the session ended within minutes without starting a run")
        if self.failures >= FAILURES_TO_PAUSE and not state.get("tickets_paused"):
            state["tickets_paused"] = {"at": now, "why": f"{self.failures} ticket launches in a row failed: "
                                                         "read the log, then `CLI autopilot resume`"}
            self.new_pause = state["tickets_paused"]
            log(self.main, "ticket launches paused: " + state["tickets_paused"]["why"])
        building = work_inbox.in_progress(self.main, runs)
        free = config["max_in_progress"] - len(building)
        report: dict[str, Any] = {"in_progress": building, "free": max(free, 0), "launched": [], "left": []}
        finished = self.next_work.poll(config)
        if finished:
            report["next_work"] = finished
        if state.get("tickets_paused"):
            report["paused"] = state["tickets_paused"]["why"]
            return report
        cap = config["max_new_per_day"]
        if cap and launched_today(self.main) >= cap:
            report["paused"] = f"max_new_per_day ({cap}) reached: new tickets start again tomorrow"
            return report
        if free <= 0 or self.next_work.busy():
            return report
        answer = self.next_work.answer()
        stale = (not answer.get("at") or answer.get("consumed")
                 or now - float(answer["at"]) > config["next_work_minutes"] * 60)
        if stale:
            if now - float(answer.get("error_at") or 0) > 300:  # a failed next-work is retried after 5 min
                again, _ = self.interrupted(config, runs)
                if again:
                    log(self.main, f"ended with no PR, may start again: {', '.join(again)}")
                self.next_work.start(free, [b["ticket"] for b in building], config,
                                     local_context(self.main, runs, self.my_prs, again))
            return report
        if not any(isinstance(item, dict) for item in answer.get("tickets") or []):
            return report
        again, held = self.interrupted(config, runs)  # read again: a PR or a session may have appeared since
        chosen, left = eligible(self.main, answer, runs, again, held)
        report["left"] = left
        if left != (answer.get("left") or []):
            for line in left:
                log(self.main, f"not started: {line}")
            answer = {**answer, "left": left}
            _write(self.next_work.cache, answer)
        for item in chosen[:free]:
            result = work_inbox.launch(self.main, item["key"], item["title"], agent=self.agent, runs=runs,
                                       again=again)
            report["launched"].append({"ticket": item["key"], "status": result.get("status"),
                                       "error": result.get("error") or result.get("why")})
            log(self.main, f"ticket {item['key']}: {result.get('status')} {result.get('error') or result.get('why') or ''}".rstrip())
            if result.get("status") == "failed":
                self.failures += 1
            elif result.get("status") == "launched":
                self.failures = 0
        if report["launched"]:
            _write(self.next_work.cache, {**answer, "consumed": True})  # the next answer must know these run
        return report

    # the loop ----------------------------------------------------------------------------------------
    def once(self) -> dict[str, Any]:
        from android_workflow import work_inbox

        config = settings(self.main)
        state = _read(state_path(self.main))
        if not state.get("tickets_paused") and self.failures >= FAILURES_TO_PAUSE:
            self.failures = 0  # the developer lifted the brake (`resume`)
        self.new_pause = None
        result: dict[str, Any] = {"at": time.time()}
        if state.get("paused"):
            result["paused"] = True
            self.next_work.poll(config)
        else:
            runs = work_inbox.ticket_runs(self.main)
            following = str(config.get("follow") or "tabs").lower() == "supervisor"
            watch_step = (lambda: self.follow(config, runs)) if following else (
                lambda: self.watches(state, runs) if config["watch_all_prs"] else {})
            for name, step in (("watches", watch_step),
                               ("reviews", lambda: self.reviews(config)),
                               ("tickets", lambda: self.tickets(state, config, runs))):
                try:
                    result[name] = step()
                except Exception as error:  # noqa: BLE001 - one source down never stops the others
                    result[name] = {"error": f"{type(error).__name__}: {str(error)[:300]}"}
                    log(self.main, f"{name} failed: {result[name]['error']}")
                    if name != "tickets":
                        self.github.clear()  # GitHub env re-resolved next pass (network, gh account)
        fresh = _read(state_path(self.main))  # `pause`/`resume`/`stop` may have written during the pass
        fresh.update({"last_pass": result, "watch_launches": state.get("watch_launches", {})})
        if self.new_pause:
            fresh["tickets_paused"] = self.new_pause
        _write(state_path(self.main), fresh)
        return result


def run(target: Path, agent: str) -> dict[str, Any]:
    """The supervisor loop (what `start` runs in the background). Ends on `stop` or SIGTERM."""
    main = main_of(target)
    stopping = {"now": False}

    def on_term(*_: Any) -> None:
        stopping["now"] = True

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    # `follow`: this supervisor follows open PRs itself (follow.py); an older one does not, so sessions keep
    # their own watch until it is restarted.
    update_state(main, pid=os.getpid(), agent=agent, stop=False, running_since=time.time(), capabilities=["follow"])
    supervisor = Supervisor(main, agent)
    log(main, f"supervisor running (pid {os.getpid()}, {agent})")
    while not stopping["now"] and not _read(state_path(main)).get("stop"):
        supervisor.once()
        deadline = time.time() + settings(main)["poll_seconds"]
        while time.time() < deadline and not stopping["now"]:
            if _read(state_path(main)).get("stop"):
                break
            time.sleep(1)
    if supervisor.next_work.process and supervisor.next_work.process.poll() is None:
        os.killpg(supervisor.next_work.process.pid, signal.SIGTERM)
    update_state(main, pid=None, ended_at=time.time())
    log(main, "supervisor ended")
    return {"status": "ended"}


# --- status ---------------------------------------------------------------------------------------


def status(target: Path) -> dict[str, Any]:
    """What the autopilot does now, read from the files (no GitHub call)."""
    from android_workflow import alerts, review_inbox, work_inbox
    from android_workflow.paths import workflow_root

    main = main_of(target)
    state = _read(state_path(main))
    config = settings(main)
    runs = work_inbox.ticket_runs(main)
    building = work_inbox.in_progress(main, runs)
    waiting = []
    for item in building:
        if not item.get("checkout"):
            continue
        folder = workflow_root(Path(item["checkout"])) / item["ticket"]
        asks = alerts.needs_you(folder, _read(folder / "run-state.json"))
        if asks:
            waiting.append({"ticket": item["ticket"], "why": asks["why"]})
    reviews = []
    for number, entry in sorted((_read(cache_dir(main) / review_inbox.STATE_FILE).get("prs") or {}).items()):
        if review_inbox.session_alive(main, int(number)):
            reviews.append({"pr": int(number), "title": entry.get("title"),
                            "watching": review_inbox.session_watching(main, int(number))})
    from android_workflow import pr_inbox

    watches = []
    for number, entry in sorted((_read(cache_dir(main) / pr_inbox.STATE_FILE).get("prs") or {}).items()):
        if entry.get("present") and entry.get("checkout") and review_inbox.session_alive(
                Path(entry["checkout"]), int(number), "WATCH"):
            watches.append(int(number))
    answer = _read(cache_dir(main) / NEXT_WORK_FILE)
    last = state.get("last_pass") or {}
    # `follow: supervisor` follows open PRs without a tab: what the last pass decided for each one.
    followed = last.get("watches") if isinstance(last.get("watches"), dict) else {}
    following = [{"pr": int(number), "side": side, **{key: item[key] for key in ("action", "launch", "why", "tell")
                                                       if item.get(key)}}
                 for side in ("own", "reviews") for number, item in sorted((followed.get(side) or {}).items())
                 if str(number).isdigit() and isinstance(item, dict)]
    pid = supervisor_pid(main)
    return {
        "running": bool(pid), "pid": pid, "agent": state.get("agent"),
        "paused": bool(state.get("paused")), "tickets_paused": (state.get("tickets_paused") or {}).get("why"),
        "limits": {key: config[key] for key in ("max_in_progress", "max_reviews", "max_new_per_day")},
        "in_progress": building, "waiting_for_you": waiting,
        "reviewing": [r for r in reviews if not r["watching"]], "watch_tabs": watches, "following": following,
        "next_work": {"tickets": [i.get("key") for i in answer.get("tickets") or [] if isinstance(i, dict)],
                      "not_started": answer.get("left") or [],
                      "at": answer.get("at"), "error": answer.get("error"), "sources": answer.get("sources")},
        "launched_today": launched_today(main),
        "last_pass_at": last.get("at"),
        "errors": {name: (last.get(name) or {}).get("error") for name in ("watches", "reviews", "tickets")
                   if isinstance(last.get(name), dict) and last[name].get("error")},
        "log": str(log_path(main)),
    }


def resume(target: Path) -> dict[str, Any]:
    main = main_of(target)
    update_state(main, paused=None, tickets_paused=None)
    log(main, "resumed (pause and ticket brake lifted)")
    return {"status": "resumed", "running": bool(supervisor_pid(main))}

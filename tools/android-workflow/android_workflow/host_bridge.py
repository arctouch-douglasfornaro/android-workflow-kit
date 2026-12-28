"""Host commands for an agent that Codex runs in its sandbox.

`codex exec` with `workspace-write` can write the worktree and the temp folder, nothing else. The build
queue and the device leases, `~/.gradle`, Maestro and the repository's Git objects are outside, so
`perf stability`, `delta`, `device replay` and every Gradle run failed there. Opening those folders to the
agent would open the sandbox: Gradle on the host runs scripts that live in them.

The process that starts the agent serves it instead. A command in `HOST_COMMANDS` leaves a request in a
folder of the worktree, the server runs that same CLI command outside the sandbox and returns its output.
The list holds builds, device checks and reads of the run; nothing in it approves, commits, pushes or
posts. The command is checked again on the host (`check`) after the real parser read it: its target is
this worktree, and a path it names stays in the worktree or the temp folder.

The agent owns the folder's content, so the server never follows a link in it: files are opened through
the folder's own descriptor with `O_NOFOLLOW`.
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

ENV = "AW_HOST_BRIDGE"  # the sandboxed side: the request folder
SERVED = "AW_HOST_BRIDGE_SERVED"  # the host side: `{"target": …, "review": …}` this command must match
ALIVE = "alive"
POLL_SECONDS = 0.2
BEAT_SECONDS = 2.0
STALE_SECONDS = 20.0
CLOSE_SECONDS = 10.0  # how long `close` waits for the serving thread
MAX_REQUEST_BYTES = 64_000
MAX_RUNNING = 4

HOST_COMMANDS: dict[str, frozenset[str] | None] = {
    "delta": None,
    "gradle": None,
    "emulator": None,
    "base": frozenset({"status", "refresh"}),
    "device": frozenset({"replay", "scaffold", "build", "install", "launch", "login", "probe", "scenario"}),
    "evidence": frozenset({"capture", "ingest", "compare", "list", "frames"}),
    "perf": frozenset({"stability", "report"}),
    "render": frozenset({"probe", "run", "verdict"}),
    "retro": frozenset({"digest", "gripe"}),
}
# The developer's own answers and folders: never an agent's to give.
NEVER = ("new_avd", "store", "kit", "app")

NOTE = (
    "This session runs in a sandbox that cannot write ~/.gradle. When your role runs Gradle, use "
    "`python3 ~/.ai/bin/android-workflow gradle --target TARGET -- :module:task [--tests 'Pattern']` instead of "
    "`./gradlew`: it runs on the host. The other workflow commands reach the host by themselves; a long one "
    "prints only when it ends.")


def action_of(args: argparse.Namespace) -> str | None:
    for name in ("action", "base_action", "retro_action"):
        if getattr(args, name, None):
            return str(getattr(args, name))
    return None


def allowed(args: argparse.Namespace) -> bool:
    if args.command not in HOST_COMMANDS:
        return False
    actions = HOST_COMMANDS[args.command]
    return actions is None or action_of(args) in actions


# --- the sandboxed side ---------------------------------------------------------------------------


def _fresh(folder: Path) -> bool:
    try:
        return time.time() - (folder / ALIVE).stat().st_mtime < STALE_SECONDS
    except OSError:
        return False


def forward(args: argparse.Namespace, argv: list[str]) -> int | None:
    """Run `argv` on the host and print what it printed: its exit code, or None when it runs here (no
    bridge, a command that is not on the list, or a server that is gone)."""
    configured = os.environ.get(ENV)
    if not configured or os.environ.get(SERVED) or not allowed(args):
        return None
    folder = Path(configured)
    if not _fresh(folder):
        return None
    name = uuid.uuid4().hex
    argv = list(argv)
    temporary = folder / f"{name}.tmp"
    temporary.write_text(json.dumps({"argv": argv, "cwd": os.getcwd()}), encoding="utf-8")
    temporary.rename(folder / f"{name}.request")
    answer = folder / f"{name}.answer"
    try:
        while not answer.is_file():
            if not _fresh(folder):
                print("error: the workflow driver that runs host commands stopped; run the command again",
                      file=sys.stderr)
                return 2
            time.sleep(POLL_SECONDS)
    except KeyboardInterrupt:
        (folder / f"{name}.cancel").touch()
        raise
    value = json.loads(answer.read_text(encoding="utf-8"))
    answer.unlink(missing_ok=True)
    sys.stdout.write(value.get("stdout") or "")
    sys.stderr.write(value.get("stderr") or "")
    return int(value.get("code") or 0)


# --- the host side --------------------------------------------------------------------------------


def check(args: argparse.Namespace) -> None:
    """Refuse a request that is not what the bridge serves. Runs in the host command, after its parser."""
    raw = os.environ.get(SERVED)
    if not raw:
        return
    served = json.loads(raw)
    target = Path(served["target"]).resolve()
    if not allowed(args):
        raise ValueError(f"`{args.command} {action_of(args) or ''}`".replace(" `", "`") + " is not a host command")
    if getattr(args, "target", None) is None or args.target.resolve() != target:
        raise ValueError(f"a host command takes this run's own target ({target})")
    for name in NEVER:
        if getattr(args, name, None):
            raise ValueError(f"--{name.replace('_', '-')} is the developer's to give, never an agent's")
    if args.command == "gradle" and served.get("review"):
        raise ValueError("a review runs no Gradle task of its own")
    roots = [target, *{Path(item).resolve() for item in ("/tmp", tempfile.gettempdir())}]
    for name, value in vars(args).items():
        if name == "target" or not isinstance(value, Path):
            continue
        real = value.expanduser().resolve()
        if not any(real == root or root in real.parents for root in roots):
            raise ValueError(f"--{name}: {value} is outside the worktree")


class Bridge:
    """Serves one agent process: a thread that runs its host commands until the agent ends."""

    def __init__(self, target: Path, cli: list[str] | None = None) -> None:
        self.target = Path(target).resolve()
        root = self.target / ".ai" / "workflow" / "_bridge"
        root.mkdir(parents=True, exist_ok=True)
        if root.resolve() != root:
            raise OSError(f"{root} is a link")
        self.folder = Path(tempfile.mkdtemp(prefix="b-", dir=root))
        self.fd = os.open(self.folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.cli = cli or [sys.executable, str(Path(__file__).resolve().parents[3] / "bin" / "android-workflow")]
        self.served = json.dumps({"target": str(self.target), "review": _is_review(self.target)})
        self.stop = threading.Event()
        self.running: dict[str, subprocess.Popen[str]] = {}
        self.workers: list[threading.Thread] = []
        self.server: threading.Thread | None = None
        self.closing = threading.Lock()
        self.closed = False
        self.beat()
        atexit.register(self.close)  # a process that ends right after its agent leaves nothing behind

    # files, always through the folder's descriptor

    def _write(self, name: str, text: str) -> None:
        temporary = f"{name}.{uuid.uuid4().hex}"
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.rename(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def _take(self, name: str) -> dict[str, Any]:
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(handle, "rb") as stream:
            raw = stream.read(MAX_REQUEST_BYTES + 1)
        os.unlink(name, dir_fd=self.fd)
        value = json.loads(raw) if len(raw) <= MAX_REQUEST_BYTES else None
        argv = value.get("argv") if isinstance(value, dict) else None
        if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
            raise ValueError("not a request")
        return value

    def beat(self) -> None:
        self._write(ALIVE, "")

    def serve(self, agent: Any) -> threading.Thread:
        thread = threading.Thread(target=self._loop, args=(agent,), name="aw-host-bridge", daemon=True)
        thread.start()
        self.server = thread
        return thread

    def _loop(self, agent: Any) -> None:
        beaten = 0.0
        try:
            while not self.stop.is_set() and agent.poll() is None:
                if time.monotonic() - beaten >= BEAT_SECONDS:
                    self.beat()
                    beaten = time.monotonic()
                self.look()
                self.stop.wait(POLL_SECONDS)
        except OSError:
            pass  # the folder is gone (the worktree was removed): nobody is left to serve
        finally:
            self.close()

    def look(self) -> None:
        self.workers = [worker for worker in self.workers if worker.is_alive()]
        for name in sorted(os.listdir(self.fd)):
            stem, _, kind = name.rpartition(".")
            if kind == "cancel":
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=self.fd)
                self._kill(self.running.get(stem))
            elif kind == "request" and re.fullmatch(r"[0-9a-f]{32}", stem) and len(self.workers) < MAX_RUNNING:
                try:
                    request = self._take(name)
                except (OSError, ValueError):
                    with contextlib.suppress(OSError):
                        os.unlink(name, dir_fd=self.fd)
                    self._write(f"{stem}.answer", json.dumps({"code": 2, "stderr": "error: not a valid host request\n"}))
                    continue
                worker = threading.Thread(target=self._run, args=(stem, request), daemon=True)
                self.workers.append(worker)
                worker.start()

    def _run(self, stem: str, request: dict[str, Any]) -> None:
        env = {key: value for key, value in os.environ.items() if key != ENV}
        env[SERVED] = self.served
        cwd = Path(str(request.get("cwd") or self.target)).resolve()
        if cwd != self.target and self.target not in cwd.parents:
            cwd = self.target
        try:
            process = subprocess.Popen([*self.cli, *request["argv"]], cwd=cwd, env=env, text=True,
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
            self.running[stem] = process
            if self.stop.is_set():
                self._kill(process)
            stdout, stderr = process.communicate()
            value = {"code": process.returncode, "stdout": stdout, "stderr": stderr}
        except (OSError, ValueError) as error:
            value = {"code": 2, "stderr": f"error: {error}\n"}
        self.running.pop(stem, None)
        with contextlib.suppress(OSError):
            self._write(f"{stem}.answer", json.dumps(value))

    @staticmethod
    def _kill(process: Any) -> None:
        if process is not None and process.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGTERM)

    def close(self) -> None:
        """The agent ended: what it left running ends too, and the folder goes."""
        self.stop.set()
        # A heartbeat written while the folder is being deleted keeps it on disk, so the serving thread ends first.
        # It may be the one closing, and one stuck in a slow disk never holds the driver's exit.
        if self.server is not None and self.server is not threading.current_thread():
            self.server.join(timeout=CLOSE_SECONDS)
        with self.closing:
            if self.closed:
                return
            self.closed = True
            for process in list(self.running.values()):
                self._kill(process)
            for worker in self.workers:
                worker.join(timeout=10)
            with contextlib.suppress(OSError):
                os.close(self.fd)
            if not self.folder.is_symlink():
                shutil.rmtree(self.folder, ignore_errors=True)
        atexit.unregister(self.close)


def _is_review(target: Path) -> bool:
    from android_workflow.paths import run_dir

    try:
        return json.loads((run_dir(target) / "run-state.json").read_text(encoding="utf-8")).get("mode") == "review"
    except (OSError, ValueError):
        return False


def sandboxed(argv: list[str]) -> bool:
    return argv[:2] == ["codex", "exec"] and any("workspace-write" in item for item in argv)


# --- `CLI gradle` ---------------------------------------------------------------------------------

TASK = re.compile(r":?[A-Za-z][\w-]*(?::[\w-]+)*")
FLAGS = frozenset({"-q", "--quiet", "--info", "--stacktrace", "--rerun", "--rerun-tasks", "--continue", "--offline", "--all"})
VALUES = frozenset({"--tests", "--task"})
OUTWARD = re.compile(r"publish|upload|deploy|distribut|release(?:Bundle|Apk)|install|connected|^wrapper$", re.I)
TAIL_LINES = 80


def gradle_words(words: list[str]) -> list[str]:
    """The tasks and options an agent may give: a task by name, a test filter, output flags. No init
    script, project folder or property, and no task that publishes, installs or runs on a device."""
    tasks = 0
    left = iter(words)
    for word in left:
        name, equals, value = word.partition("=")
        if word in FLAGS:
            continue
        if name in VALUES:
            value = value if equals else next(left, "")
            if not value or value.startswith("-"):
                raise ValueError(f"{name} needs a value")
            continue
        if not TASK.fullmatch(word):
            raise ValueError(f"`{word}` is not a Gradle task or an option `CLI gradle` takes")
        if OUTWARD.search(word.rsplit(":", 1)[-1]):
            raise ValueError(f"`{word}` publishes, installs or needs a device: it is not a local check")
        tasks += 1
    if not tasks:
        raise ValueError("name at least one Gradle task after `--`")
    return list(words)


def gradle(target: Path, words: list[str], timeout: float = 1800) -> tuple[dict[str, Any], int]:
    """Local Gradle tasks of the change, in the machine's build queue and this checkout's build lock."""
    from android_workflow import gradle_cache
    from android_workflow.cli import read_json, worktree_build_lock
    from android_workflow.locks import PRIORITY_GATE, build_slot
    from android_workflow.paths import cache_dir

    words = gradle_words(words)
    if not (target / "gradlew").is_file():
        raise ValueError(f"no ./gradlew in {target}")
    path = cache_dir(target) / "project-config.json"
    config = read_json(path) if path.is_file() else {}
    log = cache_dir(target) / "gradle" / f"{int(time.time() * 1000)}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    code, text = 1, ""
    with worktree_build_lock(target), build_slot("gradle (agent)", config, priority=PRIORITY_GATE, owner=target):
        for _ in range(2):
            parts, env = gradle_cache.wrap(["./gradlew", "--console=plain", *words], target)
            try:
                done = subprocess.run(parts, cwd=target, env=env, text=True, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=timeout, check=False)
                code, text = done.returncode, done.stdout
            except subprocess.TimeoutExpired:
                code, text = 124, f"timed out after {timeout:g} s"
            if not code or not gradle_cache.note_ksp_fault(target, text):
                break
    log.write_text(text, encoding="utf-8")
    return {"status": "failed" if code else "passed", "exit_code": code, "log": str(log),
            "seconds": round(time.monotonic() - started, 1), "output": text.splitlines()[-TAIL_LINES:]}, 1 if code else 0

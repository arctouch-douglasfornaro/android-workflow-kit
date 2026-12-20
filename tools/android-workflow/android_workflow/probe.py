"""`CLI device probe`: what the app left in the system, read by code on the device, no screen involved.

A screenshot cannot prove that a reminder alarm is scheduled, that a notification carries the right text,
that a background job is queued or that a row reached the app's database. These checks read it from the
device with adb and answer pass or fail, so the Device stage proves notifications, WorkManager and Room
changes at no token cost, and a fix round replays them.

A check is `kind[:argument]`:

- `notification:<text>`  a notification of the app that shows `<text>` (`dumpsys notification --noredact`)
- `alarm[:<text>]`       an alarm the app scheduled, whose record shows `<text>` when given (`dumpsys alarm`)
- `job[:<text>]`         a job the app scheduled (WorkManager included), whose record shows `<text>`
                         when given (`dumpsys jobscheduler`)
- `db:<file>:<sql>`      the query returns a row in the app's `databases/<file>` (a debug build: `run-as`)

`--run-jobs` forces the app's scheduled jobs to run now (`cmd jobscheduler run -f`) before the checks, so
work that would wait for a constraint or a period runs while the Device stage looks. `--wait` polls until
every check passes or the seconds run out (a notification or a sync takes a moment).
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

KINDS = ("notification", "alarm", "job", "db")
POLL_SECONDS = 2.0
DETAIL_CHARS = 240
ROWS_KEPT = 3
JOB_ID = re.compile(r"JOB #?\S*?/(-?\d+):")

Shell = Callable[..., subprocess.CompletedProcess]


def parse(text: str) -> dict[str, str]:
    """`kind[:argument]` → {kind, arg} (`db` → {kind, file, sql})."""
    kind, _, rest = text.strip().partition(":")
    kind = kind.strip().lower()
    if kind not in KINDS:
        raise ValueError(f"probe check {text!r}: the kind is one of {', '.join(KINDS)} (kind:argument)")
    if kind == "notification" and not rest.strip():
        raise ValueError("probe check notification needs the text it must show: notification:<text>")
    if kind == "db":
        name, _, sql = rest.partition(":")
        if not name.strip() or not sql.strip():
            raise ValueError("probe check db needs the database file and a query: db:<file>:<select …>")
        if not re.match(r"(?is)^\s*(select|with)\b", sql):
            raise ValueError("probe check db runs a read: its query starts with SELECT or WITH")
        if "/" in name or name.startswith("."):
            raise ValueError("probe check db names a file in the app's databases folder, not a path")
        return {"kind": kind, "file": name.strip(), "sql": sql.strip(), "check": text.strip()}
    return {"kind": kind, "arg": rest.strip(), "check": text.strip()}


def _records(dump: str, start: re.Pattern[str]) -> list[str]:
    """A dumpsys output cut into records, each starting at a line `start` matches."""
    records: list[str] = []
    for line in dump.splitlines():
        if start.search(line) or not records:
            records.append(line)
        else:
            records[-1] += "\n" + line
    return records


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= DETAIL_CHARS else text[:DETAIL_CHARS - 1] + "…"


def notification(dump: str, app: str, text: str) -> tuple[bool, str]:
    for record in _records(dump, re.compile(r"^\s*NotificationRecord\(")):
        if f"pkg={app} " in record and text in record:
            return True, _short(next((line for line in record.splitlines() if text in line), record))
    return False, f"no notification of {app} shows {text!r}"


def alarm(dump: str, app: str, text: str) -> tuple[bool, str]:
    owner = re.compile(r"Alarm\{[^}]*\s" + re.escape(app) + r"\}")
    for record in _records(dump, re.compile(r"^\s*(RTC|ELAPSED)\S* #\d+:")):
        if owner.search(record.splitlines()[0]) and (not text or text in record):
            return True, _short(record.splitlines()[0])
    return False, f"no alarm of {app}" + (f" shows {text!r}" if text else "")


def jobs(dump: str, app: str) -> list[tuple[str, str]]:
    """(job id, record) for each job the app scheduled."""
    found = []
    for record in _records(dump, re.compile(r"^\s*JOB #")):
        head = record.splitlines()[0]
        match = JOB_ID.search(head)
        if match and f" {app}/" in head:
            found.append((match.group(1), record))
    return found


def job(dump: str, app: str, text: str) -> tuple[bool, str]:
    for _, record in jobs(dump, app):
        if not text or text in record:
            return True, _short(record.splitlines()[0])
    return False, f"no job of {app}" + (f" shows {text!r}" if text else "")


def query(folder: Path, name: str, sql: str) -> tuple[bool, str]:
    try:
        with sqlite3.connect(f"file:{folder / name}?mode=ro", uri=True) as db:
            rows = db.execute(sql).fetchmany(ROWS_KEPT)
    except sqlite3.Error as error:
        return False, f"the query failed: {error}"
    if not rows:
        return False, "the query returned no row"
    return True, _short("; ".join(json.dumps(list(row), default=str) for row in rows))


class Device:
    """adb on one serial, for one app."""

    def __init__(self, adb: str, serial: str, app: str, run: Shell = subprocess.run) -> None:
        self.adb, self.serial, self.app, self.run = adb, serial, app, run

    def shell(self, *args: str, timeout: float = 30) -> str:
        done = self.run([self.adb, "-s", self.serial, "shell", *args], text=True, capture_output=True,
                        timeout=timeout, check=False)
        return done.stdout or ""

    def pull_database(self, name: str, folder: Path) -> bool:
        """The database and its WAL and SHM, copied with `run-as` (a debuggable build)."""
        got = False
        for suffix in ("", "-wal", "-shm"):
            done = self.run([self.adb, "-s", self.serial, "exec-out", "run-as", self.app, "cat",
                             f"databases/{name}{suffix}"], capture_output=True, timeout=60, check=False)
            data = done.stdout or b""
            if done.returncode == 0 and data and not data.startswith(b"run-as:"):
                (folder / f"{name}{suffix}").write_bytes(data)
                got = got or suffix == ""
        return got

    def run_jobs(self) -> list[str]:
        ran = []
        for job_id, _ in jobs(self.shell("dumpsys", "jobscheduler"), self.app):
            self.shell("cmd", "jobscheduler", "run", "-f", self.app, job_id)
            ran.append(job_id)
        return ran


def check_once(device: Device, checks: list[dict[str, str]]) -> list[dict[str, Any]]:
    dumps: dict[str, str] = {}

    def dump(name: str, *args: str) -> str:
        if name not in dumps:
            dumps[name] = device.shell("dumpsys", *args)
        return dumps[name]

    results = []
    for item in checks:
        kind = item["kind"]
        if kind == "notification":
            passed, detail = notification(dump("notification", "notification", "--noredact"), device.app, item["arg"])
        elif kind == "alarm":
            passed, detail = alarm(dump("alarm", "alarm"), device.app, item["arg"])
        elif kind == "job":
            passed, detail = job(dump("jobscheduler", "jobscheduler"), device.app, item["arg"])
        else:
            with tempfile.TemporaryDirectory(prefix="aw-probe-") as temp:
                if device.pull_database(item["file"], Path(temp)):
                    passed, detail = query(Path(temp), item["file"], item["sql"])
                else:
                    passed, detail = False, (f"could not read databases/{item['file']} with run-as "
                                             "(no such database, or a build that is not debuggable)")
        results.append({"check": item["check"], "kind": kind, "passed": passed, "detail": detail})
    return results


def probe(device: Device, texts: list[str], wait: float = 0, run_jobs: bool = False,
          sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    checks = [parse(text) for text in texts]
    if not checks and not run_jobs:
        raise ValueError("device probe needs --check (notification:…, alarm, job, db:…) or --run-jobs")
    result: dict[str, Any] = {"serial": device.serial, "app": device.app}
    if run_jobs:
        result["jobs_run"] = device.run_jobs()
    deadline = clock() + max(wait, 0)
    while True:
        found = check_once(device, checks)
        if all(item["passed"] for item in found) or clock() >= deadline:
            break
        sleep(POLL_SECONDS)
    result["checks"] = found
    result["status"] = "passed" if all(item["passed"] for item in found) else "failed"
    return result


def save(folder: Path, result: dict[str, Any]) -> Path:
    """Appended to `probes.json` of the phase's media folder: the evidence the Device report cites."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "probes.json"
    try:
        kept = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except ValueError:
        kept = []
    kept = kept if isinstance(kept, list) else []
    kept.append({"at": int(time.time()), **result})
    path.write_text(json.dumps(kept, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path

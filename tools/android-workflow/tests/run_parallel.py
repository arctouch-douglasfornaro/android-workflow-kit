"""Run the CLI's unit tests in parallel and time every test.

    cd ~/.ai/tools/android-workflow && python3 tests/run_parallel.py            # the whole suite
    python3 tests/run_parallel.py -j 4 -p "test_perf*.py"                       # some files, 4 workers
    python3 tests/run_parallel.py --durations 30                                # the 30 slowest tests too

The tests are split into units (a test class, or a slice of a long one) balanced by the durations of the
last run (`~/.cache/android-workflow/test-durations.json`), slowest first. Each unit runs in its own
`python3` with its own state, office and temp folders, so units never share a lock, a build slot or a
cache. Exit code 1 when any test fails or errors, or a file cannot be imported.
`python3 -m unittest discover -s tests` still runs the same tests one after the other.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # tools/android-workflow
TESTS = ROOT / "tests"


class _Timed(unittest.TextTestResult):
    """Records each test's wall time and outcome."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.times: list[tuple[str, float]] = []
        self._started = 0.0

    def startTest(self, test) -> None:  # noqa: N802 - unittest API
        self._started = time.monotonic()
        super().startTest(test)

    def stopTest(self, test) -> None:  # noqa: N802 - unittest API
        self.times.append((test.id(), time.monotonic() - self._started))
        super().stopTest(test)


def _load(names: list[str]) -> unittest.TestSuite:
    sys.path[:0] = [str(TESTS), str(ROOT)]  # as `-m unittest discover -s tests`, run from ROOT
    os.chdir(ROOT)
    return unittest.TestLoader().loadTestsFromNames(names)


def _ids(suite: unittest.TestSuite) -> list[str]:
    found: list[str] = []
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            found += _ids(item)
        else:
            found.append(item.id())
    return found


def _list(pattern: str, out: str) -> int:
    """Inside a child process: every test id the files matching `pattern` hold."""
    sys.path[:0] = [str(TESTS), str(ROOT)]
    os.chdir(ROOT)
    suite = unittest.TestLoader().discover(str(TESTS), pattern=pattern)
    Path(out).write_text(json.dumps(_ids(suite)), encoding="utf-8")
    return 0


def _worker(names_file: str, out: str) -> int:
    """Inside a child process: run one unit's tests and write the result as JSON."""
    names = json.loads(Path(names_file).read_text(encoding="utf-8"))
    started = time.monotonic()
    suite = _load(names)
    runner = unittest.TextTestRunner(stream=open(os.devnull, "w"), resultclass=_Timed, verbosity=0)
    result = runner.run(suite)
    failures = [{"test": test.id(), "kind": kind, "trace": trace[-4000:]}
                for kind, items in (("FAIL", result.failures), ("ERROR", result.errors)) for test, trace in items]
    Path(out).write_text(json.dumps({
        "unit": names[0].rsplit(".", 1)[0], "ran": result.testsRun, "skipped": len(result.skipped),
        "failures": failures, "seconds": round(time.monotonic() - started, 2), "times": result.times,
    }), encoding="utf-8")
    return 0 if result.wasSuccessful() else 1


def _child(args: list[str], home: Path, timeout: int) -> str:
    env = {**os.environ,
           "ANDROID_WORKFLOW_STATE_HOME": str(home / "state"),
           "ANDROID_WORKFLOW_OFFICE_HOME": str(home / "office"),
           "TMPDIR": str(home / "tmp"),
           # as tests/test_workflow.py: no test reads the developer's transcripts or `pmset -g log`
           "CLAUDE_CONFIG_DIR": str(home / "claude"), "CODEX_HOME": str(home / "codex"), "AW_HOST_SLEEP": "0"}
    for folder in ("tmp", "claude", "codex"):
        (home / folder).mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), *args],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout, check=False)
        return (proc.stdout + proc.stderr)[-6000:]
    except subprocess.TimeoutExpired:
        return f"timed out after {timeout}s"


def _run_unit(index: int, names: list[str], scratch: Path, timeout: int) -> dict:
    """One unit in its own process, with its own state folders."""
    home = scratch / f"unit-{index}"
    home.mkdir()
    (home / "names.json").write_text(json.dumps(names), encoding="utf-8")
    out = home / "result.json"
    started = time.monotonic()
    log = _child(["--worker", str(home / "names.json"), "--out", str(out)], home, timeout)
    if out.is_file():
        result = json.loads(out.read_text(encoding="utf-8"))
    else:  # the unit did not import, or its process died
        result = {"unit": names[0].rsplit(".", 1)[0], "ran": 0, "skipped": 0, "times": [],
                  "failures": [{"test": names[0].rsplit(".", 1)[0], "kind": "ERROR", "trace": log}]}
    result["wall"] = round(time.monotonic() - started, 2)
    return result


DURATIONS = Path.home() / ".cache" / "android-workflow" / "test-durations.json"
DEFAULT_SECONDS = 1.5  # a test with no recorded duration


def _units(ids: list[str], durations: dict[str, float], jobs: int) -> list[list[str]]:
    """Test classes, a long one cut into slices, so no unit outweighs the suite's share per worker; heaviest
    first, so the long ones start at once and the short ones fill the gaps."""
    weight = lambda name: durations.get(name, DEFAULT_SECONDS)  # noqa: E731
    total = sum(weight(name) for name in ids) or 1.0
    cap = max(total / (jobs * 3), 5.0)
    classes: dict[str, list[str]] = {}
    for name in ids:
        classes.setdefault(name.rsplit(".", 1)[0], []).append(name)
    units: list[list[str]] = []
    for names in classes.values():
        current: list[str] = []
        load = 0.0
        for name in names:
            if current and load + weight(name) > cap:
                units.append(current)
                current, load = [], 0.0
            current.append(name)
            load += weight(name)
        units.append(current)
    return sorted(units, key=lambda unit: -sum(weight(name) for name in unit))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-p", "--pattern", default="test*.py", help="which test files (glob in tests/)")
    parser.add_argument("-j", "--jobs", type=int, default=max((os.cpu_count() or 2) - 1, 1))
    parser.add_argument("--durations", type=int, default=0, help="print the N slowest tests")
    parser.add_argument("--files", type=int, default=0, help="print the N slowest files")
    parser.add_argument("--timeout", type=int, default=1800, help="seconds per unit")
    parser.add_argument("--json", help="write every file's result here")
    parser.add_argument("--worker", help=argparse.SUPPRESS)
    parser.add_argument("--list", help=argparse.SUPPRESS)
    parser.add_argument("--out", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.list:
        return _list(args.list, args.out)
    if args.worker:
        return _worker(args.worker, args.out)

    scratch = Path(tempfile.mkdtemp(prefix="aw-tests-"))
    started = time.monotonic()
    listed = scratch / "ids.json"
    log = _child(["--list", args.pattern, "--out", str(listed)], scratch / "list", args.timeout)
    if not listed.is_file():
        print(f"could not list the tests:\n{log}")
        return 1
    ids = json.loads(listed.read_text(encoding="utf-8"))
    try:
        durations = json.loads(DURATIONS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        durations = {}
    units = _units(ids, durations, args.jobs)
    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = [pool.submit(_run_unit, index, names, scratch, args.timeout) for index, names in enumerate(units)]
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            if result["failures"]:
                print(f"{result['wall']:7.1f}s  {result['unit']}  ({len(result['failures'])} failed)", flush=True)
    wall = time.monotonic() - started
    failures = [item for result in results for item in result["failures"]]
    for item in failures:
        print(f"\n{item['kind']}: {item['test']}\n{item['trace']}")
    if args.files:
        per_file: dict[str, float] = {}
        for result in results:
            for name, seconds in result["times"]:
                per_file[name.split(".", 1)[0]] = per_file.get(name.split(".", 1)[0], 0.0) + seconds
        print(f"\nSlowest {args.files} files (sum of their tests):")
        for name, seconds in sorted(per_file.items(), key=lambda item: -item[1])[:args.files]:
            print(f"{seconds:7.1f}s  {name}")
    if args.durations:
        times = sorted((t for result in results for t in result["times"]), key=lambda t: -t[1])
        print(f"\nSlowest {args.durations} tests:")
        for test, seconds in times[:args.durations]:
            print(f"{seconds:7.2f}s  {test}")
    measured = {name: round(seconds, 3) for result in results for name, seconds in result["times"]}
    if measured:
        DURATIONS.parent.mkdir(parents=True, exist_ok=True)
        DURATIONS.write_text(json.dumps({**durations, **measured}, indent=0, sort_keys=True), encoding="utf-8")
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=1), encoding="utf-8")
    ran = sum(result["ran"] for result in results)
    skipped = sum(result["skipped"] for result in results)
    if ran + sum(len(r["failures"]) for r in results if not r["ran"]) < len(ids):
        failures.append({"test": "(runner)", "kind": "ERROR", "trace": f"listed {len(ids)} tests, ran {ran}"})
        print(f"\nERROR: listed {len(ids)} tests, ran {ran}")
    print(f"\nRan {ran} tests in {wall:.1f}s with {args.jobs} workers, {len(units)} units"
          + (f" (skipped={skipped})" if skipped else ""))
    print("FAILED" if failures else "OK")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

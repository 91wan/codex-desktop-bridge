#!/usr/bin/env python3
"""Run the checkout's unittest methods in balanced, isolated Python workers."""

import argparse
from collections import Counter
from contextlib import ExitStack
import io
import json
import math
import os
from pathlib import Path
import py_compile
import subprocess
import sys
import tempfile
from time import perf_counter
import unittest


SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
TESTS = ROOT / "tests"
BRIDGE = ROOT / "skills" / "codex-desktop-bridge" / "bridge.py"
PATH_SENSITIVE = {"test_release", "test_desktop_direct", "test_config_models", "test_mcp_app", "test_bridge"}


def test_cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from test_cases(item)
        else:
            yield item


def load_methods(names):
    sys.path.insert(0, str(TESTS))
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromNames(names) if names else loader.discover(str(TESTS))
    cases = list(test_cases(suite))
    if loader.errors or any(isinstance(case, unittest.loader._FailedTest) for case in cases):
        raise ValueError("Test loading failed:\n" + "\n".join(loader.errors))
    methods = {case.id(): case for case in cases}
    if not methods:
        raise ValueError("No test methods selected")
    if not names and len(methods) != len(cases):
        raise ValueError("Discovery returned duplicate method IDs")
    return methods


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args):
        super().__init__(*args)
        self.started = []
        self.passed = []
        self.timings = {}
        self._start = None

    def startTest(self, test):
        super().startTest(test)
        self.started.append(test.id())
        self._start = perf_counter()

    def stopTest(self, test):
        self.timings[test.id()] = perf_counter() - self._start
        super().stopTest(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id())


def child_main(mode, report, names):
    methods = load_methods(names)
    if mode == "_discover":
        report.write_text(json.dumps(list(methods)), encoding="utf-8")
        return 0
    if list(methods) != names:
        raise ValueError("Worker loading did not reproduce the assigned method list")
    result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=TimedResult, verbosity=0).run(
        unittest.TestSuite(methods.values())
    )
    report.write_text(json.dumps({
        "ran": result.testsRun,
        "started": result.started,
        "passed": result.passed,
        "timings": result.timings,
        "failures": [(test.id(), trace) for test, trace in result.failures],
        "errors": [(test.id(), trace) for test, trace in result.errors],
        "skipped": [(test.id(), reason) for test, reason in result.skipped],
        "unexpected_successes": [test.id() for test in result.unexpectedSuccesses],
        "expected_failures": [(test.id(), trace) for test, trace in result.expectedFailures],
    }), encoding="utf-8")
    return int(not result.wasSuccessful())


def environment(codexless, bytecode):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", GIT_OPTIONAL_LOCKS="0",
               CODEX_BRIDGE_TEST_PYC=str(bytecode))
    if codexless:
        env["PATH"] = "/usr/bin:/bin"
    if sys.platform == "darwin":
        # _CS_DARWIN_USER_TEMP_DIR from Darwin unistd.h is absent from Python's name table.
        default = os.confstr(65537)
        tmp = env.get("TMPDIR")
        if codexless or not tmp or (default and Path(tmp).resolve() == Path(default).resolve()):
            env["TMPDIR"] = "/private/tmp"
    if env.get("TMPDIR") and not os.path.isabs(env["TMPDIR"]):
        env["TMPDIR"] = os.path.abspath(env["TMPDIR"])
    return env


def command(mode, report, names):
    return [sys.executable, "-B", str(SCRIPT), mode, str(report), *names]


def discover(scratch, env, filters):
    report = scratch / "discovery.json"
    child = subprocess.run(command("_discover", report, filters), cwd=ROOT, env=env)
    if child.returncode:
        raise ValueError(f"Discovery exited {child.returncode}")
    methods = json.loads(report.read_text(encoding="utf-8"))
    if (not isinstance(methods, list) or not methods or any(not isinstance(method, str) for method in methods)
            or len(set(methods)) != len(methods)):
        raise ValueError("Invalid discovery report")
    return methods


OUTCOMES = ("failures", "errors", "skipped", "unexpected_successes", "expected_failures")


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate report key {key!r}")
        result[key] = value
    return result


def inspect_report(report, assigned):
    data = json.loads(report.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    if not isinstance(data, dict) or type(data.get("ran")) is not int or data["ran"] < 0:
        raise ValueError("Invalid test count")
    problems = []
    if data["ran"] != len(assigned):
        problems.append(f'ran {data["ran"]}, assigned {len(assigned)}')
    expected = Counter(assigned)
    for key in ("started", "passed"):
        ids = data[key]
        if not isinstance(ids, list) or any(not isinstance(test, str) for test in ids):
            raise ValueError(f"Invalid {key} ID list")
        if Counter(ids) != expected:
            problems.append(f"{key.capitalize()} method IDs differ from the assignment")
    timings = data["timings"]
    if not isinstance(timings, dict) or any(
        type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0
        for seconds in timings.values()
    ):
        raise ValueError("Invalid method timings")
    if set(timings) != set(assigned):
        problems.append("Timings do not account for every assigned method")
    for outcome in OUTCOMES:
        entries = data[outcome]
        if not isinstance(entries, list):
            raise ValueError(f"Invalid {outcome} list")
        if entries:
            problems.append(f"{outcome} ({len(entries)}):\n" + "\n".join(
                item if isinstance(item, str) else "\n".join(item) for item in entries
            ))
    return data, problems


def run_pass(scratch, env, label, options, targeted=False):
    start = perf_counter()
    scratch.mkdir()
    methods = discover(scratch, env, options.filters)
    if targeted:
        methods = [name for name in methods if name.split(".", 1)[0] in PATH_SENSITIVE]
        if not methods:
            raise ValueError("No selected tests match the normal PATH-sensitive modules")
    worker_count = min(options.workers, len(methods))
    shards = [methods[index::worker_count] for index in range(worker_count)]
    print(f"{label}: selected {len(methods)} tests, shards {', '.join(str(len(s)) for s in shards)}", flush=True)
    records = []
    problems = []
    timings = {}
    counts = dict.fromkeys(("ran", *OUTCOMES), 0)
    with ExitStack() as logs:
        try:
            for index, shard in enumerate(shards, 1):
                report = scratch / f"worker-{index}.json"
                log = logs.enter_context((scratch / f"worker-{index}.log").open("w+", encoding="utf-8", errors="replace"))
                process = subprocess.Popen(command("_worker", report, shard), cwd=ROOT, env=env,
                                           stdout=log, stderr=subprocess.STDOUT)
                records.append((process, report, log, shard))
            for index, (process, report, log, shard) in enumerate(records, 1):
                issues = []
                status = process.wait()
                if status:
                    issues.append(f"exited {status}")
                try:
                    data, report_issues = inspect_report(report, shard)
                    issues.extend(report_issues)
                    counts["ran"] += data["ran"]
                    for key in OUTCOMES:
                        counts[key] += len(data[key])
                    timings.update(data["timings"])
                except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError) as exc:
                    issues.append(f"invalid or missing report: {exc}")
                if issues:
                    problems.append(f"Worker {index}: " + "\n".join(issues))
                    log.seek(0)
                    sys.stderr.write(log.read())
        finally:
            for process, *_ in records:
                if process.poll() is None:
                    process.kill()
            for process, *_ in records:
                process.wait()
    if counts["ran"] != len(methods):
        problems.append(f'Ran {counts["ran"]} of {len(methods)} selected methods')
    elapsed = perf_counter() - start
    summary = ", ".join(f"{key}={value}" for key, value in counts.items())
    print(f"{label}: {'FAIL' if problems else 'OK'} ({summary}, workers={worker_count}, wall={elapsed:.3f}s)")
    slowest = sorted(timings.items(), key=lambda item: (-item[1], item[0]))[:options.slowest]
    if slowest:
        print(f"Slowest {len(slowest)} methods:")
        for name, seconds in slowest:
            print(f"  {seconds:8.3f}s  {name}")
    for problem in problems:
        print(problem, file=sys.stderr)
    return {"environment": label, "workers": worker_count, "selected": len(methods),
            **counts, "wall_seconds": elapsed, "timings": timings, "ok": not problems}


def write_timings(path, passes):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            json.dump({"passes": passes}, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.close()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def bounded_integer(value, minimum, maximum=None):
    number = int(value)
    if number < minimum or (maximum is not None and number > maximum):
        limits = f"{minimum} to {maximum}" if maximum is not None else f"at least {minimum}"
        raise argparse.ArgumentTypeError(f"expected an integer {limits}")
    return number


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--workers", type=lambda value: bounded_integer(value, 1, 6),
                        default=min(6, max(1, os.cpu_count() or 1)))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--codexless", action="store_true", help="Use only system tools on PATH")
    modes.add_argument("--dual-env", choices=("all", "targeted"),
                       help="Run Codex-less first, then normal PATH (bare flag means all)")
    parser.add_argument("--slowest", type=lambda value: bounded_integer(value, 0), default=15)
    parser.add_argument("--json-timings", type=Path, metavar="PATH")
    parser.add_argument("filters", nargs="*", metavar="TEST")
    # The optional value requires '=' so it cannot consume a positional test.
    end = argv.index("--") if "--" in argv else len(argv)
    normalized = ["--dual-env=all" if arg == "--dual-env" else arg for arg in argv[:end]]
    return parser.parse_intermixed_args([*normalized, *argv[end:]])


def main(argv):
    if argv and argv[0] in ("_discover", "_worker"):
        return child_main(argv[0], Path(argv[1]), argv[2:])
    options = parse_args(argv)
    base_env = environment(bool(options.codexless or options.dual_env), "")
    with tempfile.TemporaryDirectory(prefix="bridge-test-run-", dir=base_env.get("TMPDIR") or None) as temporary:
        scratch = Path(temporary)
        bytecode = scratch / "bridge.pyc"
        py_compile.compile(str(BRIDGE), cfile=str(bytecode), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        bytecode.chmod(0o400)
        passes = []
        if options.codexless or options.dual_env:
            passes.append(run_pass(scratch / "codexless", environment(True, bytecode), "Codex-less", options))
        if not options.codexless:
            passes.append(run_pass(scratch / "normal", environment(False, bytecode), "Normal PATH", options,
                                   targeted=options.dual_env == "targeted"))
        if options.json_timings is not None:
            write_timings(options.json_timings, passes)
        return int(not all(result["ok"] for result in passes))


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, py_compile.PyCompileError) as exc:
        print(f"{SCRIPT.name}: {exc}", file=sys.stderr)
        sys.exit(1)

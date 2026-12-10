"""Regression tests for the checkout test runner and its fixture adapter."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from _loader import BRIDGE, ROOT, bridge, invoke_bridge


RUNNER = runpy.run_path(str(ROOT / "scripts" / "run_tests.py"))


class RunnerTests(unittest.TestCase):
    def test_worker_exit_report_and_exact_ids_are_independent_gates(self):
        methods = ["fixture.Case.test_first", "fixture.Case.test_second"]
        valid = {
            "ran": 2,
            "started": methods,
            "passed": methods,
            "timings": dict.fromkeys(methods, 0.01),
            **dict.fromkeys(RUNNER["OUTCOMES"], []),
        }
        cases = (
            ("pass", json.dumps(valid), 0, True),
            ("nonzero", json.dumps(valid), 3, False),
            ("missing", None, 0, False),
            ("malformed", "{", 0, False),
            ("duplicate", json.dumps({**valid, "passed": methods[:1] * 2}), 0, False),
            ("skip", json.dumps({**valid, "skipped": [[methods[1], "fixture skip"]]}), 0, False),
        )
        child = (
            "from pathlib import Path; import sys; "
            "print('{\"ran\": 999}' * 10000); "
            "Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8') if sys.argv[2] else None; "
            "sys.exit(int(sys.argv[3]))"
        )
        run_pass = RUNNER["run_pass"]
        options = SimpleNamespace(workers=1, slowest=0, filters=[])
        with tempfile.TemporaryDirectory() as scratch:
            for name, content, status, expected in cases:
                with self.subTest(name=name):
                    def command(mode, path, assigned):
                        self.assertEqual((mode, assigned), ("_worker", methods))
                        return [sys.executable, "-B", "-c", child, str(path), content or "", str(status)]

                    with (mock.patch.dict(run_pass.__globals__, {"discover": lambda *_: methods, "command": command}),
                          redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                        result = run_pass(Path(scratch) / name, dict(os.environ), "Fixture", options)
                    self.assertEqual(result["ok"], expected, result)

    def test_subtest_failure_is_recorded_with_parent_method_timing(self):
        class Fixture(unittest.TestCase):
            def runTest(self):
                with self.subTest(value=1):
                    self.fail("fixture assertion")

        case = Fixture()
        result = unittest.TextTestRunner(stream=io.StringIO(), resultclass=RUNNER["TimedResult"]).run(case)
        self.assertFalse(result.wasSuccessful())
        self.assertEqual((result.testsRun, result.started, result.passed), (1, [case.id()], []))
        self.assertEqual(set(result.timings), {case.id()})
        (failed, traceback), = result.failures
        self.assertIn(case.id(), failed.id())
        self.assertIn("AssertionError: fixture assertion", traceback)

    def test_fixture_invocation_restores_process_state_after_success_and_parser_exit(self):
        cwd, environ, argv = Path.cwd(), dict(os.environ), sys.argv
        with tempfile.TemporaryDirectory() as scratch:
            base = Path(scratch).resolve()
            env = {"FIXTURE_FLAG": "isolated"}
            original_main = bridge.main

            def check_context(args):
                self.assertEqual(Path.cwd(), base)
                self.assertEqual(dict(os.environ), env)
                self.assertEqual(sys.argv, [str(BRIDGE), *args])
                return original_main(args)

            with mock.patch.object(bridge, "main", side_effect=check_context):
                self.assertEqual(invoke_bridge(["--help"], cwd=base, env=env, capture_exit=True)[0], 0)
                self.assertEqual(invoke_bridge(["--invalid"], cwd=base, env=env, capture_exit=True)[0], 2)
                with self.assertRaises(SystemExit) as raised:
                    invoke_bridge(["--invalid"], cwd=base, env=env)
                self.assertEqual(raised.exception.code, 2)
        self.assertEqual(Path.cwd(), cwd)
        self.assertEqual(dict(os.environ), environ)
        self.assertIs(sys.argv, argv)

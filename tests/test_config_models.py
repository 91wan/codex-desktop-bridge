"""Isolated Bridge defaults, TOML synchronization, and catalog contracts."""

import contextlib
import errno
import io
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _loader import PACKAGE_DIR, bridge


FIXTURE_SERVER = r'''
import json
import os
import subprocess
import sys
import time
from pathlib import Path

witness = Path(sys.argv[1])
behavior = os.environ["DEMO_CATALOG_SCENARIO"]
cwd = Path.cwd()
def record(obj):
    with witness.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(obj) + "\n")

record({"argv": sys.argv[2:], "cwd": str(cwd), "entries": list(map(str, cwd.iterdir())),
        "home": os.environ["CODEX_HOME"], "pid": os.getpid(), "group": os.getpgrp()})
if behavior == "unsupported":
    sys.exit(2)
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    params = request["params"]
    record(request)
    if method == "initialize":
        response = {"codexHome": os.environ["CODEX_HOME"], "userAgent": "demo-cli/1.2.3 (fixture)"}
    elif method == "initialized":
        continue
    elif method == "model/list":
        cursor = params.get("cursor")
        if behavior == "list-timeout":
            time.sleep(30)
        if behavior == "orphan":
            helper = subprocess.Popen(
                [sys.executable, "-B", "-c", "import time; time.sleep(30)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            record({"helper": helper.pid, "helper_group": os.getpgid(helper.pid)})
            os._exit(0)
        if behavior == "cycle":
            response = {"data": [], "nextCursor": "repeated"}
        elif behavior == "many-pages":
            response = {"data": [], "nextCursor": str(int(cursor or "0") + 1)}
        elif behavior == "bad-cursor":
            response = {"data": [], "nextCursor": 12}
        elif cursor is None:
            response = {"data": [
                {"id": "old-id", "model": "demo-model", "displayName": "Demo Model",
                 "description": "Visible model", "isDefault": True, "defaultReasoningEffort": "low",
                 "supportedReasoningEfforts": [
                     {"reasoningEffort": "low", "description": "Low"},
                     {"reasoningEffort": "demo-effort", "description": "Future option"},
                     None, {"reasoningEffort": 4},
                 ]},
                {"id": "hidden-model", "hidden": True}, None, {"model": 14},
            ], "nextCursor": "page-two"}
        else:
            response = {"data": [{"id": "other-model", "defaultReasoningEffort": "medium",
                                  "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}], "nextCursor": None}
    elif method == "config/read":
        if behavior == "config-timeout":
            time.sleep(30)
        if behavior == "config-error":
            print(json.dumps({"id": request["id"], "error": {"code": -32601, "message": "Fixture"}}), flush=True)
            continue
        if behavior == "config-malformed":
            response = {"config": {"model": "demo-model", "model_reasoning_effort": 1}}
        else:
            model, effort = {
                "missing-default": ("missing-model", "demo-effort"),
                "hidden-default": ("hidden-model", "demo-effort"),
                "unsupported-effort": ("other-model", "demo-effort"),
            }.get(behavior, ("demo-model", "demo-effort"))
            response = {"config": {"model": model, "model_reasoning_effort": effort}}
    else:
        raise AssertionError(method)
    print(json.dumps({"id": request["id"], "result": response}), flush=True)
'''


EMPTY_ROLES = {role: {"model": None, "thinking": None} for role in ("planner", "coder", "reviewer")}
NEW_DEFAULTS = {"role_models": EMPTY_ROLES, "watch_timeout_sec": 14400, "notify_interval_sec": None,
                "max_reviewers_per_round": None, "ui_locale": "auto"}
NEW_UNSET = dict.fromkeys(NEW_DEFAULTS) | {"role_models": EMPTY_ROLES}
NEW_SOURCES = dict.fromkeys(NEW_DEFAULTS, "default")


class ConfigModelsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.root = self.base / "runtime"
        self.home = self.base / "codex"
        self.home.mkdir()
        self.user_home = self.base / "home"
        self.user_home.mkdir()
        self.cli = self.base / "demo-cli"
        self.log = self.base / "observations.jsonl"
        self.config = self.root / "config.json"
        self.codex_config = self.home / "config.toml"
        self.env = dict(os.environ, CODEX_HOME=str(self.home), HOME=str(self.user_home), CODEX_BIN=str(self.cli))

    def server(self, behavior="normal"):
        self.env["DEMO_CATALOG_SCENARIO"] = behavior
        if self.cli.exists():
            return
        worker = self.base / "worker.py"
        worker.write_text(FIXTURE_SERVER, encoding="utf-8")
        command = shlex.join([sys.executable, "-B", str(worker), str(self.log)])
        self.cli.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        self.cli.chmod(0o700)

    def invoke(self, *args, root=None, home=None, expected=0, as_json=True):
        out, err = io.StringIO(), io.StringIO()
        options = ["--bridges-dir", str(root or self.root), "--codex-home", str(home or self.home)]
        with (mock.patch.dict(os.environ, self.env, clear=True),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            rc = bridge.main([*options, *args, *(("--json",) if as_json else ())])
        self.assertEqual(rc, expected, (out.getvalue(), err.getvalue()))
        if as_json and out.getvalue():
            return json.loads(out.getvalue())
        return out.getvalue(), err.getvalue()

    def records(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def assert_catalog_project_isolation(self, override, cwd, tmpdir):
        self.assertTrue(override.startswith("projects={") and override.endswith("}"), override)
        raw_cwd = str(Path(tmpdir) / Path(cwd).name)
        self.assertEqual(os.path.realpath(raw_cwd), cwd)
        expected = {path: {"trust_level": "untrusted"} for path in (raw_cwd, cwd)}
        if bridge.tomllib is not None:
            self.assertEqual(bridge.tomllib.loads(override), {"projects": expected})
        else:
            # Python 3.10 has no tomllib. Compare the complete override to reject duplicates and extras.
            entries = [
                json.dumps(path, ensure_ascii=False).replace("\x7f", r"\u007f") + '={trust_level="untrusted"}'
                for path in expected
            ]
            self.assertEqual(override, "projects={" + ",".join(entries) + "}")

    def seed_bridge(self, raw, mode=0o600):
        self.root.mkdir(exist_ok=True)
        self.config.write_bytes(raw)
        self.config.chmod(mode)

    def test_role_sparse_updates_clears_and_all(self):
        with mock.patch.object(bridge.subprocess, "Popen", side_effect=AssertionError("Must stay offline")):
            self.invoke("config", "set", "--planner-model=demo-model", "--reviewer-thinking=high")
            saved = self.invoke("config", "set", "--planner-thinking=persistent", "--coder-model=other-model")
            roles = {"planner": {"model": "demo-model", "thinking": "persistent"},
                     "reviewer": {"thinking": "high"}, "coder": {"model": "other-model"}}
            self.assertEqual(json.loads(self.config.read_bytes()), {"role_models": roles})
            self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
            self.assertEqual(saved["warnings"][0]["scopes"], ["planner"])
            self.assertEqual(saved["bridge_defaults"]["role_models"]["coder"], {"model": "other-model", "thinking": None})
            self.invoke("config", "set", "--unset=planner.thinking", "--unset=coder")
            self.assertEqual(json.loads(self.config.read_bytes()), {"role_models": {
                "planner": {"model": "demo-model"}, "reviewer": {"thinking": "high"}}})
            self.invoke("config", "unset", "--reviewer-thinking", "--planner-model")
            self.assertFalse(self.config.exists())
            for clear in (("set", "--unset=role_models"), ("unset", "--role-models")):
                self.invoke("config", "set", "--ui-locale=en", "--coder-thinking=high")
                self.invoke("config", *clear)
                self.assertEqual(json.loads(self.config.read_bytes()), {"ui_locale": "en"})
            self.invoke("config", "set", "--model=demo-model", "--reviewer-model=demo-model")
            for flag in ("--ui-locale", "--role-models", "--coder-thinking", "--model"):
                self.invoke("config", "unset", "--all", flag, expected=1)
                self.assertTrue(self.config.exists())
            self.assertFalse(self.invoke("config", "unset", "--all")["exists"])
            self.assertFalse(self.config.exists())

    def test_role_invalid_schema_and_conflicts_are_atomic(self):
        for target in ("role_models", "planner", "planner.model"):
            self.invoke("config", "set", "--planner-model=demo-model", "--unset=" + target, expected=1)
        for flag in ("--planner-model=", "--coder-thinking=bad id", "--reviewer-model=" + "a" * 129,
                     "--reviewer-thinking=" + "x" * 65):
            self.invoke("config", "set", flag, expected=1)
        self.assertFalse(self.root.exists())
        for raw in (b'{"role_models":{"coder":{"model":"demo","model":"other"}}}',
                    b'{"role_models":{"planner":{"thinking":NaN}}}',
                    b'{"role_models":{"reviewer":{"thinking":Infinity}}}'):
            self.seed_bridge(raw)
            self.invoke("config", "set", "--unset=role_models", expected=1)
            self.assertEqual(self.config.read_bytes(), raw)
        for value in (None, {}, [], {"other": {}}, {"coder": {}}, {"planner": "bad"}, {"coder": {"extra": 1}},
                      *({"reviewer": {field: item}} for field in ("model", "thinking")
                        for item in (None, 0, False, "", "中文", "high\n", "a" * 129))):
            with self.subTest(value=value):
                raw = json.dumps({"role_models": value}).encode()
                self.seed_bridge(raw)
                self.invoke("config", "unset", "--all", expected=1)
                self.assertEqual(self.config.read_bytes(), raw)

    def test_role_update_respects_serialized_config_limit(self):
        self.seed_bridge(b'{"model":"demo-model"}')
        with mock.patch.object(bridge, "_BRIDGE_CONFIG_LIMIT", 40):
            self.invoke("config", "set", "--reviewer-thinking=high", expected=1)
        self.assertEqual(self.config.read_bytes(), b'{"model":"demo-model"}')

    def test_role_sync_isolation_and_persistent_warnings(self):
        self.invoke("config", "set", "--planner-model=demo-model", "--sync-codex-config", expected=1)
        self.assertFalse(self.config.exists())
        self.assertFalse(self.codex_config.exists())
        saved = self.invoke("config", "set", "--thinking=persistent", "--reviewer-thinking=persistent",
                            "--planner-model=demo-model", "--sync-codex-config")
        self.assertEqual(self.codex_config.read_text(), 'model_reasoning_effort = "persistent"\n')
        warning, = saved["warnings"]
        self.assertEqual(warning["code"], "persistent_reasoning_effort")
        self.assertEqual(warning["scopes"], ["main", "reviewer"])
        self.assertIn("watch_timeout_sec", warning["detail"])
        self.invoke("config", "unset", "--thinking")
        with mock.patch.object(bridge, "_probe_codex_catalog", return_value={
            "status": "ok", "reason": None, "codex_defaults": {"model": None, "thinking": "persistent"},
        }):
            shown = self.invoke("config", "show")
            self.assertEqual(shown["warnings"], [warning])
            self.assertEqual(shown["sources"]["role_models"], "bridge_config")
            out, err = self.invoke("config", "show", as_json=False)
            self.assertIn("Planner=demo-model, Reviewer=effort:persistent", out)
            self.assertIn(warning["detail"], err)
        self.server()
        models = self.invoke("models")
        self.assertEqual(models["effective_defaults"]["role_models"], shown["bridge_defaults"]["role_models"])
        self.assertEqual(models["sources"]["role_models"], "bridge_config")

    def test_show_missing_root_offline_then_native_config_only(self):
        result = self.invoke("config", "show")
        self.assertEqual(set(result), {
            "config_path", "exists", "bridge_defaults", "codex_defaults", "codex_probe", "effective_defaults", "sources",
            "recommended_notification_timeout_sec", "warnings",
        })
        self.assertFalse(self.root.exists())
        self.assertFalse(result["exists"])
        self.assertEqual(result["codex_probe"]["status"], "unavailable")
        self.assertEqual(result["effective_defaults"], {"model": None, "thinking": None, "default_profile": "default", **NEW_DEFAULTS})
        self.assertEqual(result["sources"], {"model": "none", "thinking": "none", "default_profile": "default", **NEW_SOURCES})
        loop = self.base / "loop"
        loop.symlink_to(loop)
        self.assertEqual(self.invoke("config", "show", home=loop)["codex_probe"]["status"], "unavailable")
        self.server()
        self.invoke("config", "set", "--thinking", "alternate-effort")
        real_probe = bridge._probe_codex_catalog
        with mock.patch.object(
            bridge, "_probe_codex_catalog",
            side_effect=lambda raw_home, timeout, **kw: real_probe(raw_home, max(timeout, 8.0), **kw),
        ):
            result = self.invoke("config", "show")
        self.assertEqual(result["codex_probe"], {"status": "ok", "reason": None})
        self.assertEqual(result["sources"], {"model": "codex_config", "thinking": "bridge_config", "default_profile": "default", **NEW_SOURCES})
        self.assertEqual(result["effective_defaults"]["thinking"], "alternate-effort")
        self.assertEqual([entry.get("method") for entry in self.records()[1:]], ["initialize", "initialized", "config/read"])

    def test_set_and_unset_are_offline_and_only_change_bridge(self):
        self.codex_config.write_bytes(b'# preserved\nmodel="native-model"\n')
        profile = self.root / "profiles" / "team-review.md"
        profile.parent.mkdir(parents=True)
        profile.write_text("<!-- INLINE_DIRECTIVE: Confirm test evidence. -->\n# Review\n")
        with mock.patch.object(bridge, "_discover_codex_binary", side_effect=AssertionError("Unexpected probe")):
            set_result = self.invoke("config", "set", "--model", "demo-model", "--thinking", "demo-effort",
                                     "--default-profile", "team-review")
            self.assertEqual(set_result, {
                "status": "ok", "config_path": str(self.config), "exists": True, "bridge_config_observed": True,
                "bridge_defaults": {"model": "demo-model", "thinking": "demo-effort",
                                    "default_profile": "team-review", **NEW_UNSET},
                "codex_config_synced": False, "codex_config_path": None, "warnings": [],
            })
            self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((self.root / ".config.lock").stat().st_mode), 0o600)
            unset_result = self.invoke("config", "unset", "--thinking", "--default-profile")
        self.assertEqual(unset_result["bridge_defaults"], {"model": "demo-model", "thinking": None, "default_profile": None, **NEW_UNSET})
        self.assertEqual(json.loads(self.config.read_bytes()), {"model": "demo-model"})
        self.assertEqual(self.codex_config.read_bytes(), b'# preserved\nmodel="native-model"\n')

    def test_monitor_and_language_legacy_defaults_set_unset_and_sync(self):
        self.seed_bridge(b'{"model":"demo-model","thinking":"demo-effort","default_profile":"default"}')
        self.codex_config.write_bytes(b'# preserved\n')
        old = self.invoke("config", "show")
        self.assertEqual({key: old["bridge_defaults"][key] for key in NEW_UNSET}, NEW_UNSET)
        self.assertIsNone(old["recommended_notification_timeout_sec"])
        self.assertEqual(self.invoke("config", "set", "--watch-timeout=60",
                                     "--notify-interval=60", "--ui-locale=zh-CN")["status"], "ok")
        changed = self.invoke("config", "set", "--watch-timeout=86400", "--notify-interval=14400",
                              "--ui-locale=en", "--sync-codex-config")
        self.assertIs(changed["codex_config_synced"], True)
        self.assertEqual(self.codex_config.read_bytes(), b'# preserved\nmodel = "demo-model"\n'
                                                        b'model_reasoning_effort = "demo-effort"\n')
        result = self.invoke("config", "show")
        self.assertEqual(result["recommended_notification_timeout_sec"], 14400)
        self.assertEqual({key: result["effective_defaults"][key] for key in NEW_DEFAULTS},
                         {"watch_timeout_sec": 86400, "notify_interval_sec": 14400,
                          "max_reviewers_per_round": None, "ui_locale": "en", "role_models": EMPTY_ROLES})
        self.assertEqual({key: result["sources"][key] for key in NEW_SOURCES},
                         dict.fromkeys(NEW_SOURCES, "bridge_config") | {"max_reviewers_per_round": "default", "role_models": "default"})
        self.assertEqual(self.invoke("config", "set", "--ui-locale=auto")["bridge_defaults"]["ui_locale"], "auto")
        self.assertEqual(self.invoke("config", "unset", "--watch-timeout", "--notify-interval",
                                     "--ui-locale")["bridge_defaults"], old["bridge_defaults"])
        self.invoke("config", "set", "--ui-locale=en", "--unset=default_profile")
        self.invoke("config", "set", "--unset=ui_locale")
        self.assertEqual(json.loads(self.config.read_bytes()), {"model": "demo-model", "thinking": "demo-effort"})

    def test_reviewer_limit_is_bridge_only_and_cli_override_is_frozen(self):
        key = "max_reviewers_per_round"
        original = b'# fixture TOML\n'
        self.codex_config.write_bytes(original)
        saved = self.invoke("config", "set", "--max-reviewers=3")
        self.assertEqual(saved["bridge_defaults"][key], 3)
        self.assertEqual(self.codex_config.read_bytes(), original)
        shown = self.invoke("config", "show")
        self.assertEqual(shown["effective_defaults"][key], 3)
        self.assertEqual(shown["sources"][key], "bridge_config")
        self.invoke("config", "set", "--max-reviewers=2", "--model=fixture-model", "--sync-codex-config")
        self.assertEqual(self.codex_config.read_bytes(), original + b'model = "fixture-model"\n')
        args = ("answer-question", "--project", "demo-project", "--call-id", "fixture-call", "--answer", "Go")
        for flags, expected in (((), 2), (("--max-reviewers=42",), 42), (("--no-loop-guard",), 0),
                                (("--max-reviewers=0",), 0)):
            self.seed_bridge(b'{"max_reviewers_per_round":2}')
            def submit(*unused):
                self.config.write_bytes(b'{"max_reviewers_per_round":6}')
                return 0, {"delivery_mode": "active_turn_hook"}, None, None

            with (mock.patch.object(bridge, "_submit_question", side_effect=submit),
                  mock.patch.object(bridge, "cmd_watch", return_value=0) as watch):
                self.invoke(*args, "--watch", *flags)
                self.assertEqual(watch.call_args.args[0].max_reviewers, expected)
        with mock.patch.object(bridge, "_submit_question") as submit, contextlib.redirect_stderr(io.StringIO()):
            for flags in (("--max-reviewers=1",), ("--no-loop-guard",), ("--watch", "--max-reviewers=-1"),
                          ("--watch", "--max-reviewers=1.5"), ("--watch", "--max-reviewers=2", "--no-loop-guard")):
                with self.assertRaisesRegex(SystemExit, "2"):
                    self.invoke(*args, *flags)
            submit.assert_not_called()
        self.assertIsNone(self.invoke("config", "set", f"--unset={key}")["bridge_defaults"][key])
        self.seed_bridge(b'{"max_reviewers_per_round":null}')
        self.assertIsNone(self.invoke("config", "show")["effective_defaults"][key])
        for value in (True, "3", 3.0, 0, 21):
            self.seed_bridge(json.dumps({key: value}).encode())
            with self.assertRaises(ValueError):
                bridge._read_bridge_config(self.root)

    def test_answer_watch_resolves_timeout_before_delivery(self):
        arguments = ("answer-question", "--project", "demo-project", "--call-id", "demo-call", "--answer", "Continue")
        for raw, flags, expected in (
            (b'{}', (), 14400.0),
            (b'{"watch_timeout_sec":7200}', (), 7200),
            (b'{"watch_timeout_sec":7200}', ("--timeout=0.3",), 0.3),
            (b'{"watch_timeout_sec":60.0}', ("--timeout=0.5",), 0.5),
        ):
            with self.subTest(raw=raw, flags=flags):
                self.seed_bridge(raw)

                def submit(*unused):
                    # A concurrent override after delivery must not change this watch budget.
                    self.config.write_bytes(b'{"watch_timeout_sec":60}')
                    return 0, {"delivery_mode": "active_turn_hook"}, None, None

                with (mock.patch.object(bridge, "_submit_question", side_effect=submit) as deliver,
                      mock.patch.object(bridge, "cmd_watch", return_value=0) as watch):
                    self.invoke(*arguments, "--watch", *flags)
                    deliver.assert_called_once()
                    watch.assert_called_once()
                    self.assertEqual(watch.call_args.args[0].timeout, expected)
        self.seed_bridge(b'{"watch_timeout_sec":60.0}')
        with (mock.patch.object(bridge, "_submit_question", return_value=(0, {}, None, None)) as deliver,
              mock.patch.object(bridge, "cmd_watch") as watch):
            rejection = self.invoke(*arguments, "--watch", expected=1)
            self.assertEqual(rejection["status"], "rejected")
            deliver.assert_not_called()
            watch.assert_not_called()
            self.invoke(*arguments)
            deliver.assert_called_once()

    def test_invalid_monitor_and_locale_fields_and_conflicts(self):
        for key, invalid in (
            ("watch_timeout_sec", [True, 60.0, 59, 86401, "60", None]),
            ("notify_interval_sec", [False, 60.0, 59, 14401, "60", None]),
            ("ui_locale", [[], True, "zh", "EN", None]),
        ):
            for value in invalid:
                with self.subTest(key=key, value=value):
                    raw = json.dumps({key: value}).encode()
                    self.seed_bridge(raw)
                    self.invoke("config", "show", expected=1)
                    self.assertEqual(self.config.read_bytes(), raw)
        self.config.unlink()
        for flag in ("--watch-timeout=59", "--watch-timeout=86401", "--notify-interval=59", "--notify-interval=14401"):
            with self.subTest(flag=flag):
                self.assertEqual(self.invoke("config", "set", flag, expected=1)["status"], "error")
        for flag in ("--watch-timeout=60.0", "--notify-interval=true", "--ui-locale=fr"):
            with self.subTest(flag=flag), self.assertRaises(SystemExit) as exc:
                self.invoke("config", "set", flag)
            self.assertEqual(exc.exception.code, 2)
        conflicts = (
            ("watch_timeout_sec", "--watch-timeout=60"),
            ("notify_interval_sec", "--notify-interval=60"),
            ("max_reviewers_per_round", "--max-reviewers=3"),
            ("ui_locale", "--ui-locale=en"),
        )
        for key, flag in conflicts:
            with self.subTest(key=key):
                self.assertEqual(self.invoke("config", "set", flag, "--unset=" + key, expected=1)["status"], "error")
        self.assertFalse(self.config.exists())

    def test_clearing_absent_config_records_observed_absence_without_creating_root(self):
        result = self.invoke("config", "set", "--unset=ui_locale")
        self.assertIs(result["bridge_config_observed"], True)
        self.assertIs(result["exists"], False)
        self.assertEqual(result["bridge_defaults"], {"model": None, "thinking": None, "default_profile": None, **NEW_UNSET})
        self.assertFalse(self.root.exists())

    def test_invalid_configs_profiles_and_arguments_fail_closed(self):
        for raw, mode in (
            (b'[]', 0o600), (b'{"model":"demo","model":"other"}', 0o600), (b'{"other":"demo"}', 0o600),
            (b'{"model":null}', 0o600), (b'{"thinking":NaN}', 0o600), (b'{"thinking":2}', 0o600),
            (b'{"default_profile":"missing"}', 0o600), (b'\xff', 0o600), (b'{}', 0o640),
            (b' ' * (16 * 1024) + b'{}', 0o600),
        ):
            with self.subTest(raw=raw[:60], mode=mode):
                self.seed_bridge(raw, mode)
                self.invoke("config", "show", expected=1)
                self.assertEqual(self.invoke("config", "set", "--model", "demo", expected=1)["status"], "error")
                self.assertEqual(self.config.read_bytes(), raw)
        self.config.unlink()
        profile = self.root / "profiles" / "team-review.md"
        profile.parent.mkdir()
        profile.write_text("<!-- INLINE_DIRECTIVE: broken\n")
        for flags in ([], ["--sync-codex-config"], ["--model", "m" * 129], ["--model", "é"],
                      ["--thinking", "e" * 65], ["--thinking", "has space"], ["--default-profile", "team-review"]):
            with self.subTest(flags=flags):
                self.assertEqual(self.invoke("config", "set", *flags, expected=1)["status"], "error")
                self.assertFalse(self.config.exists())
        self.assertEqual(self.invoke("config", "unset", expected=1)["status"], "error")

    def test_config_link_special_file_and_home_link_refusals(self):
        outside = self.base / "outside"
        outside.write_bytes(b'{}')
        outside.chmod(0o600)
        self.root.mkdir()
        for make in (lambda path: path.symlink_to(outside), lambda path: os.link(outside, path), os.mkfifo):
            make(self.config)
            self.invoke("config", "show", expected=1)
            self.assertEqual(self.invoke("config", "set", "--model", "demo", expected=1)["status"], "error")
            self.config.unlink()
            make(self.codex_config)
            self.assertEqual(self.invoke("config", "set", "--model", "demo", "--sync-codex-config",
                                         expected=1)["status"], "error")
            self.assertFalse(self.config.exists())
            self.codex_config.unlink()
        link = self.base / "codex-link"
        link.symlink_to(self.home, target_is_directory=True)
        self.invoke("config", "set", "--model", "demo", "--sync-codex-config", home=link, expected=1)
        self.invoke("config", "set", "--model", "demo", "--sync-codex-config", home=link / "child", expected=1)
        self.assertFalse(self.codex_config.exists())
        self.assertEqual(outside.read_bytes(), b'{}')

    def test_preserves_toml_layout_with_or_without_tomllib(self):
        original = (
            '# root note\r\n  "mo\\u0064el" \t= \t\'old-model\'  # inline note\r\n'
            'example = """\r\n[pretend]\r\nmodel = \'unchanged\'\r\n"""\r\n'
            "literal = '''\r\n[[pretend]]\r\n'''\r\n"
            'array = [\r\n  { model = "inline", reasoning = ["max", "low"] }, # comment in array\r\n]\r\n'
            '"model.value" = "literal dotted key"\r\nother.model = "dotted value"\r\n\r\n'
            ' [local]\r\nmodel = "section-model"\r\nmodel_reasoning_effort = "section-effort"'
        ).encode()
        expected = (original.replace(b"'old-model'", b'"demo-model"')
                    .replace(b' [local]', b'model_reasoning_effort = "demo-effort"\r\n [local]'))
        for parser in (bridge.tomllib, None):
            with self.subTest(parser=parser), mock.patch.object(bridge, "tomllib", parser):
                self.codex_config.write_bytes(original)
                self.codex_config.chmod(0o640)
                result = self.invoke("config", "set", "--model", "demo-model", "--thinking", "demo-effort",
                                     "--sync-codex-config")
                self.assertIs(result["codex_config_synced"], True)
                self.assertEqual(result["codex_config_path"], str(self.codex_config))
                self.assertEqual(self.codex_config.read_bytes(), expected)
                self.assertEqual(stat.S_IMODE(self.codex_config.stat().st_mode), 0o640)
        self.codex_config.write_bytes(b'# note\nother = true')
        self.invoke("config", "set", "--sync-codex-config")
        self.assertEqual(self.codex_config.read_bytes(),
                         b'# note\nother = true\nmodel = "demo-model"\nmodel_reasoning_effort = "demo-effort"')
        self.codex_config.unlink()
        self.invoke("config", "set", "--sync-codex-config")
        self.assertEqual(stat.S_IMODE(self.codex_config.stat().st_mode), 0o600)

    def test_bad_toml_leaves_both_files_unchanged(self):
        self.seed_bridge(b'{"thinking":"demo-effort"}')
        for parser in (bridge.tomllib, None):
            for raw in (
                b'\xff', b'model="a"\n"mo\\u0064el"="b"', b'model.part="a"', b'[model]\nother=true',
                b'model = { part = "a" }', b'model = """old\nlong"""', b'model = false',
                b'bad = ["unclosed"', b'bad = {one=1, one=2}', b'other=1\rother=2',
                b'bad = 2024-01-01T23:00:23+01:60',
                b'# ' + b'a' * (1024 * 1024),
            ):
                with self.subTest(parser=parser, raw=raw[:30]), mock.patch.object(bridge, "tomllib", parser):
                    self.codex_config.write_bytes(raw)
                    result = self.invoke("config", "set", "--model", "demo-model", "--sync-codex-config", expected=1)
                    self.assertEqual(result["status"], "error")
                    self.assertEqual(self.config.read_bytes(), b'{"thinking":"demo-effort"}')
                    self.assertEqual(self.codex_config.read_bytes(), raw)

    def test_codex_publish_failure_reports_partial_and_sync_only_can_retry(self):
        old = b'model = "native-model"\n'
        self.codex_config.write_bytes(old)
        normal_replace = os.replace

        def replace(src, dst, **options):
            if dst == "config.toml":
                raise OSError("fixture rename failed")
            normal_replace(src, dst, **options)

        with mock.patch.object(bridge.os, "replace", side_effect=replace):
            result = self.invoke("config", "set", "--model", "demo-model", "--coder-thinking=persistent",
                                 "--sync-codex-config", expected=1)
        self.assertEqual(result["warnings"][0]["scopes"], ["coder"])
        self.assertEqual((result["status"], result["exists"], result["codex_config_synced"]), ("partial", True, False))
        self.assertEqual(result["bridge_defaults"]["model"], "demo-model")
        self.assertEqual(self.codex_config.read_bytes(), old)
        self.assertFalse(list(self.home.glob(".config.toml.*.tmp")))
        identity = self.config.stat().st_ino
        self.assertIs(self.invoke("config", "set", "--sync-codex-config")["codex_config_synced"], True)
        self.assertEqual(self.config.stat().st_ino, identity)
        self.assertEqual(self.codex_config.read_bytes(), b'model = "demo-model"\n')

    def test_codex_directory_durability_is_retried_without_replacing_files(self):
        self.codex_config.write_bytes(b'model = "native-model"\n')
        normal_fsync = os.fsync
        codex_directory = self.home.stat()
        hits = []
        fail = True

        def sync(fd):
            if os.path.samestat(os.fstat(fd), codex_directory):
                hits.append(fail)
                if fail:
                    raise OSError(errno.EIO, "fixture Codex directory sync failed")
            normal_fsync(fd)

        with mock.patch.object(bridge.os, "fsync", side_effect=sync):
            first = self.invoke("config", "set", "--model", "demo-model", "--sync-codex-config", expected=1)
            self.assertEqual(first["status"], "partial")
            self.assertIs(first["codex_config_published"], True)
            self.assertIs(first["codex_config_synced"], False)
            files = (self.config, self.codex_config)
            published = [(path.stat().st_ino, path.read_bytes()) for path in files]
            self.assertEqual(published[1][1], b'model = "demo-model"\n')

            retry = self.invoke("config", "set", "--sync-codex-config", expected=1)
            self.assertIs(retry["codex_config_synced"], False)
            self.assertNotIn("codex_config_published", retry)
            self.assertEqual(hits, [True, True])
            self.assertEqual([(path.stat().st_ino, path.read_bytes()) for path in files], published)

            fail = False
            retried = self.invoke("config", "set", "--sync-codex-config")
            self.assertIs(retried["codex_config_synced"], True)
            self.assertEqual(hits, [True, True, False])
            self.assertEqual([(path.stat().st_ino, path.read_bytes()) for path in files], published)

    def test_bridge_ancestor_durability_is_retried_without_replacing_config(self):
        ancestor = self.base / "new-parent"
        self.root = ancestor / "runtime"
        self.config = self.root / "config.json"
        self.assertFalse(ancestor.exists())
        normal_fsync = os.fsync
        hits = []
        fail = True

        def sync(fd):
            if os.path.samestat(os.fstat(fd), ancestor.stat()):
                hits.append(fail)
                if fail:
                    raise OSError(errno.EIO, "fixture Bridge ancestor sync failed")
            normal_fsync(fd)

        with mock.patch.object(bridge.os, "fsync", side_effect=sync):
            first = self.invoke("config", "set", "--model", "demo-model", expected=1)
            self.assertEqual(first["status"], "partial")
            self.assertIs(first["bridge_config_published"], True)
            published = (self.config.stat().st_ino, self.config.read_bytes())

            retry = self.invoke("config", "set", "--model", "demo-model", expected=1)
            self.assertNotIn("bridge_config_published", retry)
            self.assertEqual(hits, [True, True])
            self.assertEqual((self.config.stat().st_ino, self.config.read_bytes()), published)

            fail = False
            self.invoke("config", "set", "--model", "demo-model")
            self.assertEqual(hits, [True, True, False])
            self.assertEqual((self.config.stat().st_ino, self.config.read_bytes()), published)
        self.assertFalse(self.codex_config.exists())

    def test_idempotent_unset_retries_bridge_directory_durability(self):
        self.seed_bridge(b'{"model":"demo-model"}')
        normal_fsync = os.fsync
        runtime = self.root.stat()
        fail = True

        def sync(fd):
            if fail and os.path.samestat(os.fstat(fd), runtime):
                raise OSError(errno.EIO, "fixture Bridge directory sync failed")
            normal_fsync(fd)

        with mock.patch.object(bridge.os, "fsync", side_effect=sync):
            _, warning = self.invoke("config", "unset", "--model", expected=1, as_json=False)
            self.assertIn("Repeat the same command", warning)
            self.assertNotIn("--sync-codex-config", warning)
            self.assertFalse(self.config.exists())
            retry = self.invoke("config", "unset", "--model", expected=1)
            self.assertEqual(retry["status"], "error")
            self.assertIs(retry["exists"], False)
            fail = False
            confirmed = self.invoke("config", "unset", "--model")
            self.assertIs(confirmed["exists"], False)
            self.assertFalse(self.config.exists())
        self.assertFalse(self.codex_config.exists())

    def test_bridge_durability_detects_replaced_ancestor_of_same_runtime(self):
        ancestor = self.base / "new-parent"
        displaced = self.base / "previous-parent"
        self.root = ancestor / "runtime"
        self.config = self.root / "config.json"
        normal_fsync = os.fsync
        synced = []

        def swap_on_sync(fd):
            info = os.fstat(fd)
            if os.path.samestat(info, self.root.stat()) and not displaced.exists():
                ancestor.rename(displaced)
                ancestor.mkdir()
                (displaced / self.root.name).rename(self.root)
            synced.append((info.st_dev, info.st_ino))
            normal_fsync(fd)

        with mock.patch.object(bridge.os, "fsync", side_effect=swap_on_sync):
            first = self.invoke("config", "set", "--model", "demo-model", expected=1)
        self.assertEqual(first["status"], "partial")
        self.assertIn("Config directory changed", first["detail"])
        replaced = ancestor.stat()
        self.assertNotIn((replaced.st_dev, replaced.st_ino), synced)
        published = (self.config.stat().st_ino, self.config.read_bytes())
        self.invoke("config", "set", "--model", "demo-model")
        self.assertEqual((self.config.stat().st_ino, self.config.read_bytes()), published)

    def test_target_replacement_between_preflight_and_publish_is_detected(self):
        self.codex_config.write_bytes(b'model = "native-model"\n')
        write_json = bridge._write_json_atomic

        def intervene(path, data, before_publish, **options):
            self.codex_config.unlink()
            self.codex_config.write_bytes(b'model = "concurrent-model"\n')
            return write_json(path, data, before_publish, **options)

        with mock.patch.object(bridge, "_write_json_atomic", side_effect=intervene):
            result = self.invoke("config", "set", "--model", "demo-model", "--sync-codex-config", expected=1)
        self.assertEqual(result["status"], "error")
        self.assertFalse(self.config.exists())
        self.assertEqual(self.codex_config.read_bytes(), b'model = "concurrent-model"\n')

    def test_probe_arguments_pagination_native_fields_and_hidden(self):
        self.server()
        self.invoke("config", "set", "--model", "bridge-model", "--default-profile", "default")
        result = self.invoke("models")
        self.assertEqual(result["status"], "ok")
        self.assertEqual((result["cli_source"], result["cli_version"]), ("CODEX_BIN", "1.2.3"))
        model, other = result["models"]
        self.assertEqual(model, {
            "id": "demo-model", "display_name": "Demo Model", "description": "Visible model",
            "is_default": True, "hidden": False, "default_reasoning_effort": "demo-effort",
            "supported_reasoning_efforts": [{"value": "low", "description": "Low"},
                                            {"value": "demo-effort", "description": "Future option"}],
        })
        self.assertEqual(other["id"], "other-model")
        self.assertFalse(other["is_default"])
        self.assertEqual(result["effective_defaults"], {"model": "bridge-model", "thinking": "demo-effort",
                                                        "default_profile": "default", **NEW_DEFAULTS})
        launch, *requests = self.records()
        args = launch["argv"]
        self.assertEqual(args[:2], ["--disable", "plugins"])
        self.assertEqual(args[2::2], ["-c", "-c", "-c", "app-server"])
        self.assertEqual(args[3:7:2], ["approval_policy=never", "project_root_markers=[]"])
        self.assert_catalog_project_isolation(args[7], launch["cwd"], tempfile.gettempdir())
        self.assertEqual(args[-1], "--stdio")
        self.assertEqual(launch["home"], str(self.home))
        self.assertEqual(launch["entries"], [])
        self.assertEqual(launch["pid"], launch["group"])
        self.assertFalse(Path(launch["cwd"]).exists())
        with self.assertRaises(ProcessLookupError):
            os.killpg(launch["group"], 0)
        self.assertEqual([(r["method"], r["params"]) for r in requests[1:]], [
            ("initialized", {}), ("model/list", {"limit": 100}),
            ("model/list", {"limit": 100, "cursor": "page-two"}),
            ("config/read", {"includeLayers": False}),
        ])
        self.log.unlink()
        visible = self.invoke("models", "--include-hidden")["models"]
        self.assertEqual([m["id"] for m in visible], ["demo-model", "hidden-model", "other-model"])
        self.assertTrue(visible[1]["hidden"])
        self.assertTrue(all(r["params"]["includeHidden"] is True for r in self.records() if r.get("method") == "model/list"))

    def test_models_isolates_symlinked_tmpdir(self):
        self.server()
        real_tmpdir = self.base / "real-tmp"
        real_tmpdir.mkdir()
        alias = self.base / "tmp-alias"
        alias.symlink_to(real_tmpdir, target_is_directory=True)
        with (mock.patch.dict(self.env, {"TMPDIR": str(alias)}),
              mock.patch.object(tempfile, "tempdir", None)):
            self.assertEqual(self.invoke("models")["status"], "ok")
        launch, *_ = self.records()
        self.assert_catalog_project_isolation(launch["argv"][7], launch["cwd"], alias)

    def test_override_syntax_for_canonical_and_alias_paths(self):
        alias = self.base / 'alias with "quote" and \\slash and 😀'
        alias.symlink_to(self.home)
        override = bridge._catalog_overrides(alias)[-1]
        self.assertIn(r'\"quote\"', override)
        self.assertIn(r'\\slash', override)
        self.assertIn("😀", override)
        self.assertEqual(override.count('trust_level="untrusted"'), 2)
        if bridge.tomllib is not None:
            result = bridge.tomllib.loads(override)
            self.assertEqual(result["projects"], {
                str(alias): {"trust_level": "untrusted"}, str(self.home): {"trust_level": "untrusted"},
            })

    def test_configured_default_badge_and_supported_effort_rules(self):
        for scenario in ("missing-default", "hidden-default", "unsupported-effort"):
            with self.subTest(scenario=scenario):
                self.server(scenario)
                receipt = self.invoke("models")
                expected = ["other-model"] if scenario == "unsupported-effort" else []
                self.assertEqual([m["id"] for m in receipt["models"] if m["is_default"]], expected)
                self.assertEqual(receipt["models"][1]["default_reasoning_effort"], "medium")
                self.assertEqual(receipt["codex_defaults"]["thinking"], "demo-effort")

    def test_catalog_config_failure_keeps_models_and_bounded_subdeadline(self):
        for scenario in ("config-error", "config-malformed", "config-timeout"):
            with self.subTest(scenario=scenario):
                self.server(scenario)
                started = time.monotonic()
                if scenario == "config-timeout":
                    result = self.invoke("models", "--timeout", "1.4")
                    self.assertLess(time.monotonic() - started, 2.5)
                else:
                    result = self.invoke("models")
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["models"][0]["default_reasoning_effort"], "low")
                self.assertEqual(result["codex_defaults"], {"model": None, "thinking": None})
                self.assertEqual(len(result["warnings"]), 1)
        for overall, expected in ((110.0, 103.0), (102.0, 102.0)):
            server = mock.Mock(deadline=overall)

            def read(method, params):
                self.assertEqual(server.deadline, expected)
                raise bridge.DesktopTaskError("timeout", "Fixture")

            server.request.side_effect = read
            with mock.patch.object(bridge.time, "monotonic", return_value=100.0), self.assertRaises(bridge.DesktopTaskError):
                bridge._catalog_codex_defaults(server)
            self.assertEqual(server.deadline, overall)

    def test_models_failures_have_complete_schema_and_exit_codes(self):
        expected_keys = {
            "status", "reason", "detail", "cli_source", "cli_version", "codex_home", "models", "codex_defaults",
            "bridge_defaults", "effective_defaults", "sources", "warnings",
        }
        for scenario, reason, pages in (
            ("missing", "cli_unavailable", 0), ("unsupported", "app_server_startup_failed", 0),
            ("cycle", "app_server_protocol", 2), ("bad-cursor", "app_server_protocol", 1),
            ("many-pages", "app_server_protocol", bridge.MAX_MODEL_PAGES), ("list-timeout", "timeout", 1),
        ):
            with self.subTest(scenario=scenario):
                if self.log.exists():
                    self.log.unlink()
                if scenario != "missing":
                    self.server(scenario)
                options = ("--timeout", "3.0") if scenario == "list-timeout" else ()
                result = self.invoke("models", *options, expected=1)
                self.assertEqual(set(result), expected_keys)
                self.assertEqual((result["status"], result["reason"], result["models"]), ("unavailable", reason, []))
                self.assertEqual(result["codex_defaults"], {"model": None, "thinking": None})
                if self.log.exists():
                    launch, *requests = self.records()
                    self.assertEqual(sum(r["method"] == "model/list" for r in requests), pages)
                    with self.assertRaises(ProcessLookupError):
                        os.killpg(launch["group"], 0)
                    self.assertFalse(Path(launch["cwd"]).exists())
        for timeout in ("0", "-1", "nan", "inf"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                bridge.main(["models", "--timeout", timeout])
            self.assertEqual(error.exception.code, 2)
        with mock.patch.object(bridge, "_probe_codex_catalog", side_effect=KeyboardInterrupt):
            self.invoke("models", expected=130)

    def test_live_probe_interrupt_cleans_process_and_scratch(self):
        self.server()
        with mock.patch.object(bridge, "_catalog_models", side_effect=KeyboardInterrupt):
            self.invoke("models", expected=130)
        launch = self.records()[0]
        with self.assertRaises(ProcessLookupError):
            os.killpg(launch["group"], 0)
        self.assertFalse(Path(launch["cwd"]).exists())

    def test_process_group_cleanup_after_leader_exits(self):
        self.server("orphan")
        group_signal = os.killpg
        observed = []

        def observe(group, next_signal):
            if next_signal == signal.SIGKILL:
                launch = self.records()[0]
                observed.append((group, Path(launch["cwd"]).is_dir()))
            group_signal(group, next_signal)

        try:
            with mock.patch.object(bridge.os, "killpg", side_effect=observe):
                result = self.invoke("models", expected=1)
            launch, *_, helper = self.records()
            self.assertEqual(result["reason"], "app_server_eof")
            self.assertTrue(observed)
            self.assertEqual(set(observed), {(launch["group"], True)})
            self.assertEqual(helper["helper_group"], launch["group"])
            if sys.platform == "darwin":
                with self.assertRaises(ProcessLookupError):
                    os.kill(helper["helper"], 0)
            self.assertFalse(Path(launch["cwd"]).exists())
        finally:
            if self.log.exists():
                for row in self.records():
                    if "helper" in row:
                        with contextlib.suppress(ProcessLookupError):
                            os.kill(row["helper"], signal.SIGKILL)

    def test_separate_bridge_roots_preserve_concurrent_syncs(self):
        commands = []
        for root, key, value in ((self.root, "model", "demo-model"),
                                 (self.base / "second-runtime", "thinking", "demo-effort")):
            argv = [sys.executable, "-B", str(PACKAGE_DIR / "bridge.py"), "--bridges-dir", str(root),
                    "--codex-home", str(self.home), "config", "set", "--" + key, value, "--sync-codex-config", "--json"]
            commands.append(subprocess.Popen(argv, env=self.env, cwd=self.base, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        try:
            for child in commands:
                out, err = child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0, (out, err))
                self.assertTrue(json.loads(out)["codex_config_synced"])
        finally:
            for child in commands:
                if child.poll() is None:
                    child.kill()
                    child.communicate(timeout=2)
        self.assertEqual(set(self.codex_config.read_text().splitlines()),
                         {'model = "demo-model"', 'model_reasoning_effort = "demo-effort"'})


if __name__ == "__main__":
    unittest.main()

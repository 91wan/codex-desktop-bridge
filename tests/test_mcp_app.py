"""Offline subprocess and packaging contracts for the Bridge MCP App."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import errno
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest import mock

from _loader import BRIDGE, PACKAGE_DIR, ROOT, bridge, cached_cli
from test_config_models import FIXTURE_SERVER, NEW_DEFAULTS, NEW_SOURCES, NEW_UNSET


SERVER = ROOT / "mcp" / "server.py"
APP = ROOT / "mcp" / "app.html"
URI = "ui://codex-desktop-bridge/defaults.html"
MIME = "text/html;profile=mcp-app"


class BundleParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class McpAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        layout = Path(scratch.name).resolve()
        cls.cached_cli, cls.cached_bridge_import = cached_cli()
        bridge_entry = layout / "skills" / PACKAGE_DIR.name / "bridge.py"
        bridge_entry.parent.mkdir(parents=True)
        shutil.copyfile(cls.cached_cli, bridge_entry)
        cls.cached_server = layout / "mcp" / "server.py"
        cls.cached_server.parent.mkdir()
        shutil.copyfile(SERVER, cls.cached_server)
        shutil.copyfile(APP, layout / "mcp" / "app.html")

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.root = self.base / "runtime"
        self.codex = self.base / "codex"
        self.home = self.base / "home"
        self.tmp = self.base / "temp"
        for path in (self.codex, self.home, self.tmp):
            path.mkdir()
        self.profiles = self.root / "profiles"
        self.config = self.root / "config.json"
        self.toml = self.codex / "config.toml"
        self.cli = self.base / "demo-cli"
        self.log = self.base / "calls.jsonl"
        self.env = dict(os.environ, HOME=str(self.home), TMPDIR=str(self.tmp), CODEX_HOME=str(self.codex),
                        CODEX_DESKTOP_BRIDGE_HOME=str(self.root), CODEX_BIN=str(self.cli),
                        ANTIGRAVITY_PLUGINS_DIR=str(ROOT), DEMO_CATALOG_SCENARIO="normal")

    def profile(self, name, text):
        self.profiles.mkdir(parents=True, exist_ok=True)
        (self.profiles / name).write_text(text, encoding="utf-8")

    def catalog_fixture(self):
        worker = self.base / "mock_catalog.py"
        worker.write_text(FIXTURE_SERVER, encoding="utf-8")
        command = shlex.join([sys.executable, "-B", str(worker), str(self.log)])
        self.cli.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        self.cli.chmod(0o700)

    def probes(self):
        return sum("argv" in json.loads(line) for line in self.log.read_text().splitlines())

    def exchange(self, *messages, server=None):
        server = self.cached_server if server is None else server
        payload = b"".join((message if isinstance(message, bytes) else json.dumps(message).encode()) + b"\n"
                           for message in messages)
        proc = subprocess.run([sys.executable, "-B", str(server)], input=payload, env=self.env,
                              cwd=self.base, capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        return [json.loads(line) for line in proc.stdout.splitlines()]

    @staticmethod
    def request(method, params=None, request_id=1):
        request = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            request["params"] = params
        return request

    def tool(self, name, args, *, server=None):
        response, = self.exchange(self.request("tools/call", {"name": name, "arguments": args}), server=server)
        return response

    def update(self, args, *, server=None):
        return self.tool("app_update_defaults", args, server=server)["result"]

    def list_profiles(self, *flags, cli=None):
        cli = self.cached_cli if cli is None else cli
        proc = subprocess.run([sys.executable, "-B", str(cli), "profiles", "--json", *flags],
                              env=self.env, cwd=self.base, capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        return json.loads(proc.stdout)

    def test_stdio_protocol_and_bounded_input(self):
        replies = self.exchange(
            self.request("initialize", {"protocolVersion": "2026-01-01"}),
            self.request("initialize", {}, "default-version"),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "unknown-notification"},
            self.request("ping", request_id=0),
            b"{bad json",
            b" " * (1024 * 1024 + 10),
            {"jsonrpc": "1.0", "id": 3, "method": "ping"},
            self.request("missing", request_id=4),
            self.request("ping", [], 5),
            self.request("ping", request_id=6),
            server=SERVER,
        )
        self.assertEqual(len(replies), 9)
        initialize = replies[0]["result"]
        self.assertEqual(initialize["protocolVersion"], "2026-01-01")
        self.assertEqual(initialize["serverInfo"], {"name": "codex-desktop-bridge-defaults", "version": "2.8.5"})
        self.assertEqual(initialize["capabilities"], {
            "tools": {}, "resources": {}, "extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": [MIME]}},
        })
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(replies[2], {"jsonrpc": "2.0", "id": 0, "result": {}})
        self.assertEqual([reply["error"]["code"] for reply in replies[3:8]], [-32700, -32700, -32600, -32601, -32602])
        self.assertEqual(replies[-1]["result"], {})

    def test_stdio_numeric_request_ids_keep_the_server_alive(self):
        first, overflow, invalid, malformed, last = self.exchange(
            self.request("ping", request_id=7.0),
            b'{"jsonrpc":"2.0","id":1e999,"method":"ping"}',
            self.request("ping", request_id=True),
            b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}',
            self.request("ping", request_id=7.5),
        )
        self.assertIs(type(first["id"]), float)
        self.assertEqual(first, {"jsonrpc": "2.0", "id": 7.0, "result": {}})
        self.assertEqual([reply["error"]["code"] for reply in (overflow, invalid, malformed)],
                         [-32600, -32600, -32700])
        self.assertTrue(all(reply["id"] is None for reply in (overflow, invalid, malformed)))
        self.assertEqual(last, {"jsonrpc": "2.0", "id": 7.5, "result": {}})

    def test_resource_and_tool_metadata(self):
        listed, read, missing, tools = self.exchange(
            self.request("resources/list"),
            self.request("resources/read", {"uri": URI}),
            self.request("resources/read", {"uri": "ui://demo-project/unknown.html"}),
            self.request("tools/list"),
            server=SERVER,
        )
        resource, = listed["result"]["resources"]
        self.assertEqual(resource, {
            "uri": URI, "name": "Codex Bridge Defaults Panel",
            "description": "Interactive Antigravity MCP App for inspecting and updating Codex Desktop Bridge defaults.",
            "mimeType": MIME, "_meta": {"ui": {"prefersBorder": False}},
        })
        self.assertEqual(read["result"]["contents"], [{"uri": URI, "mimeType": MIME, "text": APP.read_text()}])
        self.assertEqual(missing["error"]["code"], -32602)
        open_tool, get, update, language = tools["result"]["tools"]
        for entry in (open_tool, get, update, language):
            self.assertEqual(entry["annotations"], {
                "readOnlyHint": entry in (open_tool, get), "destructiveHint": False,
                "idempotentHint": True, "openWorldHint": False,
            })
        self.assertEqual(get["inputSchema"]["properties"]["timeout"],
                         {"type": "number", "minimum": 1, "maximum": 30})
        self.assertEqual(open_tool["name"], "open_codex_defaults")
        self.assertEqual(open_tool["inputSchema"], {
            "type": "object",
            "properties": {"include_hidden": {"type": "boolean", "description": "Include hidden models from the Codex catalog."}},
            "additionalProperties": False,
        })
        self.assertEqual(open_tool["_meta"], {
            "ui": {"resourceUri": URI},
            "com.google.antigravity/ui": {"entrypoints": [
                {"type": "aux_pane", "title": "Codex Defaults", "hideFloatingComposer": True},
                {"type": "global", "title": "Codex Bridge"},
            ]},
        })
        for entry, name in ((get, "app_get_defaults"), (update, "app_update_defaults"),
                            (language, "app_set_ui_locale")):
            self.assertEqual(entry["name"], name)
            self.assertEqual(entry["_meta"], {"ui": {"visibility": ["app"]}})

        self.assertEqual(language["inputSchema"], {
            "type": "object", "properties": {"ui_locale": {"type": ["string", "null"],
                                                          "enum": ["auto", "zh-CN", "en", None]}},
            "required": ["ui_locale"], "additionalProperties": False,
        })

    def test_resource_rejects_links_non_utf8_and_oversize(self):
        server, _ = self.panel_layout()
        path = server.with_name("app.html")
        original = self.base / "original.html"
        shutil.copyfile(APP, original)
        for make in (
            lambda: path.symlink_to(APP),
            lambda: os.link(original, path),
            lambda: path.write_bytes(b"\xff"),
            lambda: path.touch(),
        ):
            with self.subTest(kind=make):
                make()
                if path.is_file() and path.stat().st_size == 0:
                    with path.open("ab") as stream:
                        stream.truncate(10 * 1024 * 1024)
                response, = self.exchange(self.request("resources/read", {"uri": URI}), server=server)
                self.assertEqual(response["error"]["code"], -32603)
                path.unlink()

    def test_open_catalog_profiles_and_provenance(self):
        self.catalog_fixture()
        self.profile("team-review.md", "<!-- INLINE_DIRECTIVE: Confirm test evidence. -->\n# Body only\n")
        self.root.joinpath("config.json").write_text('{"thinking":"alternate-effort","default_profile":"team-review"}')
        self.config.chmod(0o600)
        result = self.tool("open_codex_defaults", {}, server=SERVER)["result"]
        data = result["structuredContent"]
        self.assertIs(result["isError"], False)
        self.assertEqual(data["catalog"]["status"], "ok")
        self.assertEqual(data["catalog"]["cli_version"], "1.2.3")
        self.assertEqual(data["sources"], {"model": "codex_config", "thinking": "bridge_config",
                                          "default_profile": "bridge_config", **NEW_SOURCES})
        self.assertEqual(data["effective_defaults"], {"model": "demo-model", "thinking": "alternate-effort",
                                                     "default_profile": "team-review", **NEW_DEFAULTS})
        self.assertEqual([model["id"] for model in data["models"]], ["demo-model", "other-model"])
        self.assertIn({"value": "demo-effort", "description": "Future option"},
                      data["models"][0]["supported_reasoning_efforts"])
        self.assertEqual([profile["name"] for profile in data["profiles"]], ["default", "pr-review-loop", "team-review"])
        self.assertEqual(data["profiles"][-1]["inline_directive"], "Confirm test evidence.")
        self.assertEqual([row["file_uri"] for row in data["profiles"]],
                         [None, None, (self.profiles / "team-review.md").resolve().as_uri()])
        reopened = self.tool("app_get_defaults", {})["result"]["structuredContent"]
        self.assertEqual((data["server_version"], reopened["server_version"]), ("2.8.5", "2.8.5"))
        self.assertEqual(reopened["profiles"], data["profiles"])
        self.assertTrue(data["config_exists"])
        self.assertEqual(self.probes(), 2)
        self.assertNotIn("Body only", json.dumps(data))
        for private_value in ("demo-model", "alternate-effort", "team-review", "Confirm test evidence.", str(self.root)):
            self.assertNotIn(private_value, json.dumps(result["content"]))

    def test_online_hidden_option_and_codexless_snapshot(self):
        self.profile("team-review.md", "# Review")
        offline = self.tool("app_get_defaults", {"include_hidden": True})["result"]
        self.assertIs(offline["isError"], False)
        data = offline["structuredContent"]
        self.assertEqual(data["catalog"]["status"], "unavailable")
        self.assertEqual(data["models"], [])
        self.assertEqual(data["sources"], {"model": "unset", "thinking": "unset", "default_profile": "default", **NEW_SOURCES})
        self.assertEqual(data["effective_defaults"]["default_profile"], "default")
        self.assertEqual(data["profiles"][-1]["name"], "team-review")

        self.catalog_fixture()
        self.assertEqual(self.cached_server.read_bytes(), SERVER.read_bytes())
        options = (True, False)
        requests = [self.request("tools/call", {
            "name": "app_get_defaults", "arguments": {"include_hidden": hidden, "timeout": 5},
        }, request_id=index) for index, hidden in enumerate(options, 1)]
        replies = self.exchange(*requests, server=self.cached_server)
        for index, (hidden, reply) in enumerate(zip(options, replies, strict=True), 1):
            self.assertEqual(reply["id"], index)
            result = reply["result"]
            self.assertIs(result["isError"], False)
            data = result["structuredContent"]
            self.assertEqual(data["catalog"]["status"], "ok", data["catalog"])
            self.assertEqual((data["catalog"]["cli_source"], data["catalog"]["cli_version"]), ("CODEX_BIN", "1.2.3"))
            self.assertEqual("hidden-model" in [model["id"] for model in data["models"]], hidden)
            self.assertIs(data["include_hidden"], hidden)
        self.assertEqual(self.probes(), 2)
        requests_seen = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(sum(record.get("method") == "initialize" for record in requests_seen), 2)
        first_pages = [record["params"] for record in requests_seen
                       if record.get("method") == "model/list" and "cursor" not in record["params"]]
        self.assertEqual([params.get("includeHidden", False) for params in first_pages], list(options))

    def test_role_schema_and_sparse_patch_validation(self):
        panel = self.panel_module()
        schema = panel.TOOL_SCHEMAS["app_update_defaults"]["properties"]["role_models"]
        self.assertEqual(schema["type"], ["object", "null"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(schema["properties"]), {"planner", "coder", "reviewer"})
        for role in schema["properties"].values():
            self.assertFalse(role["additionalProperties"])
            self.assertEqual(set(role["properties"]), {"model", "thinking"})
        for patch in (False, [], {"bad": None}, {"planner": 1}, {"reviewer": []}, {"coder": {"extra": None}},
                      *({"coder": {key: item}} for key in ("model", "thinking")
                        for item in (1, True, [], "bad id", "bad\n", "中文", "x" * 129)),
                      {"planner": {"thinking": "a" * 65}}):
            with self.subTest(patch=patch), self.assertRaises(panel.InvalidParams):
                panel.validate_tool_args("app_update_defaults", {"role_models": patch})
        for patch in ({}, {"planner": {}}):
            with self.assertRaises(panel.InvalidParams):
                panel.call_tool({"name": "app_update_defaults", "arguments": {"role_models": patch}})

    def test_role_atomic_updates_sync_clears_and_receipts(self):
        self.catalog_fixture()
        roles = {"planner": {"model": "demo-model", "thinking": "high"}, "reviewer": {"thinking": "persistent"}}
        failed = self.update({"role_models": roles, "sync_codex_config": True})
        self.assertTrue(failed["isError"])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.toml.exists())
        data = self.update({"role_models": roles})["structuredContent"]
        self.assertTrue(data["receipt_verified"])
        self.assertTrue(data["receipt"]["exists"])
        self.assertEqual(data["snapshot"]["sources"]["role_models"], "bridge_config")
        data = self.tool("app_get_defaults", {})["result"]["structuredContent"]
        self.assertEqual(data["effective_defaults"]["role_models"]["planner"], roles["planner"])
        self.assertEqual(data["effective_defaults"]["role_models"]["coder"], {"model": None, "thinking": None})
        result = self.update({"role_models": {"planner": {"thinking": ""}, "coder": {}, "reviewer": {}},
                              "model": "other-model", "sync_codex_config": True})["structuredContent"]
        self.assertTrue(result["receipt_verified"])
        self.assertEqual(self.toml.read_text(), 'model = "other-model"\n')
        del roles["planner"]["thinking"]
        self.assertEqual(json.loads(self.config.read_bytes()), {"model": "other-model", "role_models": roles})
        result = self.update({"model": None, "role_models": {"planner": None, "reviewer": {"model": None}}})
        self.assertFalse(result["isError"])
        self.assertEqual(json.loads(self.config.read_bytes()), {"role_models": {"reviewer": roles["reviewer"]}})
        final = self.update({"role_models": None})["structuredContent"]
        self.assertTrue(final["receipt_verified"])
        self.assertFalse(final["receipt"]["exists"])
        self.assertEqual(final["snapshot"]["sources"]["role_models"], "default")
        self.assertEqual(self.toml.read_text(), 'model = "other-model"\n')

    def test_role_receipts_reject_stale_clears_wrong_sources_and_false_existence(self):
        panel = self.panel_module()
        roles = panel.EMPTY_ROLES | {"planner": {"model": "demo-model", "thinking": "high"}}
        fields = dict.fromkeys(panel.ALL_FIELDS) | {"role_models": roles}
        receipt = {"status": "ok", "bridge_defaults": fields, "bridge_config_observed": True,
                   "config_path": str(self.config), "exists": True}
        expected = {"role_models": {"planner": {"model": "demo-model"}}}
        self.assertTrue(panel.valid_update_receipt(receipt, 0, expected, False))
        self.assertFalse(panel.valid_update_receipt(receipt | {"exists": False}, 0, expected, False))
        for patch in (None, {"planner": None}, {"planner": {"thinking": None}}, {"planner": {"model": "other-model"}}):
            self.assertFalse(panel.valid_update_receipt(receipt, 0, {"role_models": patch}, False))
        for malformed in (None, {}, {"planner": roles["planner"]}, roles | {"extra": None},
                          roles | {"coder": {"model": None}}, roles | {"coder": {"model": "bad id", "thinking": None}},
                          panel.EMPTY_ROLES):
            invalid = receipt | {"bridge_defaults": fields | {"role_models": malformed}}
            self.assertFalse(panel.valid_update_receipt(invalid, 0, {}, False))
        codex = dict.fromkeys(panel.CODEX_FIELDS)
        effective, sources = panel.resolve_defaults(fields, codex)
        base = {"status": "ok", "models": [], "warnings": [], "bridge_defaults": fields, "codex_defaults": codex,
                "effective_defaults": effective, "sources": sources}
        for invalid in ({"sources": sources | {"role_models": "default"}}, {"sources": None},
                        {"effective_defaults": effective | {"role_models": panel.EMPTY_ROLES}}):
            with mock.patch.object(panel, "bridge_json", side_effect=[(base | invalid, 0), ({"profiles": []}, 0)]):
                self.assertEqual(panel.defaults_snapshot()["defaults_status"], "unavailable")

    def test_save_sync_mixed_updates_and_reset(self):
        original = b'# note\r\nmodel = "native-model" # keep\r\nmodel_reasoning_effort = "native-effort"\r\n[demo]\r\nvalue = 7\r\n'
        self.toml.write_bytes(original)
        self.profile("team-review.md", "# Review")
        receipt = self.update({"model": "demo-model", "thinking": "demo-effort", "default_profile": "team-review"})
        self.assertIs(receipt["isError"], False)
        self.assertEqual(receipt["structuredContent"]["snapshot"]["bridge_defaults"],
                         {"model": "demo-model", "thinking": "demo-effort", "default_profile": "team-review", **NEW_UNSET})
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.toml.read_bytes(), original)

        result = self.update({"model": "other-model", "thinking": None, "default_profile": "",
                              "sync_codex_config": True, "include_hidden": True}, server=self.cached_server)
        self.assertIs(result["isError"], False)
        details = result["structuredContent"]
        self.assertIs(details["receipt"]["codex_config_synced"], True)
        self.assertIs(details["snapshot"]["include_hidden"], True)
        self.assertEqual(json.loads(self.config.read_bytes()), {"model": "other-model"})
        synced = original.replace(b'"native-model"', b'"other-model"')
        self.assertEqual(self.toml.read_bytes(), synced)

        result = self.update({"reset_all": True}, server=self.cached_server)
        self.assertEqual(result["structuredContent"]["snapshot"]["bridge_defaults"],
                         {"model": None, "thinking": None, "default_profile": None, **NEW_UNSET})
        self.assertIs(result["structuredContent"]["receipt"]["exists"], False)
        self.assertFalse(self.config.exists())
        self.assertEqual(self.toml.read_bytes(), synced)

    def test_locale_only_tool_and_reset_preserve_language(self):
        self.catalog_fixture()
        self.profile("team-review.md", "# Review")
        original = b'model = "demo-model"\n'
        self.toml.write_bytes(original)
        for locale in ("auto", "en", "zh-CN"):
            with self.subTest(locale=locale):
                response = self.tool("app_set_ui_locale", {"ui_locale": locale})["result"]
                self.assertFalse(response["isError"])
                data = response["structuredContent"]
                self.assertEqual((data["status"], data["receipt_verified"]), ("ok", True))
                self.assertEqual((data["ui_locale"], data["effective_ui_locale"], data["source"]),
                                 (locale, locale, "bridge_config"))
                self.assertNotIn("snapshot", data)
        self.assertFalse(self.log.exists())
        panel_roles = NEW_UNSET["role_models"] | {"coder": {"model": "demo-model", "thinking": None}}
        changes = {"role_models": {"coder": {"model": "demo-model"}},
                   "model": "demo-model", "thinking": "demo-effort", "default_profile": "team-review",
                   "watch_timeout_sec": 86400, "notify_interval_sec": 14400, "max_reviewers_per_round": 20}
        update = self.update(changes)["structuredContent"]
        self.assertTrue(update["receipt_verified"])
        self.assertEqual(update["snapshot"]["bridge_defaults"], changes | {"ui_locale": "zh-CN", "role_models": panel_roles})
        self.assertEqual(update["snapshot"]["sources"]["max_reviewers_per_round"], "bridge_config")
        cleared = self.update({"max_reviewers_per_round": None})["structuredContent"]
        self.assertIsNone(cleared["snapshot"]["effective_defaults"]["max_reviewers_per_round"])
        self.update({"max_reviewers_per_round": 1})
        reset = self.update({"reset_all": True})["structuredContent"]
        self.assertTrue(reset["receipt_verified"])
        self.assertIs(reset["receipt"]["exists"], True)
        self.assertEqual(json.loads(self.config.read_bytes()), {"ui_locale": "zh-CN"})
        probes = self.probes()
        cleared = self.tool("app_set_ui_locale", {"ui_locale": None})["result"]["structuredContent"]
        self.assertEqual((cleared["ui_locale"], cleared["effective_ui_locale"], cleared["source"]),
                         (None, "auto", "default"))
        self.assertEqual(self.probes(), probes)
        self.assertFalse(self.config.exists())
        self.assertEqual(self.toml.read_bytes(), original)

    def test_corrupt_config_leaves_locale_unobserved_in_cli_and_mcp(self):
        self.root.mkdir()
        before = b'{"ui_locale":"zh-CN","watch_timeout_sec":59}'
        self.config.write_bytes(before)
        self.config.chmod(0o600)
        proc = subprocess.run([sys.executable, "-B", str(BRIDGE), "config", "set", "--ui-locale=en", "--json"],
                              env=self.env, cwd=self.base, capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 1, proc.stderr.decode())
        receipt = json.loads(proc.stdout)
        self.assertEqual(receipt["status"], "error")
        self.assertIs(receipt["bridge_config_observed"], False)
        self.assertIsNone(receipt["exists"])
        self.assertIsNone(receipt["bridge_defaults"])
        self.assertEqual(self.config.read_bytes(), before)

        result = self.tool("app_set_ui_locale", {"ui_locale": "en"})["result"]
        self.assertIs(result["isError"], True)
        data = result["structuredContent"]
        self.assertEqual(data["status"], "error")
        self.assertIs(data["receipt_verified"], False)
        self.assertEqual(set(data["receipt"]), {"status", "detail"})
        self.assertEqual(data["retry_commands"], {})
        for key in ("ui_locale", "effective_ui_locale", "source", "recovery"):
            self.assertIsNone(data[key])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.log.exists())

    def test_observed_locale_error_can_report_the_preexisting_preference(self):
        panel = self.panel_module()
        receipt = {"status": "error", "detail": "Fixture write denied", "config_path": str(self.config),
                   "bridge_config_observed": True, "exists": True,
                   "bridge_defaults": dict.fromkeys(panel.ALL_FIELDS) | NEW_UNSET | {"ui_locale": "zh-CN"}}
        with mock.patch.object(panel, "bridge_json", return_value=(receipt, 1)):
            result = panel.set_ui_locale("en")
        self.assertIs(result["isError"], True)
        data = result["structuredContent"]
        self.assertIs(data["receipt_verified"], True)
        self.assertEqual((data["ui_locale"], data["effective_ui_locale"], data["source"]),
                         ("zh-CN", "zh-CN", "bridge_config"))
        self.assertIsNone(data["recovery"])
        self.assertEqual(data["retry_commands"], {})

    def test_locale_receipt_rejects_wrong_exit_preference_and_types(self):
        panel = self.panel_module()
        base = {"status": "ok", "config_path": str(self.config), "exists": True, "bridge_config_observed": True,
                "bridge_defaults": dict.fromkeys(panel.ALL_FIELDS) | NEW_UNSET | {"ui_locale": "en"}}
        for patch, exit_code in (
            ({}, 1), ({"exists": False}, 0), ({"codex_config_synced": True}, 0),
            ({"bridge_defaults": base["bridge_defaults"] | {"ui_locale": "zh-CN"}}, 0),
            ({"bridge_defaults": base["bridge_defaults"] | {"watch_timeout_sec": 60.0}}, 0),
            ({"bridge_config_published": "true"}, 0),
            ({"bridge_config_observed": 1}, 0),
            ({"status": "error", "detail": "Fixture read failed", "bridge_config_observed": False,
              "exists": False, "bridge_defaults": dict.fromkeys(panel.ALL_FIELDS) | NEW_UNSET}, 1),
        ):
            with self.subTest(patch=patch, exit_code=exit_code), mock.patch.object(
                panel, "bridge_json", return_value=(base | patch, exit_code)
            ) as invoke:
                result = panel.call_tool({"name": "app_set_ui_locale", "arguments": {"ui_locale": "en"}})
                self.assertTrue(result["isError"])
                self.assertFalse(result["structuredContent"]["receipt_verified"])
                self.assertIsNone(result["structuredContent"]["source"])
                invoke.assert_called_once_with("config", "set", "--ui-locale=en")

    def test_partial_removal_can_return_an_absent_config(self):
        panel = self.panel_module()
        receipt = {"status": "partial", "bridge_config_published": True, "exists": False,
                   "bridge_config_observed": True,
                   "config_path": str(self.config), "detail": "Directory sync incomplete",
                   "bridge_defaults": dict.fromkeys(panel.ALL_FIELDS) | NEW_UNSET}
        with mock.patch.object(panel, "bridge_json", return_value=(receipt, 1)):
            data = panel.set_ui_locale(None)["structuredContent"]
        self.assertTrue(data["receipt_verified"])
        self.assertEqual(data["effective_ui_locale"], "auto")
        self.assertIn("--unset=ui_locale", data["retry_commands"]["bridge"])
        expected = dict.fromkeys(panel.OVERRIDE_FIELDS)
        self.assertTrue(panel.valid_update_receipt(receipt, 1, expected, False))
        self.assertFalse(panel.valid_update_receipt(receipt | {"bridge_defaults": receipt["bridge_defaults"]
                                                              | {"ui_locale": "en"}}, 1, expected, False))

    def test_invalid_arguments_and_unsafe_profiles_fail_closed(self):
        invalid_args = (
            ("app_update_defaults", {}), ("app_update_defaults", {"include_hidden": True}),
            ("app_update_defaults", {"reset_all": True, "model": None}),
            *[("app_update_defaults", {"max_reviewers_per_round": value}) for value in (True, "3", 3.5, 0, 21)],
            ("app_update_defaults", {"reset_all": True, "sync_codex_config": True}),
            ("app_update_defaults", {"other": "demo"}), ("app_update_defaults", {"model": 7}),
            ("app_update_defaults", {"thinking": "one\ntwo"}), ("app_update_defaults", {"default_profile": "\u200f"}),
            ("app_update_defaults", {"sync_codex_config": 1}), ("open_codex_defaults", {"include_hidden": "true"}),
            ("app_get_defaults", {"timeout": True}), ("app_get_defaults", {"timeout": 0.5}),
            ("app_get_defaults", {"timeout": 31}),
            ("app_update_defaults", {"watch_timeout_sec": 60.0}),
            ("app_update_defaults", {"watch_timeout_sec": True}),
            ("app_update_defaults", {"watch_timeout_sec": 86401}),
            ("app_update_defaults", {"notify_interval_sec": 59}),
            ("app_update_defaults", {"notify_interval_sec": 14401}),
            ("app_update_defaults", {"ui_locale": "en"}),
            ("app_set_ui_locale", {}), ("app_set_ui_locale", {"ui_locale": "zh"}),
            ("app_set_ui_locale", {"ui_locale": False}), ("app_set_ui_locale", {"ui_locale": "en", "other": None}),
            ("app_get_defaults", {"timeout": float("nan")}),
        )
        requests = (self.request("tools/call", {"name": name, "arguments": args})
                    for name, args in invalid_args)
        replies = self.exchange(*requests)
        self.assertEqual([reply["error"]["code"] for reply in replies], [-32602] * (len(invalid_args) - 1) + [-32700])
        self.profile("bad.md", "<!-- INLINE_DIRECTIVE: unclosed\n# Profile")
        self.profile("team-review.md", "# Review")
        (self.profiles / "linked.md").symlink_to(self.profiles / "team-review.md")
        for invalid in ({"default_profile": "bad"}, {"default_profile": "linked"}):
            with self.subTest(args=invalid):
                result = self.update(invalid, server=self.cached_server)
                self.assertIs(result["isError"], True)
                self.assertEqual(result["structuredContent"]["status"], "error")
                self.assertFalse(result["structuredContent"]["snapshot"]["config_exists"])
                self.assertFalse(self.config.exists())

    def test_sync_preflight_failure_preserves_both_config_files(self):
        before = b'{"model":"demo-model","thinking":"demo-effort"}'
        self.root.mkdir()
        self.config.write_bytes(before)
        self.config.chmod(0o600)
        invalid = b'model = "unclosed\n'
        self.toml.write_bytes(invalid)
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(out):
            code = bridge.main(["config", "set", "--model=other-model", "--unset=thinking", "--sync-codex-config", "--json"])
        self.assertEqual(code, 1)
        receipt = json.loads(out.getvalue())
        self.assertEqual(receipt["status"], "error")
        self.assertIs(receipt["bridge_config_observed"], True)
        self.assertIs(receipt["exists"], True)
        self.assertEqual(receipt["bridge_defaults"]["model"], "demo-model")
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.toml.read_bytes(), invalid)

    def test_partial_failure_refreshes_disk_state_and_supplies_recovery(self):
        self.toml.write_bytes(b'model = "native-model"\n')
        server = self.base / "test-plugin" / "mcp" / "server.py"
        server.parent.mkdir(parents=True)
        shutil.copyfile(SERVER, server)
        bridge = server.parents[1] / "skills" / PACKAGE_DIR.name / "bridge.py"
        bridge.parent.mkdir(parents=True)
        bridge.write_text(
            self.cached_bridge_import
            + "real_publish = bridge._publish_config_file\n"
            "def fail_codex_publish(directory, path, *args, **kwargs):\n"
            "    if path.name == 'config.toml':\n"
            "        raise OSError('fixture TOML publication failed')\n"
            "    return real_publish(directory, path, *args, **kwargs)\n"
            "bridge._publish_config_file = fail_codex_publish\n"
            "raise SystemExit(bridge.main())\n",
            encoding="utf-8",
        )
        data = self.update({"model": "demo-model", "sync_codex_config": True}, server=server)
        self.assertIs(data["isError"], True)
        result = data["structuredContent"]
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["receipt"]["bridge_config_published"])
        self.assertIn("fixture TOML publication failed", result["receipt"]["detail"])
        self.assertIn("config set --sync-codex-config", result["recovery"])
        self.assertEqual(result["snapshot"]["bridge_defaults"]["model"], "demo-model")
        self.assertEqual(json.loads(self.config.read_bytes()), {"model": "demo-model"})
        self.assertEqual(self.toml.read_bytes(), b'model = "native-model"\n')

    def panel_layout(self):
        root = Path(tempfile.mkdtemp(dir=self.base))
        server = root / "mcp" / "server.py"
        worker = root / "skills" / PACKAGE_DIR.name / "bridge.py"
        server.parent.mkdir()
        worker.parent.mkdir(parents=True)
        shutil.copyfile(SERVER, server)
        shutil.copyfile(self.cached_cli, worker)
        return server, root / "plugin.json"

    @staticmethod
    def panel_module(server=SERVER):
        spec = importlib.util.spec_from_file_location("panel_fixture", server)
        panel = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(panel)
        return panel

    def assert_restart(self, panel, disk):
        version = panel.VERSION
        common = {"defaults_status": "server_restart_required", "running_version": version,
                  "server_version": version, "disk_version": disk}
        with mock.patch.object(panel, "bridge_json") as invoke:
            for name in ("open_codex_defaults", "app_get_defaults", "app_update_defaults", "app_set_ui_locale"):
                args = {"ui_locale": "en"} if name == "app_set_ui_locale" else {"include_hidden": True}
                if name == "app_update_defaults":
                    args["model"] = "demo-model"
                result = panel.call_tool({"name": name, "arguments": args})
                self.assertIs(result["isError"], True)
                message = result["content"][0]["text"]
                self.assertIn("restart Antigravity", message)
                snapshot = {
                    **common, "bridge_defaults": None, "codex_defaults": None, "effective_defaults": None,
                    "sources": None, "models": [], "profiles": [], "warnings": [], "profiles_dir": None,
                    "config_path": None, "config_exists": None, "include_hidden": True,
                    "catalog": {"status": "unavailable", "reason": "server_restart_required", "detail": message,
                                "cli_source": None, "cli_version": None},
                }
                expected = snapshot
                if name in ("app_update_defaults", "app_set_ui_locale"):
                    fields = ({"snapshot": snapshot} if name == "app_update_defaults" else
                              {"ui_locale": None, "effective_ui_locale": None, "source": None})
                    expected = {**common, "status": "error", "receipt": {"status": "error", "detail": message},
                                "receipt_verified": False, "recovery": None, "retry_commands": {}, **fields}
                self.assertEqual(result["structuredContent"], expected, name)
            invoke.assert_not_called()

    def test_disk_drift_blocks_all_tools_before_any_bridge_invocation(self):
        for target in ("SERVER_PY", "BRIDGE_PY", "PLUGIN_JSON"):
            for change in ("replace", "remove", "symlink", "hardlink", "fifo"):
                with self.subTest(target=target, change=change):
                    server, manifest = self.panel_layout()
                    manifest.write_text('{"version":"2.8.5"}')
                    panel = self.panel_module(server)
                    self.assertIsNone(panel.detect_server_drift())
                    path = getattr(panel, target)
                    backup = path.with_suffix(".old")
                    if change == "hardlink":
                        os.link(path, backup)
                    else:
                        path.rename(backup)
                        if change == "replace":
                            shutil.copy2(backup, path)
                        elif change == "symlink":
                            path.symlink_to(backup)
                        elif change == "fifo":
                            os.mkfifo(path)
                    self.assert_restart(panel, None if target == "PLUGIN_JSON" and change != "replace" else "2.8.5")

    def test_manifest_presence_strict_json_version_and_size(self):
        server, manifest = self.panel_layout()
        panel = self.panel_module(server)
        self.assertIsNone(panel.detect_server_drift())
        manifest.write_text('{"version":"2.8.5"}')
        self.assert_restart(panel, "2.8.5")
        manifest.write_text('{"version":"2.8.0"}')
        self.assert_restart(self.panel_module(server), "2.8.0")
        for raw in (b'{"version":"bad","version":"2.8.5"}', b'{"version":NaN}', b"\xff", b"[" * 2000):
            with self.subTest(raw=raw[:24]):
                manifest.write_bytes(raw)
                self.assert_restart(self.panel_module(server), None)
        manifest.write_bytes(b'{"version":"2.8.5"}'.ljust(65536))
        self.assertIsNone(self.panel_module(server).detect_server_drift())
        manifest.write_bytes(manifest.read_bytes() + b" ")
        self.assert_restart(self.panel_module(server), None)

    @staticmethod
    def bridge_receipt(*args, **_subprocess_options):
        # Fault-injection cases already replace subprocess outcomes. Run the
        # unaffected commands against the real CLI parser and scratch files.
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = bridge.main([*args, "--json"])
        return json.loads(output.getvalue()), code

    def test_timeout_refreshes_once_after_an_uncertain_write(self):
        panel = self.panel_module()
        fields = {"model": "demo-model", "thinking": None, "default_profile": None, **NEW_UNSET}
        calls = [
            panel.BridgeCommandError("The Bridge command timed out."),
            ({"status": "unavailable", "reason": "cli_unavailable", "bridge_defaults": fields,
              "codex_defaults": {"model": None, "thinking": None}, "models": [],
              "sources": {"model": "bridge_config", "thinking": "none", "default_profile": "default", **NEW_SOURCES},
              "warnings": ["demo catalog warning"], "effective_defaults": {**fields, "default_profile": "default", **NEW_DEFAULTS}}, 1),
            ({"profiles": [], "config_exists": True, "warnings": ["demo profile warning"]}, 0),
        ]
        with mock.patch.object(panel, "bridge_json", side_effect=calls) as invoke:
            response = panel.update_defaults({"model": "demo-model", "thinking": None,
                                              "default_profile": "--sync-codex-config"})
        self.assertEqual(invoke.call_args_list, [
            mock.call("config", "set", "--model=demo-model", "--unset=thinking",
                      "--default-profile=--sync-codex-config", timeout=10),
            mock.call("models", "--timeout=5", timeout=10),
            mock.call("profiles"),
        ])
        self.assertTrue(response["isError"])
        data = response["structuredContent"]
        self.assertIn("timed out", data["receipt"]["detail"])
        self.assertIn("confirm what persisted", data["recovery"])
        self.assertEqual(data["snapshot"]["defaults_status"], "verified")
        self.assertEqual(data["snapshot"]["bridge_defaults"], fields)
        self.assertEqual(data["snapshot"]["warnings"], ["demo catalog warning", "demo profile warning"])

    def test_timed_out_refresh_after_save_keeps_receipt_and_withholds_unverified_defaults(self):
        panel = self.panel_module()

        def delayed_models(*args, **kwargs):
            if args[0] == "models":
                raise panel.BridgeCommandError("The Bridge command timed out.")
            return self.bridge_receipt(*args, **kwargs)

        with mock.patch.dict(os.environ, self.env, clear=True):
            with mock.patch.object(panel, "bridge_json", side_effect=delayed_models) as invoke:
                result = panel.update_defaults({"model": "demo-model"})
            self.assertEqual([call.args[0] for call in invoke.call_args_list], ["config", "models", "profiles"])
            self.assertEqual(json.loads(self.config.read_bytes()), {"model": "demo-model"})
            data = result["structuredContent"]
            self.assertFalse(result["isError"])
            self.assertEqual(data["receipt"]["status"], "ok")
            self.assertEqual(data["receipt"]["bridge_defaults"]["model"], "demo-model")
            self.assertEqual(data["snapshot"]["defaults_status"], "unavailable")
            for key in ("bridge_defaults", "codex_defaults", "effective_defaults", "sources"):
                self.assertIsNone(data["snapshot"][key])
            self.assertIn("refresh was unavailable", result["content"][0]["text"])
            with mock.patch.object(panel, "bridge_json", side_effect=self.bridge_receipt):
                offline = panel.call_tool({"name": "app_get_defaults"})
        self.assertFalse(offline["isError"])
        self.assertEqual(offline["structuredContent"]["defaults_status"], "verified")
        self.assertEqual(offline["structuredContent"]["bridge_defaults"]["model"], "demo-model")
        self.assertEqual(offline["structuredContent"]["catalog"]["status"], "unavailable")

    def test_incomplete_or_failed_models_receipt_reports_unavailable_defaults(self):
        panel = self.panel_module()
        fields = {"model": None, "thinking": None, "default_profile": None, **NEW_UNSET}
        for models, code in (
            ({"status": "unavailable"}, 1),
            ({"status": "unavailable", "reason": "invalid_bridge_config", "bridge_defaults": fields}, 1),
            ({"status": "ok", "bridge_defaults": {"model": "demo-model"}}, 0),
        ):
            with self.subTest(models=models), mock.patch.object(
                panel, "bridge_json", side_effect=[(models, code), ({"profiles": [], "config_exists": True}, 0)],
            ) as invoke:
                result = panel.call_tool({"name": "app_get_defaults"})
                self.assertTrue(result["isError"])
                self.assertEqual(result["structuredContent"]["defaults_status"], "unavailable")
                self.assertIsNone(result["structuredContent"]["sources"])
                self.assertEqual([call.args[0] for call in invoke.call_args_list], ["models", "profiles"])

    def test_models_receipt_must_agree_with_recomputed_defaults_and_sources(self):
        panel = self.panel_module()
        models = {
            "status": "ok", "bridge_defaults": {"model": "demo-model", "thinking": None, "default_profile": None, **NEW_UNSET},
            "codex_defaults": {"model": "other-model", "thinking": "demo-effort"},
            "effective_defaults": {"model": "demo-model", "thinking": "demo-effort", "default_profile": "default", **NEW_DEFAULTS},
            "sources": {"model": "bridge_config", "thinking": "codex_config", "default_profile": "default", **NEW_SOURCES},
            "models": [], "warnings": [],
        }
        for update, allowed in (
            ({}, True),
            ({"effective_defaults": {**models["effective_defaults"], "model": "other-model"}}, False),
            ({"effective_defaults": {**models["effective_defaults"], "watch_timeout_sec": 14400.0}}, False),
            ({"effective_defaults": {**models["effective_defaults"], "ui_locale": "fr"}}, False),
            ({"effective_defaults": {**models["effective_defaults"], "thinking": None}}, False),
            ({"effective_defaults": {**models["effective_defaults"], "default_profile": None}}, False),
            ({"sources": {**models["sources"], "model": "codex_config"}}, False),
            ({"sources": {**models["sources"], "thinking": "unset"}}, False),
        ):
            with self.subTest(update=update), mock.patch.object(
                panel, "bridge_json", side_effect=[(models | update, 0), ({"profiles": []}, 0)]
            ):
                result = panel.call_tool({"name": "app_get_defaults"})
                data = result["structuredContent"]
                self.assertEqual(result["isError"], not allowed)
                self.assertEqual(data["sources"], models["sources"] if allowed else None)
                self.assertEqual(data["effective_defaults"], models["effective_defaults"] if allowed else None)

    def test_stored_override_grammar_applies_to_arguments_and_receipts(self):
        panel = self.panel_module()
        fields = dict.fromkeys(panel.ALL_FIELDS) | NEW_UNSET | {"model": "demo-model", "ui_locale": "en"}
        codex = {"model": "Vendor/model name", "thinking": "Vendor effort"}
        receipt = {"status": "ok", "exists": True, "bridge_config_observed": True,
                   "bridge_defaults": fields, "config_path": str(self.config)}
        self.assertTrue(panel.valid_update_receipt(receipt, 0, {"ui_locale": "en"}, False))
        for field, value in (("model", "bad id"), ("model", "m" * 129), ("thinking", "two words"),
                             ("thinking", "t" * 65), ("default_profile", "../demo"),
                             ("default_profile", "Default"), ("default_profile", "PR-REVIEW-LOOP"),
                             ("default_profile", "demo\u200fprofile")):
            with self.subTest(field=field, value=value):
                with self.assertRaises(panel.InvalidParams):
                    panel.validate_tool_args("app_update_defaults", {field: value})
                malformed = fields | {field: value}
                self.assertFalse(panel.valid_update_receipt(receipt | {"bridge_defaults": malformed}, 0,
                                                            {"ui_locale": "en"}, False))
                effective, sources = panel.resolve_defaults(malformed, codex)
                models = {"status": "ok", "bridge_defaults": malformed, "codex_defaults": codex,
                          "effective_defaults": effective, "sources": sources, "models": [], "warnings": []}
                with mock.patch.object(panel, "bridge_json", side_effect=[(models, 0), ({}, 0)]):
                    self.assertEqual(panel.defaults_snapshot()["defaults_status"], "unavailable")

        for profile in ("default", "pr-review-loop", "Team review", "评审流程", "team\u2028review"):
            with self.subTest(profile=profile):
                panel.validate_tool_args("app_update_defaults", {"default_profile": profile})
                self.assertTrue(panel.valid_update_receipt(receipt | {"bridge_defaults": fields
                                                                       | {"default_profile": profile}},
                                                            0, {"ui_locale": "en"}, False))

        fields = dict.fromkeys(panel.ALL_FIELDS) | NEW_UNSET
        effective, sources = panel.resolve_defaults(fields, codex)
        models = {"status": "ok", "bridge_defaults": fields, "codex_defaults": codex, "effective_defaults": effective,
                  "sources": sources, "models": [], "warnings": []}
        with mock.patch.object(panel, "bridge_json", side_effect=[(models, 0), ({}, 0)]):
            data = panel.defaults_snapshot()
        self.assertEqual(data["defaults_status"], "verified")
        self.assertEqual(data["codex_defaults"], codex)

    def test_mutation_receipt_matches_requested_fields_publication_and_sync(self):
        panel = self.panel_module()
        fields = {"model": "demo-model", "thinking": None, "default_profile": None, **NEW_UNSET}
        receipt = {"status": "ok", "exists": True, "bridge_config_observed": True,
                   "bridge_defaults": fields, "config_path": str(self.config)}
        codex_flags = {"codex_config_path": str(self.toml), "codex_config_synced": True}
        publication = {"codex_config_path": str(self.toml), "codex_config_published": True,
                       "codex_config_synced": False, "detail": "Directory sync incomplete"}
        partial = {"status": "partial", "bridge_config_published": True, "detail": "Directory sync incomplete"}
        for args, flags, code, accepted, scopes in (
            ({"model": "demo-model"}, {}, 0, True, []),
            ({"sync_codex_config": True}, codex_flags, 0, True, []),
            ({"sync_codex_config": True}, publication, 0, False, []),
            ({"sync_codex_config": True}, {"codex_config_path": str(self.toml)}, 0, False, []),
            ({"sync_codex_config": True}, {**codex_flags, "codex_config_published": True}, 0, False, []),
            ({"model": "demo-model"}, codex_flags, 0, False, []),
            ({"model": "demo-model"}, {"codex_config_path": str(self.toml)}, 0, False, []),
            ({"reset_all": True}, codex_flags, 0, False, []),
            ({"reset_all": True}, {}, 0, False, []),
            ({"model": "other-model"}, {}, 0, False, []),
            ({"thinking": None}, {"bridge_defaults": {**fields, "thinking": "demo-effort"}}, 0, False, []),
            ({"model": "demo-model"}, {"bridge_config_published": True}, 0, False, []),
            ({"model": "demo-model"}, {**partial, "bridge_config_published": False}, 1, False, []),
            ({"model": "other-model"}, partial, 1, False, []),
            ({"model": "demo-model"}, {**publication, "status": "error"}, 1, False, []),
            ({"sync_codex_config": True}, {**publication, "status": "error"}, 1, True, ["codex"]),
            ({"model": "demo-model", "sync_codex_config": True}, {**publication, "status": "error"}, 1, True, ["codex"]),
            ({"sync_codex_config": True}, partial | publication, 1, False, []),
            ({"model": "demo-model", "sync_codex_config": True}, partial | publication, 1, True, ["codex"]),
            ({"model": "demo-model", "sync_codex_config": True},
             partial | {"codex_config_path": str(self.toml)}, 1, True, ["bridge", "codex"]),
            ({"model": "demo-model"}, partial, 130, True, ["bridge"]),
        ):
            with self.subTest(args=args, flags=flags), mock.patch.object(
                panel, "bridge_json", return_value=(receipt | flags, code)
            ), mock.patch.object(panel, "defaults_snapshot", return_value={"defaults_status": "verified"}) as refresh:
                result = panel.update_defaults(args)
                data = result["structuredContent"]
                refresh.assert_called_once_with(False)
                self.assertIs(data["receipt_verified"], accepted)
                self.assertEqual(data["status"], (receipt | flags)["status"] if accepted else "error")
                self.assertEqual(result["isError"], not accepted or code != 0)
                self.assertEqual(list(data["retry_commands"]), scopes)
                if not accepted:
                    self.assertEqual(set(data["receipt"]), {"status", "detail"})

    def test_sync_only_durability_failure_preserves_cli_status_and_supplies_retry(self):
        panel = self.panel_module()
        self.root.mkdir()
        self.config.write_text('{"model":"demo-model"}')
        self.config.chmod(0o600)
        self.toml.write_text('model = "native-model"\n')
        codex_info = self.codex.stat()
        fsync = os.fsync

        def fail_codex_directory_sync(fd):
            if os.path.samestat(os.fstat(fd), codex_info):
                raise OSError(errno.EIO, "fixture directory sync failure")
            fsync(fd)

        command = ["config", "set", "--sync-codex-config", "--json"]
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(out):
            with mock.patch.object(os, "fsync", side_effect=fail_codex_directory_sync):
                self.assertEqual(bridge.main(command), 1)
            receipt = json.loads(out.getvalue())
            self.assertEqual(receipt["status"], "error")
            self.assertTrue(receipt["codex_config_published"])
            self.assertEqual(self.toml.read_text(), 'model = "demo-model"\n')

            def failed_sync(*args, **kwargs):
                return (receipt, 1) if args[:2] == ("config", "set") else self.bridge_receipt(*args, **kwargs)

            with mock.patch.object(panel, "bridge_json", side_effect=failed_sync):
                result = panel.update_defaults({"sync_codex_config": True})
            data = result["structuredContent"]
            self.assertTrue(result["isError"])
            self.assertEqual(data["status"], "error")
            self.assertEqual(data["receipt"], receipt)
            self.assertIn("durability is unconfirmed", result["content"][0]["text"])
            self.assertIn("config set --sync-codex-config", data["recovery"])
            self.assertEqual(data["snapshot"]["defaults_status"], "verified")

            out.seek(0)
            out.truncate()
            self.assertEqual(bridge.main(command), 0)
            self.assertTrue(json.loads(out.getvalue())["codex_config_synced"])

    def test_partial_write_and_failed_refresh_keep_applicable_durability_guidance(self):
        panel = self.panel_module()
        self.root.mkdir()
        root_info = self.root.stat()
        self.toml.write_text('model = "native-model"\n')
        fsync = os.fsync

        def fail_bridge_directory_sync(fd):
            if os.path.samestat(os.fstat(fd), root_info):
                raise OSError(errno.EIO, "fixture Bridge directory sync failure")
            fsync(fd)

        def paired_failure(*args, **kwargs):
            if args[0] == "models":
                raise panel.BridgeCommandError("The Bridge command timed out.")
            if args[0] == "config":
                with mock.patch.object(os, "fsync", side_effect=fail_bridge_directory_sync):
                    receipt, code = self.bridge_receipt(*args, **kwargs)
                self.assertEqual(code, 1)
                return receipt, code
            return self.bridge_receipt(*args, **kwargs)

        for model, sync, guidance in (
            ("demo-model", False, "Repeat the same update to confirm durability."),
            ("other-model", True, "Use config set --sync-codex-config to retry the sync."),
        ):
            with (self.subTest(sync=sync), mock.patch.dict(os.environ, self.env, clear=True),
                  mock.patch.object(panel, "bridge_json", side_effect=paired_failure) as invoke):
                response = panel.update_defaults({"model": model, "sync_codex_config": sync})
                self.assertEqual([call.args[0] for call in invoke.call_args_list], ["config", "models", "profiles"])
                data = response["structuredContent"]
                self.assertTrue(response["isError"])
                self.assertEqual(data["status"], "partial")
                self.assertTrue(data["receipt"]["bridge_config_published"])
                self.assertFalse(data["receipt"].get("codex_config_published", False))
                self.assertEqual(json.loads(self.config.read_bytes()), {"model": model})
                self.assertEqual(self.toml.read_text(), 'model = "native-model"\n')
                self.assertEqual(data["snapshot"]["defaults_status"], "unavailable")
                self.assertTrue(data["recovery"].startswith("Refresh defaults"))
                self.assertIn(guidance, data["recovery"])
                self.assertEqual(shlex.split(data["retry_commands"]["bridge"]), [
                    sys.executable, "-B", str(panel.BRIDGE_PY), f"--bridges-dir={self.root}",
                    "config", "set", f"--model={model}", "--json",
                ])
                if sync:
                    self.assertEqual(shlex.split(data["retry_commands"]["codex"]), [
                        sys.executable, "-B", str(panel.BRIDGE_PY), f"--bridges-dir={self.root}",
                        f"--codex-home={self.codex}", "config", "set", "--sync-codex-config", "--json",
                    ])
                else:
                    self.assertNotIn("codex", data["retry_commands"])
        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch.object(panel, "bridge_json", side_effect=self.bridge_receipt)):
            fresh = panel.call_tool({"name": "app_get_defaults"})
        self.assertFalse(fresh["isError"])
        self.assertEqual(fresh["structuredContent"]["bridge_defaults"]["model"], "other-model")

    def test_bridge_retry_preserves_quoted_values_without_adding_sync(self):
        panel = self.panel_module()
        profile = "review's $(fixture); & more"
        root = self.base / "example's runtime"
        native_path = self.base / "example's codex"
        receipt = {"status": "partial", "config_path": str(root / "config.json"),
                   "codex_config_path": str(native_path / "config.toml")}
        command = ["config", "set", "--default-profile=" + profile, "--unset=thinking", "--sync-codex-config"]
        commands = panel.retry_commands(receipt, command, True)
        self.assertEqual(shlex.split(commands["bridge"]), [
            sys.executable, "-B", str(panel.BRIDGE_PY), f"--bridges-dir={root}",
            *command[:-1], "--json",
        ])
        self.assertEqual(shlex.split(commands["codex"]), [
            sys.executable, "-B", str(panel.BRIDGE_PY), f"--bridges-dir={root}",
            f"--codex-home={native_path}", "config", "set", "--sync-codex-config", "--json",
        ])

    def test_profiles_cli_absent_dir_and_directory_symlink(self):
        data = self.list_profiles("--bridges-dir", str(self.root), "--codex-home", str(self.codex))
        self.assertEqual(data["profiles_dir"], str(self.profiles))
        self.assertEqual(data["config_path"], str(self.config))
        self.assertFalse(data["config_exists"])
        self.assertEqual(data["warnings"], [])
        self.assertEqual([(row["name"], row["source"], row["valid"]) for row in data["profiles"]],
                         [("default", "builtin", True), ("pr-review-loop", "builtin", True)])
        self.assertFalse(self.root.exists())
        elsewhere = self.base / "outside"
        elsewhere.mkdir()
        (elsewhere / "outside.md").write_text("# Outside")
        self.root.mkdir()
        self.profiles.symlink_to(elsewhere)
        linked = self.list_profiles(cli=self.cached_cli)
        self.assertEqual(linked["profiles"], data["profiles"])
        self.assertTrue(linked["warnings"])

    def test_profiles_cli_classifies_custom_files(self):
        self.profile("with.md", "<!-- INLINE_DIRECTIVE: Confirm test evidence. -->\n# Body only\n")
        self.profile("without.md", "# Plain profile")
        self.profile("broken.md", "<!-- INLINE_DIRECTIVE: one\n two -->\n# Invalid")
        self.profile("blank.md", "\ufeff \u2800\n")
        self.profile("large.md", "x" * 65537)
        self.profile(".invalid.md", "# Invalid name")
        self.profile("default.md", "# Built-in shadow")
        self.profile("wrong-ext.MD", "# Unselectable")
        (self.profiles / "encoding.md").write_bytes(b"\xff")
        (self.profiles / "folder.md").mkdir()
        os.mkfifo(self.profiles / "fifo.md")
        (self.profiles / "link.md").symlink_to(self.profiles / "without.md")
        result = self.list_profiles(cli=BRIDGE)
        custom = {row["name"]: row for row in result["profiles"] if row["source"] == "custom"}
        self.assertEqual({name for name, row in custom.items() if row["valid"]}, {"with", "without"})
        for name, expected in {
            "broken": "physical line", "blank": "visible text", "large": "65536", ".invalid": "Invalid profile name",
            "default": "shadows a built-in",
            "wrong-ext": "extension", "encoding": "UTF-8", "folder": "regular", "fifo": "regular", "link": "regular",
        }.items():
            self.assertIn(expected, custom[name]["error"])
            self.assertIsNone(custom[name]["inline_directive"])
            self.assertIsNone(custom[name]["file_uri"])
        self.assertEqual(custom["without"]["file_uri"], (self.profiles / "without.md").resolve().as_uri())
        self.assertEqual(custom["with"]["inline_directive"], "Confirm test evidence.")
        self.assertIsNone(custom["without"]["inline_directive"])
        self.assertNotIn("Body only", json.dumps(result))

    def test_profile_aliases_even_on_case_insensitive_filesystems(self):
        self.profiles.mkdir(parents=True)
        # Some filesystems coalesce these names on creation. Exercise enumeration
        # with the exact directory entries a case-sensitive filesystem can return.
        filenames = ["Straße.md", "STRASSE.MD", "Café.md", "Cafe\u0301.md", "case.md", "CASE.md"]
        args = argparse.Namespace(bridges_dir=str(self.root), codex_home=str(self.codex), json=True)
        out = io.StringIO()
        entries = contextlib.nullcontext(iter(SimpleNamespace(name=name) for name in filenames))
        with mock.patch.object(bridge.os, "scandir", return_value=entries), contextlib.redirect_stdout(out):
            self.assertEqual(bridge.cmd_profiles(args), 0)
        rows = [row for row in json.loads(out.getvalue())["profiles"] if row["source"] == "custom"]
        self.assertEqual(len(rows), len(filenames))
        self.assertTrue(all(not row["valid"] and "alias collision" in row["error"] for row in rows))

    def test_profile_discovery_stops_at_entry_or_candidate_limit(self):
        self.profiles.mkdir(parents=True)
        args = argparse.Namespace(bridges_dir=str(self.root), codex_home=str(self.codex), json=True)
        for pattern, entry_limit, candidate_limit, consumed, warning in (
            ("demo-{}.txt", 4, 2, 5, "more than 4 directory entries"),
            ("demo-{}.MD", 9, 3, 4, "more than 3 Markdown candidates"),
        ):
            with self.subTest(pattern=pattern):
                inspected = []

                def scan(fd):
                    self.assertIsInstance(fd, int)
                    self.assertTrue(os.path.samestat(os.fstat(fd), self.profiles.stat()))

                    def entries():
                        for index in range(20):
                            inspected.append(index)
                            yield SimpleNamespace(name=pattern.format(index))

                    return contextlib.nullcontext(entries())

                out = io.StringIO()
                with (mock.patch.object(bridge.os, "scandir", side_effect=scan),
                      mock.patch.multiple(bridge, PROFILE_DISCOVERY_ENTRY_LIMIT=entry_limit,
                                          PROFILE_DISCOVERY_CANDIDATE_LIMIT=candidate_limit),
                      contextlib.redirect_stdout(out)):
                    self.assertEqual(bridge.cmd_profiles(args), 0)
                receipt = json.loads(out.getvalue())
                self.assertEqual(len(inspected), consumed)
                self.assertEqual([row["source"] for row in receipt["profiles"]], ["builtin", "builtin"])
                self.assertIn(warning, receipt["warnings"][0])

    def test_profile_discovery_refuses_oversized_escaped_receipt_atomically(self):
        directive = "🍋" * 400
        for index in range(64):
            self.profile(f"demo-{index:02d}.md", f"<!-- INLINE_DIRECTIVE: {directive} -->\n# Demo\n")
        receipt = self.list_profiles(cli=self.cached_cli)
        self.assertEqual([row["source"] for row in receipt["profiles"]], ["builtin", "builtin"])
        self.assertIn("exceed 256 KiB", receipt["warnings"][0])
        result = self.tool("app_get_defaults", {}, server=self.cached_server)["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"]["profiles"], receipt["profiles"])
        self.assertEqual(result["structuredContent"]["warnings"], receipt["warnings"])

    def test_selected_profile_remains_readable_and_repairable_above_discovery_limit(self):
        self.profile("team-review.md", "# Selected workflow")
        self.profile("other-review.md", "# Replacement workflow")
        self.config.write_text('{"default_profile":"team-review"}')
        self.config.chmod(0o600)

        def invoke(*arguments, code=0):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(bridge.main([*arguments, "--json"]), code)
            return json.loads(out.getvalue())

        original_scan = os.scandir
        profiles_info = self.profiles.stat()
        counts = []

        @contextlib.contextmanager
        def counted_scan(fd):
            self.assertIsInstance(fd, int)
            self.assertTrue(os.path.samestat(os.fstat(fd), profiles_info))
            index = len(counts)
            counts.append(0)
            with original_scan(fd) as entries:
                def stream():
                    for entry in entries:
                        counts[index] += 1
                        yield entry
                yield stream()

        with (mock.patch.dict(os.environ, self.env, clear=True),
              mock.patch.object(bridge, "PROFILE_DISCOVERY_ENTRY_LIMIT", 3)):
            for count in (2, 3, 5):
                with self.subTest(entries=count):
                    for index in range(count - 2):
                        (self.profiles / f"demo-{index}.txt").touch()
                    counts.clear()
                    with mock.patch.object(bridge.os, "scandir", side_effect=counted_scan):
                        listed = invoke("profiles")
                    self.assertEqual(counts, [min(count, 4)])
                    self.assertTrue(listed["config_exists"])
                    if count <= 3:
                        self.assertEqual(len(listed["profiles"]), 4)
                        self.assertEqual(listed["warnings"], [])
                    else:
                        self.assertEqual([row["source"] for row in listed["profiles"]], ["builtin", "builtin"])
                        self.assertIn("more than 3 directory entries", listed["warnings"][0])
            self.assertEqual(invoke("models", code=1)["bridge_defaults"]["default_profile"], "team-review")
            changed = invoke("config", "set", "--default-profile=other-review")
            self.assertEqual(changed["bridge_defaults"]["default_profile"], "other-review")
            cleared = invoke("config", "unset", "--default-profile")
            self.assertIsNone(cleared["bridge_defaults"]["default_profile"])

    def test_profile_listing_checks_config_name_schema_and_file_safety(self):
        self.root.mkdir()
        args = argparse.Namespace(bridges_dir=str(self.root), codex_home=str(self.codex), json=True)
        for text, mode, expected_warning in (
            ('{"default_profile":"reserved-name"}', 0o600, None),
            ('{"default_profile":"Default"}', 0o600, "aliases a reserved built-in name"),
            ('{"default_profile":null}', 0o600, "Invalid profile name"),
            ('{"default_profile":"team-review","model":false}', 0o600, "model must be an ASCII model ID"),
            ('{"default_profile":"team-review","default_profile":"other"}', 0o600, "invalid JSON"),
            ('{"default_profile":"team-review"}', 0o644, "mode 0600"),
        ):
            with self.subTest(text=text, mode=mode):
                self.config.write_text(text)
                self.config.chmod(mode)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(bridge.cmd_profiles(args), 0)
                listed = json.loads(out.getvalue())
                self.assertTrue(listed["config_exists"])
                if expected_warning is None:
                    self.assertEqual(listed["warnings"], [])
                else:
                    self.assertIn(expected_warning, listed["warnings"][0])

    def test_cli_stdout_limit_reaps_worker_without_reading_remaining_output(self):
        panel = self.panel_module()
        script = self.base / "worker.py"
        marker = self.base / "worker.pid"
        completed = self.base / "completed-output"
        script.write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text(str(os.getpid()))\n"
            "mode, limit = sys.argv[1], int(sys.argv[2])\n"
            "sys.stderr.write('fixture diagnostic')\n"
            "opening, closing = b'{\"data\":\"', b'\"}' + bytes([10])\n"
            "stream = sys.stdout.buffer\n"
            "stream.write(opening)\n"
            "if mode == 'oversize':\n"
            "    for _ in range(48):\n"
            "        stream.write(b'x' * 65536)\n"
            "else:\n"
            "    stream.write(b'x' * (limit - len(opening) - len(closing)))\n"
            "stream.write(closing)\n"
            "stream.flush()\n"
            f"Path({str(completed)!r}).touch()\n"
            "sys.exit(1)\n",
        )
        with mock.patch.object(panel, "BRIDGE_PY", script):
            with self.assertRaisesRegex(panel.BridgeCommandError, "exceeded 512 KiB"):
                panel.bridge_json("oversize", str(panel.CLI_STDOUT_LIMIT))
            with self.assertRaises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)
            self.assertFalse(completed.exists())

            receipt, code = panel.bridge_json("at-limit", str(panel.CLI_STDOUT_LIMIT))
            self.assertEqual(code, 1)
            self.assertEqual(len(receipt["data"]), panel.CLI_STDOUT_LIMIT - len(b'{"data":""}\n'))
            self.assertTrue(completed.exists())

    def test_cli_deadline_reaps_worker_during_read_and_after_stdout_eof(self):
        panel = self.panel_module()
        script = self.base / "worker.py"
        script.write_text(
            "import os, sys, time\n"
            "from pathlib import Path\n"
            "print('{}', flush=True)\n"
            "if sys.argv[1] == 'close-stdout':\n"
            "    os.close(1)\n"
            "Path(sys.argv[2]).write_text(str(os.getpid()))\n"
            "time.sleep(30)\n",
        )
        def assert_deadline(mode):
            marker = self.base / (mode + ".pid")
            with self.assertRaisesRegex(panel.BridgeCommandError, "timed out"):
                panel.bridge_json(mode, str(marker), timeout=0.5)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(marker.read_text()), 0)
            marker.unlink()

        # Use separate PID files and keep each child's original timeout.
        with (mock.patch.object(panel, "BRIDGE_PY", script), ThreadPoolExecutor(2) as pool):
            runs = {mode: pool.submit(assert_deadline, mode) for mode in ("open-stdout", "close-stdout")}
            for mode, run in runs.items():
                with self.subTest(mode=mode):
                    run.result()

    def test_final_tool_result_limit_accounts_for_json_escaping(self):
        panel = self.panel_module()
        data = {"large": "🍋" * (panel.TOOL_RESULT_LIMIT // 10)}
        self.assertLess(len(json.dumps(data, ensure_ascii=False).encode()), panel.TOOL_RESULT_LIMIT)
        self.assertFalse(panel.result("Fixture", {"small": "demo-model"})["isError"])
        result = panel.result("Fixture", data)
        self.assertTrue(result["isError"])
        self.assertIn("exceeded 1 MiB", result["content"][0]["text"])
        self.assertLess(len(json.dumps(result)), panel.TOOL_RESULT_LIMIT)

    def test_static_manifest_bundle_safety_and_notices(self):
        manifest = json.loads((ROOT / "mcp_config.json").read_bytes())
        self.assertEqual(manifest, {"mcpServers": {"defaults": {
            "command": "python3", "args": ["-B", "${PLUGIN_ROOT}/mcp/server.py"],
        }}})
        raw = APP.read_bytes()
        self.assertLess(len(raw), 10 * 1024 * 1024)
        html = raw.decode("utf-8")
        self.assertIn('<meta name="color-scheme" content="light dark">', html)
        parser = BundleParser()
        parser.feed(html)
        tags = [name for name, _ in parser.tags]
        self.assertEqual(tags.count("h1"), 1)
        for tag in ("main", "form", "dialog", "script", "style", "progress"):
            self.assertIn(tag, tags)
        roles = [attrs["role"] for _, attrs in parser.tags if "role" in attrs]
        self.assertCountEqual(roles, ["status"] * 5 + ["group", "alert"])
        reviewer_status = [(tag, attrs) for tag, attrs in parser.tags if attrs.get("id") == "reviewer-validation-status"]
        self.assertEqual(reviewer_status, [
            ("p", {"id": "reviewer-validation-status", "class": "visually-hidden", "role": "status"}),
        ])
        for _, attrs in parser.tags:
            for attr in ("src", "href", "srcset", "action", "poster"):
                self.assertNotRegex(attrs.get(attr, ""), r"(?i)(?:https?:)?//")
        self.assertEqual(len(re.findall(r"</script\s*>", html, re.I)), 1)
        self.assertNotRegex(html, r"\b(?:fetch\s*\(|XMLHttpRequest\b|localStorage\b|sessionStorage\b)")
        source = (ROOT / "mcp/ui/src/app.js").read_text()
        for symbol in ("app-with-deps", "applyDocumentTheme", "applyHostStyleVariables", "applyHostFonts",
                       "updateModelContext", "getHostCapabilities"):
            self.assertTrue(symbol in source and symbol in html, symbol)
        script = html.split("<script>", 1)[1]
        for method in ("updateModelContext", "getHostCapabilities", "callServerTool"):
            self.assertTrue(method in script, method)
        self.assertRegex(html, r"(?s)<!--\s+Built with.*?Third-party notices.*?Apache License.*?Colin McDonnell.*?"
                               r"Jeremy Danyow.*?Douglas Christopher Wilson.*?-->")

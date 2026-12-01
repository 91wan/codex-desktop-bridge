"""Isolated acceptance for the Desktop project catalog and first-message handshake."""

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

from _loader import bridge


def response(text):
    return {
        "type": "response_item",
        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
    }


def event(kind, **payload):
    return {"type": "event_msg", "payload": {"type": kind, **payload}}


def wire(*items):
    return "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items).encode()


def file_image(path):
    info = path.stat()
    return path.read_bytes(), info.st_ino, info.st_mtime_ns, info.st_ctime_ns


class DesktopHandshakeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.home = self.base / "home"
        self.codex = self.home / ".codex"
        self.codex.mkdir(parents=True)
        self.runtime = self.base / "runtime"
        self.repo = self.base / "项目 #&? $(example) 'workspace'"
        self.repo.mkdir()
        self.db = self.codex / "state_5.sqlite"
        self.slot = self.runtime / "projects" / "work" / "state.json"
        self.bundle = self.base / "Applications" / "ChatGPT.app"
        binary = self.bundle / bridge.DESKTOP_CLI_LOCATIONS[0]
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
        binary.chmod(0o700)
        for patch in (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_BIN": str(binary)}),
            mock.patch.object(bridge, "DESKTOP_APP_BUNDLES", (self.bundle,)),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.seed_catalog()

    @contextlib.contextmanager
    def connection(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            yield conn

    def seed_catalog(self, *, catalog=True, project_id=True, attached=True):
        self.db.unlink(missing_ok=True)
        with self.connection() as conn:
            fields = [
                "id TEXT PRIMARY KEY", "name TEXT", "title TEXT", "rollout_path TEXT", "updated_at INTEGER",
                "created_at_ms INTEGER", "originator TEXT", "source TEXT", "cwd TEXT",
                "first_user_message TEXT", "archived INTEGER",
            ]
            if project_id:
                fields.append("project_id TEXT")
            if attached:
                fields.append("attached_thread_parent_id TEXT")
            conn.execute(f"CREATE TABLE threads ({', '.join(fields)})")
            if catalog:
                conn.execute("CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, position INTEGER)")
                conn.execute("CREATE TABLE project_roots(project_id TEXT, path TEXT, position INTEGER)")
                conn.execute("INSERT INTO projects VALUES ('alpha', 'Example', 2)")
                conn.execute("INSERT INTO project_roots VALUES ('alpha', ?, 1)", (str(self.repo),))
        self.project_id = project_id
        self.attached = attached

    def put_project(self, project_id, name, position, *roots):
        with self.connection() as conn:
            conn.execute("INSERT INTO projects VALUES (?, ?, ?)", (project_id, name, position))
            conn.executemany(
                "INSERT INTO project_roots VALUES (?, ?, ?)",
                [(project_id, str(path), order) for order, path in roots],
            )

    def rollout(self, thread_id, day=None):
        day = day or dt.date.today()
        return self.codex / "sessions" / day.strftime("%Y/%m/%d") / f"rollout-{day}T00-00-00-{thread_id}.jsonl"

    def session_meta(self, thread_id, cwd=None):
        return {"type": "session_meta", "payload": {
            "id": thread_id, "cwd": str(cwd or self.repo), "source": "vscode", "originator": "Codex Desktop",
        }}

    def desktop_startup(self, thread_id, prompt):
        # Codex Desktop 0.171.0 startup, with synthetic IDs, paths, tool declarations and message text.
        turn_id = "synthetic-first-turn"
        cwd = str(self.repo)

        def message(role, texts, kinds, provenance=None):
            metadata = {"turn_id": turn_id, "content_item_kinds": kinds}
            if provenance is not None:
                metadata["content_item_metadata"] = [{"provenance": item} for item in provenance]
            return {"type": "response_item", "payload": {
                "type": "message", "role": role,
                "content": [{"type": "input_text", "text": text} for text in texts],
                "internal_chat_message_metadata_passthrough": metadata,
            }}

        session = self.session_meta(thread_id)
        session["payload"]["cli_version"] = "0.171.0-alpha.13.2"
        environment = (
            '<environment_context><environments><environment id="local" primary="true">'
            f"<cwd>{escape(cwd)}</cwd><shell>zsh</shell></environment></environments></environment_context>"
        )
        return [
            session,
            event("task_started", turn_id=turn_id, root_turn_id=turn_id),
            {"type": "response_item", "payload": {
                "type": "additional_tools", "role": "developer",
                "tools": [{"type": "function", "name": "synthetic_tool"}],
            }},
            message("developer", ["Synthetic base instructions"], ["model.base_instructions"]),
            message("developer", ["Synthetic developer settings"], ["generic.developer_instructions"]),
            message("developer", ["Synthetic role instructions"], ["multi_agent.role_instructions"]),
            message("developer", ["Synthetic collaboration mode"], ["multi_agent.mode_instructions"]),
            message(
                "user", ["Synthetic repository instructions", environment],
                ["agents_md.instructions", "environments.environment_context"],
                [{"type": "agents_md"}, {"type": "harness", "hook": False}],
            ),
            {"type": "world_state", "payload": {"type": "full", "state": {}}},
            {"type": "turn_context", "payload": {"turn_id": turn_id, "cwd": cwd}},
            event("thread_settings_applied", thread_id=thread_id, thread_settings={}),
            message(
                "developer", ["Synthetic client time"], ["additional_content.codex_apps_client_time_context"],
                [{"type": "harness"}],
            ),
            message("user", [prompt], ["user.text"], [{"type": "user"}]),
        ]

    def write_rollout(self, path, thread_id, *items, cwd=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(wire(self.session_meta(thread_id, cwd), *items))

    def put_thread(
        self, prompt, *, thread_id=None, path=None, created=2_000_000_000_000, cwd=None, project_id=None,
        source="vscode", originator="Codex Desktop", archived=0, attached=None, messages=None,
        write=True, connection=None,
    ):
        thread_id = thread_id or str(uuid.uuid4())
        path = path or self.rollout(thread_id)
        cwd = cwd or self.repo
        if write:
            self.write_rollout(path, thread_id, *(messages if messages is not None else [response(prompt)]), cwd=cwd)
        row = {
            "id": thread_id, "name": "Example chat", "title": "Synthetic chat", "rollout_path": str(path),
            "updated_at": created // 1000, "created_at_ms": created, "archived": archived,
            "source": source, "originator": originator, "cwd": str(cwd), "first_user_message": prompt,
        }
        if self.project_id:
            row["project_id"] = project_id
        if self.attached:
            row["attached_thread_parent_id"] = attached
        with self.connection() if connection is None else connection as conn:
            conn.execute(f"INSERT INTO threads ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))
        return thread_id, path

    def cli(self, command, *args, launcher=None, home=None, runtime=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        subprocesses = []

        def run(argv, **kwargs):
            subprocesses.append((argv, kwargs))
            if launcher and argv[:2] == ["/usr/bin/open", "-a"] and len(argv) == 4:
                return launcher(argv[3])
            return subprocess.CompletedProcess(argv, 1)

        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
                mock.patch.object(bridge.subprocess, "run", side_effect=run), \
                mock.patch.object(bridge.subprocess, "Popen", side_effect=AssertionError("unexpected subprocess")) as popen:
            rc = bridge.main([
                "--codex-home", str(home or self.codex), "--bridges-dir", str(runtime or self.runtime),
                command, *args, "--json",
            ])
        popen.assert_not_called()
        if launcher is None:
            self.assertEqual(subprocesses, [], "Neither Desktop launch nor queue was authorized in this test")
        for argv, kwargs in subprocesses:
            self.assertEqual(argv[:3], ["/usr/bin/open", "-a", str(self.bundle)])
            self.assertEqual(len(argv), 4)
            self.assertFalse(kwargs.get("shell", False))
        self.assertTrue(stdout.getvalue(), stderr.getvalue())
        return rc, json.loads(stdout.getvalue()), stderr.getvalue()

    def new(self, *args, target=("--codex-project-id", "alpha"), key="work", **options):
        return self.cli("new-task", *target, "--project", key, *args, **options)

    def request(self, *, target=("--codex-project-id", "alpha")):
        rc, payload, _ = self.new(target=target)
        self.assertEqual((rc, payload["status"]), (0, "awaiting_user"))
        return payload

    def attach(self, request, thread_id, *, key="work", target=("--codex-project-id", "alpha")):
        return self.new(
            "--attach-thread", thread_id, "--request-id", request["request_id"],
            "--created-after", str(request["requested_at_ms"]), target=target, key=key,
        )

    def assert_need_manual(self, result):
        rc, payload, stderr = result
        self.assertEqual((rc, payload["status"]), (1, "needs_manual_bind"), stderr)
        self.assertTrue(payload["reason"])
        self.assertFalse(self.slot.exists())
        return payload

    @staticmethod
    def opened(url):
        return subprocess.CompletedProcess(["/usr/bin/open"], 0)

    def test_catalog_preserves_order_duplicate_names_roots_and_membership(self):
        alias = self.base / "workspace-alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        missing = self.base / "missing"
        second = self.base / "second"
        second.mkdir()
        self.put_project("zeta", "Example", 0, (7, missing), (1, second))
        self.put_project("beta", "Rootless", 2)
        with self.connection() as conn:
            conn.execute("INSERT INTO project_roots VALUES ('alpha', ?, 3)", (str(alias),))
            conn.execute("INSERT INTO project_roots VALUES ('alpha', ?, 4)", ("bad\0root",))
        self.put_thread("explicit beta", project_id="beta", cwd=self.repo, write=False)
        self.put_thread("explicit zeta", project_id="zeta", cwd=self.repo, write=False)
        self.put_thread("legacy same directory", cwd=alias, write=False)
        self.put_thread("active other client", cwd=self.repo, source="chatgpt", write=False)
        self.put_thread("active CLI", cwd=second, source="cli", write=False)
        self.put_thread("unrelated explicit membership", project_id="unknown", cwd=self.repo, write=False)
        self.put_thread("archived", cwd=self.repo, archived=1, write=False)
        self.put_thread("attached", cwd=self.repo, attached=str(uuid.uuid4()), write=False)
        self.put_thread("exec", cwd=self.repo, source="exec", write=False)
        self.put_thread("subdir", cwd=self.repo / "nested", write=False)
        before = file_image(self.db)
        rc, projects, _ = self.cli("projects")
        self.assertEqual(rc, 0)
        self.assertEqual([(p["id"], p["name"], p["active_thread_count"]) for p in projects], [
            ("zeta", "Example", 2), ("alpha", "Example", 2), ("beta", "Rootless", 1),
        ])
        first, alpha, rootless = projects
        self.assertEqual([root["position"] for root in first["roots"]], [1, 7])
        self.assertFalse(first["roots"][1]["exists"])
        self.assertEqual(alpha["roots"][1]["canonical_path"], str(self.repo))
        self.assertFalse(alpha["roots"][2]["exists"])
        self.assertIsNone(alpha["roots"][2]["canonical_path"])
        self.assertEqual(rootless["roots"], [])
        self.assertEqual(file_image(self.db), before)
        self.assertEqual(sorted(self.codex.iterdir()), [self.db])
        self.assertFalse(self.runtime.exists())

    def test_catalog_handles_absent_project_and_attached_columns(self):
        self.seed_catalog(project_id=False, attached=False)
        self.put_thread("legacy atlas", source="atlas", write=False)
        rc, projects, _ = self.cli("projects")
        self.assertEqual(rc, 0)
        self.assertEqual(projects[0]["active_thread_count"], 1)

    def test_catalog_reports_missing_schema_and_unstable_and_corrupt_db_as_json(self):
        self.seed_catalog(catalog=False)
        self.put_thread("local", write=False)
        rc, payload, _ = self.cli("projects")
        self.assertEqual((rc, payload["reason"]), (1, "schema_unavailable"))
        self.assertFalse(payload.get("projects"))
        self.seed_catalog()
        old = file_image(self.db)
        with mock.patch.object(bridge, "_copy_sqlite_snapshot", return_value=False):
            rc, payload, _ = self.cli("projects")
        self.assertEqual((rc, payload["reason"]), (1, "snapshot_busy"))
        self.assertEqual(file_image(self.db), old)
        self.db.write_bytes(b"invalid synthetic SQLite")
        rc, payload, _ = self.cli("projects")
        self.assertEqual((rc, payload["reason"]), (1, "corrupt"))
        self.db.unlink()
        rc, payload, _ = self.cli("projects")
        self.assertEqual((rc, payload["reason"]), (1, "missing"))
        self.assertFalse(self.runtime.exists())

    def test_awaiting_user_generates_encoded_different_nonces_and_performs_no_writes(self):
        before = file_image(self.db)
        first, second = self.request(), self.request()
        self.assertRegex(first["request_id"], r"^[0-9a-f]{32}$")
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.assertGreater(first["requested_at_ms"], 0)
        self.assertEqual(first["prompt"].splitlines()[0], f"[CODEX-BRIDGE-NEW:{first['request_id']}]")
        url = urlsplit(first["url"])
        self.assertEqual((url.scheme, url.netloc, url.path), ("codex", "threads", "/new"))
        self.assertEqual(parse_qs(url.query), {"path": [str(self.repo)], "prompt": [first["prompt"]]})
        self.assertEqual(file_image(self.db), before)
        self.assertFalse(self.runtime.exists())

    def test_selectors_reject_duplicate_names_and_require_explicit_existing_root(self):
        self.put_project("beta", "Example", 3)
        self.put_project("gamma", "Multi", 4, (1, self.repo), (2, self.base / "missing"))
        rc, payload, _ = self.new(target=("--codex-project", "Example"))
        self.assertEqual(rc, 1)
        self.assertEqual({project["id"] for project in payload["candidates"]}, {"alpha", "beta"})
        for target, args in (
            (("--codex-project-id", "beta"), ()),
            (("--codex-project-id", "gamma"), ()),
            (("--codex-project-id", "gamma"), ("--root", str(self.base / "missing"))),
            (("--cwd", str(self.repo)), ("--root", str(self.repo))),
        ):
            with self.subTest(target=target, options=args):
                rc, payload, _ = self.new(*args, target=target)
                self.assertEqual(rc, 1)
                self.assertTrue(payload["reason"])
        rc, payload, _ = self.new("--root", str(self.repo), target=("--codex-project-id", "gamma"))
        self.assertEqual((rc, payload["status"]), (0, "awaiting_user"))
        self.assertIn("shared", json.dumps(payload).lower())
        unregistered = self.base / "unregistered"
        unregistered.mkdir()
        rc, payload, _ = self.new(target=("--cwd", str(unregistered)))
        self.assertEqual((rc, payload["status"]), (0, "awaiting_user"))
        self.assertIn("register", json.dumps(payload).lower())
        self.assertFalse(self.runtime.exists())

    def test_open_uses_only_verified_app_argv_and_checks_effective_home(self):
        urls = []

        def launch(url):
            urls.append(url)
            return self.opened(url)

        rc, payload, _ = self.new("--open", launcher=launch)
        self.assertEqual(rc, 0)
        self.assertEqual(urls, [payload["url"]])
        self.assertEqual(parse_qs(urlsplit(urls[0]).query)["path"], [str(self.repo)])
        alternate = self.base / "alternate-codex"
        alternate.mkdir()
        self.assertEqual(self.new("--open", home=alternate)[0], 1)
        with mock.patch.object(bridge, "DESKTOP_APP_BUNDLES", (self.base / "absent.app",)):
            self.assertEqual(self.new("--open")[0], 1)
        self.assertFalse(self.runtime.exists())

    def test_invalid_options_and_runtime_paths_do_not_launch_or_create_state(self):
        for args in (
            ("--timeout", "1"), ("--wait", "--timeout", "0"), ("--wait", "--timeout", "-1"),
            ("--wait", "--timeout", "nan"), ("--wait", "--timeout", "inf"),
            ("--request-id", "a" * 32), ("--attach-thread", str(uuid.uuid4())),
        ):
            with self.subTest(args=args):
                rc, payload, _ = self.new(*args)
                self.assertEqual(rc, 1)
                self.assertTrue(payload["reason"])
        self.assertEqual(self.new("--open", runtime=self.repo / "managed")[0], 1)
        self.assertEqual(self.new("--open", key="../outside")[0], 1)
        self.assertFalse(self.runtime.exists())
        self.assertFalse((self.repo / "managed").exists())

    def test_attach_proves_paginated_first_message_and_project_id(self):
        proof = self.request()
        prompt = proof["prompt"]
        context = response(
            f'<environment_context><environments><environment id="local" primary="true">'
            f"<cwd>{escape(str(self.repo))}</cwd></environment></environments></environment_context>"
        )
        context["payload"]["internal_chat_message_metadata_passthrough"] = {
            "turn_id": "fixture-first",
            "content_item_kinds": ["environments.environment_context"],
        }
        first_input = response(prompt)
        first_input["payload"]["internal_chat_message_metadata_passthrough"] = {
            "turn_id": "fixture-first",
            "content_item_kinds": ["user.text"],
        }
        messages = [
            event("thread_settings_applied"),
            event("task_started", turn_id="fixture-first"),
            event("token_count"),
            response(f"<environment_context>\n  <cwd>{escape(str(self.repo))}</cwd>\n  <shell>zsh</shell>\n</environment_context>"),
            context,
            first_input,
        ]
        tid, path = self.put_thread(prompt, project_id="alpha", messages=messages, created=proof["requested_at_ms"])
        before = {file: file_image(file) for file in (self.db, path)}
        rc, payload, _ = self.attach(proof, tid)
        self.assertEqual((rc, payload["status"]), (0, "bound"))
        state = json.loads(self.slot.read_bytes())
        self.assertEqual((state["thread_id"], state["codex_home"], state["repo_path"], state["rollout_path"]),
                         (tid, str(self.codex), str(self.repo), str(path)))
        self.assertEqual({file: file_image(file) for file in before}, before)
        self.assertFalse((self.codex / "queue_1.sqlite").exists())

    def test_attach_proves_desktop_startup_before_first_user_input(self):
        proof = self.request()
        prompt = proof["prompt"]
        for omitted in ((), (3,), (8,), (3, 8)):
            with self.subTest(omitted_records=omitted):
                tid, path = self.put_thread(prompt, project_id="alpha", write=False)
                records = self.desktop_startup(tid, prompt)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(wire(*[
                    record for number, record in enumerate(records, start=1) if number not in omitted
                ]))
                rc, payload, _ = self.attach(proof, tid, key=f"startup-{len(omitted)}-{sum(omitted)}")
                self.assertEqual((rc, payload["status"]), (0, "bound"), payload)
                self.assertEqual(payload["thread_id"], tid)

    def test_rollout_rejects_invalid_additional_tools_before_user_input(self):
        marker = "[CODEX-BRIDGE-NEW:" + "a" * 32 + "]"
        tid = str(uuid.uuid4())
        records = self.desktop_startup(tid, marker)
        for fields in (
            {"role": "user", "tools": []},
            {"role": "system", "tools": []},
            {"tools": []},
            {"role": "developer"},
            {"role": "developer", "tools": {}},
            {"role": "developer", "tools": None},
        ):
            with self.subTest(fields=fields):
                records[2] = {"type": "response_item", "payload": {"type": "additional_tools", **fields}}
                result = bridge._rollout_first_nonce(io.BytesIO(wire(*records)), tid, marker, str(self.repo))
                self.assertEqual(result, "rejected")

    def test_rollout_rejects_unverified_startup_user_items(self):
        marker = "[CODEX-BRIDGE-NEW:" + "a" * 32 + "]"
        other_marker = "[CODEX-BRIDGE-NEW:" + "b" * 32 + "]"
        tid = str(uuid.uuid4())
        records = self.desktop_startup(tid, marker)
        startup = records[7]["payload"]
        agents, environment = startup["content"]
        metadata = startup["internal_chat_message_metadata_passthrough"]
        agents_kind, environment_kind = metadata["content_item_kinds"]
        agents_provenance, harness_provenance = metadata["content_item_metadata"]
        user_provenance = {"provenance": {"type": "user"}}
        wrong_cwd = {**environment, "text": environment["text"].replace(
            escape(str(self.repo)), escape(str(self.base)),
        )}
        injected_environment = {**environment, "text": (
            f"<environment_context><cwd>{escape(str(self.repo))}</cwd>"
            f"<status>failed</status><error>{marker}</error></environment_context>"
        )}
        missing_metadata = object()
        for name, content, kinds, provenance in (
            ("missing AGENTS metadata", [agents, environment], [agents_kind, environment_kind], missing_metadata),
            ("null metadata", [agents, environment], [agents_kind, environment_kind], None),
            ("metadata not a list", [agents, environment], [agents_kind, environment_kind], {}),
            ("unaligned metadata", [agents, environment], [agents_kind, environment_kind], [agents_provenance]),
            ("metadata entry not a dict", [agents, environment], [agents_kind, environment_kind],
             [None, harness_provenance]),
            ("AGENTS missing provenance", [agents, environment], [agents_kind, environment_kind],
             [{}, harness_provenance]),
            ("provenance not a dict", [agents, environment], [agents_kind, environment_kind],
             [{"provenance": "agents_md"}, harness_provenance]),
            ("AGENTS claiming user provenance", [agents, environment], [agents_kind, environment_kind],
             [user_provenance, harness_provenance]),
            ("unlabelled AGENTS", [agents], [], [agents_provenance]),
            ("AGENTS nonce", [{**agents, "text": "Quoted " + marker}, environment],
             [agents_kind, environment_kind], [agents_provenance, harness_provenance]),
            ("AGENTS other nonce", [{**agents, "text": "Quoted " + other_marker}, environment],
             [agents_kind, environment_kind], [agents_provenance, harness_provenance]),
            ("mismatched inline AGENTS kind", [{**agents, "kind": "user.text"}, environment],
             [agents_kind, environment_kind], [agents_provenance, harness_provenance]),
            ("mixed AGENTS and user input", [agents, {"type": "input_text", "text": marker}],
             [agents_kind, "user.text"], [agents_provenance, user_provenance]),
            ("wrong environment cwd", [agents, wrong_cwd],
             [agents_kind, environment_kind], [agents_provenance, harness_provenance]),
            ("environment claiming user provenance", [agents, environment],
             [agents_kind, environment_kind], [agents_provenance, user_provenance]),
            ("environment nonce", [agents, injected_environment], [agents_kind, environment_kind],
             [agents_provenance, harness_provenance]),
            ("unknown kind", [agents, environment], ["unknown.startup", environment_kind],
             [agents_provenance, harness_provenance]),
            ("unaligned kinds", [agents, environment], [agents_kind],
             [agents_provenance, harness_provenance]),
        ):
            with self.subTest(case=name):
                updated_metadata = {"turn_id": metadata["turn_id"], "content_item_kinds": kinds}
                if provenance is not missing_metadata:
                    updated_metadata["content_item_metadata"] = provenance
                records[7] = {"type": "response_item", "payload": {
                    **startup, "content": content, "internal_chat_message_metadata_passthrough": updated_metadata,
                }}
                result = bridge._rollout_first_nonce(io.BytesIO(wire(*records)), tid, marker, str(self.repo))
                self.assertEqual(result, "rejected")

    def test_rollout_checks_provenance_of_every_first_user_item_and_first_line(self):
        marker = "[CODEX-BRIDGE-NEW:" + "a" * 32 + "]"
        tid = str(uuid.uuid4())
        records = self.desktop_startup(tid, marker)
        first_input = records[-1]["payload"]
        metadata = first_input["internal_chat_message_metadata_passthrough"]
        user_provenance, = metadata["content_item_metadata"]
        non_user_provenance = {"provenance": {"type": "harness"}}
        (first_item,) = first_input["content"]
        second_item = {"type": "input_text", "text": "Synthetic second part"}
        records.append(records[-1])  # A later matching message cannot rescue a rejected first message.
        for name, items, provenance, expected in (
            ("valid multipart input", [first_item, second_item], [user_provenance, user_provenance], "proven"),
            ("null metadata", [first_item], None, "rejected"),
            ("first item claims harness provenance", [first_item], [non_user_provenance], "rejected"),
            ("late item claims harness provenance", [first_item, second_item],
             [user_provenance, non_user_provenance], "rejected"),
            ("marker in second item", [second_item, first_item], [user_provenance, user_provenance], "rejected"),
            ("marker below first line", [{**first_item, "text": "Quoted\n" + marker}], [user_provenance], "rejected"),
            ("mismatched late inline kind", [first_item, {**second_item, "kind": "user.text"}],
             [user_provenance, user_provenance], "rejected"),
        ):
            with self.subTest(case=name):
                records[-2] = {"type": "response_item", "payload": {
                    **first_input, "content": items,
                    "internal_chat_message_metadata_passthrough": {
                        **metadata, "content_item_kinds": ["user.text"] * len(items),
                        "content_item_metadata": provenance,
                    },
                }}
                result = bridge._rollout_first_nonce(io.BytesIO(wire(*records)), tid, marker, str(self.repo))
                self.assertEqual(result, expected)

    def test_attach_legacy_first_message_with_null_project_and_unique_root(self):
        proof = self.request()
        prompt = proof["prompt"]
        tid, _ = self.put_thread(prompt, project_id=None, messages=[
            event("task_started", turn_id="fixture-legacy"),
            event("user_message", message=prompt),
        ])
        rc, payload, _ = self.attach(proof, tid)
        self.assertEqual((rc, payload["status"]), (0, "bound"))

    def test_attach_named_project_with_absent_column_falls_back_to_explicit_cwd(self):
        self.seed_catalog(project_id=False)
        proof = self.request()
        tid, _ = self.put_thread(proof["prompt"])
        self.assert_need_manual(self.attach(proof, tid))
        rc, payload, _ = self.attach(proof, tid, target=("--cwd", str(self.repo)))
        self.assertEqual((rc, payload["status"]), (0, "bound"))

    def test_attach_requires_matching_nonnull_id_and_null_needs_unshared_project_root(self):
        alias = self.repo.with_name(self.repo.name.upper())
        if not alias.is_dir():
            alias.symlink_to(self.repo, target_is_directory=True)
        self.assertTrue(alias.samefile(self.repo))
        self.put_project("beta", "Second Project", 3, (1, alias))
        proof = self.request()
        prompt = proof["prompt"]
        for project_id in (None, "beta"):
            with self.subTest(project_id=project_id):
                tid, _ = self.put_thread(prompt, project_id=project_id)
                self.assert_need_manual(self.attach(proof, tid))
        tid, _ = self.put_thread(prompt, project_id="alpha")
        rc, payload, _ = self.attach(proof, tid)
        self.assertEqual((rc, payload["status"]), (0, "bound"))

    def test_explicit_cwd_accepts_shared_root_and_does_not_infer_project_id(self):
        self.put_project("beta", "Second Project", 3, (1, self.repo))
        target = ("--cwd", str(self.repo))
        for index, membership in enumerate((None, "beta")):
            with self.subTest(membership=membership):
                proof = self.request(target=target)
                tid, _ = self.put_thread(proof["prompt"], project_id=membership)
                rc, payload, _ = self.attach(proof, tid, key=f"work-{index}", target=target)
                self.assertEqual((rc, payload["status"]), (0, "bound"))

    def test_attach_rejects_wrong_source_originator_archive_attachment_root_and_age(self):
        proof = self.request()
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        for fields in (
            {"source": "exec"}, {"source": "cli"}, {"source": '{"subagent":"review"}'},
            {"source": "vscode", "originator": "unknown"}, {"archived": 1},
            {"attached": str(uuid.uuid4())}, {"cwd": elsewhere}, {"created": proof["requested_at_ms"] - 1},
        ):
            with self.subTest(fields=fields):
                tid, _ = self.put_thread(proof["prompt"], **fields)
                self.assert_need_manual(self.attach(proof, tid))
        alias = str(uuid.uuid4())
        tid, _ = self.put_thread(proof["prompt"])
        with self.connection() as conn:
            conn.execute("UPDATE threads SET name = ? WHERE id = ?", (alias, tid))
        self.assert_need_manual(self.attach(proof, alias))
        self.assertEqual(self.attach(proof, "Example chat")[0], 1)

    def test_attach_rejects_database_body_quoted_nonce_and_rollout_later_messages(self):
        proof = self.request()
        prompt = proof["prompt"]
        ordinary = "First ordinary user message"
        attempts = [
            ("quoted\n" + prompt, [response(prompt)]),
            (prompt, [response("quoting in the body\n" + prompt)]),
            (prompt, [response(" " + prompt)]),
            (prompt, [response(prompt.replace("\n", "\u2028", 1))]),
            (prompt, [response(ordinary), response(prompt)]),
            (prompt, [event("user_message", message=ordinary), response(prompt)]),
            (prompt, [event("task_complete", turn_id="earlier"), response(prompt)]),
            (prompt, [{"type": "compacted", "payload": {"message": ""}}, response(prompt)]),
            (prompt, [response("<environment_context>\n</environment_context>\n" + prompt)]),
        ]
        for preview, messages in attempts:
            with self.subTest(preview=preview, messages=messages):
                tid, _ = self.put_thread(preview, messages=messages)
                self.assert_need_manual(self.attach(proof, tid))

    def test_attach_rejects_untyped_text_mixed_preambles_and_prior_turns(self):
        proof = self.request()
        prompt = proof["prompt"]
        output = response(prompt)
        output["payload"]["content"][0]["type"] = "output_text"
        unknown = response(prompt)
        unknown["payload"]["content"][0]["type"] = "unknown_text"
        labelled = response(prompt)
        labelled["payload"]["internal_chat_message_metadata_passthrough"] = {
            "content_item_kinds": ["environments.environment_context"],
        }
        mixed = response(f"<environment_context>\n  <cwd>{escape(str(self.repo))}</cwd>\n</environment_context>")
        mixed["payload"]["content"].append({"type": "input_image", "image_url": "synthetic"})
        typed_human_context = response(f"<environment_context><cwd>{escape(str(self.repo))}</cwd></environment_context>")
        typed_human_context["payload"]["internal_chat_message_metadata_passthrough"] = {
            "content_item_kinds": ["user.text"],
        }
        unexpected_prefixes = [
            [output],
            [unknown],
            [labelled],
            [mixed, response(prompt)],
            [typed_human_context, response(prompt)],
            [response("<environment_context>Earlier human text</environment_context>"), response(prompt)],
            [event("agent_message", message="Earlier assistant response"), response(prompt)],
            [event("context_compacted", turn_id="older"), response(prompt)],
            [event("view_image_tool_call", turn_id="older"), response(prompt)],
            [event("turn_diff", turn_id="older"), response(prompt)],
            [event("unrecognized_event", turn_id="older"), response(prompt)],
            [
                {"type": "turn_context", "payload": {"turn_id": "first"}},
                {"type": "turn_context", "payload": {"turn_id": "second"}},
                response(prompt),
            ],
        ]
        for messages in unexpected_prefixes:
            with self.subTest(messages=messages):
                tid, _ = self.put_thread(prompt, messages=messages)
                self.assert_need_manual(self.attach(proof, tid))

    def test_attach_checks_rollout_identity_and_home_containment(self):
        proof = self.request()
        prompt = proof["prompt"]
        foreign_id = str(uuid.uuid4())
        inside, path = self.put_thread(prompt)
        self.write_rollout(path, foreign_id, response(prompt))
        self.assert_need_manual(self.attach(proof, inside))
        outside = self.base / "externally-recorded.jsonl"
        tid, _ = self.put_thread(prompt, path=outside)
        self.assert_need_manual(self.attach(proof, tid))
        path.unlink()
        path.symlink_to(outside)
        self.write_rollout(outside, inside, response(prompt))
        self.assert_need_manual(self.attach(proof, inside))

    def test_attach_cannot_read_outside_when_a_rollout_parent_is_replaced(self):
        proof = self.request()
        prompt = proof["prompt"]
        tid, path = self.put_thread(prompt, messages=[response("First safe local input")])
        outside = self.base / "outside"
        self.write_rollout(outside / path.name, tid, response(prompt))
        parent = path.parent
        moved = parent.with_name("renamed-day")
        checked = bridge._rollout_in_sessions

        def replace_after_check(home, raw):
            if parent.is_symlink():
                parent.unlink()
                moved.rename(parent)
            approved = checked(home, raw)
            self.assertEqual(approved, path)
            parent.rename(moved)
            parent.symlink_to(outside, target_is_directory=True)
            return approved

        with mock.patch.object(bridge, "_rollout_in_sessions", side_effect=replace_after_check):
            self.assert_need_manual(self.attach(proof, tid))

    def test_existing_binding_conflict_and_idempotent_attachment_leave_bytes_unchanged(self):
        proof = self.request()
        prompt = proof["prompt"]
        tid, _ = self.put_thread(prompt)
        other, _ = self.put_thread(prompt)
        self.assertEqual(self.attach(proof, tid)[0], 0)
        before = file_image(self.slot)
        self.assertEqual(self.new("--open")[0], 1)
        self.assertEqual(self.attach(proof, other)[0], 1)
        self.assertEqual(self.attach(proof, tid)[0], 0)
        self.assertEqual(file_image(self.slot), before)
        state = json.loads(self.slot.read_bytes())
        round_id = "round-001"
        state["in_flight_rounds"][round_id] = {"project": "work", "round_id": round_id}
        self.slot.write_text(json.dumps(state), encoding="utf-8")
        blocked = file_image(self.slot)
        self.assertEqual(self.attach(proof, tid)[0], 1)
        self.assertEqual(file_image(self.slot), blocked)

    def test_attach_retry_confirms_visible_binding_without_rewriting_it(self):
        proof = self.request()
        tid, _ = self.put_thread(proof["prompt"])
        with mock.patch.object(bridge, "_sync_directory", side_effect=OSError("injected attachment barrier")):
            first, payload, _ = self.attach(proof, tid)
            self.assertEqual(first, 1)
            self.assertIn("directory durability is unconfirmed", payload["detail"])
            published = file_image(self.slot)
            retry, payload, _ = self.attach(proof, tid)
            self.assertEqual(retry, 1)
            self.assertIn("injected attachment barrier", payload["detail"])
            self.assertEqual(file_image(self.slot), published)

        self.assertEqual(self.attach(proof, tid)[0], 0)
        self.assertEqual(file_image(self.slot), published)

    def test_wait_proves_desktop_startup_before_first_user_input(self):
        tid = str(uuid.uuid4())
        path = self.rollout(tid)

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.put_thread(prompt, thread_id=tid, path=path, project_id="alpha", write=False)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(wire(*self.desktop_startup(tid, prompt)))
            return self.opened(url)

        rc, payload, _ = self.new("--open", "--wait", "--timeout", "0.8", launcher=launch)
        self.assertEqual((rc, payload["status"]), (0, "bound"), payload)
        self.assertEqual(payload["thread_id"], tid)
        self.assertEqual(json.loads(self.slot.read_bytes())["thread_id"], tid)

    def test_wait_rejects_prelaunch_baseline_and_reports_timeout_recovery(self):
        tid, path = self.put_thread("old first message")

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            with self.connection() as conn:
                conn.execute("UPDATE threads SET first_user_message = ? WHERE id = ?", (prompt, tid))
            self.write_rollout(path, tid, response(prompt))
            return self.opened(url)

        rc, payload, stderr = self.new("--open", "--wait", "--timeout", "0.10", launcher=launch)
        self.assertEqual((rc, payload["reason"]), (3, "timeout"))
        for flag in ("--attach-thread", "--request-id", "--created-after"):
            self.assertIn(flag, json.dumps(payload) + stderr)
        self.assertFalse(self.runtime.exists())

    def test_wait_provides_guidance_before_waiting_without_open(self):
        waits = []
        native = bridge.KqueueWatcher.wait

        def watch(watcher, timeout):
            self.assertIn("codex://threads/new?", bridge.sys.stderr.getvalue())
            waits.append(timeout)
            return native(watcher, timeout)

        with mock.patch.object(bridge.KqueueWatcher, "wait", watch):
            rc, payload, _ = self.new("--wait", "--timeout", "0.10")
        self.assertEqual((rc, payload["reason"]), (3, "timeout"))
        self.assertGreaterEqual(len(waits), 1)
        self.assertLess(len(waits), 6)
        self.assertTrue(all(0 < timeout <= 0.10 for timeout in waits))
        self.assertFalse(self.runtime.exists())

    def test_idle_wait_does_not_wake_on_its_own_sqlite_snapshots(self):
        scan_candidates = bridge._scan_desktop_candidates
        for location in (self.codex.parent, self.codex):
            with self.subTest(location=location):
                before_home = self.codex.stat().st_mtime_ns
                with mock.patch.object(tempfile, "tempdir", str(location)), \
                        mock.patch.object(bridge, "_scan_desktop_candidates", wraps=scan_candidates) as scans:
                    rc, payload, _ = self.new("--wait", "--timeout", "0.12")
                self.assertEqual((rc, payload["reason"]), (3, "timeout"))
                self.assertGreaterEqual(scans.call_count, 1)
                self.assertLess(scans.call_count, 7, "An idle wait should not rescan continually")
                self.assertEqual(self.codex.stat().st_mtime_ns, before_home)
        self.assertFalse(self.runtime.exists())

    def test_wait_wakes_on_utc_new_year_directory_then_partial_rollout_append(self):
        last_day = dt.date(2040, 12, 31)
        utc_day = dt.date(2041, 1, 1)
        dates = [(last_day,)]
        tid = str(uuid.uuid4())
        path = self.rollout(tid, utc_day)
        old_path = self.rollout(str(uuid.uuid4()), last_day)
        old_path.parent.mkdir(parents=True)
        traffic = []
        wakes = []
        native = bridge.KqueueWatcher.wait

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.put_thread(prompt, thread_id=tid, path=path, write=False)
            traffic.append(wire(response(prompt)))
            return self.opened(url)

        def watch(watcher, timeout):
            self.assertFalse(self.slot.exists())
            if not wakes:
                dates[0] = (last_day, utc_day)
                path.parent.mkdir(parents=True)
            elif len(wakes) == 1:
                path.write_bytes(wire(self.session_meta(tid)) + traffic[0][:18])
            elif len(wakes) == 2:
                with path.open("ab") as out:
                    out.write(traffic[0][18:])
            events = native(watcher, timeout)
            wakes.append(events)
            return events

        with mock.patch.object(bridge, "_watch_dates", side_effect=lambda: dates[0]), \
                mock.patch.object(bridge.KqueueWatcher, "wait", watch):
            rc, payload, _ = self.new("--open", "--wait", "--timeout", "1.5", launcher=launch)
        self.assertEqual((rc, payload["status"]), (0, "bound"), payload)
        self.assertEqual(json.loads(self.slot.read_bytes())["thread_id"], tid)
        self.assertGreaterEqual(len(wakes), 3)
        self.assertTrue(all(wakes[:3]), wakes)

    def test_wait_wakes_on_in_place_wal_commit_when_rollout_arrived_first(self):
        writer = sqlite3.connect(self.db)
        self.addCleanup(writer.close)
        self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        writer.execute("UPDATE projects SET name = ? WHERE id = 'alpha'", ("Fresh catalog",))
        writer.commit()
        sidecar = self.db.with_name(self.db.name + "-wal")
        before = sidecar.stat().st_ino
        native = bridge.KqueueWatcher.wait
        launched = []
        wakes = []
        tid = str(uuid.uuid4())
        path = self.rollout(tid)

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.write_rollout(path, tid, event("user_message", message=prompt))
            launched.append(prompt)
            return self.opened(url)

        def watch(watcher, timeout):
            if not wakes:
                self.put_thread(launched[0], thread_id=tid, path=path, write=False, connection=writer)
            events = native(watcher, timeout)
            wakes.append(events)
            return events

        with mock.patch.object(bridge.KqueueWatcher, "wait", watch):
            rc, payload, _ = self.new("--open", "--wait", "--timeout", "1.5", launcher=launch)
        self.assertEqual((rc, payload["status"]), (0, "bound"), payload)
        self.assertTrue(wakes[0], wakes)
        self.assertEqual(sidecar.stat().st_ino, before)

    def test_wait_does_not_commit_first_candidate_while_second_nonce_is_incomplete(self):
        prompts = []
        pending = []
        native = bridge.KqueueWatcher.wait

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.put_thread(prompt)
            second, path = self.put_thread(prompt, write=False)
            path.write_bytes(wire(self.session_meta(second)))
            prompts.append(prompt)
            pending.append(path)
            return self.opened(url)

        def watch(watcher, timeout):
            self.assertFalse(self.slot.exists())
            if pending:
                with pending.pop().open("ab") as output:
                    output.write(wire(response(prompts[0])))
            return native(watcher, timeout)

        with mock.patch.object(bridge.KqueueWatcher, "wait", watch):
            rc, payload, _ = self.new("--open", "--wait", "--timeout", "1.5", launcher=launch)
        self.assertEqual((rc, payload["reason"]), (1, "ambiguous_candidates"), payload)
        self.assertFalse(self.slot.exists())

    def test_wait_rechecks_uniqueness_inside_binding_lock(self):
        launched = []
        acquire = bridge._namespace_lock

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.put_thread(prompt)
            launched.append(prompt)
            return self.opened(url)

        @contextlib.contextmanager
        def lock(root, **options):
            with acquire(root, **options):
                if launched:
                    self.put_thread(launched.pop())
                yield

        with mock.patch.object(bridge, "_namespace_lock", lock):
            rc, payload, _ = self.new("--open", "--wait", "--timeout", "1.5", launcher=launch)
        self.assertEqual((rc, payload["reason"]), (1, "ambiguous_candidates"))
        self.assertFalse(self.slot.exists())

    def test_wait_refuses_binding_when_its_named_project_loses_the_selected_root(self):
        replacement = self.base / "replacement-workspace"
        replacement.mkdir()

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.put_thread(prompt, project_id="alpha")
            with self.connection() as conn:
                conn.execute("UPDATE project_roots SET path = ? WHERE project_id = 'alpha'", (str(replacement),))
            return self.opened(url)

        self.assert_need_manual(self.new("--open", "--wait", "--timeout", "1.5", launcher=launch))

    def test_wait_does_not_treat_unproven_shared_root_row_as_a_match(self):
        self.put_project("beta", "Second Project", 3, (1, self.repo))
        witnessed = []

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.put_thread(prompt, project_id=None, messages=[response("ordinary content")])
            tid, _ = self.put_thread(prompt, project_id="alpha")
            witnessed.append(tid)
            return self.opened(url)

        rc, payload, _ = self.new("--open", "--wait", "--timeout", "1.5", launcher=launch)
        self.assertEqual((rc, payload["status"]), (0, "bound"), payload)
        self.assertEqual(json.loads(self.slot.read_bytes())["thread_id"], witnessed[0])

    def test_wait_never_publishes_a_binding_after_its_deadline(self):
        monotonic = bridge.time.monotonic
        acquire = bridge._namespace_lock
        delay = []

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.put_thread(prompt)
            return self.opened(url)

        @contextlib.contextmanager
        def lock(root, **options):
            with acquire(root, **options):
                delay.append(5)
                yield

        with mock.patch.object(bridge, "_namespace_lock", lock), \
                mock.patch.object(bridge.time, "monotonic", side_effect=lambda: monotonic() + sum(delay)):
            rc, payload, _ = self.new("--open", "--wait", "--timeout", "1.5", launcher=launch)
        self.assertEqual((rc, payload.get("reason")), (3, "timeout"))
        self.assertFalse(self.slot.exists())

    def test_wait_shared_root_with_null_project_reaches_manual_fallback(self):
        self.put_project("beta", "Second Project", 3, (1, self.repo))

        def launch(url):
            prompt = parse_qs(urlsplit(url).query)["prompt"][0]
            self.put_thread(prompt)
            return self.opened(url)

        self.assert_need_manual(self.new("--open", "--wait", "--timeout", "0.80", launcher=launch))


class FileWatcherRegressionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name).resolve()
        self.tid = str(uuid.uuid4())
        self.path = self.home / f"rollout-{self.tid}.jsonl"
        self.prefix = wire(event("token_count", marker="existing bytes"))
        self.path.write_bytes(self.prefix)
        self.event = wire(event("task_complete", turn_id="current", last_agent_message="CURRENT"))

    def test_kqueue_reports_append_and_rename_without_owning_fd(self):
        fd = os.open(self.path, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        watcher = bridge.KqueueWatcher()
        self.addCleanup(watcher.close)
        watcher.watch_fd(fd)
        with self.path.open("ab") as output:
            output.write(self.event)
        self.assertTrue(any(item.fd == fd and not item.invalidated for item in watcher.wait(0.8)))
        self.path.rename(self.path.with_suffix(".jsonl.1"))
        self.assertTrue(any(item.fd == fd and item.invalidated for item in watcher.wait(0.8)))
        watcher.unwatch_fd(fd)
        watcher.close()
        self.assertEqual(os.fstat(fd).st_size, len(self.prefix) + len(self.event))

    def follow(self, write):
        follower = bridge.RolloutFollower(self.path, len(self.prefix), self.home, self.tid)
        follower.open()
        self.addCleanup(follower.close)
        state = bridge.TurnWatchState(run_token=None)
        write()
        result = follower.wait_for_terminal(state, timeout_sec=0.8, start_timeout_sec=0)
        self.assertEqual(result, "task_complete")
        self.assertEqual(state.terminal_event["payload"]["last_agent_message"], "CURRENT")

    def test_follower_drains_renamed_inode_before_replacement(self):
        def write():
            with self.path.open("ab") as output:
                output.write(self.event)
            self.path.rename(self.path.with_suffix(".jsonl.1"))
            self.path.write_bytes(wire(event("task_complete", turn_id="other", last_agent_message="REPLACEMENT")))

        self.follow(write)

    def test_follower_recovers_unread_bytes_from_copytruncate_archive(self):
        def write():
            with self.path.open("ab") as output:
                output.write(self.event)
            shutil.copyfile(self.path, self.path.with_suffix(".jsonl.1"))
            self.path.write_bytes(b"")

        self.follow(write)

    def test_follower_reassembles_a_short_jsonl_write(self):
        native = bridge.KqueueWatcher.wait
        chunks = iter((self.event[:12], self.event[12:]))
        waits = []

        def wait(watcher, timeout):
            with self.path.open("ab") as output:
                output.write(next(chunks, b""))
            events = native(watcher, timeout)
            waits.append(events)
            return events

        with mock.patch.object(bridge.KqueueWatcher, "wait", wait):
            self.follow(lambda: None)
        self.assertEqual(len(waits), 2)
        self.assertTrue(all(waits))


if __name__ == "__main__":
    unittest.main()

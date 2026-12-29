"""Desktop relay contracts with private SQLite, synthetic rollouts and a mocked queue."""

import contextlib
import datetime as dt
import fcntl
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.sax.saxutils import escape

from _loader import bridge
from test_bridge import _seed_queue_db, _zstd_frame
from test_desktop_new_task import event, response, wire


class DesktopRelayTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.home = self.base / "home"
        self.codex = self.home / ".codex"
        self.codex.mkdir(parents=True)
        self.runtime = self.base / "runtime"
        self.workspace = self.base / "workspace & fixtures"
        self.workspace.mkdir()
        self.db = self.codex / "state_5.sqlite"
        self.binary = str(self.base / "mock-codex")
        self.queue_calls = []
        with self.connection() as conn:
            conn.executescript("""
                CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, position INTEGER);
                CREATE TABLE project_roots(project_id TEXT, path TEXT, position INTEGER);
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, name TEXT, title TEXT, rollout_path TEXT, updated_at INTEGER,
                    created_at_ms INTEGER, originator TEXT, source TEXT, cwd TEXT, first_user_message TEXT,
                    archived, project_id TEXT, attached_thread_parent_id TEXT, thread_source TEXT,
                    model TEXT, reasoning_effort TEXT
                );
                INSERT INTO projects VALUES ('fixture-project', 'Fixture Workspace', 1);
            """)
            conn.execute("INSERT INTO project_roots VALUES ('fixture-project', ?, 1)", (str(self.workspace),))
        _seed_queue_db(self.codex, [])
        prior_turn = str(uuid.uuid4())
        self.launcher, self.launcher_rollout = self.put_thread(
            event("task_started", turn_id=prior_turn), event("task_complete", turn_id=prior_turn),
        )
        self.writer_states = {self.launcher: "active"}
        self.bind("launcher", self.launcher)

    @contextlib.contextmanager
    def connection(self):
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            yield conn

    def update_thread(self, thread_id, **values):
        with self.connection() as conn:
            conn.execute(
                f"UPDATE threads SET {', '.join(f'{key} = ?' for key in values)} WHERE id = ?",
                (*values.values(), thread_id),
            )

    def put_thread(self, *items, **fields):
        thread_id = str(uuid.uuid4())
        day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        path = self.codex / "sessions" / day.replace("-", "/") / f"rollout-{day}T00-00-00-{thread_id}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        session = {"type": "session_meta", "payload": {
            "id": thread_id, "cwd": str(self.workspace), "source": "vscode", "originator": "Codex Desktop",
            "thread_source": fields.get("thread_source", "user"), "cli_version": "0.171.0-alpha.13.2",
        }}
        path.write_bytes(wire(session, *items))
        row = {
            "id": thread_id, "name": "Fixture Chat", "title": "Fixture preview", "rollout_path": str(path),
            "updated_at": 2_000_000_000, "created_at_ms": 2_000_000_000_000,
            "originator": "Codex Desktop", "source": "vscode", "cwd": str(self.workspace),
            "first_user_message": "Fixture prompt", "archived": 0, "project_id": "fixture-project",
            "thread_source": "user", **fields,
        }
        with self.connection() as conn:
            conn.execute(
                f"INSERT INTO threads ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                tuple(row.values()),
            )
        return thread_id, path

    def invoke(self, command, *options, queue=None, home=None):
        stdout, stderr = io.StringIO(), io.StringIO()

        def run(argv, **kwargs):
            self.assertIsNotNone(queue, f"Unexpected subprocess {argv[:2]}")
            self.assertEqual(argv[:5], [self.binary, "queue", "--thread", self.launcher, "--message"])
            self.assertEqual(len(argv), 6, "Relay queue must not use --resume")
            self.assertEqual(kwargs["env"]["CODEX_HOME"], str(self.codex))
            self.assertFalse(kwargs.get("shell", False))
            self.queue_calls.append(argv[5])
            return queue(argv)

        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(stdout))
            stack.enter_context(contextlib.redirect_stderr(stderr))
            stack.enter_context(mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.codex)}))
            stack.enter_context(mock.patch.object(bridge, "DEFAULT_CODEX_HOME", self.codex))
            stack.enter_context(mock.patch.object(bridge, "find_codex_binary", return_value=self.binary))
            stack.enter_context(mock.patch.object(
                bridge, "writer_lock_state", side_effect=lambda _home, thread: self.writer_states.get(thread, "idle"),
            ))
            stack.enter_context(mock.patch.object(bridge, "capture_git_head", return_value=None))
            stack.enter_context(mock.patch.object(bridge, "capture_git_snapshot", return_value={}))
            stack.enter_context(mock.patch.object(bridge.signal, "signal"))
            stack.enter_context(mock.patch.object(bridge.subprocess, "run", side_effect=run))
            stack.enter_context(mock.patch.object(
                bridge.subprocess, "Popen", side_effect=AssertionError("Unexpected subprocess"),
            ))
            try:
                rc = bridge.main([
                    "--bridges-dir", str(self.runtime), "--codex-home", str(home or self.codex), command, *options,
                ])
            except SystemExit as exc:
                rc = exc.code
        output = stdout.getvalue()
        return SimpleNamespace(rc=rc, output=output, stderr=stderr.getvalue(), json=json.loads(output) if output else None)

    def new(self, *options, key="target", via="launcher", target=None, **effects):
        selector = ("--codex-project-id", "fixture-project") if target is None else target
        relay = ("--via", via) if via is not None else ()
        return self.invoke("new-task", *selector, "--project", key, *relay, *options, "--json", **effects)

    def archive(self, *options, **effects):
        return self.invoke("archive", "--project", "target", "--via", "launcher", *options, "--json", **effects)

    def state_path(self, key="target"):
        return self.runtime / "projects" / key / "state.json"

    def read_state(self, key="target"):
        return json.loads(self.state_path(key).read_bytes())

    def bind(self, key, thread_id):
        result = self.invoke("bind", "--project", key, "--thread", thread_id, "--repo", str(self.workspace))
        self.assertEqual(result.rc, 0, result.stderr)
        self.assertEqual(result.json["state"]["thread_id"], thread_id)

    def assert_result(self, result, rc, status):
        self.assertEqual(result.rc, rc, (result.output, result.stderr))
        self.assertIsNotNone(result.json, result.stderr)
        self.assertEqual(result.json["status"], status, result.json)
        return result.json

    def test_active_launcher_retains_relay_busy_reason(self):
        with self.launcher_rollout.open("ab") as stream:
            stream.write(wire(event("task_started", turn_id="fixture-busy-turn")))
        result = self.new("--timeout", "2")
        self.assertEqual(result.rc, 1, (result.output, result.stderr))
        self.assertEqual(result.json["reason"], "launcher_busy")
        self.assertEqual(result.json["detail"], "The Desktop launcher rollout has an active or unresolved turn.")
        self.assertEqual(self.queue_calls, [])

    def lose_negative_publish_ack(self):
        write_state = bridge._write_state_unlocked

        def lose_ack(root, project, state, *args):
            saved = write_state(root, project, state, *args)
            if project == "target" and "desktop_relay" not in state:
                raise bridge._DirectoryDurabilityError(saved, OSError("fixture sync failed after claim removal"))
            return saved

        return mock.patch.object(bridge, "_write_state_unlocked", side_effect=lose_ack)

    def accepted(self, argv):
        return subprocess.CompletedProcess(argv, 0, f"Queued message {uuid.uuid4()} for thread {self.launcher}.\n", "")

    def child_rollout(self, claim, *, source=None, extra_input="", include_completion=True, **thread_fields):
        child, path = self.put_thread(
            first_user_message="", thread_source="agent_created_thread", project_id=None,
            created_at_ms=claim["requested_at_ms"] + 1, **thread_fields,
        )
        turn_id = str(uuid.uuid4())
        tool_id = "fco_" + str(uuid.uuid4())
        prompt = (f"[CODEX-BRIDGE-NEW:{claim['request_id']}]\n"
                  "Please confirm that this new Desktop chat is open for Codex Desktop Bridge." + extra_input)
        output = ("<codex_delegation>\n"
                  f"  <source_thread_id>{source or self.launcher}</source_thread_id>\n"
                  f"  <input>{escape(prompt)}</input>\n"
                  "</codex_delegation>")
        properties = {"id": tool_id, "name": "create_thread", "namespace": "codex_app", "output": output}
        items = [
            event("task_started", turn_id=turn_id, root_turn_id=turn_id),
            {"type": "turn_context", "payload": {"turn_id": turn_id, "cwd": str(self.workspace)}},
            {"type": "response_item", "payload": {
                "type": "function_call_output", **properties,
                "internal_chat_message_metadata_passthrough": {"turn_id": turn_id, "create_time": time.time()},
            }},
        ]
        if include_completion:
            timestamp = claim["requested_at_ms"] + 2
            items.append(event(
                "item_completed", thread_id=child, turn_id=turn_id,
                item={"type": "FunctionCallOutput", **properties}, started_at_ms=timestamp, completed_at_ms=timestamp,
            ))
        items.append(event("task_complete", turn_id=turn_id))
        with path.open("ab") as stream:
            stream.write(wire(*items))
        return child

    def thread_rollout_path(self, thread_id):
        with self.connection() as conn:
            path = conn.execute("SELECT rollout_path FROM threads WHERE id = ?", (thread_id,)).fetchone()[0]
        return Path(path)

    def defer_child_completion(self, thread_id):
        path = self.thread_rollout_path(thread_id)
        records = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join(records[:-2]))

        def complete():
            with path.open("ab") as stream:
                stream.write(b"".join(records[-2:]))

        return complete

    def finish_relay(
        self, argv, *, child_factory=None, archive_value=None, output_transform=None, report_transform=None,
        creation_outcome=None, record_native=True, launcher_terminal="task_complete", launcher_error=None,
        paginated_input=False, project="target", record_usage=False,
    ):
        claim = self.read_state(project)["desktop_relay"]
        self.assertEqual(claim["launcher_thread_id"], self.launcher)
        round_dir = self.state_path("launcher").parent / "rounds" / claim["launcher_round_id"]
        dispatch = json.loads((round_dir / "dispatch.json").read_bytes())
        meta = json.loads((round_dir / "round_meta.json").read_bytes())
        self.assertEqual(meta["desktop_relay"], claim)
        self.assertEqual(meta["mode"], "custom")
        self.assertEqual(meta["profile"]["text"], "")
        self.assertEqual(dispatch["phase"], "intent")

        if creation_outcome is not None:
            self.assertEqual(claim["action"], "create")
            if child_factory is not None:
                child_factory(claim)
            status, reason = creation_outcome
            thread_id = None
        elif claim["action"] == "create":
            child_factory = child_factory or self.child_rollout
            thread_id = child_factory(claim)
            status = "created"
        else:
            thread_id = claim["target"]["thread_id"]
            self.update_thread(thread_id, archived=archive_value)
            status = "archived"
        proof = {"status": status, "thread_id": thread_id, "request_id": claim["request_id"], "host_id": "local"}
        if creation_outcome is not None:
            proof["reason"] = reason
        report = report_transform(proof) if report_transform else json.dumps(proof)
        if report is not None:
            (round_dir / "report.md").write_text(report, encoding="utf-8")

        turn_id = str(uuid.uuid4())
        call_id = "call_" + uuid.uuid4().hex
        metadata = {"turn_id": turn_id, "create_time": time.time()}
        tool_call = {
            "type": "custom_tool_call", "name": "exec", "status": "completed", "id": "ctc_" + str(uuid.uuid4()),
            "call_id": call_id, "input": bridge._desktop_relay_program(claim),
            "internal_chat_message_metadata_passthrough": metadata,
        }
        tool_output = {
            "type": "custom_tool_call_output", "id": "ctco_" + str(uuid.uuid4()), "call_id": call_id,
            "internal_chat_message_metadata_passthrough": metadata.copy(),
            "output": [
                {"type": "input_text", "text": "Script completed\nWall time 1.7 seconds\nOutput:\n"},
                {"type": "input_text", "text": json.dumps(proof)},
            ],
        }
        if output_transform:
            output_transform(tool_call, tool_output)
        trigger = response(argv[5])
        if paginated_input:
            trigger["payload"].pop("internal_chat_message_metadata_passthrough", None)
            user_items = (trigger, event(
                "item_completed", thread_id=self.launcher, turn_id=turn_id,
                item={"type": "UserMessage", "content": [{"type": "text", "text": argv[5]}]},
            ))
        else:
            trigger["payload"]["internal_chat_message_metadata_passthrough"] = {"turn_id": turn_id}
            user_items = (trigger,)
        native_items = (
            {"type": "response_item", "payload": tool_call},
            {"type": "response_item", "payload": tool_output},
        ) if record_native else ()
        terminal = event(launcher_terminal, turn_id=turn_id)
        if launcher_error is not None:
            terminal["payload"]["error"] = launcher_error
        usage_items = ({"type": "token_usage_record", "payload": {"thread_id": self.launcher, "turn_id": turn_id,
                       "session_id": self.launcher, "response_id": "fixture-response",
                       "usage": {"input_tokens": 80, "output_tokens": 20}}},) if record_usage else ()
        with self.launcher_rollout.open("ab") as stream:
            stream.write(wire(
                event("task_started", turn_id=turn_id, turn_attribution={"turn_trigger": "queue"}),
                *user_items,
                *native_items,
                *usage_items,
                terminal,
            ))
        return self.accepted(argv)

    def test_launcher_task_forbids_preflight_and_extra_native_tool_references(self):
        report = self.base / "report.md"
        for action, target in (
            ("create", {"root": str(self.workspace)}),
            ("archive", {"thread_id": self.launcher}),
        ):
            with self.subTest(action=action):
                claim = {"action": action, "request_id": uuid.uuid4().hex, "target": target}
                task = bridge._desktop_relay_task(claim, report)
                guidance, fence, program = task.partition("```javascript\n")
                self.assertTrue(fence)
                self.assertEqual(program, bridge._desktop_relay_program(claim) + "```\n")
                self.assertIn(
                    "Do not run preflight `exec` checks, including inspecting `ALL_TOOLS` or probing tool availability.",
                    guidance,
                )
                self.assertIn(
                    "Run only the exact fixed program below, including its trailing newline, in one `functions.exec` call.",
                    guidance,
                )
                self.assertIn(
                    "Do not reference `mcp__codex_app__create_thread` or `mcp__codex_app__set_thread_archived` in any "
                    "other `exec` call during this turn because any extra `exec` script referencing either name "
                    "invalidates the launcher proof.",
                    guidance,
                )
                self.assertIn(
                    "Write the single emitted JSON object from the runtime result verbatim to the report path.", guidance,
                )
                self.assertIn("If the runtime result is missing, leave the report absent.", guidance)

    def test_delegated_child_raw_proof_without_a_report(self):
        claim = {"request_id": uuid.uuid4().hex, "requested_at_ms": time.time_ns() // 1_000_000,
                 "launcher_thread_id": self.launcher, "target": {"root": str(self.workspace)}}
        for changes, expected in (
            ({}, "proven"),
            ({"source": str(uuid.uuid4())}, "rejected"),
            ({"extra_input": "\nAnother instruction"}, "rejected"),
            ({"include_completion": False}, "rejected"),
        ):
            with self.subTest(changes=changes):
                child = self.child_rollout(claim, **changes)
                path = self.thread_rollout_path(child)
                self.assertEqual(bridge._prove_relay_child(self.codex, path, child, claim), expected)
        self.assertFalse(self.state_path().exists())

    def test_report_read_rejects_duplicates_unsafe_paths_and_oversized_content(self):
        round_id = "round-012"
        path = self.state_path("launcher").parent / "rounds" / round_id / "report.md"
        path.parent.mkdir(parents=True)
        claim = {"action": "create", "request_id": uuid.uuid4().hex,
                 "launcher_project": "launcher", "launcher_round_id": round_id}
        proof = {"status": "created", "request_id": claim["request_id"], "thread_id": str(uuid.uuid4()), "host_id": "local"}
        valid = json.dumps(proof).encode()
        path.write_bytes(valid)
        parsed, snapshot, _ = bridge._read_relay_report(path, claim)
        self.assertEqual(parsed, proof)
        self.assertEqual(snapshot["sha256"], hashlib.sha256(valid).hexdigest())
        for raw in (
            b'{"host_id":"local",' + valid[1:], valid + b" {}", valid + b" " * 4096, valid + b"\xff",
            json.dumps({**proof, "unexpected": True}).encode(),
        ):
            with self.subTest(data=raw[:60]):
                path.write_bytes(raw)
                with self.assertRaises(ValueError):
                    bridge._read_relay_report(path, claim)
        path.write_bytes(valid)
        alias = path.with_name("other.md")
        os.link(path, alias)
        with self.assertRaises(ValueError):
            bridge._read_relay_report(path, claim)
        alias.unlink()
        path.rename(alias)
        path.symlink_to(alias)
        with self.assertRaises(OSError):
            bridge._read_relay_report(path, claim)

    def test_cold_start_keeps_user_prompt_and_strict_generic_attach(self):
        pending = self.assert_result(self.new(via=None), 0, "awaiting_user")
        self.assertTrue(pending["url"].startswith("codex://threads/new?"))
        self.assertTrue(pending["prompt"].startswith(f"[CODEX-BRIDGE-NEW:{pending['request_id']}]\n"))
        self.assertFalse(self.state_path().exists())
        self.assertEqual(self.queue_calls, [])
        prompt = pending["prompt"]
        tid, _ = self.put_thread(response(prompt), first_user_message=prompt)
        result = self.new(
            "--attach-thread", tid, "--request-id", pending["request_id"],
            "--created-after", str(pending["requested_at_ms"]), via=None,
        )
        self.assertEqual(self.assert_result(result, 0, "bound")["thread_id"], tid)

    def test_relay_only_arguments_and_invalid_combinations_are_rejected(self):
        invalid = (
            ("--open",), ("--wait",), ("--model", "bad model"), ("--model=-bad",),
            ("--thinking", "very-high"), ("--title", "line\nbreak"), ("--title", "\x7f"),
            ("--title", ""), ("--timeout", "nan"), ("--timeout", "inf"), ("--timeout", "0"),
            ("--resume-relay", "--model", "fixture-model"), ("--resume-relay", "--title", "New title"),
        )
        launcher_before = self.state_path("launcher").read_bytes()
        for arguments in invalid:
            with self.subTest(arguments=arguments):
                self.assertEqual(self.new(*arguments).rc, 1)
        self.assertEqual(self.new(target=("--cwd", str(self.workspace))).rc, 1)
        for arguments in (("--resume-relay",), ("--model", "fixture-model"), ("--thinking", "high"), ("--title", "Fixture")):
            with self.subTest(no_launcher=arguments):
                self.assertEqual(self.new(*arguments, via=None).rc, 1)
        self.assertEqual(self.archive("--timeout", "-1").rc, 1)
        self.assertEqual(self.archive("--timeout", "inf").rc, 1)
        self.assertEqual(self.new(home=self.base / "other-home").rc, 1)
        self.assertFalse(self.state_path().exists())
        self.assertEqual(self.state_path("launcher").read_bytes(), launcher_before)
        self.assertEqual(self.queue_calls, [])

    def test_namespace_rejects_duplicate_bindings_and_alias_launcher(self):
        alias = self.invoke("bind", "--project", "alias", "--thread", self.launcher, "--repo", str(self.workspace))
        self.assertEqual(alias.rc, 1, (alias.output, alias.stderr))
        self.assertFalse(self.state_path("alias").exists())
        self.assertEqual(self.new(key="launcher").rc, 1)

        # Simulate a second binding left by a previous version.
        self.state_path("alias").parent.mkdir(exist_ok=True)
        self.state_path("alias").write_text(json.dumps({**self.read_state("launcher"), "project": "alias"}))
        self.assertEqual(self.new().rc, 1)
        self.assertFalse(self.state_path().exists())
        self.assertEqual(self.queue_calls, [])

    def test_queue_unavailable_and_nonempty_reject_before_reservation(self):
        _seed_queue_db(self.codex, [(str(uuid.uuid4()), self.launcher, json.dumps("unrelated"), 1)])
        self.assertEqual(self.new().rc, 1)
        with contextlib.closing(sqlite3.connect(self.codex / "queue_1.sqlite")) as conn, conn:
            conn.execute("DROP TABLE queued_items")
        self.assertEqual(self.new().rc, 1)
        self.assertFalse(self.state_path().exists())
        self.assertEqual(self.queue_calls, [])

    def test_launcher_requires_a_verified_active_desktop_writer(self):
        for state in ("idle", "probe_failed"):
            with self.subTest(state=state):
                self.writer_states[self.launcher] = state
                self.assertEqual(self.new().rc, 1)
                self.assertFalse(self.state_path().exists())
        self.assertEqual(self.queue_calls, [])

    def test_launcher_manual_turn_blocks_new_submission_with_empty_queue(self):
        with self.launcher_rollout.open("ab") as stream:
            stream.write(wire(event("task_started", turn_id=str(uuid.uuid4()))))
        self.assert_result(self.new(), 1, "rejected")
        if self.state_path().exists():
            self.assertFalse(self.read_state().get("desktop_relay"))
        self.assertEqual(self.queue_calls, [])

    def test_archive_requires_a_bound_distinct_target(self):
        self.assertEqual(self.archive().rc, 1)
        self.assertEqual(self.archive("--resume-relay").rc, 1)
        result = self.invoke("archive", "--project", "launcher", "--via", "launcher", "--json")
        self.assertEqual(result.rc, 1)
        self.assertEqual(self.read_state("launcher")["thread_id"], self.launcher)
        self.assertEqual(self.queue_calls, [])

    def test_archive_rejects_active_or_queued_target(self):
        target, _ = self.put_thread()
        self.bind("target", target)
        original = self.state_path().read_bytes()
        self.writer_states[target] = "active"
        self.assertEqual(self.archive().rc, 1)
        self.writer_states[target] = "idle"
        _seed_queue_db(self.codex, [(str(uuid.uuid4()), target, json.dumps("unrelated"), 1)])
        self.assertEqual(self.archive().rc, 1)
        self.assertEqual(self.state_path().read_bytes(), original)
        self.assertEqual(self.queue_calls, [])

    def test_zstd_launcher_and_target_cannot_enter_a_relay(self):
        target, rollout = self.put_thread()
        self.bind("target", target)
        for path in (rollout, self.launcher_rollout):
            plain = path.read_bytes()
            compressed = path.with_suffix(".jsonl.zst")
            compressed.write_bytes(_zstd_frame(plain))
            path.unlink()
            with mock.patch.object(bridge, "_zstd_command", side_effect=AssertionError("relay decoder")):
                result = self.assert_result(self.archive(), 1, "rejected")
            self.assertEqual(result["reason"], "rollout_compressed_only")
            self.assertNotIn("desktop_relay", self.read_state())
            self.assertEqual(self.queue_calls, [])
            compressed.unlink()
            path.write_bytes(plain)

    def test_unobservable_launcher_and_archive_target_fail_before_the_relay_claim(self):
        target, target_rollout = self.put_thread()
        self.bind("target", target)
        for path, reason in ((self.launcher_rollout, "rollout_compressed_only"), (target_rollout, "rollout_paginated_only")):
            with self.subTest(reason=reason):
                original = path.read_bytes()
                before = self.state_path().read_bytes()
                if path == self.launcher_rollout:
                    path.rename(path.with_suffix(".jsonl.zst"))
                else:
                    with self.connection() as conn:
                        conn.execute("ALTER TABLE threads ADD COLUMN history_mode TEXT DEFAULT 'legacy'")
                        conn.execute("UPDATE threads SET history_mode='paginated' WHERE id=?", (target,))
                    path.unlink()
                refused = self.assert_result(self.archive(), 1, "rejected")
                self.assertEqual(refused["reason"], reason)
                self.assertEqual(self.state_path().read_bytes(), before)
                self.assertFalse(list((self.state_path("launcher").parent / "rounds").glob("*/round_meta.json")))
                self.assertEqual(self.queue_calls, [])
                path.with_suffix(".jsonl.zst").unlink(missing_ok=True)
                path.write_bytes(original)

    def test_rejected_sidecar_with_retained_claim_can_resume_after_target_compression(self):
        target, rollout = self.put_thread()
        self.bind("target", target)
        write_state = bridge._write_state_unlocked

        def switch_format(root, project, state, *args):
            saved = write_state(root, project, state, *args)
            if project == "launcher" and state["in_flight_rounds"] and rollout.exists():
                rollout.rename(rollout.with_suffix(".jsonl.zst"))
            return saved

        with (mock.patch.object(bridge, "_write_state_unlocked", side_effect=switch_format),
              mock.patch.object(bridge, "_relay_release_claim", side_effect=OSError("fixture lost cleanup write"))):
            first = self.assert_result(self.archive(), 6, "recovery_required")
        round_dir = self.state_path("launcher").parent / "rounds" / first["launcher_round_id"]
        self.assertEqual(json.loads((round_dir / "dispatch.json").read_bytes())["phase"], "rejected")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], first["request_id"])
        for _ in range(2):
            refused = self.assert_result(self.archive("--resume-relay"), 1, "rejected")
            self.assertEqual(refused["reason"], "not_dispatched")
            self.assertEqual(refused["request_id"], first["request_id"])
            self.assertNotIn("desktop_relay", self.read_state())
            self.assertEqual(self.read_state()["thread_id"], target)
        self.assertEqual(self.queue_calls, [])

    def test_malformed_twin_is_refused_before_any_relay_claim_is_written(self):
        header = {"type": "session_meta", "payload": {"id": self.launcher, "history_mode": "legacy"}}
        self.launcher_rollout.write_bytes(wire(header) + b"malformed fixture record\n")
        self.launcher_rollout.with_suffix(".jsonl.zst").touch()
        refused = self.assert_result(self.new(), 1, "rejected")
        self.assertEqual(refused["reason"], "rollout_mixed_history")
        self.assertFalse(self.state_path().exists())
        self.assertFalse(list(self.runtime.rglob("round_meta.json")))
        self.assertEqual(self.queue_calls, [])

    def test_rejected_queue_releases_claim_but_preserves_reserved_round(self):
        def reject(argv):
            return subprocess.CompletedProcess(argv, 1, "", "Error: queue rejected before enqueue")

        result = self.assert_result(self.new("--timeout", "2", queue=reject), 1, "rejected")
        self.assertFalse(self.read_state().get("desktop_relay"))
        round_id = result["launcher_round_id"]
        round_dir = self.state_path("launcher").parent / "rounds" / round_id
        self.assertEqual(json.loads((round_dir / "dispatch.json").read_bytes())["phase"], "rejected")
        tag = json.loads((round_dir / "round_meta.json").read_bytes())["desktop_relay"]
        self.assertEqual(tag["request_id"], result["request_id"])
        task_before = (round_dir / "task.md").read_bytes()
        for action, options in (
            ("prepare-round", ("--mode", "custom", "--task-text", "Attempt to replace reserved task")),
            ("dispatch", ("--no-wait", "--json")),
        ):
            with self.subTest(action=action):
                retry = self.invoke(action, "--project", "launcher", "--round-id", round_id, *options, queue=self.accepted)
                self.assertEqual(retry.rc, 1, (retry.output, retry.stderr))
        self.assertEqual((round_dir / "task.md").read_bytes(), task_before)
        self.assertEqual(len(self.queue_calls), 1)

    def test_verified_catalog_refusal_releases_claim_and_keeps_round_reserved(self):
        for reason in ("catalog_mismatch", "catalog_unavailable"):
            with self.subTest(reason=reason):
                def queue(argv):
                    return self.finish_relay(argv, creation_outcome=("not_invoked", reason))

                declined = self.assert_result(self.new("--timeout", "2", queue=queue), 1, "rejected")
                self.assertEqual(declined["reason"], reason)
                self.assertNotIn("desktop_relay", self.read_state())
                round_id = declined["launcher_round_id"]
                original_round = self.state_path("launcher").parent / "rounds" / round_id
                tag = json.loads((original_round / "round_meta.json").read_bytes())["desktop_relay"]
                self.assertEqual(tag["request_id"], declined["request_id"])
                self.assertEqual(json.loads((original_round / "dispatch.json").read_bytes())["phase"], "finalized")
                retry = self.invoke("dispatch", "--project", "launcher", "--round-id", round_id, "--no-wait", "--json")
                self.assertEqual(retry.rc, 1, (retry.output, retry.stderr))
        self.assertEqual(len(self.queue_calls), 2)
        bound = self.assert_result(self.new("--timeout", "2", queue=self.finish_relay), 0, "bound")
        self.assertNotEqual(bound["launcher_round_id"], round_id)
        self.assertEqual(len(self.queue_calls), 3)

    def test_catalog_refusal_keeps_claim_when_matching_child_is_pending(self):
        def pending_child(claim):
            self.defer_child_completion(self.child_rollout(claim))

        def queue(argv):
            return self.finish_relay(argv, child_factory=pending_child, creation_outcome=("not_invoked", "catalog_mismatch"))

        pending = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], pending["request_id"])
        self.assertEqual(len(self.queue_calls), 1)

    def test_catalog_refusal_report_alone_keeps_claim(self):
        def invalidate_pair(_tool_call, output):
            output["call_id"] = "call_" + uuid.uuid4().hex

        def queue(argv):
            return self.finish_relay(argv, creation_outcome=("not_invoked", "catalog_mismatch"),
                                     output_transform=invalidate_pair)

        pending = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], pending["request_id"])
        self.assertEqual(len(self.queue_calls), 1)

    def test_catalog_uncertainty_keeps_claim_even_with_matching_report(self):
        def queue(argv):
            return self.finish_relay(argv, creation_outcome=("uncertain", "native_unconfirmed"))

        pending = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], pending["request_id"])
        self.assertEqual(len(self.queue_calls), 1)

    def test_catalog_refusal_can_resume_after_visible_claim_clear_loses_durability_ack(self):
        def decline(argv):
            return self.finish_relay(argv, creation_outcome=("not_invoked", "catalog_mismatch"))

        with self.lose_negative_publish_ack():
            first = self.assert_result(self.new("--timeout", "2", queue=decline), 6, "recovery_required")
        original_state = self.state_path().read_bytes()
        self.assertNotIn("desktop_relay", self.read_state())
        self.assertFalse(self.read_state()["bound"])
        self.assertIn("--resume-relay", first["recovery"]["resume_relay"])

        with mock.patch.object(bridge, "_sync_directory_chain", side_effect=OSError("fixture sync still unavailable")):
            again = self.assert_result(self.new("--resume-relay"), 6, "recovery_required")
        self.assertEqual(again["request_id"], first["request_id"])

        with mock.patch.object(bridge, "_sync_directory_chain", wraps=bridge._sync_directory_chain) as sync:
            resumed = self.assert_result(self.new("--resume-relay"), 1, "rejected")
        self.assertEqual(resumed["reason"], "catalog_mismatch")
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(resumed["launcher_round_id"], first["launcher_round_id"])
        sync.assert_called_once_with(self.state_path().parent)
        self.assertEqual(self.state_path().read_bytes(), original_state)

        round_dir = self.state_path("launcher").parent / "rounds" / first["launcher_round_id"]
        report = round_dir / "report.md"
        original_report = report.read_bytes()
        report.write_bytes(original_report + b"\n")
        with mock.patch.object(bridge, "_sync_directory_chain") as sync:
            changed_report = self.assert_result(self.new("--resume-relay"), 1, "rejected")
        self.assertNotEqual(changed_report["reason"], "catalog_mismatch")
        sync.assert_not_called()

        report.write_bytes(original_report)
        tag_path = round_dir / "round_meta.json"
        old_tag = json.loads(tag_path.read_bytes())
        del old_tag["desktop_relay_target_state_sha256"]
        tag_path.write_text(json.dumps(old_tag), encoding="utf-8")
        with mock.patch.object(bridge, "_sync_directory_chain") as sync:
            old = self.assert_result(self.new("--resume-relay"), 1, "rejected")
        self.assertEqual(old["reason"], "binding_mismatch")
        sync.assert_not_called()
        self.assertEqual(len(self.queue_calls), 1)

    def test_transport_refusal_can_resume_same_bound_archive_victim_after_visible_claim_clear(self):
        victim, _ = self.put_thread()
        self.bind("target", victim)

        def refuse_queue(argv):
            return subprocess.CompletedProcess(argv, 1, "", "Error: queue rejected before enqueue")

        with self.lose_negative_publish_ack():
            first = self.assert_result(self.archive("--timeout", "2", queue=refuse_queue), 6, "recovery_required")
        original_state = self.state_path().read_bytes()
        self.assertNotIn("desktop_relay", self.read_state())
        self.assertEqual(self.read_state()["thread_id"], victim)
        self.assertIn("--resume-relay", first["recovery"]["resume_relay"])

        with mock.patch.object(bridge, "_sync_directory_chain", wraps=bridge._sync_directory_chain) as sync:
            resumed = self.assert_result(self.archive("--resume-relay"), 1, "rejected")
        self.assertEqual(resumed["reason"], "not_dispatched")
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(resumed["launcher_round_id"], first["launcher_round_id"])
        sync.assert_called_once_with(self.state_path().parent)
        self.assertEqual(self.state_path().read_bytes(), original_state)

        prepared = self.invoke("prepare-round", "--project", "target", "--mode", "custom")
        self.assertEqual(prepared.rc, 0, prepared.stderr)
        with mock.patch.object(bridge, "_sync_directory_chain") as sync:
            changed_history = self.assert_result(self.archive("--resume-relay"), 1, "rejected")
        self.assertEqual(changed_history["reason"], "binding_mismatch")
        sync.assert_not_called()
        self.assertEqual(len(self.queue_calls), 1)

    def test_unknown_queue_outcome_and_repeated_create_keep_original_claim(self):
        def lose_response(argv):
            return subprocess.CompletedProcess(argv, 1, "", "Connection closed before acknowledgement")

        first = self.assert_result(self.new("--timeout", "2", queue=lose_response), 6, "recovery_required")
        original = self.state_path().read_bytes()
        claim = self.read_state()["desktop_relay"]
        self.assertEqual((claim["request_id"], claim["launcher_round_id"]),
                         (first["request_id"], first["launcher_round_id"]))
        self.assertIn("--resume-relay", str(first["recovery"]["resume_relay"]))
        self.assertNotEqual(self.new("--timeout", "0.1").rc, 0)
        unrelated, _ = self.put_thread()
        for command, options in (
            ("bind", ("--project", "target", "--thread", unrelated, "--repo", str(self.workspace))),
            ("unbind", ("--project", "target", "--json")),
            ("prepare-round", ("--project", "launcher", "--mode", "custom")),
            ("gc", ("--project", "launcher", "--apply", "--json")),
        ):
            with self.subTest(command=command):
                blocked = self.invoke(command, *options)
                self.assertEqual(blocked.rc, 1, (blocked.output, blocked.stderr))
        retry = self.new("--resume-relay", "--timeout", "0.1")
        self.assertIn(retry.rc, (3, 6), (retry.output, retry.stderr))
        self.assertEqual(retry.json["request_id"], first["request_id"])
        self.assertEqual(self.state_path().read_bytes(), original)
        self.assertEqual(len(self.queue_calls), 1)

    def test_pending_relay_blocks_cold_start_and_returns_only_original_recovery(self):
        def lose_response(argv):
            return subprocess.CompletedProcess(argv, 1, "", "Connection closed before acknowledgement")

        first = self.assert_result(self.new("--timeout", "2", queue=lose_response), 6, "recovery_required")
        original = self.state_path().read_bytes()
        cold = self.new(via=None)
        self.assertEqual(cold.rc, 1)
        self.assertEqual(cold.json["reason"], "relay_pending")
        self.assertIsNone(cold.json["url"])
        self.assertIsNone(cold.json["prompt"])
        for key in ("request_id", "requested_at_ms", "launcher_round_id", "recovery"):
            self.assertEqual(cold.json[key], first[key])

        # The initial reader can miss a claim that is visible to the later binding guard.
        guard = bridge._assert_no_relay_activity
        checked = []

        def miss_before_preflight(*args, **kwargs):
            checked.append(True)
            if len(checked) > 1:
                guard(*args, **kwargs)

        with mock.patch.object(bridge, "_assert_no_relay_activity", side_effect=miss_before_preflight):
            cold = self.new(via=None)
        self.assertEqual(cold.rc, 1)
        for key in ("url", "prompt"):
            self.assertIsNone(cold.json[key])
        for key in ("request_id", "requested_at_ms", "launcher_round_id", "recovery"):
            self.assertEqual(cold.json[key], first[key])

        checked.clear()
        with bridge.state_lock(self.runtime, "target"), mock.patch.object(
            bridge, "_assert_no_relay_activity", side_effect=miss_before_preflight,
        ):
            cold = self.new(via=None)
        self.assertEqual(cold.rc, 1)
        self.assertEqual(cold.json["reason"], "relay_pending")
        for key in ("url", "prompt"):
            self.assertIsNone(cold.json[key])
        self.assertEqual(cold.json["recovery"], first["recovery"])
        self.assertEqual(self.state_path().read_bytes(), original)
        self.assertEqual(len(self.queue_calls), 1)

    def test_relay_lock_deadline_does_not_wait_for_launcher_lock_after_queue(self):
        launcher_lock = self.state_path("launcher").with_name(".state.lock")
        holder_released = threading.Event()
        started = []

        def queue(argv):
            holder = launcher_lock.open("rb")
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            started.append(time.monotonic())

            def release():
                holder_released.set()
                holder.close()

            timer = threading.Timer(0.8, release)
            timer.start()
            self.addCleanup(timer.join)
            return self.accepted(argv)

        result = self.assert_result(self.new("--timeout", "0.15", queue=queue), 3, "timeout")
        self.assertEqual(len(started), 1)
        self.assertLess(time.monotonic() - started[0], 0.5)
        self.assertFalse(holder_released.is_set(), "The relay must return before the contested lock releases")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], result["request_id"])
        self.assertEqual(len(self.queue_calls), 1)
        # A standalone blocking caller still waits and then succeeds after the relay scope ends.
        with bridge.state_lock(self.runtime, "launcher"):
            self.assertTrue(holder_released.is_set())

    def test_relay_git_and_writer_probes_share_deadline_and_legacy_caps(self):
        writer_lock = self.codex / "thread-writer-locks" / f"{self.launcher}.lock"
        writer_lock.parent.mkdir()
        writer_lock.touch()
        probes = (
            (bridge.writer_lock_state, (self.codex, self.launcher), 3.0, "active"),
            (bridge._run_git, (self.workspace, ["rev-parse", "HEAD"]), 10.0, "123"),
        )
        for probe, args, default, success in probes:
            with self.subTest(probe=probe.__name__), mock.patch.object(
                bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "123\n", ""),
            ) as run:
                self.assertEqual(probe(*args), success)
                self.assertEqual(run.call_args.kwargs["timeout"], default)

                clock = [100.0]

                def expire_using_supplied_budget(argv, *, timeout, **kwargs):
                    clock[0] += timeout
                    raise subprocess.TimeoutExpired(argv, timeout)

                run.side_effect = expire_using_supplied_budget
                scope = bridge._RELAY_LOCK_DEADLINE.set(100.08)
                try:
                    with mock.patch.object(bridge.time, "monotonic", side_effect=lambda: clock[0]):
                        with self.assertRaises(bridge.DesktopTaskError) as timed_out:
                            probe(*args)
                        self.assertEqual(timed_out.exception.reason, "timeout")
                        self.assertAlmostEqual(run.call_args.kwargs["timeout"], 0.08)
                        with self.assertRaises(bridge.DesktopTaskError):
                            probe(*args)
                        self.assertEqual(run.call_count, 2, "An expired relay must not start another process")
                finally:
                    bridge._RELAY_LOCK_DEADLINE.reset(scope)

    def test_one_deadline_preserves_accepted_request_without_resending(self):
        monotonic = time.monotonic
        elapsed = 0

        def queue(argv):
            nonlocal elapsed
            accepted = self.finish_relay(argv)
            elapsed = 3
            return accepted

        with mock.patch.object(bridge.time, "monotonic", side_effect=lambda: monotonic() + elapsed):
            first = self.assert_result(self.new("--timeout", "2", queue=queue), 3, "timeout")
        claim = self.read_state()["desktop_relay"]
        self.assertEqual(claim["request_id"], first["request_id"])
        self.assertFalse(self.read_state().get("bound"))
        self.assertIn("--resume-relay", str(first["recovery"]["resume_relay"]))
        self.writer_states[self.launcher] = "idle"
        resumed = self.assert_result(self.new("--resume-relay", "--timeout", "2"), 0, "bound")
        self.assertEqual(resumed["request_id"], claim["request_id"])
        self.assertNotIn("desktop_relay", self.read_state())
        self.assertEqual(len(self.queue_calls), 1)

    def test_already_archived_target_clears_binding_without_queue_and_retains_history(self):
        target, _ = self.put_thread()
        self.bind("target", target)
        prep = self.invoke("prepare-round", "--project", "target", "--mode", "custom", "--task-text", "Fixture history")
        self.assertEqual(prep.rc, 0, prep.stderr)
        path = Path(prep.json["task_path"])
        history = path.read_bytes()
        self.update_thread(target, archived=1)
        self.assert_result(self.archive(), 0, "archived")
        state = self.read_state()
        self.assertIs(state["bound"], False)
        for key in ("thread_id", "thread_name", "thread_title", "rollout_path"):
            self.assertIsNone(state[key])
        self.assertNotIn("desktop_relay", state)
        self.assertEqual(path.read_bytes(), history)
        self.assertEqual(self.queue_calls, [])

    def test_direct_archive_can_resume_after_visible_unbind_loses_durability_ack(self):
        victim, _ = self.put_thread(archived=1)
        self.bind("target", victim)
        write_state = bridge._write_state_unlocked

        def lose_ack(root, project, state, *args):
            saved = write_state(root, project, state, *args)
            if project == "target" and not state["bound"]:
                raise bridge._DirectoryDurabilityError(saved, OSError("fixture direct archive sync failure"))
            return saved

        with mock.patch.object(bridge, "_write_state_unlocked", side_effect=lose_ack):
            first = self.assert_result(self.archive(), 6, "recovery_required")
        self.assertFalse(self.read_state()["bound"])
        self.assertNotIn("desktop_relay", self.read_state())
        self.assertIn("--resume-relay", first["recovery"]["resume_relay"])
        round_dir = self.state_path("launcher").parent / "rounds" / first["launcher_round_id"]
        tag = json.loads((round_dir / "round_meta.json").read_bytes())
        self.assertEqual(tag["desktop_relay"]["target"]["thread_id"], victim)
        self.assertIs(tag["desktop_relay_direct_archive"], True)
        self.assertFalse((round_dir / "dispatch.json").exists())
        with mock.patch.object(bridge, "_sync_directory_chain", side_effect=OSError("fixture sync still unavailable")):
            again = self.assert_result(self.archive("--resume-relay"), 6, "recovery_required")
        self.assertEqual(again["request_id"], first["request_id"])
        self.assertEqual(again["recovery"], first["recovery"])
        resumed = self.assert_result(self.archive("--resume-relay"), 0, "archived")
        self.assertEqual(resumed["thread_id"], victim)
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(self.queue_calls, [])

    def test_direct_archive_retains_claim_if_unbind_is_interrupted_before_publish(self):
        victim, _ = self.put_thread(archived=1)
        self.bind("target", victim)
        write_state = bridge._write_state_unlocked

        def interrupt(root, project, state, *args):
            if project == "target" and not state["bound"]:
                raise OSError("fixture stopped before direct archive publish")
            return write_state(root, project, state, *args)

        with mock.patch.object(bridge, "_write_state_unlocked", side_effect=interrupt):
            first = self.assert_result(self.archive(), 6, "recovery_required")
        claim = self.read_state()["desktop_relay"]
        self.assertEqual(claim["request_id"], first["request_id"])
        self.assertEqual(self.read_state()["thread_id"], victim)
        self.update_thread(victim, archived=0)
        self.assert_result(self.archive("--resume-relay"), 6, "recovery_required")
        self.assertEqual(self.read_state()["desktop_relay"], claim)
        self.update_thread(victim, archived=1)
        settled = self.assert_result(self.archive("--resume-relay"), 0, "archived")
        self.assertEqual(settled["request_id"], first["request_id"])
        self.assertFalse(self.read_state()["bound"])
        self.assertNotIn("desktop_relay", self.read_state())
        self.assertEqual(self.queue_calls, [])

    def test_create_binds_only_after_matching_launcher_and_delegated_child_proof(self):
        model = "fixture-model_v2.1"
        title = "Fixture's \"title\" $(data)"

        def make_child(claim):
            self.assertEqual((claim["target"]["model"], claim["target"]["thinking"], claim["target"]["title"]),
                             (model, "high", title))
            return self.child_rollout(claim, name=title, model=model, reasoning_effort="high")

        result = self.new("--model", model, "--thinking", "high", "--title", title, "--root", str(self.workspace),
                          "--timeout", "2", target=("--codex-project", "Fixture Workspace"),
                          queue=lambda argv: self.finish_relay(argv, child_factory=make_child))
        bound = self.assert_result(result, 0, "bound")
        self.assertEqual(self.read_state()["thread_id"], bound["thread_id"])
        self.assertEqual(self.read_state()["thread_name"], title)
        self.assertEqual(self.read_state()["thread_title"], "Fixture preview")
        self.assertNotIn("desktop_relay", self.read_state())
        self.assertEqual(len(self.queue_calls), 1)

    def test_paginated_launcher_proves_create_and_archive_from_paired_user_messages(self):
        victim, victim_path = self.put_thread()
        self.bind("victim", victim)
        with self.connection() as conn:
            conn.execute("ALTER TABLE threads ADD COLUMN history_mode TEXT DEFAULT 'paginated'")
        for path in (self.launcher_rollout, victim_path):
            first_line, _, tail = path.read_bytes().partition(b"\n")
            header = json.loads(first_line)
            header["payload"]["history_mode"] = "paginated"
            path.write_bytes(wire(header) + tail)

        created = self.assert_result(self.new(queue=lambda argv: self.finish_relay(argv, paginated_input=True)),
                                     0, "bound")
        self.assertEqual(self.read_state()["thread_id"], created["thread_id"])
        archived = self.invoke("archive", "--project", "victim", "--via", "launcher", "--json",
                               queue=lambda argv: self.finish_relay(argv, archive_value=1, paginated_input=True, project="victim"))
        self.assert_result(archived, 0, "archived")
        self.assertFalse(self.read_state("victim")["bound"])
        self.assertEqual(len(self.queue_calls), 2)

    def test_via_live_waits_do_not_create_sidebar_badges(self):
        pending = b""
        waits = []
        original_wait = bridge.KqueueWatcher.wait

        def queue(argv):
            nonlocal pending
            offset = self.launcher_rollout.stat().st_size
            result = self.finish_relay(argv, archive_value=1)
            with self.launcher_rollout.open("r+b") as rollout:
                rollout.seek(offset)
                pending = rollout.read()
                rollout.truncate(offset)
            return result

        def release_events(watcher, timeout):
            nonlocal pending
            if pending:
                waits.append(timeout)
                with self.launcher_rollout.open("ab") as rollout:
                    rollout.write(pending)
                pending = b""
            return original_wait(watcher, timeout)

        env = {
            "CODEX_BRIDGE_SIDEBAR_BADGE": "1",
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1",
            "ANTIGRAVITY_CSRF_TOKEN": "fixture-csrf",
            "ANTIGRAVITY_CONVERSATION_ID": "fixture-conversation",
        }
        with (mock.patch.dict(os.environ, env),
              mock.patch.object(bridge.request, "build_opener") as opener,
              mock.patch.object(bridge.KqueueWatcher, "wait", release_events)):
            self.assert_result(self.new("--timeout", "2", queue=queue), 0, "bound")
            victim = self.read_state()["thread_id"]
            self.writer_states[victim] = "idle"
            self.assert_result(self.archive("--timeout", "2", queue=queue), 0, "archived")
        self.assertEqual(len(waits), 2)
        opener.assert_not_called()
        self.assertFalse((self.runtime / ".sidebar_badges").exists())

    def test_launcher_terminal_alias_preserves_relay_proof_and_digest(self):
        def queue(argv):
            return self.finish_relay(argv, launcher_terminal="turn_complete", record_usage=True)

        result = self.assert_result(self.new("--timeout", "2", queue=queue), 0, "bound")
        self.assertEqual(self.read_state()["thread_id"], result["thread_id"])
        launcher_rounds = self.state_path("launcher").parent / "rounds"
        receipt, = launcher_rounds.glob("*/result.json")
        saved = json.loads(receipt.read_bytes())
        digest = bridge.stat_file_digest(receipt.with_name("report.md"))
        self.assertTrue(digest["non_empty"])
        self.assertEqual(saved["report_digest"], digest)
        self.assertEqual(saved["token_usage"]["totals"]["total_tokens"], 100)

    def test_launcher_task_error_cannot_prove_creation_or_explicit_attach(self):
        children = []

        def record_child(claim):
            child = self.child_rollout(claim)
            children.append(child)
            return child

        def queue(argv):
            return self.finish_relay(
                argv, child_factory=record_child, launcher_terminal="turn_complete", record_usage=True,
                launcher_error={"codexErrorInfo": {"cyberPolicy": {"httpStatusCode": 403}},
                                "message": "Fixture policy block", "additionalDetails": "fixture availability details"},
            )

        first = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        claim = self.read_state()["desktop_relay"]
        rdir = self.state_path("launcher").parent / "rounds" / claim["launcher_round_id"]
        saved = json.loads((rdir / "result.json").read_bytes())
        self.assertEqual(saved["status"], "task_error")
        self.assertEqual((saved["error_code"], saved["error_http_status"], saved["error_limit_kind"]), ("cyberPolicy", 403, "policy"))
        self.assertEqual(saved["error_additional_details"], "fixture availability details")
        self.assertEqual(saved["token_usage"]["totals"]["total_tokens"], 100)
        self.assertEqual(saved["delivery_status"], "not_applicable")
        self.assertTrue(saved["report_updated"])
        dispatch = json.loads((rdir / "dispatch.json").read_bytes())
        self.assertEqual(dispatch["phase"], "finalized")
        self.assertIsNone(bridge._prove_relay_launch(self.codex, dispatch, claim))

        attached = self.new("--attach-thread", children[0], "--request-id", first["request_id"],
                            "--created-after", str(first["requested_at_ms"]), via=None)
        self.assert_result(attached, 6, "recovery_required")
        self.assertFalse(self.read_state().get("bound"))
        self.assertEqual(self.read_state()["desktop_relay"], claim)
        self.assertEqual(len(self.queue_calls), 1)

    def test_launcher_task_error_retains_partial_report_facts(self):
        partial = '{"status":'

        def queue(argv):
            return self.finish_relay(
                argv, launcher_error="Fixture spend cap", report_transform=lambda _proof: partial,
            )

        outcome = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        rdir = self.state_path("launcher").parent / "rounds" / outcome["launcher_round_id"]
        saved = json.loads((rdir / "result.json").read_bytes())
        self.assertEqual(saved["status"], "task_error")
        self.assertEqual(saved["delivery_status"], "not_applicable")
        self.assertTrue(saved["report_exists"])
        self.assertTrue(saved["report_updated"])
        self.assertEqual(saved["report_digest"], {
            "exists": True, "size": len(partial.encode()), "non_empty": True,
            "sha256": hashlib.sha256(partial.encode()).hexdigest(),
        })
        self.assertEqual(saved["report_preview"], partial)
        claim = self.read_state()["desktop_relay"]
        with self.assertRaises(ValueError):
            bridge._read_relay_report(rdir / "report.md", claim)

    def test_launcher_task_error_cannot_prove_archive_with_archived_readback(self):
        target, _ = self.put_thread()
        self.bind("target", target)

        def queue(argv):
            return self.finish_relay(argv, archive_value=1, launcher_error="Fixture provider failure")

        first = self.assert_result(self.archive("--timeout", "2", queue=queue), 6, "recovery_required")
        original = self.read_state()
        self.assertTrue(original["bound"])
        self.assertEqual(original["thread_id"], target)
        rdir = self.state_path("launcher").parent / "rounds" / first["launcher_round_id"]
        saved = json.loads((rdir / "result.json").read_bytes())
        self.assertEqual(saved["status"], "task_error")
        self.assertEqual(saved["error_message"], "Fixture provider failure")
        resumed = self.assert_result(self.archive("--resume-relay", "--timeout", "2"), 6, "recovery_required")
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(self.read_state(), original)
        self.assertEqual(len(self.queue_calls), 1)

    def test_create_requires_readback_of_explicit_settings(self):
        def queue(argv):
            return self.finish_relay(
                argv, child_factory=lambda claim: self.child_rollout(claim, model="other-effective-model"),
            )

        result = self.new("--model", "fixture-model", "--timeout", "2", queue=queue)
        self.assert_result(result, 6, "recovery_required")
        self.assertFalse(self.read_state().get("bound"))
        self.assertTrue(self.read_state().get("desktop_relay"))
        self.assertEqual(len(self.queue_calls), 1)

    def test_pending_child_can_finish_in_the_original_wait(self):
        deferred = []
        scan = bridge._scan_relay_candidates

        def make_child(claim):
            child = self.child_rollout(claim)
            deferred.append(self.defer_child_completion(child))
            return child

        def observe_pending(*args, **kwargs):
            observed = scan(*args, **kwargs)
            if observed.pending and deferred:
                deferred.pop()()
            return observed

        def queue(argv):
            return self.finish_relay(argv, child_factory=make_child)

        with mock.patch.object(bridge, "_scan_relay_candidates", side_effect=observe_pending):
            bound = self.assert_result(self.new("--timeout", "2", queue=queue), 0, "bound")
        self.assertEqual(deferred, [], "The original scan must first observe incomplete child evidence")
        self.assertEqual(self.read_state()["thread_id"], bound["thread_id"])
        self.assertEqual(len(self.queue_calls), 1)

    def test_pending_child_uses_deadline_then_resumes_without_resending(self):
        deferred = []

        def make_child(claim):
            child = self.child_rollout(claim)
            deferred.append(self.defer_child_completion(child))
            return child

        def queue(argv):
            return self.finish_relay(argv, child_factory=make_child)

        first = self.assert_result(self.new("--timeout", "0.4", queue=queue), 3, "timeout")
        self.assertFalse(self.read_state().get("bound"))
        self.assertEqual(first["request_id"], self.read_state()["desktop_relay"]["request_id"])
        deferred.pop()()
        resumed = self.assert_result(self.new("--resume-relay", "--timeout", "2"), 0, "bound")
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(len(self.queue_calls), 1)

    def test_visible_binding_with_unconfirmed_directory_sync_can_resume(self):
        write_state = bridge._write_state_unlocked

        def lose_publish_ack(root, project, state, *args):
            saved = write_state(root, project, state, *args)
            if project == "target" and state.get("bound"):
                raise bridge._DirectoryDurabilityError(saved, OSError("fixture sync failure after publish"))
            return saved

        with mock.patch.object(bridge, "_write_state_unlocked", side_effect=lose_publish_ack):
            first = self.assert_result(self.new("--timeout", "2", queue=self.finish_relay), 6, "recovery_required")
        original = self.read_state()
        self.assertTrue(original["bound"])
        self.assertNotIn("desktop_relay", original)
        resumed = self.assert_result(self.new("--resume-relay", "--timeout", "2"), 0, "bound")
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(resumed["thread_id"], original["thread_id"])
        self.assertEqual(self.read_state(), original)
        self.assertEqual(len(self.queue_calls), 1)

    def test_generic_attach_cannot_claim_a_native_delegation_without_relay(self):
        pending = self.assert_result(self.new(via=None), 0, "awaiting_user")
        native = self.child_rollout(pending)
        result = self.new(
            "--attach-thread", native, "--request-id", pending["request_id"],
            "--created-after", str(pending["requested_at_ms"]), via=None,
        )
        self.assert_result(result, 1, "needs_manual_bind")
        self.assertFalse(self.state_path().exists())

    def test_launcher_report_cannot_replace_the_exact_program_output_pair(self):
        def alter_call_id(_call, tool_output):
            tool_output["call_id"] = "call_" + uuid.uuid4().hex

        def queue(argv):
            return self.finish_relay(argv, output_transform=alter_call_id)

        first = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], first["request_id"])
        self.assertFalse(self.read_state().get("bound"))
        again = self.assert_result(self.new("--resume-relay", "--timeout", "1"), 6, "recovery_required")
        self.assertEqual(again["request_id"], first["request_id"])
        self.assertEqual(len(self.queue_calls), 1)

    def test_launcher_program_result_does_not_authorize_a_different_report_uuid(self):
        def forged_report(proof):
            return json.dumps({**proof, "thread_id": str(uuid.uuid4())})

        def queue(argv):
            return self.finish_relay(argv, report_transform=forged_report)

        first = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], first["request_id"])
        self.assertFalse(self.read_state().get("bound"))
        self.assertEqual(len(self.queue_calls), 1)

    def test_exact_attach_reuses_the_claim_when_the_initial_report_is_missing(self):
        children = []

        def record_child(claim):
            child = self.child_rollout(claim)
            children.append(child)
            return child

        def queue(argv):
            return self.finish_relay(argv, child_factory=record_child, report_transform=lambda _proof: None)

        first = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertIn("--attach-thread", str(first["recovery"]["attach_thread"]))
        self.assertFalse(self.read_state().get("bound"))
        result = self.new("--attach-thread", children[0], "--request-id", first["request_id"],
                          "--created-after", str(first["requested_at_ms"]), via=None)
        self.assertEqual(self.assert_result(result, 0, "bound")["thread_id"], children[0])
        self.assertEqual(self.read_state()["thread_id"], children[0])
        self.assertNotIn("desktop_relay", self.read_state())
        self.assertEqual(len(self.queue_calls), 1)

    def test_synthetic_launcher_result_cannot_replace_the_raw_child_completion(self):
        def queue(argv):
            return self.finish_relay(argv, child_factory=lambda claim: self.child_rollout(claim, include_completion=False))

        first = self.assert_result(self.new("--timeout", "0.4", queue=queue), 3, "timeout")
        attach = self.new("--attach-thread", first["thread_id"], "--request-id", first["request_id"],
                          "--created-after", str(first["requested_at_ms"]), via=None)
        self.assert_result(attach, 6, "recovery_required")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], first["request_id"])
        self.assertFalse(self.read_state().get("bound"))
        self.assertEqual(len(self.queue_calls), 1)

    def test_duplicate_delegated_children_are_not_resolved_by_report_uuid(self):
        def make_children(claim):
            first = self.child_rollout(claim)
            self.child_rollout(claim)
            return first

        def queue(argv):
            return self.finish_relay(argv, child_factory=make_children)

        result = self.assert_result(self.new("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], result["request_id"])
        self.assertFalse(self.read_state().get("bound"))
        self.assertEqual(len(self.queue_calls), 1)

    def test_archive_requires_integer_sqlite_readback_and_reuses_original_claim(self):
        target, _ = self.put_thread()
        self.bind("target", target)

        def queue(argv):
            return self.finish_relay(argv, archive_value="1")

        first = self.assert_result(self.archive("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertEqual(self.read_state()["thread_id"], target)
        self.assertEqual(self.read_state()["desktop_relay"]["request_id"], first["request_id"])
        self.update_thread(target, archived=1)
        self.assert_result(self.archive("--resume-relay", "--timeout", "2"), 0, "archived")
        self.assertIs(self.read_state()["bound"], False)
        for key in ("thread_id", "thread_name", "thread_title", "rollout_path"):
            self.assertIsNone(self.read_state()[key])
        self.assertNotIn("desktop_relay", self.read_state())
        self.assertEqual(len(self.queue_calls), 1)

    def test_archive_resume_rejects_independently_archived_bit_without_original_invocation(self):
        target, _ = self.put_thread()
        self.bind("target", target)

        def queue(argv):
            return self.finish_relay(argv, archive_value=0, record_native=False,
                                     report_transform=lambda _proof: None)

        first = self.assert_result(self.archive("--timeout", "2", queue=queue), 6, "recovery_required")
        original = self.read_state()
        self.assertEqual(original["thread_id"], target)
        self.update_thread(target, archived=1)
        resumed = self.assert_result(self.archive("--resume-relay", "--timeout", "2"), 6, "recovery_required")
        self.assertEqual(resumed["reason"], "native_result_unproven")
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(self.read_state(), original)
        self.assertEqual(len(self.queue_calls), 1)

    def test_archive_resume_rejects_matching_native_pair_without_original_report(self):
        target, _ = self.put_thread()
        self.bind("target", target)

        def queue(argv):
            return self.finish_relay(argv, archive_value=1, report_transform=lambda _proof: None)

        first = self.assert_result(self.archive("--timeout", "2", queue=queue), 6, "recovery_required")
        self.assertEqual(first["reason"], "relay_report_unverified")
        self.assertEqual(first["thread_id"], target)
        original = self.read_state()
        resumed = self.assert_result(self.archive("--resume-relay", "--timeout", "2"), 6, "recovery_required")
        self.assertEqual(resumed["reason"], "relay_report_unverified")
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(self.read_state(), original)
        self.assertEqual(len(self.queue_calls), 1)

    def test_published_dispatched_archive_requires_original_report_and_machine_pair(self):
        target, _ = self.put_thread()
        self.bind("target", target)
        write_state = bridge._write_state_unlocked

        def lose_ack(root, project, state, *args):
            saved = write_state(root, project, state, *args)
            if project == "target" and not state["bound"]:
                raise bridge._DirectoryDurabilityError(saved, OSError("fixture archive sync failure after publish"))
            return saved

        def queue(argv):
            return self.finish_relay(argv, archive_value=1)

        with mock.patch.object(bridge, "_write_state_unlocked", side_effect=lose_ack):
            first = self.assert_result(self.archive("--timeout", "2", queue=queue), 6, "recovery_required")
        original = self.state_path().read_bytes()
        self.assertFalse(self.read_state()["bound"])
        self.assertNotIn("desktop_relay", self.read_state())
        report = self.state_path("launcher").parent / "rounds" / first["launcher_round_id"] / "report.md"
        original_report = report.read_bytes()
        report.write_bytes(original_report + b"\n")
        with mock.patch.object(bridge, "_sync_directory_chain") as sync:
            changed_report = self.assert_result(self.archive("--resume-relay", "--timeout", "2"), 6, "recovery_required")
        self.assertEqual(changed_report["reason"], "relay_report_unverified")
        self.assertEqual(changed_report["request_id"], first["request_id"])
        self.assertEqual(changed_report["recovery"], first["recovery"])
        self.assertEqual(self.state_path().read_bytes(), original)
        sync.assert_not_called()

        report.write_bytes(original_report)
        rollout_before = self.launcher_rollout.read_bytes()
        records = rollout_before.splitlines(keepends=True)
        records = [line for line in records if json.loads(line)["payload"].get("type") != "custom_tool_call_output"]
        self.launcher_rollout.write_bytes(b"".join(records))
        with mock.patch.object(bridge, "_sync_directory_chain") as sync:
            missing_pair = self.assert_result(self.archive("--resume-relay", "--timeout", "2"), 6, "recovery_required")
        self.assertEqual(missing_pair["reason"], "native_result_unproven")
        self.assertEqual(missing_pair["request_id"], first["request_id"])
        self.assertEqual(self.state_path().read_bytes(), original)
        sync.assert_not_called()

        self.launcher_rollout.write_bytes(rollout_before)
        resumed = self.assert_result(self.archive("--resume-relay", "--timeout", "2"), 0, "archived")
        self.assertEqual(resumed["request_id"], first["request_id"])
        self.assertEqual(resumed["thread_id"], target)
        self.assertEqual(self.state_path().read_bytes(), original)
        self.assertEqual(len(self.queue_calls), 1)

    def test_archive_deadline_blocks_unbind_after_readback_and_at_atomic_publish(self):
        readback = bridge._relay_archive_readback
        write_state = bridge._write_state_unlocked
        fsync = os.fsync
        monotonic = time.monotonic

        for queue_count, point in enumerate(("after_readback", "before_publish"), 1):
            with self.subTest(point=point):
                target, _ = self.put_thread()
                self.bind("target", target)
                expired = False

                def check_archive(*args):
                    nonlocal expired
                    archived = readback(*args)
                    if point == "after_readback" and archived == 1:
                        expired = True
                    return archived

                def sync_before_publish(fd):
                    nonlocal expired
                    fsync(fd)
                    expired = True

                def write_archive(root, project, state, *args):
                    if point == "before_publish" and project == "target" and not state["bound"]:
                        with mock.patch.object(bridge.os, "fsync", side_effect=sync_before_publish):
                            return write_state(root, project, state, *args)
                    return write_state(root, project, state, *args)

                def queue(argv):
                    return self.finish_relay(argv, archive_value=1)

                with (
                    mock.patch.object(bridge.time, "monotonic", side_effect=lambda: monotonic() + (3 if expired else 0)),
                    mock.patch.object(bridge, "_relay_archive_readback", side_effect=check_archive),
                    mock.patch.object(bridge, "_write_state_unlocked", side_effect=write_archive),
                ):
                    first = self.assert_result(self.archive("--timeout", "2", queue=queue), 3, "timeout")
                self.assertTrue(expired)
                pending = self.read_state()
                self.assertTrue(pending["bound"])
                self.assertEqual(pending["thread_id"], target)
                self.assertEqual(pending["desktop_relay"]["request_id"], first["request_id"])
                resumed = self.assert_result(self.archive("--resume-relay", "--timeout", "2"), 0, "archived")
                self.assertEqual(resumed["request_id"], first["request_id"])
                self.assertEqual(resumed["thread_id"], target)
                self.assertNotIn("desktop_relay", self.read_state())
                self.assertEqual(len(self.queue_calls), queue_count)

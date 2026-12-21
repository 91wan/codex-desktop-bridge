"""Real kqueue and loopback ConversationService tests with private rollouts."""

import contextlib
import hashlib
import http.server
import io
import json
import os
import shlex
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from _loader import BRIDGE, bridge, cached_cli, invoke_bridge
from test_bridge import _add_subagent, _seed_queue_db, _seed_state_db, _seed_subagent_schema
from test_dispatch_profile import tree_image


START = "2026-01-01T00:00:00Z"
END = "2026-01-01T00:10:00Z"
POLICY_ERROR = {"codex_error_info": "cyber_policy", "message": "Fixture provider stopped the turn."}
RUNNING, ERROR = bridge.SIDEBAR_BADGE_RUNNING, bridge.SIDEBAR_BADGE_ERROR
CONVERSATION_ID = "fixture-conversation"


def event(kind, turn_id, timestamp=None, **fields):
    return {
        "type": "event_msg",
        "timestamp": timestamp,
        "payload": {"type": kind, "turn_id": turn_id, **fields},
    }


class ConversationServer(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # Avoid slow socket.getfqdn("127.0.0.1") reverse-DNS stalls on CI runners.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def __init__(self):
        super().__init__(("127.0.0.1", 0), ConversationHandler)
        self.title = "Fixture title"
        self.requests = []
        self.updates = []
        self.wrapped = False
        self.reply_status = 200
        self.redirect_url = None
        self.changed = threading.Condition()

    @property
    def address(self):
        return f"127.0.0.1:{self.server_port}"

    def wait_until(self, predicate):
        with self.changed:
            return self.changed.wait_for(predicate, timeout=4)


class ConversationHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with self.server.changed:
            self.server.requests.append((self.path, self.headers, None))
        self.send_error(405)

    def do_POST(self):
        service = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with service.changed:
            service.requests.append((self.path, self.headers, body))
            if self.path.endswith("/UpdateConversation") and service.reply_status == 200:
                service.title = body["annotations"]["title"]
                service.updates.append(service.title)
            answer = {
                "annotations": {} if service.title is None else {"title": service.title},
                "state": {"summary": "Automatic fixture summary"},
            }
            if service.wrapped:
                answer = {"conversation": answer}
            status, location = service.reply_status, service.redirect_url
            service.changed.notify_all()
        wire = json.dumps(answer).encode("utf-8")
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.wfile.write(wire)

    def log_message(self, _format, *args):
        pass


class LiveWatchFixture(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.home = self.base / "codex"
        self.repo = self.base / "workspace"
        self.runtime = self.base / "runtime"
        self.rollout = self.home / "sessions" / "rollout-fixture-thread.jsonl"
        self.rollout.parent.mkdir(parents=True)
        self.repo.mkdir()
        self.append({"type": "session_meta", "payload": {"id": "fixture-thread", "title": "多字节"}})
        _seed_state_db(self.home, [("fixture-thread", "Fixture", str(self.rollout), str(self.repo))])
        _seed_queue_db(self.home, [])
        self.state_file = self.runtime / "projects" / "fixture" / "state.json"
        self.round_dir = self.state_file.parent / "rounds" / "round-001"
        self.cli = [sys.executable, "-B", str(cached_cli()[0])]
        self.cli_args = [
            "--codex-home", str(self.home), "--bridges-dir", str(self.runtime),
        ]
        self.env = {
            **os.environ,
            "CODEX_BRIDGE_SIDEBAR_BADGE": "0",
            "CODEX_BIN": str(self.base / "fixture-codex"),
            "FIXTURE_ROLLOUT": str(self.rollout),
        }
        binding = self.run_inprocess(
            "bind", "--project", "fixture", "--thread", "fixture-thread", CODEX_BIN="/usr/bin/true",
        )
        self.assertEqual(binding["state"]["thread_id"], "fixture-thread")

    def append(self, *items):
        with self.rollout.open("ab") as stream:
            for item in items:
                stream.write((json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8"))

    def launch(self, *args, json_output=True, raw_source=False, **environment):
        prefix = [sys.executable, "-B", str(BRIDGE)] if raw_source else self.cli
        child = subprocess.Popen(
            [*prefix, *self.cli_args, *args, *(("--json",) if json_output else ())],
            cwd=self.base, env={**self.env, **environment}, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
        )

        def cleanup():
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)

        self.addCleanup(cleanup)
        return child

    def result(self, child, rc=0, *, json_output=True):
        stdout, stderr = child.communicate(timeout=9)
        return self.check_output(child.returncode, stdout, stderr, rc, json_output)

    def run_inprocess(self, *args, json_output=True, rc=0, **environment):
        actual, stdout, stderr = invoke_bridge(
            [*self.cli_args, *args, *(("--json",) if json_output else ())],
            cwd=self.base, env={**self.env, **environment}, capture_exit=True,
        )
        return self.check_output(actual, stdout, stderr, rc, json_output)

    def check_output(self, actual, stdout, stderr, rc, json_output):
        self.assertEqual(actual, rc, (stdout, stderr))
        if json_output:
            self.assertEqual(stderr, "")
            return json.loads(stdout)
        return stdout, stderr

    def watch(self, *args, timeout="5", **env):
        return self.launch("watch", "--project", "fixture", "--timeout", timeout, *args, **env)

    def watch_sync(self, *args, rc=0, timeout="5", json_output=True, **env):
        return self.run_inprocess("watch", "--project", "fixture", "--timeout", timeout, *args,
                                  rc=rc, json_output=json_output, **env)

    def dispatch(self, *args, json_output=True):
        return self.launch("dispatch", "--project", "fixture", "--mode", "custom",
                           "--task-text", "Synthetic task", *args, json_output=json_output)

    def dispatch_sync(self, *args, rc=0, json_output=True, **env):
        return self.run_inprocess("dispatch", "--project", "fixture", "--mode", "custom",
                                  "--task-text", "Synthetic task", *args, rc=rc, json_output=json_output, **env)

    def status(self, *args):
        return self.run_inprocess("status", *(args or ("--project", "fixture")))

    def assert_open(self, result, active_id, started_at, count):
        self.assertEqual(
            (result["active_turn_id"], result["active_turn_started_at"], result["active_turn_count"]),
            (active_id, started_at, count),
        )

    def fixture_queue(self):
        program = self.base / "queue.py"
        program.write_text(
            r"""import json, os, sys, uuid
thread = sys.argv[sys.argv.index("--thread") + 1]
token = sys.argv[sys.argv.index("--message") + 1].splitlines()[0]
with open(os.environ["FIXTURE_ROLLOUT"], "a", encoding="utf-8") as f:
    for record in (
        {"type": "event_msg", "timestamp": "2026-01-01T00:00:00Z",
         "payload": {"type": "task_started", "turn_id": "queued"}},
        {"type": "response_item", "payload": {
            "type": "message", "role": "user", "content": token,
            "internal_chat_message_metadata_passthrough": {"turn_id": "queued"},
        }},
    ):
        f.write(json.dumps(record) + "\n")
print(f"Queued message {uuid.uuid4()} for thread {thread}.")
""",
            encoding="utf-8",
        )
        script = Path(self.env["CODEX_BIN"])
        script.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-B", str(program)]) + ' "$@"\n')
        script.chmod(0o700)

    def start_server(self):
        server = ConversationServer()
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join, 4)
        self.addCleanup(server.shutdown)
        return server


class ActiveTurnTests(LiveWatchFixture):
    def test_status_is_read_only_with_aliases_unkeyed_partial_and_unavailable(self):
        original = self.state_file.read_bytes()
        self.assert_open(self.status(), None, None, 0)
        self.append(event("task_started", "first", START), event("turn_started", "latest", started_at=1767225600))
        with self.rollout.open("ab") as stream:
            stream.write(b'{"payload":{"type":"task_complete"')
        self.assert_open(self.status(), "latest", "2026-01-01T00:00:00+00:00", 2)
        self.assert_open(self.status("--all")["projects"][0], None, None, None)
        self.assertEqual(self.state_file.read_bytes(), original)
        with self.rollout.open("ab") as stream:
            stream.write(b"malformed\n")
        self.append(event("turn_aborted", None), event("task_complete", "first", END, error=POLICY_ERROR))
        self.assert_open(self.status(), None, None, 0)
        self.append(event("task_started", None, START))
        self.assert_open(self.status(), None, START, 1)
        self.append(event("turn_complete", None, END))
        self.assert_open(self.status(), None, None, 0)
        self.rollout.unlink()
        self.assert_open(self.status(), None, None, None)
        os.mkfifo(self.rollout)
        self.assert_open(self.status(), None, None, None)
        self.watch_sync("--attach-active", rc=1, json_output=False)
        self.assertFalse((self.runtime / ".sidebar_badges").exists())

    def test_live_status_and_attach_watch_project_client_turn_id(self):
        for turn, begin, end, expected_status, expected_id in (
            ("fixture-open", "fixture-client", "fixture-client", "task_complete", "fixture-client"),
            (None, "anonymous-client", None, "task_complete", "anonymous-client"),
            (None, "anonymous-client", None, "turn_aborted", "anonymous-client"),
            (None, "anonymous-client", "different-client", "turn_aborted", None),
        ):
            with self.subTest(turn=turn, status=expected_status, terminal_id=end):
                self.append(event("turn_started", turn, START, turn_attribution={"clientTurnId": begin}))
                active = self.status()
                self.assertEqual(active["active_client_turn_id"], begin)
                self.assertEqual(active["active_turn_id"], turn)
                follower, state = bridge._open_active_turn_watch(self.rollout, self.home, "fixture-thread")
                with contextlib.closing(follower):
                    terminal = "turn_complete" if expected_status == "task_complete" else "turn_aborted"
                    self.append(event(terminal, turn, END, clientTurnId=end))
                    self.assertEqual(follower.wait_for_terminal(state, 1, 0), expected_status)
                result = bridge.build_result_summary(
                    project="fixture", thread_id="fixture-thread", rollout_path=self.rollout, mode="watch",
                    round_id=None, dispatch_seq=None, status=expected_status, watch_state=state, task_path=None,
                    report_path=None, report_before_meta=None, git_snapshot={}, watch_elapsed_sec=0,
                )
                self.assertEqual((result["turn_id"], result["client_turn_id"]), (turn, expected_id))
                self.assertIsNone(self.status()["active_client_turn_id"])

    def test_plain_watch_merges_anonymous_opening_and_terminal_client_ids(self):
        cases = (
            ("turn_complete", "task_complete", 0, {}, "opening-client"),
            ("turn_complete", "task_complete", 0, {"clientTurnId": "other-client"}, None),
            ("turn_aborted", "turn_aborted", 4, {}, "opening-client"),
            ("turn_aborted", "turn_aborted", 4, {"clientTurnId": "other-client"}, None),
        )
        for terminal, status, code, fields, expected_id in cases:
            for opening_in_prefix in (False, True):
                with self.subTest(terminal=terminal, fields=fields, opening_in_prefix=opening_in_prefix):
                    offset = self.rollout.stat().st_size
                    self.append(event("turn_started", None, START, turn_attribution={"clientTurnId": "opening-client"}))
                    if opening_in_prefix:
                        offset = self.rollout.stat().st_size
                    self.append(event(terminal, None, END, **fields))
                    flags = ("--no-question-pause",) if opening_in_prefix else ()
                    result = self.result(self.watch("--from-offset", str(offset), *flags, timeout="0"), code)
                    self.assertEqual((result["status"], result["turn_id"], result["client_turn_id"]),
                                     (status, None, expected_id))

    def test_plain_watch_anonymous_attribution_respects_parallel_openings(self):
        offset = self.rollout.stat().st_size
        self.append(event("task_started", None, START, client_turn_id="first-client"),
                    event("task_started", None, START, client_turn_id="second-client"),
                    event("task_complete", None, END, client_turn_id="terminal-client"))
        result = self.watch_sync("--from-offset", str(offset), timeout="0")
        self.assertEqual((result["status"], result["client_turn_id"]), ("task_complete", "terminal-client"))
        self.append(event("task_complete", None, END))

        offset = self.rollout.stat().st_size
        self.append(event("task_started", None, START, client_turn_id="anonymous-client"),
                    event("task_started", "keyed", START, client_turn_id="keyed-client"),
                    event("task_complete", None, END))
        result = self.watch_sync("--from-offset", str(offset), timeout="0")
        self.assertEqual((result["status"], result["client_turn_id"]), ("task_complete", "anonymous-client"))
        self.append(event("task_complete", "keyed", END))

        for fields, expected_id in (
            ({}, None),
            ({"clientTurnId": None}, None),
            ({"clientTurnId": "terminal-client"}, "terminal-client"),
            ({"client_turn_id": "terminal-client", "turn_attribution": {"clientTurnId": "conflicting-client"}}, None),
        ):
            with self.subTest(terminal_fields=fields):
                offset = self.rollout.stat().st_size
                self.append(event("task_started", None, START, client_turn_id="anonymous-client"),
                            event("task_started", "parallel", START, client_turn_id="keyed-client"),
                            event("turn_aborted", None, END, **fields))
                result = self.watch_sync("--from-offset", str(offset), timeout="0", rc=4)
                self.assertEqual((result["status"], result["turn_id"], result["client_turn_id"]),
                                 ("turn_aborted", None, expected_id))
            self.append(event("task_complete", "parallel", END))

        offset = self.rollout.stat().st_size
        self.append(event("task_started", "sole", START, client_turn_id="keyed-client"),
                    event("turn_aborted", None, END))
        result = self.watch_sync("--from-offset", str(offset), timeout="0", rc=4)
        self.assertEqual((result["status"], result["turn_id"], result["client_turn_id"]),
                         ("turn_aborted", None, "keyed-client"))

    def test_dispatch_unkeyed_abort_client_turn_id_respects_parallel_anonymous_opening(self):
        header = self.rollout.read_bytes()
        for label, with_anonymous, terminal, expected_code, expected_status, expected_id in (
            ("sole keyed opening merges on unkeyed abort", False, event("turn_aborted", None, END),
             4, "turn_aborted", "own-client"),
            ("parallel anonymous opening leaves unkeyed abort without terminal id as None", True,
             event("turn_aborted", None, END), 4, "turn_aborted", None),
            ("parallel anonymous opening preserves terminal clientTurnId on unkeyed abort", True,
             event("turn_aborted", None, END, clientTurnId="terminal-client"), 4, "turn_aborted", "terminal-client"),
            ("parallel anonymous opening still merges explicit keyed completion", True,
             event("task_complete", "queued", END), 0, "task_complete", "own-client"),
        ):
            with self.subTest(case=label):
                self.rollout.write_bytes(header)
                self.fixture_queue()
                queue_script = self.base / "queue.py"
                extra = ([event("task_started", None, START, clientTurnId="anonymous-client")]
                         if with_anonymous else []) + [terminal]
                queue_script.write_text(
                    queue_script.read_text(encoding="utf-8")
                    .replace('"type": "task_started", "turn_id": "queued"',
                             '"type": "task_started", "turn_id": "queued", "client_turn_id": "own-client"')
                    .replace('print(f"Queued',
                             f'with open(os.environ["FIXTURE_ROLLOUT"], "a", encoding="utf-8") as extra_out:\n'
                             f'    for item in {extra!r}: extra_out.write(json.dumps(item) + "\\n")\n'
                             'print(f"Queued'),
                    encoding="utf-8",
                )
                receipt = self.dispatch_sync("--timeout", "2", rc=expected_code)
                saved = json.loads((Path(receipt["task_path"]).parent / "result.json").read_bytes())
                self.assertEqual((receipt["status"], receipt["turn_id"], receipt["client_turn_id"]),
                                 (expected_status, "queued", expected_id))
                self.assertEqual((saved["status"], saved["turn_id"], saved["client_turn_id"]),
                                 (expected_status, "queued", expected_id))

    def test_no_open_turn_and_conflicting_flags(self):
        _, stderr = self.result(self.watch("--attach-active", raw_source=True), 1, json_output=False)
        self.assertIn("No active open turn", stderr)
        self.assertIn("plain watch", stderr)
        for flags in (("--from-offset", "0"), ("--resume-inflight",), ("--round-id", "round-001"), ("--reverify-report",)):
            with self.subTest(flags=flags):
                _, stderr = self.run_inprocess("watch", "--project", "fixture", "--timeout", "5", "--attach-active", *flags,
                                               rc=1, json_output=False)
                self.assertIn(f"--attach-active cannot be combined with {flags[0]}", stderr)

    def test_attach_unkeyed_turn_ignores_keyed_completion_and_uses_opening_timestamp(self):
        self.append(event("task_started", None, START), event("task_complete", "foreign", END))
        follower, state = bridge._open_active_turn_watch(self.rollout, self.home, "fixture-thread")
        with contextlib.closing(follower):
            self.append(event("task_complete", None, END))
            self.assertEqual(follower.wait_for_terminal(state, 1, 0), "task_complete")
        result = bridge.build_result_summary(
            project="fixture", thread_id="fixture-thread", rollout_path=self.rollout,
            mode="watch", round_id=None, dispatch_seq=None, status="task_complete", watch_state=state,
            task_path=None, report_path=None, report_before_meta=None, git_snapshot={}, watch_elapsed_sec=0,
        )
        self.assertEqual((result["turn_id"], result["turn_started_at"], result["elapsed_sec"]), (None, START, 600))

    def test_multiple_anonymous_terminals_settle_their_candidate_group(self):
        self.append(event("task_started", None, START), event("turn_started", None, START))
        self.append(event("task_complete", None, END))
        self.assert_open(self.status(), None, None, 1)
        _, stderr = self.run_inprocess("watch", "--project", "fixture", "--timeout", "5", "--attach-active",
                                       rc=1, json_output=False)
        self.assertIn("latest open turn is ambiguous", stderr)
        self.append(event("turn_complete", None, END))
        self.assert_open(self.status(), None, None, 0)
        _, stderr = self.run_inprocess("watch", "--project", "fixture", "--timeout", "5", "--attach-active",
                                       rc=1, json_output=False)
        self.assertIn("No active open turn", stderr)

    def test_rewritten_anonymous_opening_cannot_match_a_replacement(self):
        self.append(event("task_started", None, START))
        inode = self.rollout.stat().st_ino
        open_follower = bridge.RolloutFollower.open

        def replace_opening(follower, **options):
            with self.rollout.open("r+b") as stream:
                stream.truncate(len(stream.readline()))
            self.append(event("task_started", None, "2026-01-02T00:00:00Z"),
                        event("task_complete", None, "2026-01-02T00:01:00Z"))
            self.assertEqual(self.rollout.stat().st_ino, inode)
            return open_follower(follower, **options)

        with mock.patch.object(bridge.RolloutFollower, "open", replace_opening):
            follower, state = bridge._open_active_turn_watch(self.rollout, self.home, "fixture-thread")
        with contextlib.closing(follower), self.assertRaisesRegex(RuntimeError, "selected turn opening changed"):
            follower.wait_for_terminal(state, 1, 0)
        self.assertIsNone(state.terminal_event)

    def test_attachment_keeps_scanned_descriptor_through_rotation(self):
        self.append(event("task_started", "prior", START))
        boundary = self.rollout.stat().st_size
        self.append(event("turn_started", "selected", START))
        rotated = self.rollout.with_suffix(".jsonl.1")
        open_follower = bridge.RolloutFollower.open

        def rotate(follower, **options):
            self.append(event("task_complete", "prior", END), event("task_complete", "selected", END))
            self.rollout.rename(rotated)
            self.append(event("task_complete", "replacement", END))
            return open_follower(follower, **options)

        with mock.patch.object(bridge.RolloutFollower, "open", rotate):
            follower, state = bridge._open_active_turn_watch(self.rollout, self.home, "fixture-thread")
        with contextlib.closing(follower):
            self.assertEqual(follower.parsed_offset, boundary)
            self.assertEqual(state.active_turns, {"prior"})
            self.assertEqual(follower.wait_for_terminal(state, 1, 0), "task_complete")
            self.assertEqual(state.terminal_event["payload"]["turn_id"], "selected")


class ReviewerLoopTests(LiveWatchFixture):
    def configure_real_tree(self):
        thread = str(uuid.uuid4())
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": thread}}) + "\n")
        state = json.loads(self.state_file.read_bytes())
        bridge._write_json_atomic(self.state_file, {**state, "thread_id": thread})
        db_path = _seed_state_db(self.home, [(thread, "Fixture", str(self.rollout), str(self.repo))])
        with contextlib.closing(sqlite3.connect(db_path)) as db, db:
            _seed_subagent_schema(db)
            for path in ("/root/reviewer_63", "/root/coder_reviewer"):
                _add_subagent(db, self.home, thread, "queued", "queued", created=1767225602000,
                              status="closed", native_path=path)
        return thread

    def test_repeat_guarded_resume_keeps_owner_and_original_quota_until_terminal(self):
        thread = self.configure_real_tree()
        self.fixture_queue()
        preview = self.dispatch_sync("--dry-run", "--max-reviewers", "2")
        self.assertEqual(preview["max_reviewers_per_round"], 2)
        self.assertFalse(self.round_dir.exists())
        paused = self.dispatch_sync("--max-reviewers=1", "--rework", "--batch-id=batch", rc=10)
        self.assertEqual((paused["turn_id"], paused["thread_id"], paused["observed_reviewers"]), ("queued", thread, 2))
        self.assertEqual(paused["subagent_telemetry"]["active_children"], 0)
        self.assertNotIn("interrupt_command", paused)
        resume = shlex.split(paused["resume_watch_command"])
        self.assertIn("--no-loop-guard", resume)
        self.assertIn("--round-id=round-001", resume)
        before = json.loads(self.state_file.read_bytes())
        dispatch = json.loads((self.round_dir / "dispatch.json").read_bytes())
        self.assertIsNone(dispatch["checkpoint"]["terminal_status"])
        self.assertFalse((self.round_dir / "result.json").exists())
        for _ in range(2):
            again = self.watch_sync("--resume-inflight", "--round-id", "round-001", "--max-reviewers=1", rc=10)
            self.assertEqual((again["round_id"], again["turn_id"]), ("round-001", "queued"))
            self.assertEqual(json.loads(self.state_file.read_bytes()), before)
        self.append(event("turn_aborted", "queued", END, reason="interrupted"))
        stopped = self.watch_sync("--resume-inflight", "--round-id", "round-001", "--no-loop-guard", rc=4)
        self.assertEqual(stopped["abort_reason"], "interrupted")
        self.assertEqual(stopped["subagent_telemetry"]["scope"], "turn")
        self.assertEqual(stopped["subagent_telemetry"]["spawned_total"], 2)
        after = json.loads(self.state_file.read_bytes())
        self.assertEqual(after["batch_loops"], before["batch_loops"])
        self.assertFalse(after["in_flight_rounds"])

    def guard_follow(self, samples, *, action=None, timeout=0.12, managed=False, checkpoint=None,
                     question_probe=None, prefix=None, limit=1):
        token = "fixture-run"
        self.rollout.write_bytes(b"")
        self.append({"type": "session_meta", "payload": {"id": "fixture-thread"}})
        fp = bridge.compute_file_fingerprint(self.rollout, self.rollout.stat().st_size)
        follower = bridge.RolloutFollower(self.rollout, fp["offset"], self.home, "fixture-thread", expected_fingerprint=fp)
        state = bridge.TurnWatchState(run_token=token if managed else None, observation_prefix_idle=True)
        if prefix is None:
            prefix = [event("task_started", "ours", START)]
            if managed:
                prefix.append({"type": "response_item", "payload": {
                    "type": "message", "role": "user", "content": bridge.format_run_marker(token),
                    "internal_chat_message_metadata_passthrough": {"turn_id": "ours"},
                }})

        def sample(turn, opening, root, deadline):
            samples.append((turn, opening))
            if action is not None:
                action()
            return {"scope": "active_turn", "role_counts": {"reviewer": 2}}

        try:
            follower.open()
            self.append(*prefix)
            return follower.wait_for_terminal(state, timeout, 0, max_reviewers=limit, sample_subagents=sample,
                                              on_checkpoint=checkpoint, dispatch_seq=1 if managed else None,
                                              question_probe=question_probe)
        finally:
            follower.close()

    def test_terminal_then_pending_question_win_over_sampling_and_a_second_drain(self):
        for same_batch in (False, True):
            calls = []
            terminal = event("task_complete", "ours", END)
            outcome = self.guard_follow(
                calls, prefix=[event("task_started", "ours", START), terminal] if same_batch else None,
                action=None if same_batch else lambda: self.append(terminal),
                question_probe=lambda _tracker, _turn: [],
            )
            self.assertEqual(outcome, "task_complete")
            self.assertEqual(len(calls), 0 if same_batch else 1)
        for same_batch in (False, True):
            calls = []
            ready = same_batch

            def pending(_tracker, target):
                return [{"call_id": "fixture-question"}] if ready and target == "ours" else []

            def submitted():
                nonlocal ready
                ready = True

            self.assertEqual(self.guard_follow(calls, action=submitted, question_probe=pending), "question_pending")
            self.assertEqual(len(calls), 0 if same_batch else 1)
        # With a pending question and terminal in the second drain, terminal wins.
        ready = False
        def after_sample():
            nonlocal ready
            ready = True
            self.append(event("turn_aborted", "ours", END))

        self.assertEqual(self.guard_follow([], action=after_sample, question_probe=pending), "turn_aborted")

    def test_timeout_noop_ambiguous_unowned_and_threshold_equal_do_not_pause(self):
        for timeout, prefix, expected_calls, limit in (
            (0, None, 0, 1),
            (0.05, [event("task_started", "ours", START), event("task_started", None, START)], 0, 1),
            (0.05, [event("task_started", "ours", START)], 0, None),
            (0.05, [event("task_started", "ours", START)], 1, 2),
        ):
            with self.subTest(timeout=timeout, prefix=prefix, limit=limit):
                calls = []
                self.assertEqual(self.guard_follow(calls, timeout=timeout, prefix=prefix, limit=limit), "timeout")
                self.assertEqual(len(calls), expected_calls)
        calls = []
        self.assertEqual(self.guard_follow(calls, managed=True, checkpoint=lambda _: True,
                                           prefix=[event("task_started", "ours", START)]), "timeout")
        self.assertFalse(calls)

    def test_guard_requires_checkpoint_after_sample_and_rejects_a_competing_watcher(self):
        checkpoint = mock.Mock(side_effect=(True, False))
        samples = []
        with self.assertRaisesRegex(RuntimeError, "reviewer checkpoint was not saved"):
            self.guard_follow(samples, managed=True, checkpoint=checkpoint)
        self.assertEqual(samples, [("ours", START)])
        self.assertEqual(checkpoint.call_count, 2)
        self.assertFalse(self.round_dir.exists())

    def test_guard_debounces_unavailable_samples_and_activity(self):
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": "fixture-thread"}}) + "\n")
        fp = bridge.compute_file_fingerprint(self.rollout, self.rollout.stat().st_size)
        follower = bridge.RolloutFollower(self.rollout, fp["offset"], self.home, "fixture-thread", expected_fingerprint=fp)
        self.append(event("task_started", "ours", START))
        state = bridge.TurnWatchState(observation_prefix_idle=True)
        waits, samples = [], []
        now = 0.0

        def wait(seconds):
            nonlocal now
            waits.append(seconds)
            now += min(seconds, 5)
            self.append(event("agent_message", "ours"))
            return []

        def sample(*_):
            samples.append(now)
            return None

        try:
            follower.open()
            with (mock.patch.object(bridge.time, "monotonic", side_effect=lambda: now),
                  mock.patch.object(follower.watcher, "wait", side_effect=wait)):
                self.assertEqual(follower.wait_for_terminal(state, 31, 0, max_reviewers=1,
                                                              sample_subagents=sample), "timeout")
        finally:
            follower.close()
        self.assertEqual(samples, [0, 15, 30])
        self.assertEqual(waits[0], 15)


class TerminalObservationTests(LiveWatchFixture):
    @staticmethod
    def usage(response, *, turn="ours", thread="fixture-thread", **fields):
        delta = fields.pop("usage", {"input_tokens": 93, "output_tokens": 27})
        return {"type": "token_usage_record", "payload": {
            "thread_id": thread, "turn_id": turn, "session_id": thread, "root_turn_id": "ours",
            "response_id": response, "usage": delta, **fields,
        }}

    @staticmethod
    def snapshot(total, last, **info):
        def vector(value):
            return {"input_tokens": value, "output_tokens": value, "cached_input_tokens": 0, "reasoning_output_tokens": 0}

        return event("token_count", None, info={"total_token_usage": vector(total), "last_token_usage": vector(last), **info})

    def observe(self, *records, expected="task_complete", floor=0, on_wait=None, timeout=2, state=None):
        self.rollout.write_bytes(b"")
        self.append(*records)
        fingerprint = bridge.compute_file_fingerprint(self.rollout, floor)
        follower = bridge.RolloutFollower(self.rollout, floor, self.home, "fixture-thread", expected_fingerprint=fingerprint)
        state = state if state is not None else bridge.TurnWatchState(observation_prefix_idle=True)
        try:
            follower.open()
            self.assertEqual(follower.wait_for_terminal(state, timeout, 0, on_wait=on_wait), expected)
            return state.terminal_observation or {}
        finally:
            follower.close()

    def test_paginated_native_observation_prefers_deltas_and_retains_unknown_model(self):
        first = {"input_tokens": 93, "cache_read_input_tokens": 18, "output_tokens": 27, "reasoning_output_tokens": 8}
        second = {"input_tokens": 57, "cached_input_tokens": 12, "output_tokens": 23, "reasoning_output_tokens": 4}
        self.rollout.write_bytes(b"")
        self.append({"type": "session_meta", "payload": {"id": "fixture-thread", "cli_version": "0.173.0",
                                                         "history_mode": "paginated"}})
        floor = self.rollout.stat().st_size
        first_record = self.usage("resp-one", usage=first, turn_token_usage={"total_tokens": 120},
                                  thread_token_usage={"total_tokens": 800})
        self.append(
            event("turn_started", "ours", START),
            {"type": "turn_context", "payload": {"turn_id": "ours", "model": "context-only"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Fixture"}},
            event("item_completed", "ours", thread_id="fixture-thread",
                  item={"type": "UserMessage", "content": [{"type": "text", "text": "Fixture"}]}),
            first_record, self.snapshot(60, 60), first_record,
            {"type": "compacted", "payload": {"latest_token_usage_record": first_record["payload"]}},
            self.snapshot(2, 2),
            self.usage("resp-child", thread="child-thread", turn="child-turn"),
            self.usage("resp-two", usage=second, turn_token_usage={"total_tokens": 200}),
            self.snapshot(40, 40), event("turn_complete", "ours", END), self.usage("after-terminal"),
        )
        result = self.watch_sync("--from-offset", str(floor))
        totals = {"input_tokens": 150, "cached_input_tokens": 30, "output_tokens": 50,
                  "reasoning_output_tokens": 12, "total_tokens": 200}
        self.assertEqual(result["token_usage"], {"coverage": "observed", "source": "token_usage_record", "totals": totals,
                                               "by_model": [{"model": None, "totals": totals}]})
        for key in ("error_code", "error_message", "error_http_status", "error_limit_kind", "error_additional_details"):
            self.assertIn(key, result)
            self.assertIsNone(result[key])
        human, _ = self.result(self.watch("--from-offset", str(floor), json_output=False), json_output=False)
        self.assertIn("Tokens observed: 200 total", human)

    def test_native_model_subcounts_invalid_vectors_and_budgets(self):
        start, stop = event("task_started", "ours"), event("task_complete", "ours")
        zero = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0, "reasoning_output_tokens": 0}
        records = (self.usage("b", model="z_model", usage=zero), self.usage("c", model="a-model"),
                   self.usage("d", model="unsafe/model", usage={"input_tokens": 1, "output_tokens": 2, "cached_input_tokens": 0}))
        observed = self.observe(start, *records, stop)["token_usage"]
        self.assertEqual([row["model"] for row in observed["by_model"]], ["a-model", "z_model", None])
        self.assertEqual(observed["by_model"][1]["totals"], {**zero, "total_tokens": 0})
        self.assertIsNone(observed["totals"]["cached_input_tokens"])
        self.assertIsNone(observed["totals"]["reasoning_output_tokens"])
        self.assertEqual(observed["totals"]["total_tokens"], 123)

        for overrides in ({"input_tokens": True}, {"input_tokens": 1.0}, {"input_tokens": -1},
                          {"input_tokens": 2**53}, {"cached_input_tokens": 2},
                          {"reasoning_output_tokens": 2}, {"total_tokens": 3},
                          {"cached_input_tokens": 0, "cache_read_input_tokens": 1}):
            with self.subTest(vector=overrides):
                vector = {"input_tokens": 1, "output_tokens": 1, **overrides}
                self.assertIsNone(self.observe(start, self.usage("bad", usage=vector), stop)["token_usage"])
        for failing_records in (
            (self.usage("dup", model="a"), self.usage("dup", model="b")),
            (self.usage("dup"), self.usage("dup", usage={"input_tokens": 4, "output_tokens": 2})),
            (self.usage("界" * 86),), (self.usage("resp-no-session", session_id=None),),
            (self.usage("max", usage={"input_tokens": 2**53 - 1, "output_tokens": 0}), self.usage("second", model="second")),
            tuple(self.usage(f"resp-{index}", model=f"model-{index}") for index in range(33)),
        ):
            self.assertIsNone(self.observe(start, *failing_records, stop)["token_usage"])
        with mock.patch.object(bridge, "_MAX_TOKEN_RESPONSES", 1):
            self.assertIsNone(self.observe(start, self.usage("one"), self.usage("two"), stop)["token_usage"])
        self.assertIsNone(self.observe(start, stop)["token_usage"])

    def test_legacy_delta_requires_baseline_and_exclusive_unreset_epoch(self):
        baseline, sample = self.snapshot(50, 10), self.snapshot(70, 20)
        start, stop = event("task_started", "ours"), event("task_complete", "ours")
        observed = self.observe(baseline, start, sample, sample, self.snapshot(80, 10), stop)["token_usage"]
        self.assertEqual(observed["source"], "token_count")
        self.assertEqual(observed["totals"]["total_tokens"], 60)
        self.assertEqual(observed["by_model"], [{"model": None, "totals": observed["totals"]}])
        floor = len((json.dumps(baseline, ensure_ascii=False) + "\n").encode("utf-8"))
        self.assertEqual(self.observe(baseline, start, sample, stop, floor=floor)["token_usage"]["totals"]["total_tokens"], 40)
        foreign_baseline = {**baseline, "payload": {**baseline["payload"], "thread_id": "other-thread"}}
        foreign_floor = len((json.dumps(foreign_baseline, ensure_ascii=False) + "\n").encode("utf-8"))
        self.assertIsNone(self.observe(foreign_baseline, start, sample, stop, floor=foreign_floor)["token_usage"])
        for prefix, records in (
            ((), (sample,)), ((baseline,), (baseline,)),
            ((baseline,), (self.snapshot(70, 10),)), ((baseline,), (sample, self.snapshot(60, 10))),
            ((baseline,), (self.snapshot(70, 20, model_context_window=140),)),
            ((baseline,), (sample, {"type": "compacted", "payload": {}}, sample)),
            ((baseline,), (event("context_compacted", "ours"), sample)),
            ((baseline,), (event("thread_rolled_back", "ours"), sample)),
            ((baseline,), (event("task_started", "other"), sample)),
            ((baseline,), (event("agent_message", "other", message="Competing output"), sample)),
            ((baseline,), (event("agent_message", "other-a", turnId="other-b", thread_id="fixture-thread"), sample)),
            ((baseline,), (event("task_started", None), sample)),
            ((baseline,), (self.usage("child", turn="child", thread="other"), sample)),
            ((baseline,), (self.usage("bad-native", usage={}), sample)),
            ((baseline,), (self.usage("unknown-owner", thread=None), sample)),
            ((self.usage("before-start"), baseline), (sample,)),
        ):
            with self.subTest(records=records):
                self.assertIsNone(self.observe(*prefix, start, *records, stop)["token_usage"])
        observation = self.observe(baseline, start, self.usage("one"), event("context_compacted", "ours"),
                                   self.usage("two"), sample, stop)["token_usage"]
        self.assertEqual((observation["source"], observation["totals"]["total_tokens"]), ("token_usage_record", 240))

    def test_gateway_and_auth_errors_on_correlated_abort(self):
        for tag, kind, guidance in (
            ("gatewaySpendLimitExceeded", "spend_limit", "gateway budget owner"),
            ("daybreakRedStrongSessionRequired", "auth", "passkey/SSO"),
            ("strongSessionRequired", "auth", "passkey/SSO"),
            ("accessProgramNotEnabled", "auth", "access program eligibility"),
        ):
            snake = bridge._error_code_key(tag)
            for info in (snake, tag, {tag: {}}):
                with self.subTest(info=info):
                    side = event("error", "ours", thread_id="fixture-thread", willRetry=False,
                                 error={"codexErrorInfo": info})
                    proof = self.observe(event("turn_started", "ours"), side, event("turn_aborted", "ours"),
                                         expected="turn_aborted")
                    error = proof["abort_error"]
                    self.assertEqual(error["error_limit_kind"], kind)
                    note = bridge._turn_error_guidance("turn_aborted", kind, error["error_code"], None)
                    self.assertIn(guidance, note)
                    self.assertIn("Pause automatic retries", note)

    def test_failed_steer_clears_stale_window_error_without_ending_turn(self):
        stale = event("error", "ours", thread_id="fixture-thread", will_retry=False, code="rate_limit")
        for info in ("active_turn_not_steerable", "activeTurnNotSteerable", {"activeTurnNotSteerable": {"turnKind": "review"}}):
            for terminal in ("turn_aborted", "task_complete"):
                with self.subTest(info=info, terminal=terminal):
                    state = bridge.TurnWatchState(observation_prefix_idle=True)
                    side = event("error", "ours", thread_id="fixture-thread", willRetry=False,
                                 error={"codexErrorInfo": info, "message": "Cannot steer"})
                    proof = self.observe(event("turn_started", "ours"), stale, side, event(terminal, "ours"),
                                         expected=terminal, state=state)
                    self.assertIsNone(proof["abort_error"])
                    self.assertIsNone(bridge._reconcile_terminal_fields(state)["error_code"])
                    result = bridge.build_result_summary(
                        project="fixture", thread_id="fixture-thread", rollout_path=self.rollout,
                        mode="watch", round_id=None, dispatch_seq=None, status=terminal, watch_state=state,
                        task_path=None, report_path=None, report_before_meta=None, git_snapshot={}, watch_elapsed_sec=0,
                    )
                    self.assertEqual((result["status"], result["error_code"]), (terminal, None))
                    if terminal == "turn_aborted":
                        self.assertIn("manual stop", result["note"])

    def test_correlated_abort_uses_exact_ids_retry_state_and_terminal_boundary(self):
        start = event("turn_started", "ours")
        side = {"type": "event_msg", "payload": {"type": "error", "threadId": "fixture-thread", "turnId": "ours",
                                                 "willRetry": False, "codexErrorInfo": "projectSpendLimitExceeded"}}
        abort = event("turn_aborted", "ours", reason="fixture")
        proof = self.observe(start, side, abort, expected="turn_aborted")
        self.assertEqual(proof["abort_error"]["error_limit_kind"], "spend_limit")
        native_message = "  Fixture rate \n"
        nested = event("error", "ours", thread_id="fixture-thread", will_retry=False,
                       error={"codex_error_info": "rate_limit", "message": native_message})
        proof = self.observe(start, side, nested, abort, expected="turn_aborted")
        self.assertEqual(proof["abort_error"]["error_code"], "rate_limit")
        self.assertEqual(proof["abort_error"]["error_message"], native_message)
        for records in (
            (side, event("error", "ours", thread_id="fixture-thread", will_retry=True)),
            (side, event("agent_message", "ours", message="continuing")),
            (side, self.usage("sampling")), (side, self.snapshot(2, 2)),
            (side, event("task_started", "other")), (side, event("task_started", None)),
            (side, event("agent_message", "other", message="Competing output")),
            (event("agent_message", "other-a", turnId="other-b", thread_id="fixture-thread"), side),
            (event("agent_message", "ours", thread_id="fixture-thread", threadId="ambiguous-thread"), side),
            (event("error", "ours", thread_id="other", will_retry=False, message="foreign"),),
            (event("error", "other", thread_id="fixture-thread", will_retry=False, message="foreign"),),
            (event("error", "ours", thread_id="fixture-thread", will_retry=0, message="not explicit"),),
            (event("error", "ours", will_retry=False, message="missing thread"),),
            (event("error", "ours", thread_id="fixture-thread", will_retry=False, willRetry=True, message="conflict"),),
        ):
            with self.subTest(records=records):
                self.assertIsNone(self.observe(start, *records, abort, expected="turn_aborted")["abort_error"])
        embedded = event("turn_aborted", "ours", error="Fixture embedded", reason="fixture")
        self.assertIsNone(self.observe(start, side, embedded, expected="turn_aborted")["abort_error"])
        self.assertEqual(self.observe(start, side, expected="timeout", timeout=0.03), {})

    def test_single_fd_scan_proves_full_range_and_bounds_reads(self):
        finish = bridge._TerminalWindow.finish
        original_pread = os.pread
        calls = []
        padding = "x" * (bridge._OBSERVATION_CHUNK + 5_000)
        before = {"type": "response_item", "payload": {"data": padding}}
        terminal = event("task_complete", "ours")
        records = (before, event("task_started", "ours"), self.usage("ours"), before, terminal)
        floor = len((json.dumps(before, ensure_ascii=False) + "\n").encode("utf-8"))
        end = sum(len((json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")) for item in records)

        def tracked(window, fd, terminal_end, *args):
            self.assertEqual(terminal_end, end)
            self.assertEqual(window.floor, floor)

            def read(target, size, position):
                self.assertEqual(target, fd)
                if size > bridge.ANCHOR_WINDOW_BYTES:
                    calls.append((position, size))
                return original_pread(target, size, position)

            with mock.patch.object(bridge.os, "pread", side_effect=read):
                return finish(window, fd, terminal_end, *args)

        with mock.patch.object(bridge._TerminalWindow, "finish", tracked):
            proof = self.observe(*records, self.usage("after"), floor=floor)
        self.assertEqual(proof["token_usage"]["totals"]["total_tokens"], 120)
        self.assertEqual(calls, [(floor, bridge._OBSERVATION_CHUNK),
                                 (floor + bridge._OBSERVATION_CHUNK, end - floor - bridge._OBSERVATION_CHUNK)])
        self.assertEqual(proof["range_sha256"], hashlib.sha256(self.rollout.read_bytes()[floor:end]).hexdigest())

        for mode in ("rewrite", "short_read", "expired", "range_cap"):
            def changed(window, fd, terminal_end, *args):
                read = original_pread
                if mode == "rewrite":
                    position = floor + 2_000
                    self.assertEqual(original_pread(fd, 1, position), b"x")
                    writer = os.open(self.rollout, os.O_WRONLY)
                    try:
                        os.pwrite(writer, b"y", position)
                    finally:
                        os.close(writer)
                elif mode == "short_read":
                    def read(target, size, position):
                        return original_pread(target, size - 1 if size > bridge.ANCHOR_WINDOW_BYTES else size, position)
                with (mock.patch.object(bridge.os, "pread", side_effect=read),
                      mock.patch.object(bridge, "_OBSERVATION_SECONDS", 0 if mode == "expired" else 0.75)):
                    return finish(window, fd, terminal_end, *args)

            cap = 2_000 if mode == "range_cap" else bridge._OBSERVATION_WINDOW
            with (self.subTest(mode=mode), mock.patch.object(bridge._TerminalWindow, "finish", changed),
                  mock.patch.object(bridge, "_OBSERVATION_WINDOW", cap)):
                self.assertEqual(self.observe(*records, floor=floor), {})

        fingerprint = bridge.compute_fd_fingerprint

        def short_terminal_anchor(fd, offset, **options):
            if offset != end:
                return fingerprint(fd, offset, **options)

            def short_read(target, size, position):
                return original_pread(target, size - 1, position)

            with mock.patch.object(bridge.os, "pread", side_effect=short_read):
                return fingerprint(fd, offset, **options)

        with mock.patch.object(bridge, "compute_fd_fingerprint", side_effect=short_terminal_anchor):
            self.assertEqual(self.observe(*records, floor=floor), {})

    def test_oversize_line_late_abort_and_generation_changes_omit_observation(self):
        start, terminal = event("task_started", "ours"), event("task_complete", "ours")
        huge = {"type": "response_item", "payload": {"data": "x" * bridge._OBSERVATION_LINE}}
        self.assertEqual(self.observe(start, huge, self.usage("ours"), terminal), {})
        self.assertEqual(self.observe(*(event("task_started", str(index)) for index in range(16)), start, terminal), {})
        state = bridge.TurnWatchState(run_token="fixture", target_turn_id="ours", observation_prefix_idle=True)
        abort = event("turn_aborted", None, error="Embedded earlier abort")
        self.assertEqual(self.observe(start, self.usage("ours"), event("task_started", "other"), abort,
                                      event("task_complete", "other"), expected="turn_aborted", state=state), {})
        self.assertEqual(state.terminal_event, abort)

        for rotation in (True, False):
            def replace():
                if rotation:
                    self.rollout.rename(self.rollout.with_suffix(".jsonl.1"))
                self.rollout.write_bytes(b"")
                self.append(start, self.usage("after-change"), terminal)

            with self.subTest(rotation=rotation):
                self.assertEqual(self.observe(start, self.usage("before-change"), on_wait=replace), {})

    def test_attach_replays_verified_opening_and_partial_or_corrupt_lines_remain_conservative(self):
        start, terminal = event("task_started", "ours"), event("task_complete", "ours")
        self.append(start, self.usage("ours"))
        follower, state = bridge._open_active_turn_watch(self.rollout, self.home, "fixture-thread")
        try:
            self.append(terminal)
            self.assertEqual(follower.wait_for_terminal(state, 2, 0), "task_complete")
            self.assertEqual(state.terminal_observation["token_usage"]["totals"]["total_tokens"], 120)
        finally:
            follower.close()

        def append_raw(raw):
            with self.rollout.open("ab") as stream:
                stream.write(raw)

        for malformed in (b'{"type":"response_item","payload":{"bad":"\xff"}}\n', b"{bad-json}\n"):
            def append_bad_then_terminal():
                append_raw(malformed)
                self.append(terminal)

            self.assertEqual(self.observe(start, self.usage("ours"), on_wait=append_bad_then_terminal), {})
        self.assertEqual(self.observe(start, self.usage("ours"), expected="timeout", timeout=0.04,
                                      on_wait=lambda: append_raw(json.dumps(terminal).encode("utf-8"))), {})


class SidebarBadgeTests(LiveWatchFixture):
    def setUp(self):
        super().setUp()
        self.server = self.start_server()
        self.env.update(
            CODEX_BRIDGE_SIDEBAR_BADGE="1",
            ANTIGRAVITY_LS_ADDRESS=self.server.address,
            ANTIGRAVITY_CSRF_TOKEN="fixture-csrf",
            ANTIGRAVITY_CONVERSATION_ID=CONVERSATION_ID,
        )
        key = hashlib.sha256(CONVERSATION_ID.encode()).hexdigest()
        self.lease_path = self.runtime / ".sidebar_badges" / f"{key}.json"

    def wait_for_title(self, expected):
        self.assertTrue(self.server.wait_until(lambda: self.server.title == expected), self.server.requests)

    def wait_for_get(self, count=1):
        self.assertTrue(self.server.wait_until(lambda: len(self.server.requests) >= count), self.server.requests)

    def test_active_dispatch_after_automatic_resume_does_not_queue_or_touch_sidebar(self):
        self.fixture_queue()
        self.append(
            event("task_started", "interrupted", START),
            event("turn_aborted", "interrupted", END, reason="interrupted"),
            event("thread_settings_applied", None),
            event("task_started", "resumed", END, turn_attribution={"turn_trigger": "desktop"}),
        )
        before = tree_image(self.base)
        for json_output in (False, True):
            with self.subTest(json_output=json_output):
                child = self.dispatch("--timeout", "0.7", json_output=json_output)
                result = self.result(child, 1, json_output=json_output)
                if json_output:
                    self.assertTrue(result.pop("detail"))
                    self.assertEqual(result, {
                        "status": "rejected",
                        "reason": "active_turn_in_progress",
                        "project": "fixture",
                        "thread_id": "fixture-thread",
                        "active_turn_count": 1,
                        "active_turn_id": "resumed",
                        "active_turn_started_at": END,
                        "active_turn_trigger": "desktop",
                        "active_turns": ["resumed"],
                        "pending_null_abort_count": 0,
                        "attach_command": "bridge.py watch --project fixture --attach-active --json",
                    })
                else:
                    stdout, stderr = result
                    self.assertEqual(stdout, "")
                    self.assertTrue(stderr.startswith("ERROR: "))
                    for token in ("count=1", "resumed", END, "watch --project fixture --attach-active",
                                  "--allow-queue-while-active"):
                        self.assertIn(token, stderr)
                self.assertEqual(tree_image(self.base), before)
                self.assertEqual(self.server.requests, [])

    def test_dispatch_and_watch_running_then_clean_with_protocol_headers(self):
        self.fixture_queue()
        self.server.title = ERROR + RUNNING + ERROR + "  Fixture title  "
        self.server.wrapped = True
        # A bogus proxy must not receive the loopback request or the CSRF header.
        proxy = self.start_server()
        self.env.update(
            ANTIGRAVITY_LS_ADDRESS=f"localhost:{self.server.server_port}",
            http_proxy=f"http://{proxy.address}", no_proxy="",
        )
        base_title = "  Fixture title  "
        dispatched = self.dispatch("--timeout", "5")
        self.wait_for_title(RUNNING + base_title)
        self.append(event("task_complete", "queued", END, client_turn_id="dispatch-client"))
        result = self.result(dispatched)
        self.assertEqual((result["turn_id"], result["client_turn_id"]), ("queued", "dispatch-client"))
        self.assertEqual(json.loads((self.round_dir / "result.json").read_bytes())["client_turn_id"], "dispatch-client")
        self.assertEqual(self.server.title, base_title)

        watched = self.watch()
        self.wait_for_title(RUNNING + base_title)
        self.append(event("task_started", "later", START, turn_attribution={"client_turn_id": "watch-client"}),
                    event("task_complete", "later", END))
        result = self.result(watched)
        self.assertEqual((result["turn_id"], result["client_turn_id"]), ("later", "watch-client"))
        self.assertEqual(self.server.updates, [RUNNING + base_title, base_title] * 2)
        self.assertEqual(proxy.requests, [])
        for method, headers, body in self.server.requests:
            self.assertIn(method, ("/product.v1.ConversationService/GetConversation",
                                   "/product.v1.ConversationService/UpdateConversation"))
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(headers["Connect-Protocol-Version"], "1")
            self.assertEqual(headers["x-antigravity-csrf-token"], "fixture-csrf")
            self.assertEqual(body["conversationId"], CONVERSATION_ID)
            self.assertEqual(set(body), {"conversationId", "annotations"} if method.endswith("/UpdateConversation")
                             else {"conversationId"})

    def test_attach_after_policy_error_tracks_only_latest_and_keeps_full_receipt(self):
        self.append(
            event("task_started", "stopped", START),
            event("task_complete", "stopped", END, error=POLICY_ERROR),
            event("task_started", "older", START),
            event("turn_started", "resumed", started_at=1767225600),
        )
        self.assert_open(self.status(), "resumed", "2026-01-01T00:00:00+00:00", 2)
        report = self.base / "report.md"
        child = self.watch("--attach-active", "--report-file", str(report))
        self.wait_for_title(RUNNING + "Fixture title")
        with self.server.changed:
            self.server.title = "新的手动标题  "
        report.write_text("Synthetic report\n", encoding="utf-8")
        self.append(
            event("task_complete", "older", END, error=POLICY_ERROR),
            event("turn_aborted", "foreign", END),
            event("turn_complete", "resumed", END, duration_ms=600000),
        )
        result = self.result(child)
        self.assertEqual(self.server.title, "新的手动标题  ")
        self.assertEqual(result["turn_id"], "resumed")
        self.assertEqual(result["turn_started_at"], "2026-01-01T00:00:00+00:00")
        self.assertEqual(result["turn_completed_at"], END)
        self.assertEqual(result["elapsed_sec"], 600)
        self.assertEqual(result["duration_ms"], 600000)
        self.assertLess(result["watch_elapsed_sec"], result["elapsed_sec"])
        self.assertEqual(result["report_digest"]["sha256"], hashlib.sha256(report.read_bytes()).hexdigest())
        self.assertIsNone(result["error_code"])

    def test_attach_matches_anonymous_abort_after_other_turn_closes(self):
        self.append(event("task_started", None, START), event("task_started", "ours", START))
        child = self.watch("--attach-active")
        self.wait_for_title(RUNNING + "Fixture title")
        self.append(event("task_complete", None, END), event("turn_aborted", None, END))
        result = self.result(child, 4)
        self.assertEqual((result["status"], result["turn_id"]), ("turn_aborted", "ours"))
        self.assert_open(self.status(), None, None, 0)

    def test_attach_keeps_unique_abort_when_other_terminal_assignments_are_ambiguous(self):
        self.append(
            event("task_started", None, START), event("task_started", None, START),
            event("task_complete", None, END),
            event("task_started", None, START), event("task_started", "ours", START),
        )
        self.assert_open(self.status(), "ours", START, 3)
        child = self.watch("--attach-active")
        self.wait_for_title(RUNNING + "Fixture title")
        self.append(
            event("turn_aborted", None, END, reason="Fixture target abort"),
            event("task_complete", None, END), event("task_complete", None, END),
        )
        result = self.result(child, 4)
        self.assertEqual((result["turn_id"], result["abort_reason"]), ("ours", "Fixture target abort"))
        self.assert_open(self.status(), None, None, 0)

    def test_task_error_abort_and_timeout_mark_attention(self):
        outcomes = (
            (event("task_complete", "ours", END, error=POLICY_ERROR), 8, "task_error"),
            (event("turn_aborted", "ours", END), 4, "turn_aborted"),
            (None, 3, "timeout"),
        )
        for terminal, code, status in outcomes:
            with self.subTest(status=status):
                self.append(event("task_started", "ours", START))
                child = self.watch("--attach-active", timeout="5" if terminal else "0.7")
                self.wait_for_title(RUNNING + "Fixture title")
                if terminal:
                    self.append(terminal)
                result = self.result(child, code)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["turn_id"], "ours")
                self.assertEqual(result["turn_started_at"], START)
                self.assertEqual(result["error_code"], "cyber_policy" if code == 8 else None)
                self.assertEqual(result["error_message"], POLICY_ERROR["message"] if code == 8 else None)
                self.assertEqual(self.server.title, ERROR + "Fixture title")

    def test_cancel_signals_clear_badge_before_process_exits(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                child = self.watch()
                self.wait_for_title(RUNNING + "Fixture title")
                child.send_signal(sig)
                self.assertEqual(self.result(child, 128 + sig, json_output=False), ("", ""))
                self.assertEqual(self.server.title, "Fixture title")
                self.assertFalse(self.lease_path.exists())

    def test_sigterm_during_cleanup_clears_instead_of_leaving_green_or_red(self):
        cleanup_get = threading.Event()
        allow_reply = threading.Event()
        original = ConversationHandler.do_POST

        def delay_cleanup(handler):
            if handler.path.endswith("/GetConversation") and len(self.server.requests) == 2:
                cleanup_get.set()
                allow_reply.wait(4)
            return original(handler)

        with mock.patch.object(ConversationHandler, "do_POST", delay_cleanup):
            try:
                child = self.watch()
                self.wait_for_title(RUNNING + "Fixture title")
                self.append(event("turn_aborted", "ours", END))
                self.assertTrue(cleanup_get.wait(3))
                child.send_signal(signal.SIGTERM)
                time.sleep(0.32)
                allow_reply.set()
                stdout, stderr = self.result(child, 143, json_output=False)
            finally:
                allow_reply.set()
        self.assertEqual(stderr, "")
        self.assertEqual(json.loads(stdout)["status"], "turn_aborted")
        self.assertEqual(self.server.updates, [RUNNING + "Fixture title", "Fixture title"])
        self.assertFalse(self.lease_path.exists())

    def test_slow_sidebar_does_not_hold_up_timeout_receipt(self):
        request_seen = threading.Event()
        allow_reply = threading.Event()
        original = ConversationHandler.do_POST

        def delay(handler):
            request_seen.set()
            allow_reply.wait(4)
            return original(handler)

        with mock.patch.object(ConversationHandler, "do_POST", delay):
            try:
                child = self.watch(timeout="0.35")
                self.assertTrue(request_seen.wait(3))
                stdout, stderr = child.communicate(timeout=1.25)
                self.assertEqual(child.returncode, 3, (stdout, stderr))
                self.assertEqual(stderr, "")
                receipt = json.loads(stdout)
                self.assertEqual(receipt["status"], "timeout")
                self.assertLess(receipt["watch_elapsed_sec"], 1.25)
            finally:
                allow_reply.set()
        self.assertEqual(self.server.updates, [])

    def test_lease_orphan_classification_preserves_detached_and_unverified_watchers(self):
        cases = (
            (100, {100}, b"1", False, False),
            (100, set(), b"1", True, False),
            ({"pid": 100, "ppid": 1}, set(), b"1", True, False),
            ({"pid": 100, "ppid": 101}, set(), b"1", True, False),
            ({"pid": 100, "ppid": 101}, {101}, b"1", False, True),
            ({"pid": 100, "ppid": 101}, {101}, b"102", True, True),
            ({"pid": 100, "ppid": 101}, {101}, b"", True, True),
            ({"pid": 100, "ppid": 101}, {101}, subprocess.TimeoutExpired("/bin/ps", 1), True, True),
        )
        for entry, missing, parent, alive, ps_expected in cases:
            with self.subTest(entry=entry, missing=missing, parent=parent):
                def kill(pid, sig):
                    self.assertEqual(sig, 0)
                    if pid in missing:
                        raise ProcessLookupError

                ps = mock.Mock(side_effect=parent) if isinstance(parent, Exception) else mock.Mock(
                    return_value=subprocess.CompletedProcess([], 0, parent))
                with mock.patch.object(bridge.os, "kill", side_effect=kill), mock.patch.object(bridge.subprocess, "run", ps):
                    self.assertIs(bridge._is_lease_alive(entry), alive)
                if ps_expected:
                    ps.assert_called_once_with(["/bin/ps", "-o", "ppid=", "-p", "100"],
                                               capture_output=True, check=True, timeout=1.0)
                else:
                    ps.assert_not_called()

    def test_two_watchers_and_a_dead_pid(self):
        self.lease_path.parent.mkdir()
        exited = subprocess.Popen(["/usr/bin/true"])
        self.assertEqual(exited.wait(timeout=2), 0)
        self.lease_path.write_text(json.dumps({"dead-token": exited.pid}))
        self.append(event("task_started", "first", START))
        first = self.watch("--attach-active")
        self.wait_for_title(RUNNING + "Fixture title")
        self.append(event("turn_started", "second", START))
        second = self.watch("--attach-active")
        self.wait_for_get(3)  # The second watcher registered before performing its initial Get.
        entries = json.loads(self.lease_path.read_text()).values()
        self.assertCountEqual(entries, [{"pid": first.pid, "ppid": os.getpid()}, {"pid": second.pid, "ppid": os.getpid()}])
        self.append(event("task_complete", "first", END, error=POLICY_ERROR))
        self.assertEqual(self.result(first, 8)["turn_id"], "first")
        self.assertEqual(self.server.title, RUNNING + "Fixture title")
        self.assertEqual(list(json.loads(self.lease_path.read_text()).values()), [{"pid": second.pid, "ppid": os.getpid()}])
        self.append(event("task_complete", "second", END))
        self.assertEqual(self.result(second)["turn_id"], "second")
        self.assertFalse(self.lease_path.exists())
        self.assertEqual(self.server.updates, [RUNNING + "Fixture title", "Fixture title"])

    def test_untitled_skips_updates(self):
        requests_before = 0
        for original in (None, "  "):
            with self.subTest(title=original):
                self.server.title = original
                child = self.watch()
                self.wait_for_get(requests_before + 1)
                self.append(event("task_complete", "manual", END))
                self.result(child)
                self.assertEqual(self.server.updates, [])
                self.assertEqual(self.server.title, original)
                requests_before = len(self.server.requests)

    def test_skips_dispatch_preview_no_wait_and_cached_receipt(self):
        self.fixture_queue()
        self.result(self.dispatch("--dry-run"))
        self.result(self.dispatch("--no-wait"))
        self.append(event("task_complete", "queued", END))
        self.result(self.watch("--resume-inflight", "--no-sidebar-badge"))
        for options in ((), ("--reverify-report",)):
            self.result(self.watch("--resume-inflight", "--round-id", "round-001", *options))
        self.assertEqual(self.server.requests, [])
        self.assertFalse(self.lease_path.parent.exists())

    def test_disables_and_unusable_lease_directory_preserve_watch_timeout(self):
        for value in ("0", "FALSE", "No", "off"):
            self.assertEqual(self.result(self.watch(timeout="0.08", CODEX_BRIDGE_SIDEBAR_BADGE=value), 3)["status"],
                             "timeout")
        self.assertEqual(self.result(self.watch("--no-sidebar-badge", timeout="0.08"), 3)["status"], "timeout")
        self.lease_path.parent.write_text("Fixture occupied path")
        self.assertEqual(self.result(self.watch(timeout="0.08"), 3)["status"], "timeout")
        self.assertEqual(self.server.requests, [])

    def test_rejects_non_loopback_and_invalid_addresses_before_building_an_opener(self):
        args = bridge.build_parser().parse_args(["watch", "--project", "fixture"])
        for address in ("192.0.2.1:443", "localhost.example:80", "127.0.0.1:80@localhost:81", "localhost:65536",
                        "127.1:80", "[::1]:0", "http://localhost:80", "localhost:80/"):
            with self.subTest(address=address):
                env = {**self.env, "ANTIGRAVITY_LS_ADDRESS": address}
                with mock.patch.dict(os.environ, env), mock.patch.object(bridge.request, "build_opener") as opener:
                    with bridge._sidebar_badge_wait(args, None) as badge:
                        self.assertIsNone(badge)
                    opener.assert_not_called()

    def test_refuses_redirect_and_http_errors_do_not_fail_dispatch(self):
        redirect_target = self.start_server()
        self.server.reply_status = 302
        self.server.redirect_url = f"http://{redirect_target.address}/redirect"
        child = self.watch()
        self.wait_for_get()
        self.append(event("task_complete", "manual", END))
        self.result(child)
        self.assertEqual(redirect_target.requests, [])

        self.fixture_queue()
        self.server.reply_status = 500
        self.server.redirect_url = None
        requests_before = len(self.server.requests)
        child = self.dispatch("--timeout", "5")
        self.wait_for_get(requests_before + 1)
        self.append(event("task_complete", "queued", END))
        self.assertEqual(self.result(child)["status"], "task_complete")
        self.assertEqual(self.server.updates, [])

    def test_unreachable_badge_endpoint_does_not_fail_watch(self):
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            address = f"127.0.0.1:{reserved.getsockname()[1]}"
            child = self.watch(timeout="0.2", ANTIGRAVITY_LS_ADDRESS=address)
            self.assertEqual(self.result(child, 3)["status"], "timeout")
        self.assertEqual(self.server.requests, [])

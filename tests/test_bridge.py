#!/usr/bin/env python3
"""Exhaustive unit & adversarial regression tests for codex_bridge.bridge (all 9 P1 + 7 P2)."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import itertools
import json
import os
import shlex
import shutil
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
from urllib.parse import unquote, urlsplit

from _loader import bridge, invoke_bridge


def _zstd_frame(data: bytes) -> bytes:
    """A single-segment frame with a four-byte size and one final raw block."""
    assert len(data) <= 131072
    return (bytes.fromhex("28b52ffda0") + len(data).to_bytes(4, "little")
            + (len(data) * 8 + 1).to_bytes(3, "little") + data)


_RAW_DECODER = [sys.executable, "-I", "-B", "-c", """
import sys
data = sys.stdin.buffer.read()
size = len(data) - 12
assert data[:5] == bytes.fromhex('28b52ffda0')
assert size == int.from_bytes(data[5:9], 'little')
assert size * 8 + 1 == int.from_bytes(data[9:12], 'little')
sys.stdout.buffer.write(data[12:])
"""]


def _seed_queue_db(codex_home: Path, rows: list[tuple[str, str, str, int]]) -> Path:
    qdb = codex_home / "queue_1.sqlite"
    conn = sqlite3.connect(qdb)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS queued_items "
        "(id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT, queue_order INT, created_at_ms INT, updated_at_ms INT)"
    )
    conn.execute("DELETE FROM queued_items")
    for msg_id, tid, payload, order in rows:
        conn.execute(
            "INSERT INTO queued_items VALUES (?, ?, ?, ?, 1, 1)",
            (msg_id, tid, payload, order),
        )
    conn.commit()
    conn.close()
    return qdb


def _seed_state_db(codex_home: Path, threads: list[tuple[str, str, str, str]]) -> Path:
    sdb = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(sdb)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS threads (
            id TEXT, name TEXT, title TEXT, rollout_path TEXT, updated_at INT,
            originator TEXT, source TEXT, cwd TEXT, first_user_message TEXT, archived INT
        )"""
    )
    conn.execute("DELETE FROM threads")
    for tid, name, rollout, cwd in threads:
        conn.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (tid, name, name, rollout, 1796048154, "Codex Desktop", "vscode", cwd, "hi", 0),
        )
    conn.commit()
    conn.close()
    return sdb


class TestBridgeCompatibility(unittest.TestCase):
    def test_hook_drift_checks_hash_and_deduplicate_safe_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            copies = home / "hook copies"
            copies.mkdir()
            guard = copies / "guard.py"
            question = copies / "question_reply.py"
            bundled = bridge.TEMPLATES_DIR / "hooks"
            guard.write_bytes((bundled / guard.name).read_bytes())
            config = home / "hooks.json"
            add = mock.Mock()

            def configure(path, *, repeat=False):
                handler = {"type": "command", "command": shlex.join(["python3", "-I", str(path)])}
                config.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [handler]}],
                                                         "PostToolUse": [{"hooks": [handler]}] if repeat else []}}))

            self.assertEqual(bridge._doctor_hook_checks(home, add), [])
            configure(Path("/fixture/unrelated.py"))
            self.assertEqual(bridge._doctor_hook_checks(home, add), [])
            configure(guard, repeat=True)
            self.assertEqual(bridge._doctor_hook_checks(home, add), [])
            add.assert_not_called()

            guard.write_bytes(b"# Earlier fixture version")
            before = (config.read_bytes(), guard.read_bytes())
            outdated, = bridge._doctor_hook_checks(home, add)
            self.assertEqual(outdated, {"name": guard.name, "installed_path": str(guard),
                                       "template_path": str(bundled / guard.name), "status": "outdated",
                                       "installed_sha256": hashlib.sha256(guard.read_bytes()).hexdigest(),
                                       "template_sha256": hashlib.sha256((bundled / guard.name).read_bytes()).hexdigest()})
            add.assert_called_once()
            self.assertEqual(add.call_args.args[:3], ("hooks_outdated", "warning", "hooks"))
            self.assertIn(shlex.quote(str(guard)), add.call_args.args[-1])
            self.assertEqual((config.read_bytes(), guard.read_bytes()), before)

            configure(question)
            self.assertEqual(bridge._doctor_hook_checks(home, add)[0]["status"], "missing")
            question.symlink_to(bundled / question.name)
            self.assertEqual(bridge._doctor_hook_checks(home, add)[0]["status"], "unreadable")
            question.unlink()
            os.mkfifo(question)
            self.assertEqual(bridge._doctor_hook_checks(home, add)[0]["status"], "unreadable")
            question.unlink()
            os.link(guard, question)
            self.assertEqual(bridge._doctor_hook_checks(home, add)[0]["status"], "unreadable")
            config.unlink()
            config.symlink_to(guard)
            self.assertEqual(bridge._doctor_hook_checks(home, add), [])

    def test_client_turn_id_validates_every_projection(self):
        for payload, expected in (
            ({}, None),
            ({"client_turn_id": None, "turn_attribution": {"clientTurnId": "fixture-client"}}, "fixture-client"),
            ({"clientTurnId": "  actual  ", "client_turn_id": "  actual  "}, "  actual  "),
            ({"client_turn_id": "one", "turn_attribution": {"clientTurnId": "other"}}, None),
            ({"client_turn_id": "one", "clientTurnId": " "}, None),
            ({"client_turn_id": "one", "turn_attribution": {"clientTurnId": True}}, None),
            ({"clientTurnId": "x" * 256}, "x" * 256),
            ({"clientTurnId": "x" * 257}, None),
            ({"clientTurnId": "\ud800"}, None),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(bridge._extract_client_turn_id(payload), expected)


class TestCliJsonFlags(unittest.TestCase):
    def cli_payload(self, home: Path, runtime: Path, *args: str) -> dict:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = bridge.main([
                "--codex-home", str(home), "--bridges-dir", str(runtime), *args,
            ])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        payload = json.loads(stdout.getvalue())
        self.assertIsInstance(payload, dict)
        return payload

    def test_bind_and_prepare_round_json_flag_preserves_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            home = root / "codex"
            repo = root / "repo"
            home.mkdir()
            repo.mkdir()
            rollout = home / "rollout-fixture-thread.jsonl"
            rollout.write_text('{"type":"session_meta","payload":{"id":"fixture-thread"}}\n', encoding="utf-8")
            _seed_state_db(home, [("fixture-thread", "Fixture", str(rollout), str(repo))])
            bind_args = ("bind", "--project", "fixture", "--thread", "fixture-thread")
            prepare_args = ("prepare-round", "--project", "fixture", "--mode", "impl")
            with (
                mock.patch.dict(os.environ, {"CODEX_BIN": "/usr/bin/true"}),
                mock.patch.object(bridge, "now_iso", return_value="2026-01-01T00:00:00+00:00"),
            ):
                for args in (bind_args, prepare_args):
                    command = args[0]
                    with self.subTest(command=command):
                        runtime = root / command
                        payloads = []
                        for flag in ((), ("--json",)):
                            if command == "prepare-round":
                                self.cli_payload(home, runtime, *bind_args)
                            payloads.append(self.cli_payload(home, runtime, *args, *flag))
                            # Start each invocation with fresh state at the same path.
                            runtime.rename(root / f"{command}-{len(payloads)}")
                        self.assertEqual(payloads[0], payloads[1])

    def test_every_subcommand_declares_json_flag(self) -> None:
        def assert_json_flag(parser: argparse.ArgumentParser, path: tuple[str, ...]) -> None:
            subparsers = next(
                (action for action in parser._actions if isinstance(action, argparse._SubParsersAction)),
                None,
            )
            if subparsers is not None:
                for command, subparser in subparsers.choices.items():
                    assert_json_flag(subparser, (*path, command))
                return

            with self.subTest(command=" ".join(path)):
                options = {option for action in parser._actions for option in action.option_strings}
                self.assertIn("--json", options)

        assert_json_flag(bridge.build_parser(), ())


def _at_kqueue_wait(follower, *callbacks):
    """Advance the fixture only after the watcher has drained the previous step."""
    real_wait = follower.watcher.wait
    steps = iter(callbacks)

    def wait(_timeout):
        step = next(steps, None)
        if step is None:
            raise AssertionError("Unexpected kqueue wait after the fixture's final write")
        step()
        return real_wait(0)

    return mock.patch.object(follower.watcher, "wait", side_effect=wait)


class TestRound2P1EventAndFingerprintFixes(unittest.TestCase):
    def test_p1_1_short_file_append_does_not_replay_old_events(self) -> None:
        """P1-1: growing a file from 85B -> 934B must verify True and NOT replay pre-watch task_complete."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-short.jsonl"
            old_line = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-old", "last_agent_message": "OLD"}}) + "\n"
            p.write_text(old_line, encoding="utf-8")
            self.assertLess(p.stat().st_size, 512)
            offset = p.stat().st_size
            fp = bridge.compute_file_fingerprint(p, offset)

            # Append > 850 bytes BEFORE opening follower (growing past 512B)
            with open(p, "ab") as f:
                f.write((json.dumps({"type": "event_msg", "payload": {"type": "token_count", "pad": "a" * 800}}) + "\n").encode("utf-8"))
                f.write((json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-new", "last_agent_message": "NEW"}}) + "\n").encode("utf-8"))

            self.assertTrue(bridge.verify_file_fingerprint(p, fp))
            follower = bridge.RolloutFollower(p, offset, Path(tmp), "tid-s", expected_fingerprint=fp)
            follower.open()
            st = bridge.TurnWatchState(run_token=None)
            try:
                status = follower.wait_for_terminal(st, timeout_sec=3.0, start_timeout_sec=0)
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")
            assert st.terminal_event is not None
            self.assertEqual(st.terminal_event["payload"]["last_agent_message"], "NEW")

    def test_p1_1_same_inode_mid_file_rewrite_preserving_head_512_is_detected(self) -> None:
        """P1-1: rewriting same inode from 2380B -> 3435B while keeping first 512B identical is caught online."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-rewrite.jsonl"
            header = json.dumps({"type": "session_meta", "payload": {"id": "tid-rw", "pad": "H" * 600}}) + "\n"
            body_old = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "pad": "O" * 1700}}) + "\n"
            p.write_text(header + body_old, encoding="utf-8")
            offset = p.stat().st_size
            self.assertGreater(offset, 2000)

            follower = bridge.RolloutFollower(p, offset, Path(tmp), "tid-rw")
            follower.open()
            token = "proj:round-001:rw123"
            st = bridge.TurnWatchState(run_token=token)

            def rewrite_same_inode() -> None:
                # Keep identical header (>512B), rewrite rest in-place to a LARGER size with our token BEFORE old offset!
                ev_user = json.dumps({
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{token}]"}],
                        "internal_chat_message_metadata_passthrough": {"turn_id": "turn-rw"},
                    },
                }) + "\n"
                ev_done = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-rw", "last_agent_message": "RW_OK"}}) + "\n"
                pad_tail = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "pad": "N" * 2400}}) + "\n"
                with open(p, "r+b") as f:
                    f.seek(0)
                    f.truncate(0)
                    f.write((header + ev_user + ev_done + pad_tail).encode("utf-8"))
                    f.flush()

            try:
                with _at_kqueue_wait(follower, rewrite_same_inode):
                    status = follower.wait_for_terminal(st, timeout_sec=5.0, start_timeout_sec=4.0)
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")
            assert st.terminal_event is not None
            self.assertEqual(st.terminal_event["payload"]["last_agent_message"], "RW_OK")

    def test_p1_2_rotation_preserves_confirmed_target_turn_id_and_resume_survives_gap(self) -> None:
        """P1-2: token in old file + task_complete(target) ONLY in rotated new file completes cleanly online."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-2026-11-30-tidrot2.jsonl"
            p.write_text('{"type":"session_meta","payload":{"id":"tidrot2"}}\n', encoding="utf-8")
            start_offset = p.stat().st_size

            follower = bridge.RolloutFollower(p, start_offset, tmp_path, "tidrot2")
            follower.open()
            token = "proj:round-001:rotkeep"
            st = bridge.TurnWatchState(run_token=token)
            matched_ids: list[str] = []

            def write_marker() -> None:
                with open(p, "ab") as f:
                    f.write((json.dumps({
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{token}]"}],
                            "internal_chat_message_metadata_passthrough": {"turn_id": "turn-persist"},
                        },
                    }) + "\n").encode("utf-8"))
                    f.flush()

            def rotate() -> None:
                self.assertEqual(matched_ids, ["turn-persist"])
                p.rename(tmp_path / "rollout-2026-11-30-tidrot2.jsonl.old")

            def write_terminal() -> None:
                self.assertTrue(follower.pending_reopen)
                p.write_text(
                    json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-persist", "last_agent_message": "SPLIT_OK"}}) + "\n",
                    encoding="utf-8",
                )

            try:
                with _at_kqueue_wait(follower, write_marker, rotate, write_terminal):
                    status = follower.wait_for_terminal(
                        st,
                        timeout_sec=5.0,
                        start_timeout_sec=4.0,
                        on_checkpoint=lambda cp: matched_ids.append(cp["target_turn_id"]),
                    )
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")
            self.assertEqual(matched_ids, ["turn-persist"])
            assert st.terminal_event is not None
            self.assertEqual(st.terminal_event["payload"]["last_agent_message"], "SPLIT_OK")

    def test_p1_2_resume_during_missing_file_gap_waits_and_recovers(self) -> None:
        """P1-2: starting RolloutFollower when rollout path is momentarily missing waits for recreation."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-gap-tidgap.jsonl"
            # File does NOT exist yet at open() time!
            follower = bridge.RolloutFollower(p, 0, tmp_path, "tidgap")
            follower.open()
            self.assertTrue(follower.pending_reopen)
            st = bridge.TurnWatchState(run_token="proj:round-001:gap", target_turn_id="turn-gap", active_turns={"turn-gap"})

            def recreate_later() -> None:
                self.assertTrue(follower.pending_reopen)
                p.write_text(
                    json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-gap", "last_agent_message": "GAP_OK"}}) + "\n",
                    encoding="utf-8",
                )

            try:
                with _at_kqueue_wait(follower, recreate_later):
                    status = follower.wait_for_terminal(st, timeout_sec=5.0, start_timeout_sec=3.0)
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")

    def test_compression_during_rotation_drains_an_already_verified_fd_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            path = home / "rollout-fixture.jsonl"
            path.write_bytes(b'{"type":"session_meta","payload":{"id":"fixture"}}\n')
            follower = bridge.RolloutFollower(path, path.stat().st_size, home, "fixture")
            follower.open()
            self.addCleanup(follower.close)
            with path.open("ab") as stream:
                stream.write(b'{"type":"event_msg","payload":{"type":"task_complete","turn_id":"ours"}}\n')
            path.unlink()
            twin = path.with_suffix(".jsonl.zst")
            twin.write_bytes(b"opaque compressed fixture")
            with mock.patch.object(bridge, "_segment_timestamp_ns", wraps=bridge._segment_timestamp_ns) as stamp:
                self.assertEqual(bridge.find_all_rollout_segments_chronological(home, "fixture", twin), [])
                stamp.assert_not_called()
            state = bridge.TurnWatchState(run_token="fixture", target_turn_id="ours", active_turns={"ours"})
            self.assertEqual(follower.wait_for_terminal(state, 0.1, 0), "task_complete")

    def test_p1_3_pending_correlation_ignores_composer_upgrades_on_explicit_id_and_resolves_two_turn_abort(self) -> None:
        """P1-3: no composer hijack, explicit-ID upgrade while pending, and 2-turn null-abort resolution."""
        st = bridge.TurnWatchState(run_token="proj:round-002:corr")
        # 1. Marker without turn_id -> enters pending_correlation
        bridge.process_rollout_object(
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "[AGY-BRIDGE-RUN:proj:round-002:corr]"}]}},
            st,
        )
        self.assertTrue(st.pending_correlation)
        self.assertIsNone(st.target_turn_id)

        # 2. Manual composer turn starts & completes -> MUST NOT bind or complete!
        bridge.process_rollout_object(
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-manual", "turn_attribution": {"turn_trigger": "composer"}}},
            st,
        )
        self.assertIsNone(st.target_turn_id)
        self.assertFalse(
            bridge.process_rollout_object({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-manual"}}, st)
        )

        # 3. Subsequent message with explicit turn_id upgrades pending_correlation -> target_turn_id!
        bridge.process_rollout_object(
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-sibling", "turn_attribution": {"turn_trigger": "composer"}}},
            st,
        )
        bridge.process_rollout_object(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "[AGY-BRIDGE-RUN:proj:round-002:corr]"}],
                    "internal_chat_message_metadata_passthrough": {"turn_id": "t-target"},
                },
            },
            st,
        )
        self.assertEqual(st.target_turn_id, "t-target")
        self.assertFalse(st.pending_correlation)

        # 4. Both t-sibling and t-target are active; single turn_aborted(None) arrives -> snapshot saved
        self.assertFalse(
            bridge.process_rollout_object({"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": None, "reason": "interrupted"}}, st)
        )
        # 5. t-sibling completes -> remaining candidate is uniquely t-target -> terminates as turn_aborted!
        self.assertTrue(
            bridge.process_rollout_object({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-sibling"}}, st)
        )
        self.assertEqual(st.terminal_status, "turn_aborted")

    def test_p1_4_half_line_cut_at_start_offset_not_dropped(self) -> None:
        """P1-4: snapping offset back to last newline ensures a straddling task_started is processed cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-half.jsonl"
            line1 = json.dumps({"type": "session_meta", "payload": {"id": "tid-h"}}) + "\n"
            line2 = json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-straddle"}}) + "\n"
            # Write complete line1 + FIRST HALF of line2
            p.write_bytes((line1 + line2[:35]).encode("utf-8"))
            raw_off = p.stat().st_size
            snapped = bridge.snap_offset_to_line_boundary(p, raw_off)
            self.assertEqual(snapped, len(line1.encode("utf-8")))

            # Historical scan sees complete lines before snapped; live follower starts at snapped
            pre_active = bridge.scan_active_turns_before_offset(p, snapped)
            self.assertEqual(pre_active, set())

            follower = bridge.RolloutFollower(p, snapped, Path(tmp), "tid-h")
            follower.open()
            st = bridge.TurnWatchState(run_token="proj:round-001:half", active_turns=set(pre_active))
            # First drain reads partial first half
            for obj in follower.iter_new_objects(st):
                bridge.process_rollout_object(obj, st)
            self.assertEqual(st.active_turns, set())

            # Finish writing second half of line2 -> follower MUST assemble and record t-straddle active!
            with open(p, "ab") as f:
                f.write(line2[35:].encode("utf-8"))
                f.flush()
            for obj in follower.iter_new_objects(st):
                bridge.process_rollout_object(obj, st)
            follower.close()
            self.assertEqual(st.active_turns, {"t-straddle"})

    def test_p1_5_background_token_count_does_not_reset_idle_since_and_grace_rechecks_queue(self) -> None:
        """P1-5: 50ms token_count noise must NOT prevent queue_not_consumed; late queue presence overrides uncorrelated."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-noise.jsonl"
            p.write_text("", encoding="utf-8")
            _seed_queue_db(tmp_path, [("msg-noise", "tid-noise", "{}", 0)])

            follower = bridge.RolloutFollower(p, 0, tmp_path, "tid-noise")
            follower.open()
            st = bridge.TurnWatchState(run_token="proj:round-001:noise")
            ready = threading.Event()
            stop_noise = threading.Event()

            def spam_token_count() -> None:
                if not ready.wait(timeout=2.5):
                    return
                while not stop_noise.is_set():
                    with open(p, "ab") as f:
                        f.write((json.dumps({"type": "event_msg", "payload": {"type": "token_count"}}) + "\n").encode("utf-8"))
                        f.flush()
                    stop_noise.wait(0.05)

            th = threading.Thread(target=spam_token_count)
            th.start()
            try:
                status = follower.wait_for_terminal(
                    st, timeout_sec=2.5, start_timeout_sec=0.3,
                    queued_msg_id="msg-noise", on_wait=ready.set,
                )
            finally:
                stop_noise.set()
                ready.set()
                th.join()
                follower.close()
            self.assertEqual(status, "queue_not_consumed")

        # Part B: initially absent -> row inserted during grace period -> final re-check returns queue_not_consumed!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-grace.jsonl"
            p.write_text("", encoding="utf-8")
            _seed_queue_db(tmp_path, [])

            follower = bridge.RolloutFollower(p, 0, tmp_path, "tid-gr")
            follower.open()
            st = bridge.TurnWatchState(run_token="proj:round-001:gr")
            ready = threading.Event()
            queue_seen_absent = threading.Event()
            queue_states: list[str] = []

            def probe_queue() -> tuple[str, str | None]:
                state, msg_id = bridge.check_target_queue_state(tmp_path, "tid-gr", "msg-gr", st.run_token)
                queue_states.append(state)
                if state == "absent":
                    queue_seen_absent.set()
                return state, msg_id

            def insert_during_grace() -> None:
                if ready.wait(timeout=5.0) and queue_seen_absent.wait(timeout=5.0):
                    _seed_queue_db(tmp_path, [("msg-gr", "tid-gr", "{}", 0)])

            writer = threading.Thread(target=insert_during_grace)
            writer.start()
            try:
                status = follower.wait_for_terminal(
                    st,
                    timeout_sec=5.0,
                    start_timeout_sec=0.2,
                    queued_msg_id="msg-gr",
                    correlation_grace_sec=0.75,
                    queue_probe=probe_queue,
                    on_wait=ready.set,
                )
            finally:
                writer.join()
                follower.close()
            self.assertEqual(status, "queue_not_consumed")
            self.assertEqual(queue_states, ["absent", "present"])

    def test_p2_6_and_p2_7_single_huge_line_is_linear_and_non_object_json_does_not_crash(self) -> None:
        """P2-6 & P2-7: 16 MiB single JSONL line splits in O(N) (<0.5s) and non-object JSON lines (`[]`) are skipped."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-huge.jsonl"
            # Put valid non-object JSON lines BEFORE our real events
            huge_line = '{"type":"event_msg","payload":{"type":"token_count","blob":"' + ("Z" * (16 * 1024 * 1024)) + '"}}\n'
            ev_done = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-h", "last_agent_message": "HUGE_OK"}}) + "\n"
            p.write_bytes(b"[]\n123\n\"str\"\nnull\n" + huge_line.encode("utf-8") + ev_done.encode("utf-8"))

            follower = bridge.RolloutFollower(p, 0, tmp_path, "tid-huge")
            follower.open()
            st = bridge.TurnWatchState(run_token=None)
            t0 = time.monotonic()
            try:
                status = follower.wait_for_terminal(st, timeout_sec=5.0, start_timeout_sec=0)
            finally:
                follower.close()
            elapsed = time.monotonic() - t0
            self.assertEqual(status, "task_complete")
            self.assertEqual(st.non_object_lines_skipped, 4)
            self.assertLess(elapsed, 1.0, f"16 MiB single line took {elapsed:.3f}s")

    def test_kqueue_handles_partial_line_writes_and_online_attrib_after_short_append(self) -> None:
        """Verify live kqueue partial-line reassembly and zero replay on NOTE_ATTRIB after <512B->934B append."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-part.jsonl"
            old = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-pre", "last_agent_message": "PRE"}}) + "\n"
            p.write_text(old, encoding="utf-8")
            start_off = p.stat().st_size
            self.assertLess(start_off, 512)

            follower = bridge.RolloutFollower(p, start_off, tmp_path, "tid-part")
            follower.open()
            st = bridge.TurnWatchState(run_token=None)

            ev = json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-live", "last_agent_message": "LIVE_OK"}}) + "\n"
            noise = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "pad": "x" * 800}}) + "\n"

            def grow_and_touch() -> None:
                with p.open("ab") as stream:
                    stream.write(noise.encode("utf-8"))
                os.utime(p, None)

            def begin_line() -> None:
                self.assertEqual(follower.parsed_offset, start_off + len(noise))
                with p.open("ab") as stream:
                    stream.write(ev[:30].encode("utf-8"))

            def finish_line() -> None:
                self.assertEqual(follower.offset, start_off + len(noise) + 30)
                self.assertEqual(follower.parsed_offset, start_off + len(noise))
                with p.open("ab") as stream:
                    stream.write(ev[30:].encode("utf-8"))

            try:
                with _at_kqueue_wait(follower, grow_and_touch, begin_line, finish_line):
                    status = follower.wait_for_terminal(st, timeout_sec=5.0, start_timeout_sec=0)
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")
            assert st.terminal_event is not None
            self.assertEqual(st.terminal_event["payload"]["last_agent_message"], "LIVE_OK")

    def test_p1_3_busy_prior_turn_prevents_false_queue_not_consumed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-busy.jsonl"
            p.write_text(
                json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "prior-turn"}}) + "\n",
                encoding="utf-8",
            )
            start_off = p.stat().st_size
            pre_active = bridge.scan_active_turns_before_offset(p, start_off)
            _seed_queue_db(tmp_path, [("msg-busy", "tid-busy", "{}", 0)])

            follower = bridge.RolloutFollower(p, start_off, tmp_path, "tid-busy")
            follower.open()
            token = "proj:round-001:busy123"
            st = bridge.TurnWatchState(run_token=token, active_turns=pre_active)
            now = 100.0

            def pass_start_deadline() -> None:
                nonlocal now
                # Reevaluate the watchdog while the prior turn is still open.
                now += 0.65

            def finish_prior_and_target() -> None:
                self.assertEqual(st.active_turns, {"prior-turn"})
                lines = [
                    json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "prior-turn"}}),
                    json.dumps({
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{token}]"}],
                            "internal_chat_message_metadata_passthrough": {"turn_id": "our-turn"},
                        },
                    }),
                    json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "our-turn", "last_agent_message": "AFTER_BUSY"}}),
                ]
                with open(p, "ab") as f:
                    f.write(("\n".join(lines) + "\n").encode("utf-8"))
                    f.flush()

            try:
                with (_at_kqueue_wait(follower, pass_start_deadline, finish_prior_and_target),
                      mock.patch.object(bridge, "time", wraps=time) as clock):
                    clock.monotonic.side_effect = lambda: now
                    status = follower.wait_for_terminal(
                        st, timeout_sec=5.0, start_timeout_sec=0.25, queued_msg_id="msg-busy",
                    )
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")

    def test_p1_4_queue_consumed_uncorrelated_and_unrelated_queue_item(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-uncorr.jsonl"
            p.write_text("", encoding="utf-8")
            _seed_queue_db(tmp_path, [("msg-other", "tid-u", "{}", 0)])

            follower = bridge.RolloutFollower(p, 0, tmp_path, "tid-u")
            follower.open()
            st = bridge.TurnWatchState(run_token="proj:round-001:uncorr")
            try:
                status = follower.wait_for_terminal(
                    st, timeout_sec=6.0, start_timeout_sec=0.2, queued_msg_id="msg-target", correlation_grace_sec=0.3
                )
            finally:
                follower.close()
            self.assertEqual(status, "queue_consumed_uncorrelated")

    def test_p2_8_sqlite_ro_uri_handles_hash_and_unicode_in_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            weird_home = Path(tmp) / "中文 codex#dir?%test"
            weird_home.mkdir()
            db_path = _seed_queue_db(weird_home, [("m1", "t1", "{}", 0)])
            with bridge.open_ro_sqlite_snapshot(db_path) as conn:
                self.assertEqual(conn.execute("SELECT id FROM queued_items").fetchall(), [("m1",)])
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("CREATE TABLE bad(x INT)")
            self.assertFalse((Path(tmp) / "中文 codex").exists())


class TestLiveSQLiteSnapshots(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.home = self.base / "中文 # Codex"
        self.runtime = self.base / "runtime"
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.rollout = self.home / "sessions" / "2026" / "01" / "01" / "rollout-fixture-thread.jsonl"
        self.rollout.parent.mkdir(parents=True)
        self.rollout.write_text('{"type":"session_meta","payload":{"id":"fixture-thread"}}\n', encoding="utf-8")

    def cli(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = bridge.main(["--codex-home", str(self.home), "--bridges-dir", str(self.runtime), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def copy_wal_fixture(self, staging: Path, sql: str, rows: list[tuple]) -> Path:
        source = self.home / staging.name
        with contextlib.closing(sqlite3.connect(staging)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
            writer.execute("PRAGMA wal_autocheckpoint=0")
            self.assertEqual(writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone(), (0, 0, 0))
            main_before_insert = staging.read_bytes()
            writer.executemany(sql, rows)
            writer.commit()
            self.assertEqual(staging.read_bytes(), main_before_insert)
            staging_wal = staging.with_name(staging.name + "-wal")
            self.assertGreater(staging_wal.stat().st_size, 0)
            shutil.copyfile(staging, source)
            shutil.copyfile(staging_wal, source.with_name(source.name + "-wal"))
        return source

    @staticmethod
    def db_signature(path: Path) -> tuple:
        info = path.stat()
        return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid, info.st_gid,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_public_commands_read_wal_without_opening_source_databases(self) -> None:
        staging = self.base / "writer"
        staging.mkdir()
        nonce = "f1e7abcd"
        token = f"audit:wal:{nonce}"
        state = self.copy_wal_fixture(
            _seed_state_db(staging, []), "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                ("fixture-thread", "WAL alias", "WAL title", str(self.rollout), 10,
                 "Codex Desktop", "vscode", str(self.repo), "fixture", 0),
                ("sub-thread", "Subagent", "Subagent", str(self.rollout), 20,
                 "Codex Desktop", '{"subagent":{}}', str(self.repo), "fixture", 0),
                ("archived-thread", "Archived", "Archived", str(self.rollout), 30,
                 "Codex Desktop", "vscode", str(self.repo), "fixture", 1),
            ],
        )
        queue = self.copy_wal_fixture(
            _seed_queue_db(staging, []), "INSERT INTO queued_items VALUES (?, ?, ?, ?, ?, ?)", [
                ("wal-message", "fixture-thread", json.dumps({"text": bridge.format_run_marker(token)}), 1, 10, 10),
                ("other-message", "sub-thread", "{}", 0, 10, 10),
            ],
        )
        signatures = {path: self.db_signature(path) for db in (state, queue)
                      for path in (db, db.with_name(db.name + "-wal"))}
        before = set(self.home.iterdir())
        for db in (state, queue):
            self.assertFalse(db.with_name(db.name + "-shm").exists())

        def verify_command(*args: str) -> dict | list:
            with (mock.patch.dict(os.environ, {"CODEX_BIN": "/usr/bin/true"}),
                  mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect):
                code, output, error = self.cli(*args)
            self.assertEqual(code, 0, error or output)
            targets = []
            for call in connect.call_args_list:
                filename = os.fsdecode(call.args[0] if call.args else call.kwargs["database"])
                if filename.startswith("file:"):
                    filename = unquote(urlsplit(filename).path)
                targets.append(Path(filename).resolve())
            self.assertTrue(targets, "command did not open a private SQLite snapshot")
            self.assertTrue(all(self.home not in path.parents for path in targets), targets)
            self.assertEqual(set(self.home.iterdir()), before)
            self.assertEqual({path: self.db_signature(path) for path in signatures}, signatures)
            return json.loads(output)

        with self.subTest(command="list"):
            rows = verify_command("list", "--cwd", str(self.repo), "--json")
            self.assertEqual([item["id"] for item in rows], ["sub-thread", "fixture-thread"])
        with self.subTest(command="bind by name"):
            result = verify_command("bind", "--project", "audit", "--thread", "WAL alias")
            self.assertEqual(result["state"]["thread_id"], "fixture-thread")
        with self.subTest(command="bind by cwd"):
            result = verify_command("bind", "--project", "by-cwd", "--cwd", str(self.repo))
            self.assertEqual(result["state"]["thread_id"], "fixture-thread")
        with self.subTest(command="status"):
            result = verify_command("status", "--project", "audit", "--json")
            self.assertTrue(result["queue_db_available"])
            self.assertEqual(result["pending_queue_items"], [{"id": "wal-message", "queue_order": 1}])
        with self.subTest(command="dispatch"):
            run = subprocess.run

            def reject_queue(argv, **kwargs):
                if argv[:2] == ["/usr/bin/true", "queue"]:
                    self.assertEqual(bridge.extract_bridge_header_token(argv[argv.index("--message") + 1]), token)
                    return subprocess.CompletedProcess(argv, 1, "", "Queue rejected")
                return run(argv, **kwargs)

            with (mock.patch.object(bridge.uuid, "uuid4", return_value=mock.Mock(hex=nonce)),
                  mock.patch.object(bridge.subprocess, "run", side_effect=reject_queue)):
                result = verify_command("dispatch", "--project", "audit", "--round-id", "wal",
                                        "--raw-message", "fixture", "--no-wait")
            self.assertEqual(result["dispatch"]["phase"], "queued_after_nonzero_exit")
            self.assertEqual(result["dispatch"]["queued_message_id"], "wal-message")

    def test_missing_or_unreadable_thread_catalog_retains_rollout_fallback(self) -> None:
        state = self.home / "state_5.sqlite"
        for condition in ("missing", "unreadable"):
            with (self.subTest(condition=condition),
                  mock.patch.dict(os.environ, {"CODEX_BIN": "/usr/bin/true"})):
                if condition == "unreadable":
                    state.symlink_to(self.base / "missing.db")
                self.assertEqual(self.cli("list", "--json"), (0, "[]\n", ""))
                code, output, error = self.cli("bind", "--project", condition, "--thread", "fixture-thread")
                self.assertEqual(code, 0, error)
                self.assertEqual(json.loads(output)["state"]["rollout_path"], str(self.rollout))

    def test_busy_or_corrupt_thread_catalog_surfaces_an_error(self) -> None:
        state = self.home / "state_5.sqlite"
        for condition in ("corrupt", "snapshot_busy"):
            with self.subTest(condition=condition), contextlib.ExitStack() as cleanup:
                if condition == "corrupt":
                    state.write_bytes(b"malformed SQLite fixture")
                    cleanup.callback(state.unlink)
                else:
                    _seed_state_db(self.home, [("fixture-thread", "Alias", str(self.rollout), str(self.repo))])
                    writer = cleanup.enter_context(contextlib.closing(sqlite3.connect(state)))
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute("UPDATE threads SET name = 'Changed'")
                for args in (("list", "--json"), ("bind", "--project", "audit", "--thread", "fixture-thread")):
                    code, output, error = self.cli(*args)
                    self.assertEqual((code, output), (1, ""))
                    self.assertIn(condition, error)


def _seed_subagent_schema(db):
    db.executescript("""
        CREATE UNIQUE INDEX telemetry_thread_id ON threads(id);
        ALTER TABLE threads ADD COLUMN created_at INTEGER;
        ALTER TABLE threads ADD COLUMN created_at_ms INTEGER;
        ALTER TABLE threads ADD COLUMN updated_at_ms INTEGER;
        ALTER TABLE threads ADD COLUMN tokens_used INTEGER;
        CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT);
        CREATE INDEX spawn_parent_status ON thread_spawn_edges(parent_thread_id, status);
    """)


def _spawn_source(path):
    return json.dumps({"subagent": {"thread_spawn": {"agent_path": path}}})


def _add_subagent(db, home, parent, parent_turn, root_turn, *, created=2000, status="closed",
                  label="[ROLE: REVIEWER]", title="", tokens=7, ms=True, native_path=None):
    child = str(uuid.uuid4())
    path = home / "sessions" / f"rollout-{child}.jsonl"
    turn = "opening-" + child
    records = [{"type": "session_meta", "payload": {"id": child}}]
    if parent_turn is not None:
        records.append({"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn,
                        "turn_attribution": {"turn_id": turn, "parent_turn_id": parent_turn,
                                             "root_turn_id": root_turn}}})
    path.write_bytes(b"".join((json.dumps(record) + "\n").encode() for record in records))
    db.execute(
        "INSERT INTO threads(id,rollout_path,first_user_message,title,created_at,created_at_ms,"
        "updated_at,updated_at_ms,tokens_used,archived) VALUES (?,?,?,?,?,?,?,?,?,0)",
        (child, str(path), label, title, created // 1000, created if ms else None,
         (created + 1000) // 1000, created + 1000 if ms else None, tokens),
    )
    if native_path is not None:
        db.execute("UPDATE threads SET first_user_message='', title='', source=? WHERE id=?",
                   (_spawn_source(native_path), child))
    db.execute("INSERT INTO thread_spawn_edges VALUES (?,?,?)", (parent, child, status))
    return child, turn


class TestSubagentTelemetry(unittest.TestCase):
    setUp = TestLiveSQLiteSnapshots.setUp
    def setup_tree(self):
        self.thread = str(uuid.uuid4())
        self.rollout = self.rollout.with_name(f"rollout-{self.thread}.jsonl")
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": self.thread}}) + "\n")
        self.db = _seed_state_db(self.home, [(self.thread, "Fixture", str(self.rollout), str(self.repo))])
        _seed_queue_db(self.home, [])
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            _seed_subagent_schema(db)
            db.execute("UPDATE threads SET tokens_used = 15 WHERE id = ?", (self.thread,))

    def sample(self, *, scope="turn", turn="ours", opening="1970-01-01T00:00:01.100Z", **options):
        return bridge._subagent_telemetry(self.home, self.thread, scope=scope, turn=turn,
                                          opening=opening, terminal="1970-01-01T00:00:07.000Z", **options)

    def test_native_roles_boundaries_and_precedence(self):
        for expected, leaves in {
            "planner": ("planner", "planner_1", "planner2", "coder_planner"),
            "coder": ("coder", "coder-1"),
            "reviewer": ("reviewer", "reviewer_63", "reviewer_alpha", "reviewer-1", "reviewer2",
                         "release_reviewer", "plan_reviewer", "coder_reviewer", "planner_REVIEWER///"),
            "other": ("prereviewer", "reviewers", "helper", "explorer", "reviewer/helper"),
        }.items():
            for leaf in leaves:
                with self.subTest(leaf=leaf):
                    path = "/root/" + leaf
                    self.assertEqual(bridge._subagent_role("", "", _spawn_source(path), "/root/coder"), expected)
                    self.assertEqual(bridge._subagent_role("", "", None, path), expected)
        reviewer = _spawn_source("/root/reviewer")
        self.assertEqual(bridge._subagent_role("[ROLE: coder]", "[ROLE: planner]", reviewer, None), "coder")
        self.assertEqual(bridge._subagent_role(" \n", "[role: planner]", reviewer, None), "planner")
        self.assertEqual(bridge._subagent_role("intro\n[ROLE: coder]", "[ROLE: planner]", reviewer, None), "reviewer")
        path = "/" * 504 + "reviewer"
        for source, column in ((_spawn_source(path), None), (None, path)):
            self.assertEqual(bridge._subagent_role("", "", source, column), "reviewer")
        padded = reviewer[:-1] + ', "pad":"界"}'
        padded += " " * (16384 - len(padded.encode()))
        self.assertEqual(bridge._subagent_role("", "", padded, None), "reviewer")
        for source in (padded + " ", "", 3, b"reviewer", "\ud800", "{", "[" * 2000, "[]",
                       '{"subagent":false}', '{"subagent":{"thread_spawn":[]}}',
                       '{"subagent":null,' + reviewer[1:], '{"bad":NaN,' + reviewer[1:],
                       _spawn_source([]), _spawn_source(42), _spawn_source(""), _spawn_source("/" + path)):
            with self.subTest(source=repr(source)[:40]):
                self.assertEqual(bridge._subagent_role("", "", source, None), "other")
                self.assertEqual(bridge._subagent_role("", "", source, "/root/coder"), "coder")
        for column in ("/" + path, b"reviewer", 7, ""):
            self.assertEqual(bridge._subagent_role("", "", None, column), "other")

    def test_native_corrupt_optional_text_does_not_suppress_valid_reviewers(self):
        self.setup_tree()
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("ALTER TABLE threads ADD COLUMN agent_path TEXT")

            def child(**kwargs):
                return _add_subagent(db, self.home, self.thread, "ours", "ours", label="", **kwargs)[0]

            first = child(native_path="/root/release_reviewer")
            latest = child(created=3000)
            db.execute("UPDATE threads SET agent_path=CAST(X'FF' AS TEXT) WHERE id=?", (first,))
            db.execute("UPDATE threads SET source=CAST(X'FF' AS TEXT), agent_path='/root/reviewer_63' WHERE id=?",
                       (latest,))
            db.execute("UPDATE threads SET source=CAST(X'FF' AS TEXT), agent_path=CAST(X'FF' AS TEXT) WHERE id=?",
                       (child(),))
            db.execute("UPDATE threads SET source=?, agent_path=? WHERE id=?",
                       (_spawn_source("/root/reviewer").encode(), b"/root/reviewer", child()))
            db.execute("UPDATE threads SET source=?, agent_path='/root/planner' WHERE id=?",
                       (_spawn_source("/root/reviewer") + " " * 16384, child()))
            db.execute("UPDATE threads SET agent_path='/root/reviewer' WHERE id=?", (child(native_path="/root/helper"),))
            child(native_path="/root/coder")
        sample = self.sample()
        self.assertEqual(sample["role_counts"], {"planner": 1, "coder": 1, "reviewer": 2, "other": 3})
        self.assertEqual(sample["latest_reviewer"]["thread_id"], latest)

    def test_plaintext_schema_without_native_columns(self):
        self.setup_tree()
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("ALTER TABLE threads RENAME COLUMN source TO legacy_source")
            _add_subagent(db, self.home, self.thread, "ours", "ours")
        self.assertEqual(self.sample()["role_counts"]["reviewer"], 1)

    def test_subagent_scopes_use_wal_time_buckets_and_first_turn_ancestry(self):
        self.setup_tree()
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            prev, prev_turn = _add_subagent(db, self.home, self.thread, "previous", "previous", created=1099)
            _add_subagent(db, self.home, prev, prev_turn, "previous", created=3000)
            first, child_turn = _add_subagent(db, self.home, self.thread, "ours", "ours", created=2205)
            coder, _ = _add_subagent(db, self.home, first, child_turn, "ours", created=3000,
                                    status="open", label="  ", title=" [ROLE: CODER]", tokens=-1)
            _add_subagent(db, self.home, first, "continued-child-turn", "ours", created=4100,
                          label="[ROLE: REVIEWER] another child turn")
            _add_subagent(db, self.home, self.thread, "ours", "ours", created=5000,
                          label="unmarked\n[ROLE: REVIEWER]", title="[ROLE: REVIEWER]")
            db.commit()
            with mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
                actual = self.sample()
            connect.assert_called_once()
            opened = Path(unquote(urlsplit(connect.call_args.args[0]).path)).resolve()
            self.assertNotIn(self.home, opened.parents)
            self.assertEqual(actual["scope"], "turn")
            self.assertEqual((actual["spawned_total"], actual["thread_spawned_total"], actual["active_children"]), (3, 6, 1))
            self.assertEqual(actual["role_counts"], {"planner": 0, "coder": 1, "reviewer": 1, "other": 1})
            self.assertEqual(actual["latest_reviewer"], {"thread_id": first, "created_at": "1970-01-01T00:00:02.205Z",
                             "updated_at": "1970-01-01T00:00:03.205Z", "status": "closed", "tokens_used": 7})
            self.assertIsNone(actual["observed_tree_tokens"])
            self.assertIsNone(actual["active_turn_elapsed_sec"])
            db.execute("UPDATE threads SET tokens_used=4 WHERE id=?", (coder,))
            db.commit()
            self.assertEqual(self.sample()["observed_tree_tokens"], 33)
            _add_subagent(db, self.home, self.thread, "ours", "ours", created=1000, ms=False)
            db.commit()
            self.assertIsNone(self.sample())  # The legacy second overlaps the verified opening.
            self.assertEqual(self.sample(scope="thread_total")["spawned_total"], 7)

    def test_subagent_schema_and_identities_fail_open_and_bulk_status_never_samples(self):
        self.setup_tree()
        self.assertEqual(self.sample()["role_counts"], dict.fromkeys(("planner", "coder", "reviewer", "other"), 0))
        with mock.patch.object(bridge, "_copy_sqlite_snapshot", return_value=False) as copy:
            self.assertIsNone(self.sample())
            copy.assert_called_once()
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            parent = str(uuid.uuid4())
            db.execute("INSERT INTO thread_spawn_edges VALUES (?,?,?)", (parent, self.thread, "open"))
            child, _ = _add_subagent(db, self.home, self.thread, "ours", "different-root")
        self.assertIsNone(self.sample())
        self.assertEqual(self.sample(root_turn="different-root")["role_counts"]["reviewer"], 1)
        self.assertIsNone(self.sample(root_turn="wrong"))
        state = {"bound": True, "project": "telemetry", "thread_id": self.thread, "rollout_path": str(self.rollout)}
        with mock.patch.object(bridge, "_subagent_telemetry", side_effect=AssertionError("bulk snapshot")):
            self.assertIsNone(bridge._status_summary(state, str(self.home), live=False)["subagent_telemetry"])
        report = bridge._status_summary(state, str(self.home), live=True)
        self.assertEqual(report["subagent_telemetry"]["scope"], "thread_total")
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE thread_spawn_edges SET status = 'unexpected' WHERE child_thread_id = ?", (child,))
        self.assertIsNone(self.sample(scope="thread_total"))


class TestRound2StateConcurrencyAndCliGuards(unittest.TestCase):
    def _setup_env(self, tmp_path: Path) -> tuple[Path, Path, Path, Path]:
        codex_home = tmp_path / "codex_home"
        bridges_dir = tmp_path / "bridges"
        codex_home.mkdir()
        ra = codex_home / "sessions" / "2026" / "11" / "30" / "rollout-tid-a.jsonl"
        rb = codex_home / "sessions" / "2026" / "11" / "30" / "rollout-tid-b.jsonl"
        ra.parent.mkdir(parents=True)
        ra.write_text('{"type":"session_meta","payload":{"id":"tid-a"}}\n', encoding="utf-8")
        rb.write_text('{"type":"session_meta","payload":{"id":"tid-b"}}\n', encoding="utf-8")
        repo = tmp_path / "repo"
        repo.mkdir()
        _seed_state_db(codex_home, [("tid-a", "ta", str(ra), str(repo)), ("tid-b", "tb", str(rb), str(repo))])
        _seed_queue_db(codex_home, [])
        return codex_home, bridges_dir, ra, rb

    def test_p1_6_reconciliation_intent_unknown_and_nonzero_exit_with_queued_row(self) -> None:
        """P1-6: intent crash without send returns dispatch_outcome_unknown (exit 6); nonzero exit AFTER insert preserves in-flight."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a"])

                # Case A: write intent without calling codex queue -> watch --resume-inflight returns exit 6 (dispatch_outcome_unknown)
                rdir = bridges_dir / "projects" / "p" / "rounds" / "round-001"
                rdir.mkdir(parents=True)
                intent_rec = {
                    "phase": "intent",
                    "dispatch_seq": 1,
                    "project": "p",
                    "round_id": "round-001",
                    "mode": "impl",
                    "thread_id": "tid-a",
                    "rollout_path": str(ra),
                    "repo_path": str(tmp_path / "repo"),
                    "start_offset": ra.stat().st_size,
                    "start_fingerprint": bridge.compute_file_fingerprint(ra, ra.stat().st_size),
                    "pre_active_turns": [],
                    "run_token": "p:round-001:dead0001",
                    "target_turn_id": None,
                    "queued_message_id": None,
                    "report_before_meta": {"exists": False, "size": 0, "non_empty": False, "sha256": None},
                    "report_path": str(rdir / "report.md"),
                    "dispatched_at": bridge.now_iso(),
                }
                bridge._write_json_atomic(rdir / "dispatch.json", intent_rec)
                with bridge.state_lock(bridges_dir, "p"):
                    st = bridge._read_state_unlocked(bridges_dir, "p")
                    st["in_flight_rounds"]["round-001"] = intent_rec
                    bridge._write_state_unlocked(bridges_dir, "p", st)

                rc = bridge.main([
                    "--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir),
                    "watch", "--project", "p", "--resume-inflight", "--round-id", "round-001",
                    "--start-timeout", "0.2", "--correlation-grace", "0.2", "--timeout", "5",
                ])
                self.assertEqual(rc, 6)
                res = json.loads((rdir / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(res["status"], "dispatch_outcome_unknown")

                # Case B: subprocess inserts row into queue_1.sqlite and THEN exits 1 -> must NOT clear in_flight_rounds!
                def queue_then_fail(cmd, **kwargs):
                    # Verify CODEX_HOME propagation (P2-4)!
                    self.assertEqual(kwargs["env"]["CODEX_HOME"], str(codex_home.resolve()))
                    msg = cmd[cmd.index("--message") + 1]
                    _seed_queue_db(codex_home, [("msg-inserted", "tid-a", json.dumps({"text": msg}), 0)])
                    return mock.Mock(returncode=1, stdout="", stderr="simulated crash after commit")

                with mock.patch.object(bridge.subprocess, "run", side_effect=queue_then_fail):
                    rc_b = bridge.main([
                        "--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir),
                        "dispatch", "--project", "p", "--raw-message", "hello", "--no-wait",
                    ])
                self.assertEqual(rc_b, 0)
                st_b = bridge.load_state(bridges_dir, "p")
                self.assertIn("round-002", st_b["in_flight_rounds"])
                self.assertEqual(st_b["in_flight_rounds"]["round-002"]["queued_message_id"], "msg-inserted")
                self.assertEqual(st_b["in_flight_rounds"]["round-002"]["phase"], "queued_after_nonzero_exit")

    def test_p1_7_p1_8_duplicate_round_rejection_and_terminal_wins_commit(self) -> None:
        """P1-7 & P1-8: reject duplicate dispatch on active round; late timeout commit cannot overwrite task_complete."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a"])
                fake_q = mock.Mock(returncode=0, stdout="Queued message 11111111-1111-1111-1111-111111111111 for thread tid-a.\n", stderr="")
                with mock.patch.object(bridge.subprocess, "run", return_value=fake_q):
                    self.assertEqual(
                        bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--round-id", "round-001", "--raw-message", "x", "--no-wait"]),
                        0,
                    )
                    # Second dispatch on same in-flight round-001 MUST be rejected!
                    self.assertEqual(
                        bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--round-id", "round-001", "--raw-message", "y", "--no-wait"]),
                        1,
                    )

                rdir = bridges_dir / "projects" / "p" / "rounds" / "round-001"
                tok = bridge.load_state(bridges_dir, "p")["in_flight_rounds"]["round-001"]["run_token"]
                # Commit terminal task_complete
                term_res = {"project": "p", "round_id": "round-001", "mode": "custom", "dispatch_seq": 1, "status": "task_complete", "delivery_status": "not_applicable", "run_token": tok, "turn_id": "t1", "completed_at": bridge.now_iso(), "report_updated": None}
                bridge.commit_round_result(bridges_dir=bridges_dir, project="p", round_id="round-001", rdir=rdir, run_token=tok, dispatch_seq=1, result=term_res)
                # Now late timeout writer attempts to commit -> MUST preserve task_complete!
                timeout_res = {"project": "p", "round_id": "round-001", "mode": "custom", "dispatch_seq": 1, "status": "timeout", "delivery_status": "not_applicable", "run_token": tok, "turn_id": "t1", "completed_at": bridge.now_iso(), "report_updated": None}
                returned, _ = bridge.commit_round_result(bridges_dir=bridges_dir, project="p", round_id="round-001", rdir=rdir, run_token=tok, dispatch_seq=1, result=timeout_res)
                self.assertEqual(returned["status"], "task_complete")
                self.assertEqual(json.loads((rdir / "result.json").read_text(encoding="utf-8"))["status"], "task_complete")

    def test_p1_9_auto_round_skips_occupied_and_legacy_round_requires_explicit_mode(self) -> None:
        """P1-9: prepare-round skips occupied round-001, locks mode, and legacy round without round_meta requires --mode."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, _, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a"])
                self.assertEqual(
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "prepare-round", "--project", "p", "--round-id", "round-001", "--mode", "review"]),
                    0,
                )
                # Auto prepare-round MUST allocate round-002 (NOT reuse round-001!)
                self.assertEqual(
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "prepare-round", "--project", "p", "--mode", "impl"]),
                    0,
                )
                self.assertEqual(json.loads((bridges_dir / "projects" / "p" / "rounds" / "round-001" / "round_meta.json").read_text())["mode"], "review")
                self.assertTrue((bridges_dir / "projects" / "p" / "rounds" / "round-002" / "round_meta.json").exists())

                # Re-preparing round-001 with conflicting mode MUST fail
                self.assertEqual(
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "prepare-round", "--project", "p", "--round-id", "round-001", "--mode", "impl"]),
                    1,
                )
                # Legacy round dir with task.md but NO round_meta.json -> omitting --mode on dispatch MUST fail!
                legacy_dir = bridges_dir / "projects" / "p" / "rounds" / "round-099"
                legacy_dir.mkdir(parents=True)
                (legacy_dir / "task.md").write_text("# Design only\n", encoding="utf-8")
                self.assertEqual(
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--round-id", "round-099", "--no-wait"]),
                    1,
                )

    def test_p2_1_p2_2_p2_3_p2_5_report_digest_rework_release_lock_probe_and_dispatch_seq(self) -> None:
        """P2-1, P2-2, P2-3, P2-5: digest freshness, rework release & rebind inheritance, fail-closed lock probe, dispatch_seq order."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, rb = self._setup_env(tmp_path)

            # P2-1: content digest freshness
            rep = tmp_path / "rep.md"
            before_missing = bridge.stat_file_digest(rep)
            rep.write_text("   \n", encoding="utf-8")  # Empty/whitespace file -> NOT updated!
            _, upd_empty, _, _ = bridge.evaluate_report_freshness(rep, before_missing)
            self.assertFalse(upd_empty)

            rep.write_text("AAAA", encoding="utf-8")
            before_v1 = bridge.stat_file_digest(rep)
            os.utime(rep, None)  # Touch mtime only -> NOT updated!
            _, upd_touch, _, _ = bridge.evaluate_report_freshness(rep, before_v1)
            self.assertFalse(upd_touch)

            st_v1 = rep.stat()
            rep.write_text("BBBB", encoding="utf-8")  # Same length, different content, restore old mtime -> UPDATED!
            os.utime(rep, (st_v1.st_atime, st_v1.st_mtime))
            _, upd_content, _, _ = bridge.evaluate_report_freshness(rep, before_v1)
            self.assertTrue(upd_content)

            # Missing baseline -> None (unknown), NOT True!
            _, upd_legacy, _, _ = bridge.evaluate_report_freshness(rep, {"exists": True, "mtime_ns": 1})
            self.assertIsNone(upd_legacy)

            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                # P2-2: bind with max-auto-loops=1, rebind without flag preserves 1; confirmed rejection releases quota!
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a", "--max-auto-loops", "1"])
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-b"])
                self.assertEqual(bridge.load_state(bridges_dir, "p")["max_auto_loops"], 1)

                fail_q = mock.Mock(returncode=1, stdout="", stderr="rejected")
                with mock.patch.object(bridge.subprocess, "run", return_value=fail_q):
                    for _ in range(3):
                        self.assertEqual(
                            bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "r", "--batch-id", "b1", "--rework", "--no-wait"]),
                            1,
                        )
                # Quota must still be 0 because all 3 were confirmed rejected!
                self.assertEqual(bridge.load_state(bridges_dir, "p")["batch_loops"].get("b1", 0), 0)

                # P2-3: lock probe failure (lsof timeout) MUST refuse --allow-resume!
                lock_file = codex_home / "thread-writer-locks" / "tid-b.lock"
                lock_file.parent.mkdir(parents=True, exist_ok=True)
                lock_file.write_text("", encoding="utf-8")
                with mock.patch.object(bridge.subprocess, "run", side_effect=subprocess.TimeoutExpired(["lsof"], 3.0)):
                    self.assertEqual(bridge.writer_lock_state(codex_home, "tid-b"), "probe_failed")
                    rc_lock = bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "x", "--allow-resume", "--no-wait"])
                    self.assertEqual(rc_lock, 1)

                # P2-5: same-second dispatches select newest via monotonic dispatch_seq!
                ok_q = mock.Mock(returncode=0, stdout="Queued message 33333333-3333-3333-3333-333333333333 for thread tid-b.\n", stderr="")
                with mock.patch.object(bridge, "now_iso", return_value="2026-11-30T23:00:00+08:00"):
                    with mock.patch.object(bridge.subprocess, "run", return_value=ok_q):
                        self.assertEqual(bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "first", "--no-wait"]), 0)
                        self.assertEqual(bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "second", "--no-wait"]), 0)
                st_seq = bridge.load_state(bridges_dir, "p")
                chosen, _ = bridge._select_inflight_record(bridges_dir, "p", None)
                self.assertEqual(chosen["dispatch_seq"], max(r["dispatch_seq"] for r in st_seq["in_flight_rounds"].values()))

    def test_p1_6_merge_dispatch_json_over_stale_state_and_p2_1_unified_exit_7(self) -> None:
        """P1-6 & P2-1: watch merges queued_message_id from dispatch.json over stale state.json intent, and review missing report exits 7."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a"])
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "prepare-round", "--project", "p", "--mode", "review"])
                rdir = bridges_dir / "projects" / "p" / "rounds" / "round-001"
                tok = "p:round-001:merge99"
                base = {
                    "phase": "intent",
                    "dispatch_seq": 1,
                    "project": "p",
                    "round_id": "round-001",
                    "mode": "review",
                    "thread_id": "tid-a",
                    "rollout_path": str(ra),
                    "repo_path": str(tmp_path / "repo"),
                    "start_offset": ra.stat().st_size,
                    "start_fingerprint": bridge.compute_file_fingerprint(ra, ra.stat().st_size),
                    "pre_active_turns": [],
                    "run_token": tok,
                    "target_turn_id": None,
                    "queued_message_id": None,
                    "report_before_meta": {"exists": False, "size": 0, "non_empty": False, "sha256": None},
                    "report_path": str(rdir / "report.md"),
                    "dispatched_at": bridge.now_iso(),
                }
                # state.json still has phase=intent / queued_message_id=None, while dispatch.json advanced to phase=queued with ID!
                with bridge.state_lock(bridges_dir, "p"):
                    st = bridge._read_state_unlocked(bridges_dir, "p")
                    st["in_flight_rounds"]["round-001"] = dict(base)
                    bridge._write_state_unlocked(bridges_dir, "p", st)
                disk_rec = dict(base, phase="queued", queued_message_id="msg-from-disk")
                bridge._write_json_atomic(rdir / "dispatch.json", disk_rec)

                merged, _ = bridge._select_inflight_record(bridges_dir, "p", "round-001")
                self.assertEqual(merged["phase"], "queued")
                self.assertEqual(merged["queued_message_id"], "msg-from-disk")

                # Complete turn in rollout WITHOUT writing report.md -> watch exits 7 with delivery_status=missing_or_stale_report!
                with open(ra, "ab") as f:
                    f.write((
                        json.dumps({
                            "type": "response_item",
                            "payload": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{tok}]"}],
                                "internal_chat_message_metadata_passthrough": {"turn_id": "turn-m1"},
                            },
                        })
                        + "\n"
                        + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-m1", "last_agent_message": "forgot report"}})
                        + "\n"
                    ).encode("utf-8"))
                rc = bridge.main([
                    "--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir),
                    "watch", "--project", "p", "--resume-inflight", "--round-id", "round-001", "--timeout", "5",
                ])
                self.assertEqual(rc, 7)
                res = json.loads((rdir / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(res["status"], "task_complete")
                self.assertEqual(res["delivery_status"], "missing_or_stale_report")
                self.assertFalse(res["report_updated"])


class TestRound3AdversarialFixes(unittest.TestCase):
    def _setup_env(self, tmp_path: Path) -> tuple[Path, Path, Path, Path, Path, Path]:
        codex_home = tmp_path / "codex_home"
        bridges_dir = tmp_path / "bridges"
        repo_a = tmp_path / "repo_a"
        repo_b = tmp_path / "repo_b"
        codex_home.mkdir()
        repo_a.mkdir()
        repo_b.mkdir()
        ra = codex_home / "sessions" / "2026" / "11" / "30" / "rollout-tid-a.jsonl"
        rb = codex_home / "sessions" / "2026" / "11" / "30" / "rollout-tid-b.jsonl"
        ra.parent.mkdir(parents=True)
        ra.write_text('{"type":"session_meta","payload":{"id":"tid-a"}}\n', encoding="utf-8")
        rb.write_text('{"type":"session_meta","payload":{"id":"tid-b"}}\n', encoding="utf-8")
        _seed_state_db(codex_home, [("tid-a", "ta", str(ra), str(repo_a)), ("tid-b", "tb", str(rb), str(repo_b))])
        _seed_queue_db(codex_home, [])
        return codex_home, bridges_dir, ra, rb, repo_a, repo_b

    def test_r3_p1_1_quoted_marker_and_parallel_queue_turn_never_hijacked(self) -> None:
        tok_a = "p:round-001:aaaa1111"
        tok_b = "p:round-002:bbbb2222"

        # 1. Turn B quotes Turn A's marker in line 2 -> A must NOT match B!
        msg_b = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{tok_b}]\nSee prior [AGY-BRIDGE-RUN:{tok_a}]"}],
                "internal_chat_message_metadata_passthrough": {"turn_id": "turn-B"},
            },
        }
        done_b = {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-B", "last_agent_message": "B_DONE"}}

        st_a = bridge.TurnWatchState(run_token=tok_a)
        st_b = bridge.TurnWatchState(run_token=tok_b)
        self.assertFalse(bridge.process_rollout_object(msg_b, st_a))
        self.assertFalse(bridge.process_rollout_object(done_b, st_a))
        self.assertIsNone(st_a.target_turn_id)

        self.assertFalse(bridge.process_rollout_object(msg_b, st_b))
        self.assertTrue(bridge.process_rollout_object(done_b, st_b))
        self.assertEqual(st_b.target_turn_id, "turn-B")

        # 2. Queue SQLite payload for B quoting A on line 2 must NOT match A!
        with tempfile.TemporaryDirectory() as tmp:
            ch = Path(tmp)
            _seed_queue_db(
                ch,
                [("msg-B", "tid-1", json.dumps({"text": f"[AGY-BRIDGE-RUN:{tok_b}]\nRef [AGY-BRIDGE-RUN:{tok_a}]"}), 0)],
            )
            self.assertEqual(bridge.check_target_queue_state(ch, "tid-1", None, run_token=tok_a), ("absent", None))
            self.assertEqual(bridge.check_target_queue_state(ch, "tid-1", None, run_token=tok_b), ("present", "msg-B"))

        # 3. A's marker lacks turn_id, then B starts as queue turn AND sends B's own header -> A must NOT claim turn-B!
        st_a2 = bridge.TurnWatchState(run_token=tok_a)
        bridge.process_rollout_object(
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{tok_a}]\nDo A"}]}},
            st_a2,
        )
        bridge.process_rollout_object(
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-B", "turn_attribution": {"turn_trigger": "queue"}}},
            st_a2,
        )
        bridge.process_rollout_object(msg_b, st_a2)
        self.assertIn("turn-B", st_a2.foreign_turn_ids)
        self.assertIsNone(st_a2.tentative_turn_id)
        self.assertFalse(bridge.process_rollout_object(done_b, st_a2))

    def test_r3_p1_2_stale_retry_timeout_and_slower_missing_report_cannot_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, _, _, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a"])
                rdir = bridges_dir / "projects" / "p" / "rounds" / "round-001"
                rdir.mkdir(parents=True)
                # Retry B (seq 2) owns dispatch.json and already committed verified task_complete
                bridge._write_json_atomic(rdir / "dispatch.json", {"run_token": "p:round-001:tokB", "dispatch_seq": 2, "phase": "finalized"})
                res_b = {"project": "p", "round_id": "round-001", "mode": "review", "dispatch_seq": 2, "status": "task_complete", "delivery_status": "verified", "run_token": "p:round-001:tokB", "turn_id": "tB", "completed_at": bridge.now_iso(), "report_updated": True}
                bridge.commit_round_result(bridges_dir=bridges_dir, project="p", round_id="round-001", rdir=rdir, run_token="p:round-001:tokB", dispatch_seq=2, result=res_b)

                # Stale A (seq 1) tries to commit timeout -> MUST NOT overwrite B!
                res_a = {"project": "p", "round_id": "round-001", "mode": "review", "dispatch_seq": 1, "status": "timeout", "delivery_status": "not_applicable", "run_token": "p:round-001:tokA", "turn_id": None, "completed_at": bridge.now_iso(), "report_updated": False}
                ret, _ = bridge.commit_round_result(bridges_dir=bridges_dir, project="p", round_id="round-001", rdir=rdir, run_token="p:round-001:tokA", dispatch_seq=1, result=res_a)
                self.assertEqual(ret["run_token"], "p:round-001:tokB")
                self.assertEqual(ret["status"], "task_complete")

                # Slower watcher for SAME tokB tries to downgrade `verified` -> `missing_or_stale_report` -> MUST keep `verified`!
                res_b_stale = dict(res_b, delivery_status="missing_or_stale_report", report_updated=False)
                ret2, _ = bridge.commit_round_result(bridges_dir=bridges_dir, project="p", round_id="round-001", rdir=rdir, run_token="p:round-001:tokB", dispatch_seq=2, result=res_b_stale)
                self.assertEqual(ret2["delivery_status"], "verified")

    def test_r3_p1_3_consumed_after_accepted_id_not_rejected_and_discovered_id_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, _, repo_a, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a", "--max-auto-loops", "1"])

                # Subprocess prints accepted UUID, row already consumed (queue empty), then exits 1!
                fake_consumed_nonzero = mock.Mock(
                    returncode=1,
                    stdout="Queued message 44444444-4444-4444-4444-444444444444 for thread tid-a.\n",
                    stderr="post-enqueue error",
                )
                with mock.patch.object(bridge.subprocess, "run", return_value=fake_consumed_nonzero):
                    rc = bridge.main([
                        "--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir),
                        "dispatch", "--project", "p", "--raw-message", "hi", "--batch-id", "b1", "--rework", "--no-wait",
                    ])
                self.assertEqual(rc, 0)
                st = bridge.load_state(bridges_dir, "p")
                self.assertIn("round-001", st["in_flight_rounds"])
                self.assertEqual(st["in_flight_rounds"]["round-001"]["phase"], "queued_after_nonzero_exit")
                self.assertEqual(st["batch_loops"]["b1"], 1)  # Quota NOT falsely released!

                # Now test discovered queue ID persisted across resumes (returns 5 not 6 after drain!)
                rdir2 = bridges_dir / "projects" / "p" / "rounds" / "round-002"
                rdir2.mkdir(parents=True)
                tok2 = "p:round-002:disc2222"
                rec2 = {
                    "phase": "intent", "dispatch_seq": 2, "project": "p", "round_id": "round-002",
                    "mode": "custom", "thread_id": "tid-a", "rollout_path": str(ra), "repo_path": str(repo_a),
                    "codex_home": str(codex_home.resolve()), "start_offset": ra.stat().st_size,
                    "start_fingerprint": bridge.compute_file_fingerprint(ra, ra.stat().st_size),
                    "pre_active_turns": [], "pre_pending_null_aborts": [], "run_token": tok2,
                    "target_turn_id": None, "checkpoint": None, "queued_message_id": None,
                    "report_before_meta": {"exists": False, "size": 0, "non_empty": False, "sha256": None},
                    "report_path": str(rdir2 / "report.md"), "dispatched_at": bridge.now_iso(),
                }
                bridge._write_json_atomic(rdir2 / "dispatch.json", rec2)
                with bridge.state_lock(bridges_dir, "p"):
                    s2 = bridge._read_state_unlocked(bridges_dir, "p")
                    s2["in_flight_rounds"]["round-002"] = rec2
                    bridge._write_state_unlocked(bridges_dir, "p", s2)
                _seed_queue_db(codex_home, [("msg-disc", "tid-a", json.dumps({"text": f"[AGY-BRIDGE-RUN:{tok2}]\nhi"}), 0)])
                # Resume #1 sees queued row -> persists phase=queued + msg-disc -> returns exit 2
                rc1 = bridge.main([
                    "--bridges-dir", str(bridges_dir), "watch", "--project", "p",
                    "--resume-inflight", "--round-id", "round-002", "--start-timeout", "0.15", "--timeout", "3",
                ])
                self.assertEqual(rc1, 2)
                # Row is now drained from queue -> Resume #2 MUST return exit 5 (queue_consumed_uncorrelated), NOT 6!
                _seed_queue_db(codex_home, [])
                rc2 = bridge.main([
                    "--bridges-dir", str(bridges_dir), "watch", "--project", "p",
                    "--resume-inflight", "--round-id", "round-002", "--start-timeout", "0.15", "--correlation-grace", "0.2", "--timeout", "3",
                ])
                self.assertEqual(rc2, 5)

    def test_r3_p1_4_checkpoint_avoids_replaying_prior_anonymous_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, _, _, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a"])
                fake_q = mock.Mock(returncode=0, stdout="Queued message 55555555-5555-5555-5555-555555555555 for thread tid-a.\n", stderr="")
                with mock.patch.object(bridge.subprocess, "run", return_value=fake_q):
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "go", "--no-wait"])
                tok = bridge.load_state(bridges_dir, "p")["in_flight_rounds"]["round-001"]["run_token"]

                # Append OLD anonymous abort BEFORE target task_started & marker!
                with open(ra, "ab") as f:
                    f.write((
                        json.dumps({"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": None, "reason": "old_abort"}}) + "\n"
                        + json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-tgt", "turn_attribution": {"turn_trigger": "queue"}}}) + "\n"
                        + json.dumps({
                            "type": "response_item",
                            "payload": {
                                "type": "message", "role": "user",
                                "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{tok}]\ngo"}],
                                "internal_chat_message_metadata_passthrough": {"turn_id": "t-tgt"},
                            },
                        }) + "\n"
                    ).encode("utf-8"))

                # Resume #1 times out after locking t-tgt & saving exact cursor checkpoint!
                rc1 = bridge.main(["--bridges-dir", str(bridges_dir), "watch", "--project", "p", "--resume-inflight", "--round-id", "round-001", "--timeout", "0.25"])
                self.assertEqual(rc1, 3)
                cp = bridge.load_state(bridges_dir, "p")["in_flight_rounds"]["round-001"]["checkpoint"]
                self.assertIsNotNone(cp)
                self.assertEqual(cp["target_turn_id"], "t-tgt")

                # Append task_complete -> Resume #2 MUST resume from checkpoint (skipping old_abort!) and return 0!
                with open(ra, "ab") as f:
                    f.write((json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-tgt", "last_agent_message": "CP_OK"}}) + "\n").encode("utf-8"))
                rc2 = bridge.main(["--bridges-dir", str(bridges_dir), "watch", "--project", "p", "--resume-inflight", "--round-id", "round-001", "--timeout", "3"])
                self.assertEqual(rc2, 0)

    def test_r3_p1_5_drain_old_fd_tail_before_swap_and_chronological_multi_segment_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-tail-tidtail.jsonl"
            p.write_text('{"type":"session_meta","payload":{"id":"tidtail"}}\n', encoding="utf-8")
            off = p.stat().st_size

            follower = bridge.RolloutFollower(p, off, tmp_path, "tidtail")
            follower.open()
            tok = "p:round-001:tail1234"
            st = bridge.TurnWatchState(run_token=tok)

            # Append marker to old inode, IMMEDIATELY rename away and write new inode with ONLY task_complete BEFORE watcher drains!
            with open(p, "ab") as f:
                f.write((json.dumps({
                    "type": "response_item",
                    "payload": {
                        "type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{tok}]\nhi"}],
                        "internal_chat_message_metadata_passthrough": {"turn_id": "t-tail"},
                    },
                }) + "\n").encode("utf-8"))
            p.rename(tmp_path / "rollout-tail-tidtail.jsonl.1")
            p.write_text(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-tail", "last_agent_message": "TAIL_OK"}}) + "\n", encoding="utf-8")

            try:
                status = follower.wait_for_terminal(st, timeout_sec=3.0, start_timeout_sec=2.0)
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")

        # Multi-segment archived replay on resume: marker in seg1, task_complete in seg2, empty active seg3!
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, _, _, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a"])
                fake_q = mock.Mock(returncode=0, stdout="Queued message 66666666-6666-6666-6666-666666666666 for thread tid-a.\n", stderr="")
                with mock.patch.object(bridge.subprocess, "run", return_value=fake_q):
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "seg", "--no-wait"])
                tok = bridge.load_state(bridges_dir, "p")["in_flight_rounds"]["round-001"]["run_token"]

                with open(ra, "ab") as f:
                    f.write((json.dumps({
                        "type": "response_item",
                        "payload": {
                            "type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{tok}]\nseg"}],
                            "internal_chat_message_metadata_passthrough": {"turn_id": "t-seg"},
                        },
                    }) + "\n").encode("utf-8"))
                ra.rename(ra.parent / "rollout-tid-a.jsonl.1")
                time.sleep(0.02)
                seg2 = ra.parent / "rollout-tid-a.jsonl.2"
                seg2.write_text(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-seg", "last_agent_message": "MULTI_SEG_OK"}}) + "\n", encoding="utf-8")
                time.sleep(0.02)
                ra.write_text('{"type":"session_meta","payload":{"id":"tid-a"}}\n', encoding="utf-8")

                rc = bridge.main(["--bridges-dir", str(bridges_dir), "watch", "--project", "p", "--resume-inflight", "--round-id", "round-001", "--timeout", "3"])
                self.assertEqual(rc, 0)

    def test_r3_p1_6_open_first_fd_verification_catches_atomic_swap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-toctou.jsonl"
            p.write_text("X" * 2200 + "\n", encoding="utf-8")
            fp = bridge.compute_file_fingerprint(p, p.stat().st_size)
            # Atomically replace path with a LARGER new inode before RolloutFollower.open()
            tmp_new = Path(tmp) / "new.tmp"
            tmp_new.write_text(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-swap"}}) + "\n" + ("Y" * 3000) + "\n", encoding="utf-8")
            os.replace(tmp_new, p)

            follower = bridge.RolloutFollower(p, fp["offset"], Path(tmp), "tid-sw", expected_fingerprint=fp)
            follower.open()
            self.assertEqual(follower.offset, 0)
            st = bridge.TurnWatchState(run_token=None)
            try:
                status = follower.wait_for_terminal(st, timeout_sec=3.0, start_timeout_sec=0)
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")

    def test_r3_p1_7_idempotent_3file_reconcile_and_finalized_blocks_redispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, _, _, _ = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a"])
                fake_q = mock.Mock(returncode=0, stdout="Queued message 77777777-7777-7777-7777-777777777777 for thread tid-a.\n", stderr="")
                with mock.patch.object(bridge.subprocess, "run", return_value=fake_q):
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "r1", "--no-wait"])
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "r2", "--no-wait"])

                # Simulate crash for round-002: result.json + dispatch.json(finalized) written, but state.json NOT updated!
                rdir2 = bridges_dir / "projects" / "p" / "rounds" / "round-002"
                d2 = json.loads((rdir2 / "dispatch.json").read_text(encoding="utf-8"))
                d2["phase"] = "finalized"
                bridge._write_json_atomic(rdir2 / "dispatch.json", d2)
                bridge._write_json_atomic(rdir2 / "result.json", {"project": "p", "round_id": "round-002", "status": "task_complete", "run_token": d2["run_token"], "turn_id": "t2", "completed_at": bridge.now_iso()})

                # Default selection MUST reconcile round-002 out of in_flight_rounds and pick round-001!
                chosen, already = bridge._select_inflight_record(bridges_dir, "p", None)
                self.assertIsNone(already)
                self.assertEqual(chosen["round_id"], "round-001")
                self.assertNotIn("round-002", bridge.load_state(bridges_dir, "p")["in_flight_rounds"])

                # Even if result.json is deleted, finalized dispatch.json MUST still block re-dispatch on round-002!
                (rdir2 / "result.json").unlink()
                with mock.patch.object(bridge.subprocess, "run", return_value=fake_q):
                    rc_dup = bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--round-id", "round-002", "--raw-message", "dup", "--no-wait"])
                self.assertEqual(rc_dup, 1)

    def test_r3_p1_8_and_p2_1_to_p2_6_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            codex_home, bridges_dir, ra, rb, repo_a, repo_b = self._setup_env(tmp_path)
            with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
                # Bind to repo A & prepare review round with locked batch A
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-a", "--repo", str(repo_a)])
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "prepare-round", "--project", "p", "--round-id", "round-001", "--mode", "review", "--batch-id", "batchA"])

                # P2-4: Re-preparing same round omitting --batch-id preserves batchA; conflicting batch fails
                self.assertEqual(
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "prepare-round", "--project", "p", "--round-id", "round-001", "--mode", "review"]),
                    0,
                )
                self.assertEqual(json.loads((bridges_dir / "projects" / "p" / "rounds" / "round-001" / "round_meta.json").read_text())["batch_id"], "batchA")
                self.assertEqual(
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--round-id", "round-001", "--batch-id", "batchB", "--no-wait"]),
                    1,
                )

                # P2-6: --raw-message refused on prepared review round!
                self.assertEqual(
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--round-id", "round-001", "--raw-message", "override", "--no-wait"]),
                    1,
                )

                # P1-8: Rebind to repo B -> dispatching round-001 (prepared for repo A) MUST be refused!
                bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "bind", "--project", "p", "--thread", "tid-b", "--repo", str(repo_b)])
                self.assertEqual(
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--round-id", "round-001", "--no-wait"]),
                    1,
                )

                # P2-2: Unicode BOM + full-width spaces only report -> non_empty=False!
                rep = tmp_path / "unicode_empty.md"
                rep.write_text("\ufeff\u3000 \n\u200b", encoding="utf-8")
                self.assertFalse(bridge.stat_file_digest(rep)["non_empty"])

                # P2-3: Legacy result missing delivery_status with report_updated=False exits 7; --reverify-report upgrades to 0!
                rdir_leg = bridges_dir / "projects" / "p" / "rounds" / "round-010"
                rdir_leg.mkdir(parents=True)
                rep10 = rdir_leg / "report.md"
                bridge._write_json_atomic(rdir_leg / "dispatch.json", {"phase": "finalized", "run_token": "tok10", "round_id": "round-010", "mode": "review", "report_path": str(rep10), "report_before_meta": {"exists": False, "size": 0, "non_empty": False, "sha256": None}})
                bridge._write_json_atomic(rdir_leg / "result.json", {"project": "p", "round_id": "round-010", "mode": "review", "status": "task_complete", "run_token": "tok10", "report_path": str(rep10), "report_updated": False, "report_exists": False, "thread_id": "tid-b", "turn_id": "t10", "elapsed_sec": 1.0, "duration_ms": 100, "compactions_during_turn": 0})
                self.assertEqual(
                    bridge.main(["--bridges-dir", str(bridges_dir), "watch", "--project", "p", "--resume-inflight", "--round-id", "round-010"]),
                    7,
                )
                rep10.write_text("# Real Review\nVERDICT: APPROVE\n", encoding="utf-8")
                self.assertEqual(
                    bridge.main(["--bridges-dir", str(bridges_dir), "watch", "--project", "p", "--resume-inflight", "--round-id", "round-010", "--reverify-report"]),
                    0,
                )
                res10 = json.loads((rdir_leg / "result.json").read_text(encoding="utf-8"))
                self.assertEqual(res10["delivery_status"], "verified")
                self.assertIn("reverified_at", res10)

                # P2-5: Conflicting explicit --codex-home on resume MUST fail!
                fake_q = mock.Mock(returncode=0, stdout="Queued message 88888888-8888-8888-8888-888888888888 for thread tid-b.\n", stderr="")
                with mock.patch.object(bridge.subprocess, "run", return_value=fake_q):
                    bridge.main(["--codex-home", str(codex_home), "--bridges-dir", str(bridges_dir), "dispatch", "--project", "p", "--raw-message", "ch", "--no-wait"])
                other_home = tmp_path / "other_codex_home"
                other_home.mkdir()
                self.assertEqual(
                    bridge.main(["--codex-home", str(other_home), "--bridges-dir", str(bridges_dir), "watch", "--project", "p", "--resume-inflight"]),
                    1,
                )

    def test_r3_p2_1_same_batch_start_and_complete_refreshes_idle_since(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            p = tmp_path / "rollout-batch.jsonl"
            p.write_text("", encoding="utf-8")
            _seed_queue_db(tmp_path, [("msg-b", "tid-b", "{}", 0)])
            follower = bridge.RolloutFollower(p, 0, tmp_path, "tid-b")
            follower.open()
            tok = "p:round-001:batch99"
            st = bridge.TurnWatchState(run_token=tok)
            now = 100.0

            def write_prior_batch() -> None:
                nonlocal now
                # Both events arrive together at +0.90s, within the initial idle window.
                now = 100.90
                with open(p, "ab") as f:
                    f.write((
                        json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-prior"}}) + "\n"
                        + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-prior"}}) + "\n"
                    ).encode("utf-8"))
                    f.flush()

            def pass_initial_deadline() -> None:
                nonlocal now
                self.assertFalse(st.active_turns)
                self.assertEqual(follower.parsed_offset, p.stat().st_size)
                # Watchdog iteration after the original +1.55s and before the refreshed +2.45s deadline.
                now = 102.0

            def write_target() -> None:
                with open(p, "ab") as f:
                    f.write((
                        json.dumps({
                            "type": "response_item",
                            "payload": {
                                "type": "message", "role": "user",
                                "content": [{"type": "input_text", "text": f"[AGY-BRIDGE-RUN:{tok}]\nhi"}],
                                "internal_chat_message_metadata_passthrough": {"turn_id": "t-ours"},
                            },
                        }) + "\n"
                        + json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-ours", "last_agent_message": "BATCH_OK"}}) + "\n"
                    ).encode("utf-8"))
                    f.flush()

            try:
                with (_at_kqueue_wait(follower, write_prior_batch, pass_initial_deadline, write_target),
                      mock.patch.object(bridge, "time", wraps=time) as clock):
                    clock.monotonic.side_effect = lambda: now
                    status = follower.wait_for_terminal(
                        st, timeout_sec=6.0, start_timeout_sec=1.55, queued_msg_id="msg-b",
                    )
            finally:
                follower.close()
            self.assertEqual(status, "task_complete")


class TestResultTiming(unittest.TestCase):
    def test_elapsed_fallbacks_keep_watcher_and_rollout_times_separate(self) -> None:
        observed_at = "2026-01-01T00:30:00+00:00"
        start = "2026-01-01T00:20:00+00:00"
        early_end = "2026-01-01T00:19:00Z"
        cases = (
            ("terminal skew", start, None, early_end, 600.0),
            ("watcher and terminal skew", "2026-01-01T00:31:00Z", None, early_end, 0.04),
            ("missing terminal", start, None, None, 600.0),
            ("legacy turn boundary", None, start, None, 600.0),
            ("malformed dispatch", "not a timestamp", start, early_end, 600.0),
            ("no usable timestamps", "", None, "not a timestamp", 0.04),
            ("naive timestamp", "2026-01-01T00:00:00", None, early_end, 0.04),
        )
        for label, dispatch, turn_start, terminal, expected in cases:
            with self.subTest(case=label), mock.patch.object(bridge, "now_iso", return_value=observed_at):
                state = bridge.TurnWatchState(target_turn_id="ours")
                if turn_start is not None:
                    bridge.process_rollout_object({
                        "type": "event_msg", "timestamp": turn_start,
                        "payload": {"type": "task_started", "turn_id": "ours"},
                    }, state)
                if terminal is not None:
                    bridge.process_rollout_object({
                        "type": "event_msg", "timestamp": terminal,
                        "payload": {"type": "turn_aborted", "turn_id": "ours"},
                    }, state)
                result = self.summary(state, dispatch)
                self.assertEqual(result["watch_elapsed_sec"], 0.04)
                self.assertEqual(result["elapsed_sec"], expected)
                self.assertEqual(result["completed_at"], observed_at)
                self.assertEqual(result["turn_completed_at"], early_end if terminal == early_end else None)
                self.assertIsNone(result["error_code"])
                self.assertIsNone(result["error_message"])

    def test_anonymous_abort_recovers_only_a_unique_standalone_start(self) -> None:
        started = "2026-01-01T00:00:00Z"
        ended = "2026-01-01T00:30:00Z"
        for starts, expected in ((("ours",), started), (("ours", "other"), None)):
            with self.subTest(starts=starts):
                state = bridge.TurnWatchState()
                for turn_id in starts:
                    bridge.process_rollout_object({
                        "type": "event_msg", "timestamp": started,
                        "payload": {"type": "task_started", "turn_id": turn_id},
                    }, state)
                self.assertTrue(bridge.process_rollout_object({
                    "type": "event_msg", "timestamp": ended,
                    "payload": {"type": "turn_aborted", "turn_id": None},
                }, state))
                result = self.summary(state)
                self.assertIsNone(result["turn_id"])
                self.assertEqual(result["turn_started_at"], expected)
                self.assertEqual(result["elapsed_sec"], 1800.0 if expected else 0.04)

    def test_iso_offset_validation_and_fractional_precision(self) -> None:
        state = bridge.TurnWatchState(target_turn_id="ours")
        started = "2026-01-01T00:00:00.123456789Z"
        bridge.process_rollout_object({
            "type": "event_msg", "timestamp": started,
            "payload": {"type": "task_started", "turn_id": "ours", "started_at": 0},
        }, state)
        bridge.process_rollout_object({
            "type": "event_msg", "timestamp": "2026-01-01T00:30:00+00:99",
            "payload": {"type": "task_complete", "turn_id": "ours", "completed_at": 1767227400.75},
        }, state)
        result = self.summary(state)
        self.assertEqual(result["turn_started_at"], started)
        self.assertEqual(result["turn_completed_at"], "2026-01-01T00:30:00.750000+00:00")
        self.assertEqual(result["elapsed_sec"], 1800.63)

    def test_invalid_payload_epochs_do_not_become_timestamps_or_crash(self) -> None:
        for value in (True, "1767225600", [], 10**100, float("inf"), float("nan")):
            with self.subTest(value=value):
                state = bridge.TurnWatchState(target_turn_id="ours")
                bridge.process_rollout_object({
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "ours", "started_at": value},
                }, state)
                bridge.process_rollout_object({
                    "type": "event_msg", "timestamp": "invalid",
                    "payload": {"type": "task_complete", "turn_id": "ours", "started_at": value, "completed_at": value},
                }, state)
                result = self.summary(state)
                self.assertIsNone(result["turn_started_at"])
                self.assertIsNone(result["turn_completed_at"])
                self.assertEqual(result["elapsed_sec"], 0.04)
                json.dumps(result, allow_nan=False)

    def test_task_error_variants_keep_structured_attribution(self) -> None:
        cases = (
            (None, None, None),
            ({}, None, None),
            ("", None, None),
            (" \n ", None, None),
            ([], None, None),
            (False, None, None),
            (0, None, None),
            (" Unavailable. \n", None, "Unavailable."),
            ({"message": "Service unavailable.\nTry later. "}, None, "Service unavailable.\nTry later. "),
            ({"codex_error_info": "apiKeySpendLimitExceeded", "message": "Spend cap reached."},
             "apiKeySpendLimitExceeded", "Spend cap reached."),
            ({"codex_error_info": "rateLimitExceeded"}, "rateLimitExceeded", None),
            ({"codex_error_info": {"type": " usage_limit "}}, "usage_limit", None),
            ({"codex_error_info": {"http_connection_failed": {"status": 503}}}, "http_connection_failed", None),
            ({"codex_error_info": {"type": 1}, "code": "secondary"}, "type", None),
            ({"codex_error_info": {}, "code": " fallback ", "type": "other"}, "fallback", None),
            ({"codex_error_info": " ", "code": 2, "type": "quota_error"}, "quota_error", None),
            ({"message": "", "detail": [1, True]}, None, '{"message":"","detail":[1,true]}'),
            (["Problem", 2], None, '["Problem",2]'),
            (True, None, "true"),
            (42, None, "42"),
        )
        for error, code, message in cases:
            with self.subTest(error=error):
                state = bridge.TurnWatchState(target_turn_id="ours")
                self.assertTrue(bridge.process_rollout_object({
                    "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "ours", "error": error},
                }, state))
                expected = "task_error" if code is not None or message is not None else "task_complete"
                self.assertEqual(state.terminal_status, expected)
                result = self.summary(state)
                self.assertEqual((result["status"], result["error_code"], result["error_message"]),
                                 (expected, code, message))
                self.assertEqual(bridge._exit_code_for_result(result), 8 if expected == "task_error" else 0)
                if code in ("apiKeySpendLimitExceeded", "rateLimitExceeded", "usage_limit"):
                    self.assertIn(code, result["note"])
                    self.assertIn("Pause automatic retries", result["note"])

    def test_result_summary_reclassifies_legacy_task_complete_error(self) -> None:
        message = "First line.\n" + "Long provider detail. " * 40
        state = bridge.TurnWatchState(
            terminal_status="task_complete",
            terminal_event={"type": "event_msg", "payload": {
                "type": "turn_complete", "turn_id": "ours", "error": {"message": message},
            }},
        )
        result = self.summary(state)
        self.assertEqual(result["status"], "task_error")
        self.assertEqual(result["error_message"], message)
        self.assertIn("First line. Long provider detail.", result["note"])
        self.assertNotIn("\n", result["note"])
        self.assertLess(len(result["note"]), 320)

    def test_failed_steer_waits_for_the_real_terminal(self) -> None:
        for tag in ("active_turn_not_steerable", "activeTurnNotSteerable", {"activeTurnNotSteerable": {"turnKind": "review"}}):
            for terminal in ("turn_aborted", "task_complete"):
                with self.subTest(tag=tag, terminal=terminal):
                    state = bridge.TurnWatchState(target_turn_id="ours")
                    bridge.process_rollout_object({"type": "event_msg", "payload": {
                        "type": "error", "turnId": "ours", "willRetry": False, "error": {"codexErrorInfo": tag},
                    }}, state)
                    self.assertIsNone(state.terminal_status)
                    bridge.process_rollout_object({"type": "event_msg", "payload": {
                        "type": terminal, "turn_id": "ours",
                    }}, state)
                    result = self.summary(state)
                    self.assertEqual((result["status"], result["error_code"]), (terminal, None))
                    if terminal == "turn_aborted":
                        self.assertIn("manual stop", result["note"])

    def test_manual_abort_note_requires_live_status_and_user_confirmation(self) -> None:
        state = bridge.TurnWatchState(target_turn_id="ours")
        bridge.process_rollout_object({
            "type": "event_msg",
            "payload": {"type": "turn_aborted", "turn_id": "ours", "reason": "interrupted"},
        }, state)
        result = self.summary(state)
        self.assertEqual((result["status"], bridge._exit_code_for_result(result)), ("turn_aborted", 4))
        self.assertEqual(result["abort_reason"], "interrupted")
        for key in ("error_limit_kind", "error_code", "error_http_status", "error_message"):
            self.assertIsNone(result[key])
        for guidance in ("status --project PROJECT --json", "--attach-active", "active_turn_count is 0",
                         "Pause automatic retries", "Report abort_reason", "workspace Git state",
                         "wait for user confirmation"):
            self.assertIn(guidance, result["note"])

    def test_attributed_abort_note_preserves_error_guidance(self) -> None:
        cases = (
            ({"codexErrorInfo": "sessionBudgetExceeded"}, ("sessionBudgetExceeded", None, "session_budget"),
             "Pause the automatic loop and check the session budget and usage."),
            ({"code": "fixtureProviderError"}, ("fixtureProviderError", None, None),
             "Confirm the cause and the original turn state in Desktop."),
            ({"httpStatusCode": 429}, (None, 429, None),
             "Check the service's limit and the original turn state before considering another dispatch."),
            ({"httpStatusCode": 418}, (None, 418, None), "[HTTP 418]."),
        )
        for error, attribution, guidance in cases:
            with self.subTest(error=error):
                state = bridge.TurnWatchState(target_turn_id="ours")
                bridge.process_rollout_object({"type": "event_msg", "payload": {
                    "type": "turn_aborted", "turn_id": "ours", "reason": "interrupted",
                    "error": {**error, "message": "Fixture provider response."},
                }}, state)
                result = self.summary(state)
                self.assertEqual((result["status"], bridge._exit_code_for_result(result)), ("turn_aborted", 4))
                self.assertEqual((result["error_code"], result["error_http_status"], result["error_limit_kind"]),
                                 attribution)
                self.assertIn(guidance, result["note"])
                self.assertNotIn("possible manual stop", result["note"])

    def test_granular_error_variants_strict_http_and_redaction(self) -> None:
        cases = {
            "spend_limit": ("apiKeySpendLimitExceeded", "projectSpendLimitExceeded", "organizationSpendLimitExceeded",
                            "gatewaySpendLimitExceeded", "spend_limit"),
            "auth": ("daybreakRedStrongSessionRequired", "strongSessionRequired", "accessProgramNotEnabled"),
            "rate_limit": ("rateLimitExceeded", "rate_limit", "slow_down"),
            "usage_limit": ("usageLimitExceeded", "usage_limit", "insufficient_quota"),
            "session_budget": ("sessionBudgetExceeded",),
            "context_window": ("contextWindowExceeded",),
            "policy": ("cyberPolicy", "bioPolicy", "misalignmentPolicyViolation", "inferenceHookDenied",
                       "tooManyDenials", "policyCapacityUnavailable", "policy_violation"),
            "transport": ("httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected",
                          "responseTooManyFailedAttempts"),
            None: ("httpStatusError", "unauthorized", "serverOverloaded", "newLimitExceeded"),
        }
        for kind, codes in cases.items():
            for code in codes:
                snake = "".join(f"_{char.lower()}" if char.isupper() else char for char in code)
                for spelling, error in (
                    (code, {"codexErrorInfo": {code: {"httpStatusCode": 429}}}),
                    (snake, {"codex_error_info": {"type": snake}, "http_status_code": 429}),
                    (code, {"codexErrorInfo": code, "httpStatusCode": 429}),
                ):
                    with self.subTest(kind=kind, spelling=spelling, error=error):
                        decoded = bridge._decode_turn_error(error)
                        self.assertEqual((decoded["error_code"], decoded["error_limit_kind"], decoded["error_http_status"]),
                                         (spelling, kind, 429))
                        self.assertIsNone(decoded["error_message"])

        for http in (True, False, "429", 429.0, 99, 600, None, []):
            with self.subTest(http=http):
                result = bridge._decode_turn_error({"httpStatusCode": http, "http_status_code": 429})
                self.assertIsNone(result["error_http_status"])
        for http in (100, 599):
            decoded = bridge._decode_turn_error({"httpStatusCode": http})
            self.assertEqual(decoded["error_http_status"], http)
            self.assertIsNone(decoded["error_limit_kind"])
        for error, code in (
            ({"codex_error_info": {"rateLimitExceeded": {}}, "codexErrorInfo": "usageLimitExceeded", "httpStatusCode": 429},
             "rateLimitExceeded"),
            ({"codex_error_info": {"rateLimitExceeded": {}, "other": {}}}, "rateLimitExceeded"),
            ({"codex_error_info": {"type": 1}, "code": "secondary"}, "type"),
        ):
            decoded = bridge._decode_turn_error(error)
            self.assertEqual(decoded["error_code"], code)
            self.assertIsNone(decoded["error_http_status"])
            self.assertIsNone(decoded["error_limit_kind"])
        self.assertEqual(bridge._decode_turn_error({"codexErrorInfo": {"httpConnectionFailed": {"status": 503}}})
                         ["error_http_status"], 503)
        self.assertIsNone(bridge._decode_turn_error({"codexErrorInfo": {"httpConnectionFailed": {"status": 503}},
                                                      "httpStatusCode": 502})["error_http_status"])
        self.assertIsNone(bridge._decode_turn_error("HTTP 429; quota exceeded")["error_http_status"])

        home_path = "/" + "Users" + "/synthetic/private"
        email = "fictional" + "@" + "example.test"
        message = "First line\nAuthorization: Bearer fake-secret-fixture " + email
        bot_token = "xoxb" + "-" + "synthetic-placeholder-001"
        details = ("Provider\u0000\u202e context " + home_path + " " + email
                   + " token=private-fixture Bearer\nline-broken-fixture " + bot_token + " " + "界" * 520)
        state = bridge.TurnWatchState(target_turn_id="ours")
        bridge.process_rollout_object({"type": "event_msg", "payload": {
            "type": "turn_aborted", "turn_id": "ours", "reason": "fixture abort",
            "error": {"message": message, "additionalDetails": details, "codexErrorInfo": "sessionBudgetExceeded"},
        }}, state)
        result = self.summary(state)
        self.assertEqual((result["status"], bridge._exit_code_for_result(result)), ("turn_aborted", 4))
        self.assertEqual(result["abort_reason"], "fixture abort")
        self.assertEqual(result["error_message"], message)
        self.assertEqual(result["error_limit_kind"], "session_budget")
        safe = result["error_additional_details"]
        self.assertLessEqual(len(safe.encode("utf-8")), 1024)
        for secret in (home_path, email, "private-fixture", "line-broken-fixture", bot_token, "\u0000", "\u202e"):
            self.assertNotIn(secret, safe)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            bridge.print_result_for_agent(result, None)
        for secret in ("fake-secret-fixture", email, "Provider", "\nAuthorization:"):
            self.assertNotIn(secret, output.getvalue())
        for fields in ({"additional_details": ["structured"]}, {"additionalDetails": "\u0000\n "},
                       {"additionalDetails": email}, {"additionalDetails": "one", "additional_details": "two"}):
            self.assertIsNone(bridge._decode_turn_error(fields)["error_additional_details"])
        marker = "OPENSSH " + "PRIVATE KEY-----"
        synthetic_key_body = "S2V5IGJsb2NrIGZpeHR1cmU="
        for footer in ("\n-----END " + marker, ""):
            details = "Provider note\n-----BEGIN " + marker + "\n" + synthetic_key_body + footer
            redacted = bridge._decode_turn_error({"additional_details": details})["error_additional_details"]
            self.assertEqual(redacted, "Provider note [redacted]")

    def test_task_error_is_a_result_status_only(self) -> None:
        state = bridge.TurnWatchState(run_token="fixture", remembered_turn_id="ours", active_turns={"ours"})
        record = {"type": "event_msg", "payload": {"type": "task_error", "turn_id": "ours"}}
        self.assertFalse(bridge._is_explicit_terminal(record, "ours"))
        self.assertFalse(bridge.process_rollout_object(record, state))
        self.assertEqual(state.active_turns, {"ours"})
        self.assertIsNone(state.target_turn_id)

    @staticmethod
    def summary(state, dispatched_at=None):
        return bridge.build_result_summary(
            project="fixture", round_id=None, mode="watch", dispatch_seq=None, thread_id="thread",
            rollout_path=Path("rollout.jsonl"), status=state.terminal_status or "timeout",
            watch_state=state, task_path=None, report_path=None, report_before_meta=None, git_snapshot={},
            dispatched_at=dispatched_at, watch_elapsed_sec=0.041,
        )


class TestConcurrentRoundRecovery(unittest.TestCase):
    MISSING_THREAD_DIAGNOSTIC = (
        "Error: failed to queue session message: thread/queue/add failed: failed to read thread: "
        "invalid thread-store request: no rollout found for thread id thread-a (code -32603)"
    )
    QUEUE_USAGE = "Usage: codex queue [OPTIONS] --thread <THREAD> --message <TEXT>"
    POLICY_ERROR = {"message": "Synthetic provider stopped the turn.", "codex_error_info": "cyber_policy"}

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.home = root / "codex_home"
        self.handoff = root / "bridge"
        self.log = self.home / "sessions" / "2026" / "12" / "01" / "rollout-thread-a.jsonl"
        self.log.parent.mkdir(parents=True)
        self.log.write_text('{"type":"session_meta","payload":{"id":"thread-a"}}\n')
        self.repo = self.home / "repo-a"
        self.repo.mkdir()
        self.rdir = self.handoff / "projects" / "project" / "rounds" / "round-001"
        _seed_state_db(self.home, [("thread-a", "A", str(self.log), str(self.repo))])
        _seed_queue_db(self.home, [])
        executable = mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true")
        executable.start()
        self.addCleanup(executable.stop)
        self.assertEqual(self.cli("bind", "--thread", "thread-a"), 0)

    def cli(self, command: str, *args: str, home: Path | None = None) -> int:
        return bridge.main([
            "--codex-home", str(home or self.home), "--bridges-dir", str(self.handoff),
            command, "--project", "project", *args,
        ])

    def read_receipt(self, filename: str) -> dict:
        return json.loads((self.rdir / filename).read_text(encoding="utf-8"))

    def dispatch(self, mode: str = "custom", *, allow_queue_while_active: bool = False) -> str:
        self.assertEqual(self.cli("prepare-round", "--round-id", "round-001", "--mode", mode), 0)
        queue_options = ("--allow-queue-while-active",) if allow_queue_while_active else ()
        self.assertEqual(self.cli("dispatch", "--round-id", "round-001", "--no-wait", *queue_options), 0)
        return self.read_receipt("dispatch.json")["run_token"]

    def watch(self, *extra: str, home: Path | None = None) -> int:
        return self.cli(
            "watch", "--resume-inflight", "--round-id", "round-001",
            "--timeout", "0.4", "--start-timeout", "0", "--json", *extra, home=home,
        )

    @staticmethod
    def message(token: str, turn_id: str | None = None) -> dict:
        payload = {"type": "message", "role": "user", "content": bridge.format_run_marker(token)}
        if turn_id is not None:
            payload["internal_chat_message_metadata_passthrough"] = {"turn_id": turn_id}
        return {"type": "response_item", "payload": payload}

    @staticmethod
    def event(kind: str, turn_id: str | None, **fields) -> dict:
        return {"type": "event_msg", "payload": {"type": kind, "turn_id": turn_id, **fields}}

    def append_events(self, *events: dict) -> None:
        with self.log.open("a", encoding="utf-8") as output:
            for event in events:
                output.write(json.dumps(event) + "\n")

    def assert_policy_error(self, result: dict) -> None:
        self.assertEqual(result["status"], "task_error")
        self.assertEqual(result["delivery_status"], "not_applicable")
        self.assertEqual(result["initial_delivery_status"], "not_applicable")
        self.assertEqual(result["error_code"], self.POLICY_ERROR["codex_error_info"])
        self.assertEqual(result["error_message"], self.POLICY_ERROR["message"])
        self.assertIn(result["error_code"], result["note"])
        self.assertIn(result["error_message"], result["note"])
        self.assertIn("provider policy block", result["note"])
        self.assertIn("Verify the workspace state", result["note"])

    def test_active_turn_trigger_in_status_live_dispatch_and_preview(self) -> None:
        self.assertEqual(self.cli("prepare-round", "--round-id", "round-001", "--mode", "custom"), 0)
        timestamp = "2026-01-01T00:01:00Z"
        prefix = self.log.read_bytes()
        for trigger, expected in (("remote_ios", "remote_ios"), ("\ud800", None)):
            with self.subTest(trigger=trigger):
                self.log.write_bytes(prefix)
                self.append_events(
                    self.event("task_started", "interrupted", turn_attribution={"turn_trigger": "queue"}),
                    self.event("task_complete", "interrupted", error=self.POLICY_ERROR),
                    {**self.event("turn_started", "resumed", turn_attribution={"turn_trigger": trigger}),
                     "timestamp": timestamp},
                )
                for argv, code in ((("status", "--json"), 0),
                                   (("dispatch", "--round-id", "round-001", "--json"), 1),
                                   (("dispatch", "--round-id", "round-001", "--dry-run", "--json"), 1)):
                    with self.subTest(command=argv), contextlib.redirect_stdout(io.StringIO()) as captured:
                        self.assertEqual(self.cli(*argv), code)
                        result = json.loads(captured.getvalue())
                        self.assertEqual(result["active_turn_id"], "resumed")
                        self.assertEqual(result["active_turn_count"], 1)
                        self.assertEqual(result["active_turn_started_at"], timestamp)
                        self.assertEqual(result["active_turn_trigger"], expected)
                        if code:
                            self.assertEqual(result["reason"], "active_turn_in_progress")
                self.assertFalse((self.rdir / "dispatch.json").exists())

    def test_rollout_turn_trigger_accepts_only_bounded_printable_strings(self) -> None:
        for value in ("desktop", "queue", "remote_ios", "a" * 64, "手动"):
            with self.subTest(value=value):
                self.assertEqual(bridge._rollout_turn_trigger({"turn_attribution": {"turn_trigger": value}}), value)
        for value in (None, 1, {}, [], "", " ", "a" * 65, "line\nfeed", "\x7f", "\ud800", "\u2028"):
            with self.subTest(value=value):
                self.assertIsNone(bridge._rollout_turn_trigger({"turn_attribution": {"turn_trigger": value}}))
        for payload in ({}, {"turn_attribution": None}, {"turn_attribution": "desktop"}, {"turn_attribution": {}}):
            with self.subTest(payload=payload):
                self.assertIsNone(bridge._rollout_turn_trigger(payload))

    def test_blocking_dispatch_persists_task_error_with_report_and_timing(self) -> None:
        self.assertEqual(self.cli("prepare-round", "--round-id", "round-001", "--mode", "impl"), 0)
        report = self.rdir / "report.md"
        run = subprocess.run

        def enqueue(argv, **kwargs):
            if argv[:2] == ["/usr/bin/true", "queue"]:
                token = self.read_receipt("dispatch.json")["run_token"]
                report.write_text("Partial fixture report", encoding="utf-8")
                self.append_events(
                    self.event("task_started", "ours", started_at=1767225660),
                    self.message(token, "ours"),
                    self.event("task_complete", "ours", error=self.POLICY_ERROR,
                               completed_at=1767226800, duration_ms=1140000),
                )
            return run(argv, **kwargs)

        dispatched_at = "2026-01-01T00:00:00+00:00"
        observed_at = "2026-01-01T01:00:00+00:00"
        stdout = io.StringIO()
        with (mock.patch.object(bridge, "now_iso", side_effect=[dispatched_at, observed_at]),
              mock.patch.object(bridge.subprocess, "run", side_effect=enqueue),
              contextlib.redirect_stdout(stdout)):
            rc = self.cli("dispatch", "--round-id", "round-001", "--timeout", "0", "--json")
        self.assertEqual(rc, 8)
        result = self.read_receipt("result.json")
        self.assertEqual(json.loads(stdout.getvalue()), result)
        self.assert_policy_error(result)
        self.assertTrue(result["report_exists"])
        self.assertTrue(result["report_updated"])
        self.assertEqual(result["report_digest"], bridge.stat_file_digest(report))
        self.assertEqual(result["dispatched_at"], dispatched_at)
        self.assertEqual(result["completed_at"], observed_at)
        self.assertEqual(result["turn_started_at"], "2026-01-01T00:01:00+00:00")
        self.assertEqual(result["turn_completed_at"], "2026-01-01T00:20:00+00:00")
        self.assertEqual(result["elapsed_sec"], 1200.0)
        self.assertGreaterEqual(result["watch_elapsed_sec"], 0)
        self.assertEqual(result["duration_ms"], 1140000)
        state = bridge.load_state(self.handoff, "project")
        self.assertEqual(state["in_flight_rounds"], {})
        self.assertEqual(state["last_round"]["status"], "task_error")
        self.assertEqual(self.read_receipt("dispatch.json")["phase"], "finalized")

    def test_resume_inflight_settles_task_error_and_preserves_receipt(self) -> None:
        token = self.dispatch(mode="review")
        self.append_events(
            self.message("project:foreign:fixture", "other"),
            self.event("task_complete", "other", error="Unrelated problem"),
            self.event("turn_started", "ours", started_at=1767225660),
            self.message(token, "ours"),
            self.event("turn_complete", "ours", error=self.POLICY_ERROR, completed_at=1767226800, duration_ms=1140000),
        )
        self.assertEqual(self.watch("--timeout", "0"), 8)
        original = self.read_receipt("result.json")
        self.assert_policy_error(original)
        self.assertFalse(original["report_exists"])
        self.assertFalse(original["report_updated"])
        self.assertEqual(original["turn_id"], "ours")
        self.assertEqual(original["turn_started_at"], "2026-01-01T00:01:00+00:00")
        self.assertEqual(original["turn_completed_at"], "2026-01-01T00:20:00+00:00")
        self.assertEqual(original["duration_ms"], 1140000)
        self.assertEqual(bridge.load_state(self.handoff, "project")["in_flight_rounds"], {})

        (self.rdir / "report.md").write_text("Late report", encoding="utf-8")
        self.assertEqual(self.watch("--reverify-report"), 8)
        for status, delivery in (("timeout", "not_applicable"), ("task_complete", "verified")):
            with self.subTest(late_status=status):
                saved, _ = bridge.commit_round_result(
                    bridges_dir=self.handoff, project="project", round_id="round-001", rdir=self.rdir,
                    run_token=token, dispatch_seq=original["dispatch_seq"],
                    result={**original, "status": status, "delivery_status": delivery},
                )
                self.assertEqual(saved, original)
        self.assertEqual(self.read_receipt("result.json"), original)

    def test_resume_inflight_restores_current_and_legacy_task_error_checkpoints(self) -> None:
        token = self.dispatch()
        prefix = self.log.read_bytes()
        self.append_events(
            self.message(token),
            self.event("turn_started", "ours", turn_attribution={"turn_trigger": "queue"}, started_at=1767225660),
            self.event("turn_complete", "ours", error=self.POLICY_ERROR, completed_at=1767226800),
        )
        with mock.patch.object(bridge, "commit_round_result", side_effect=OSError("fixture interruption")):
            self.assertEqual(self.watch(), 1)
        dispatch = self.read_receipt("dispatch.json")
        self.assertEqual(dispatch["checkpoint"]["terminal_status"], "task_error")
        self.log.unlink()
        self.log.with_suffix(".jsonl.zst").write_bytes(prefix)
        follower = bridge.RolloutFollower(self.log, 0, self.home, "thread-a")
        try:
            current = follower.open_for_resume(dispatch)
            self.assertEqual(current.terminal_status, "task_error")
        finally:
            follower.close()

        dispatch["checkpoint"]["terminal_status"] = "task_complete"
        bridge._write_json_atomic(self.rdir / "dispatch.json", dispatch)
        self.assertEqual(self.watch(), 8)
        result = self.read_receipt("result.json")
        self.assert_policy_error(result)
        self.assertEqual(result["turn_started_at"], "2026-01-01T00:01:00+00:00")
        self.assertEqual(result["turn_completed_at"], "2026-01-01T00:20:00+00:00")
        self.assertEqual(bridge.load_state(self.handoff, "project")["in_flight_rounds"], {})
        self.assertEqual(self.watch(), 8)

    def test_atomic_terminal_observation_survives_an_interrupted_result_write(self) -> None:
        token = self.dispatch()
        self.append_events(
            self.event("turn_started", "ours", turn_attribution={"turn_trigger": "queue"}),
            self.message(token),
            {"type": "token_usage_record", "payload": {
                "thread_id": "thread-a", "turn_id": "ours", "session_id": "session-a", "response_id": "resp-a",
                "usage": {"input_tokens": 73, "output_tokens": 27},
            }},
            self.event("error", "ours", thread_id="thread-a", will_retry=False,
                       error={"codexErrorInfo": {"rateLimitExceeded": {"httpStatusCode": 429}}, "message": "fixture rate"}),
            self.event("turn_aborted", "ours", reason="interrupted"),
        )
        original_write = bridge._write_json_atomic

        def interrupted(path, data):
            if path.name == "result.json":
                raise OSError("fixture result interruption")
            return original_write(path, data)

        with mock.patch.object(bridge, "_write_json_atomic", side_effect=interrupted):
            self.assertEqual(self.watch(), 1)
        self.assertFalse((self.rdir / "result.json").exists())
        saved = self.read_receipt("dispatch.json")
        checkpoint = saved["checkpoint"]
        proof = checkpoint["terminal_observation_v1"]
        self.assertEqual(checkpoint["offset"], self.log.stat().st_size)
        self.assertEqual(proof["range_sha256"], hashlib.sha256(self.log.read_bytes()[saved["start_offset"]:]).hexdigest())
        self.assertEqual(proof["token_usage"]["totals"]["total_tokens"], 100)
        self.assertEqual(proof["abort_error"]["error_http_status"], 429)

        self.log.unlink()
        for patch in ({"v": True}, {"thread_id": "other-thread"}, {"turn_id": "other-turn"}, {"run_token": "other-token"},
                      {"dispatch_seq": saved["dispatch_seq"] + 1}, {"ino": proof["ino"] + 1}, {"end": proof["end"] - 1},
                      {"opening": proof["end"]}, {"floor": proof["floor"] - 1}, {"range_sha256": "invalid"},
                      {"terminal_sha256": "0" * 64}, {"abort_error": {"error_message": "x" * 33_000}},
                      {"token_usage": {**proof["token_usage"], "by_model": []}}):
            with self.subTest(fields=tuple(patch)):
                invalid = {**saved, "checkpoint": {**checkpoint, "terminal_observation_v1": {**proof, **patch}}}
                follower = bridge.RolloutFollower(self.log, 0, self.home, "thread-a")
                self.addCleanup(follower.close)
                resumed = follower.open_for_resume(invalid)
                self.assertEqual(resumed.terminal_status, "turn_aborted")
                self.assertIsNone(resumed.terminal_observation)

        self.assertEqual(self.watch(), 4)
        result = self.read_receipt("result.json")
        self.assertEqual(result["token_usage"], proof["token_usage"])
        self.assertEqual(result["error_code"], "rateLimitExceeded")
        receipt = (self.rdir / "result.json").read_bytes()
        self.assertEqual(self.watch("--reverify-report"), 4)
        self.assertEqual((self.rdir / "result.json").read_bytes(), receipt)

    def test_resume_from_active_checkpoint_does_not_publish_partial_usage(self) -> None:
        token = self.dispatch()

        def usage(response):
            return {"type": "token_usage_record", "payload": {"thread_id": "thread-a", "turn_id": "ours",
                    "session_id": "session-a", "response_id": response,
                    "usage": {"input_tokens": 10, "output_tokens": 5}}}

        self.append_events(self.event("task_started", "ours"), usage("skipped"), self.message(token, "ours"))
        self.assertEqual(self.watch(), 3)
        saved = self.read_receipt("dispatch.json")
        self.assertEqual(saved["checkpoint"]["offset"], self.log.stat().st_size)
        self.append_events(usage("later"), self.event("task_complete", "ours"))
        self.assertEqual(self.watch(), 0)
        self.assertIsNone(self.read_receipt("result.json")["token_usage"])

    def test_competing_watch_cannot_commit_a_different_terminal_against_saved_checkpoint(self) -> None:
        token = self.dispatch()
        prefix = self.log.read_bytes()
        wait = bridge.RolloutFollower.wait_for_terminal

        def append_turn(terminal):
            self.append_events(
                self.event("turn_started", "ours", turn_attribution={"turn_trigger": "queue"}), self.message(token),
                {"type": "token_usage_record", "payload": {"thread_id": "thread-a", "turn_id": "ours",
                    "session_id": "session-a", "response_id": "resp-a", "usage": {"input_tokens": 4, "output_tokens": 1}}},
                terminal,
            )

        first = self.event("turn_aborted", "ours", reason="Original interruption")
        append_turn(first)

        def interleave(follower, *args, **kwargs):
            with mock.patch.object(bridge.RolloutFollower, "wait_for_terminal", wait):
                with mock.patch.object(bridge, "commit_round_result", side_effect=OSError("fixture interrupted before receipt")):
                    self.assertEqual(self.watch(), 1)
                self.assertEqual(self.read_receipt("dispatch.json")["checkpoint"]["terminal_event"], first)
                self.log.write_bytes(prefix)
                append_turn(self.event("turn_complete", "ours"))
                return wait(follower, *args, **kwargs)

        stderr = io.StringIO()
        with (mock.patch.object(bridge.RolloutFollower, "wait_for_terminal", interleave), contextlib.redirect_stderr(stderr)):
            self.assertEqual(self.watch(), 1)
        self.assertIn("Conflicting terminal evidence", stderr.getvalue())
        self.assertFalse((self.rdir / "result.json").exists())
        self.assertEqual(self.watch(), 4)
        saved = self.read_receipt("result.json")
        self.assertEqual((saved["status"], saved["abort_reason"]), ("turn_aborted", "Original interruption"))
        self.assertEqual(saved["token_usage"]["totals"]["total_tokens"], 5)

    def test_reverify_refuses_changed_dispatch_owner_or_target_and_preserves_receipt(self) -> None:
        token = self.dispatch("review")
        self.append_events(
            self.event("turn_started", "ours"), self.message(token, "ours"),
            {"type": "token_usage_record", "payload": {"thread_id": "thread-a", "turn_id": "ours",
             "session_id": "session-a", "response_id": "resp", "usage": {"input_tokens": 2, "output_tokens": 1}}},
            self.event("turn_complete", "ours"),
        )
        self.assertEqual(self.watch(), 7)
        path = self.rdir / "result.json"
        receipt = path.read_bytes()
        dispatch = self.read_receipt("dispatch.json")
        (self.rdir / "report.md").write_text("Fixture report now ready", encoding="utf-8")
        for different in ({"dispatch_seq": dispatch["dispatch_seq"] + 1}, {"target_turn_id": "elsewhere"},
                          {"thread_id": "other-thread"}):
            with self.subTest(different=different):
                bridge._write_json_atomic(self.rdir / "dispatch.json", {**dispatch, **different})
                self.assertEqual(self.watch("--reverify-report"), 1)
                self.assertEqual(path.read_bytes(), receipt)
        bridge._write_json_atomic(self.rdir / "dispatch.json", dispatch)
        self.assertEqual(self.watch("--reverify-report"), 0)
        self.assertEqual(self.read_receipt("result.json")["token_usage"]["totals"]["total_tokens"], 3)

    def test_zstd_watch_never_decodes_a_valid_snapshot(self):
        self.dispatch()
        self.log.with_suffix(".jsonl.zst").write_bytes(_zstd_frame(self.log.read_bytes()))
        self.log.unlink()
        for mode in ((), ("--attach-active",), ("--resume-inflight", "--round-id", "round-001")):
            out = io.StringIO()
            with (mock.patch.object(bridge, "_zstd_command", side_effect=AssertionError("live decoder")),
                  contextlib.redirect_stdout(out)):
                self.assertEqual(self.cli("watch", *mode, "--timeout", "0", "--json"), 1)
            error = json.loads(out.getvalue())
            self.assertEqual(error["reason"], "rollout_compressed_only")
            self.assertIn("7 days", error["hint"])

    def test_zstd_watch_decoder_limits_identity_and_real_backend_when_available(self):
        original = self.log.read_bytes()
        source = self.log.with_suffix(".jsonl.zst")
        source.write_bytes(_zstd_frame(original))
        self.log.unlink()

        def read():
            return bridge._open_compressed_rollout(self.home, self.log, "thread-a", time.monotonic() + 3)

        commands = [_RAW_DECODER]
        try:
            real = bridge._zstd_command()
        except bridge._RolloutFormatError:
            pass
        else:
            commands.append(real)
            if real[0] != sys.executable:
                self.assertEqual(real[1:], ["-dc"])
        for cmd in commands:
            with mock.patch.object(bridge, "_zstd_command", return_value=cmd):
                with read() as (fd, size):
                    self.assertEqual(os.fstat(fd).st_nlink, 0)
                    self.assertEqual(os.pread(fd, size, 0), original)
                source.write_bytes(_zstd_frame(original)[:-1])
                with self.assertRaises(bridge._RolloutFormatError), read():
                    self.fail("truncated stream admitted")
                source.write_bytes(_zstd_frame(original))
                with self.assertRaises(bridge._RolloutFormatError), read():
                    source.rename(source.with_suffix(".previous"))
                    source.write_bytes(_zstd_frame(original))
                with self.assertRaises(bridge._RolloutFormatError), read():
                    self.log.write_bytes(original)
                self.log.unlink()

        launch = subprocess.Popen
        children = []

        def start(argv, **kwargs):
            self.assertEqual(bridge._file_identity(os.fstat(kwargs["stdin"])), bridge._file_identity(source.stat()))
            children.append(launch(argv, **kwargs))
            return children[-1]

        for body in ("import time; time.sleep(30)", "import os,time; os.close(1); time.sleep(30)",
                     "import os,time; os.write(1,b'x'*4096); time.sleep(30)", "raise SystemExit(2)"):
            with (mock.patch.object(bridge, "_zstd_command", return_value=[sys.executable, "-I", "-c", body]),
                  mock.patch.object(bridge.subprocess, "Popen", side_effect=start),
                  mock.patch.object(bridge, "_RECONCILE_SECONDS", 0.25),
                  mock.patch.object(bridge, "_RECONCILE_ROLLOUT_BYTES", 1024),
                  self.assertRaises(bridge._RolloutFormatError), read()):
                self.fail("unsafe decoder admitted")
            self.assertIsNotNone(children[-1].returncode)

    def test_watch_format_errors_preserve_inflight_receipts_and_bulk_status_skips_history(self) -> None:
        token = self.dispatch()
        self.log.rename(self.log.with_suffix(".jsonl.zst"))
        _seed_queue_db(self.home, [("fixture-queue-id", "thread-a", json.dumps(self.message(token)), 1)])
        receipt = self.rdir / "dispatch.json"
        original = receipt.read_bytes()
        for mode in ((), ("--attach-active",), ("--resume-inflight", "--round-id", "round-001")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.cli("watch", *mode, "--timeout", "0", "--json"), 1)
            error = json.loads(out.getvalue())
            self.assertEqual((error["status"], error["reason"]), ("error", "rollout_compressed_only"))
            self.assertEqual(receipt.read_bytes(), original)

        out = io.StringIO()
        with (contextlib.redirect_stdout(out),
              mock.patch.object(bridge, "_bounded_thread_history") as catalog,
              mock.patch.object(bridge, "_open_plaintext_rollout") as rollout,
              mock.patch.object(bridge, "_compressed_rollout_sample") as sample,
              mock.patch.object(bridge, "writer_lock_state", return_value="active") as writer):
            self.assertEqual(bridge.main(["--bridges-dir", str(self.handoff), "status", "--all", "--json"]), 0)
        project, = json.loads(out.getvalue())["projects"]
        self.assertIsNone(project["rollout_observation"])
        self.assertTrue(project["desktop_lock_active"])
        writer.assert_called_once()
        for probe in (catalog, rollout, sample):
            probe.assert_not_called()

    def test_resume_checks_twin_records_before_settling_an_anonymous_abort(self) -> None:
        header = {"type": "session_meta", "payload": {"id": "thread-a", "history_mode": "legacy"}}
        self.log.write_text(json.dumps(header) + "\n")
        token = self.dispatch()
        twin = self.log.with_suffix(".jsonl.zst")
        twin.write_bytes(b"opaque compressed fixture")
        self.append_events(self.event("task_started", "ours"), self.message(token, "ours"))
        with self.log.open("ab") as stream:
            stream.write(b"malformed fixture record\n")
        self.append_events(self.event("turn_aborted", None))
        stamp = twin.stat().st_mtime_ns + 10_000
        os.utime(self.log, ns=(stamp, stamp))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.watch(), 1)
        self.assertEqual(json.loads(out.getvalue())["reason"], "rollout_mixed_history")
        self.assertFalse((self.rdir / "result.json").exists())
        current = bridge.load_state(self.handoff, "project")
        self.assertEqual(current["in_flight_rounds"]["round-001"]["run_token"], token)

    def test_paginated_catalog_classifies_only_the_exact_indexed_thread(self) -> None:
        with contextlib.closing(sqlite3.connect(self.home / "state_5.sqlite")) as snapshot, snapshot:
            snapshot.execute("ALTER TABLE threads ADD COLUMN history_mode TEXT DEFAULT 'legacy'")
            snapshot.execute("CREATE UNIQUE INDEX thread_id ON threads(id)")
            snapshot.execute("UPDATE threads SET history_mode='paginated' WHERE id='thread-a'")
        (self.home / bridge.THREAD_HISTORY_DB).write_bytes(b"SQLite format 3\x00")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cli("status", "--json"), 0)
        self.assertEqual(json.loads(out.getvalue())["rollout_observation"]["state"], "paginated_with_plaintext")
        self.log.unlink()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cli("status", "--json"), 0)
        self.assertEqual(json.loads(out.getvalue())["rollout_observation"]["state"], "paginated_only")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.cli("watch", "--json"), 1)
        self.assertEqual(json.loads(out.getvalue())["reason"], "rollout_paginated_only")
        with contextlib.closing(sqlite3.connect(self.home / "state_5.sqlite")) as snapshot, snapshot:
            snapshot.execute("DROP INDEX thread_id")
        self.assertIsNone(bridge._bounded_thread_history(self.home, "thread-a"))

    def test_watch_resumes_paginated_plaintext_with_native_user_message(self) -> None:
        self.log.write_text('{"type":"session_meta","payload":{"id":"thread-a","history_mode":"paginated"}}\n')
        token = self.dispatch()
        self.append_events(self.event("task_started", "ours"), self.message(token),
                           self.completed_user("ours", bridge.format_run_marker(token)),
                           self.event("task_complete", "ours"))
        self.assertEqual(self.watch(), 0)
        self.assertEqual(self.read_receipt("result.json")["turn_id"], "ours")

    def test_watch_rechecks_paginated_twin_freshness_before_using_a_terminal(self) -> None:
        header = b'{"type":"session_meta","payload":{"id":"thread-a","history_mode":"paginated"}}\n'
        token = "project:round:fixture"
        twin = self.log.with_suffix(".jsonl.zst")
        process = bridge.process_rollout_object

        def make_twin_newer():
            stamp = self.log.stat().st_mtime_ns + 1_000_000
            os.utime(twin, ns=(stamp, stamp))

        def change_after_read(event, state):
            if event["payload"].get("type") == "task_complete":
                make_twin_newer()
            return process(event, state)

        for timing in ("before_read", "during_terminal"):
            with self.subTest(timing=timing):
                twin.write_bytes(b"compressed fixture")
                self.log.write_bytes(header)
                stamp = twin.stat().st_mtime_ns + 1_000_000
                os.utime(self.log, ns=(stamp, stamp))
                follower = bridge.RolloutFollower(self.log, len(header), self.home, "thread-a")
                try:
                    follower.open()
                    self.append_events(self.completed_user("ours", bridge.format_run_marker(token)),
                                       self.event("task_complete", "ours"))
                    if timing == "before_read":
                        make_twin_newer()
                    state = bridge.TurnWatchState(run_token=token)
                    reducer = change_after_read if timing == "during_terminal" else process
                    with mock.patch.object(bridge, "process_rollout_object", side_effect=reducer):
                        with self.assertRaises(bridge._RolloutFormatError) as refused:
                            follower.wait_for_terminal(state, timeout_sec=0, start_timeout_sec=0)
                    self.assertEqual(refused.exception.state, "mixed_history")
                finally:
                    follower.close()

    def test_copied_cursor_requires_keyed_marker_for_a_known_turn(self) -> None:
        token = "project:round:fixture"
        marker = bridge.format_run_marker(token)
        self.log.write_bytes(b'{"type":"session_meta","payload":{"id":"thread-a","history_mode":"paginated"}}\n')
        self.append_events(self.event("task_started", "ours"), self.completed_user("ours", marker))
        prefix = self.log.read_bytes()
        copy = self.log.with_suffix(".jsonl.1")
        unkeyed = self.message(token)
        foreign = self.completed_user("other", marker)
        ours = self.completed_user("ours", marker)
        for inputs, expected in (((foreign,), "timeout"), ((unkeyed, foreign), "timeout"),
                                 ((foreign, unkeyed), "timeout"), ((unkeyed, ours), "turn_aborted")):
            with self.subTest(inputs=inputs):
                follower = bridge.RolloutFollower(self.log, len(prefix), self.home, "thread-a")
                try:
                    follower.open()
                    tail = b"".join(json.dumps(event).encode() + b"\n" for event in (*inputs, self.event("turn_aborted", None)))
                    copy.write_bytes(prefix + tail)
                    state = bridge.TurnWatchState(run_token=token, target_turn_id="ours", active_turns={"ours"})
                    self.assertEqual(follower.wait_for_terminal(state, timeout_sec=0, start_timeout_sec=0), expected)
                finally:
                    follower.close()
                    copy.unlink(missing_ok=True)

    def test_copytruncate_checks_copied_evidence_online_and_on_resume(self) -> None:
        header = b'{"type":"session_meta","payload":{"id":"thread-a","history_mode":"paginated"}}\n'
        token = "project:round:fixture"
        marker = bridge.format_run_marker(token)
        unkeyed = self.message(token)
        foreign = self.completed_user("other", marker)
        ours = self.completed_user("ours", marker)
        complete = self.event("task_complete", "ours")
        early_abort = self.event("turn_aborted", None, reason="before proof")
        matched_abort = self.event("turn_aborted", None, reason="after proof")
        copy = self.log.with_suffix(".jsonl.1")
        cases = (
            ((foreign, unkeyed, early_abort), "task_complete"),
            ((unkeyed, foreign, early_abort), "task_complete"),
            ((foreign, unkeyed, early_abort, complete), "task_complete"),
            ((unkeyed, foreign, early_abort, complete), "task_complete"),
            ((complete,), "task_complete"),
            ((unkeyed, ours, matched_abort, complete), "task_complete"),
            ((unkeyed, ours, matched_abort), "turn_aborted"),
            ((early_abort, unkeyed, ours, matched_abort), "turn_aborted"),
        )
        for resume in (False, True):
            for inputs, expected in cases:
                with self.subTest(resume=resume, inputs=inputs):
                    self.log.write_bytes(header)
                    start = bridge.compute_file_fingerprint(self.log, len(header))
                    follower = bridge.RolloutFollower(self.log, len(header), self.home, "thread-a")
                    try:
                        follower.open()
                        self.append_events(self.event("task_started", "ours"), ours)
                        state = bridge.TurnWatchState(run_token=token)
                        for event in follower.iter_new_objects(state):
                            bridge.process_rollout_object(event, state)
                        self.assertEqual(state.target_turn_id, "ours")
                        offset, fingerprint = follower.current_checkpoint_cursor()
                        checkpoint = state.snapshot_for_checkpoint(self.log, offset, fingerprint)

                        tail = b"".join(json.dumps(event).encode() + b"\n" for event in inputs)
                        copy.write_bytes(self.log.read_bytes() + tail)
                        self.log.write_bytes(header)
                        self.append_events(complete)
                        if resume:
                            follower.close()
                            follower = bridge.RolloutFollower(self.log, len(header), self.home, "thread-a")
                            state = follower.open_for_resume({
                                "run_token": token, "checkpoint": checkpoint, "start_offset": len(header),
                                "start_fingerprint": start,
                            })
                        self.assertEqual(follower.wait_for_terminal(state, timeout_sec=0, start_timeout_sec=0), expected)
                        self.assertEqual(state.target_turn_id, "ours")
                        if expected == "turn_aborted":
                            self.assertEqual(state.terminal_event["payload"]["reason"], "after proof")
                    finally:
                        follower.close()
                        copy.unlink(missing_ok=True)

    def test_copied_cursor_waits_for_proof_before_resolving_a_pending_abort(self) -> None:
        header = b'{"type":"session_meta","payload":{"id":"thread-a","history_mode":"paginated"}}\n'
        self.log.write_bytes(header)
        follower = bridge.RolloutFollower(self.log, len(header), self.home, "thread-a")
        self.addCleanup(follower.close)
        follower.open()
        copy = self.log.with_suffix(".jsonl.1")
        terminals = (self.event("task_complete", "other"), self.event("task_complete", "ours"))
        copy.write_bytes(header + b"".join(json.dumps(event).encode() + b"\n" for event in terminals))
        state = bridge.TurnWatchState(
            run_token="project:round:fixture", target_turn_id="ours", active_turns={"ours", "other"},
            pending_null_aborts=[(self.event("turn_aborted", None), {"ours", "other"})],
        )
        self.assertEqual(follower.wait_for_terminal(state, timeout_sec=0, start_timeout_sec=0), "task_complete")
        self.assertEqual(state.terminal_event, terminals[1])

    @staticmethod
    def completed_user(turn: str, text: str) -> dict:
        item = {"type": "UserMessage", "content": [{"type": "text", "text": text}]}
        return {"type": "event_msg", "payload": {"type": "item_completed", "turn_id": turn, "item": item}}

    def test_native_user_message_alone_and_paired_binds_the_authoritative_turn(self) -> None:
        token = "project:round:fixture"
        completed = self.completed_user("ours", bridge.format_run_marker(token) + "\nFixture")
        projection = self.message(token)
        for records in ((completed,), (projection, completed), (completed, projection)):
            with self.subTest(records=records):
                state = bridge.TurnWatchState(run_token=token)
                for record in (self.event("task_started", "queued", turn_attribution={"turn_trigger": "queue"}), *records):
                    self.assertFalse(bridge.process_rollout_object(record, state))
                self.assertEqual(state.target_turn_id, "ours")
                self.assertFalse(state.ambiguous_user_message)
                self.assertFalse(state.unassigned_headers)
                self.assertFalse(bridge.process_rollout_object(self.event("task_complete", "queued"), state))
                self.assertTrue(bridge.process_rollout_object(self.event("task_complete", "ours"), state))

    def test_native_user_message_rejects_foreign_ordinary_and_nonuser_evidence(self) -> None:
        token = "project:round:fixture"
        marker = bridge.format_run_marker(token)
        foreign = bridge.format_run_marker("project:round:other")
        for text in (foreign, f"Ordinary prompt\n{marker}"):
            with self.subTest(text=text):
                state = bridge.TurnWatchState(run_token=token)
                for record in (
                    self.message(token),
                    self.event("task_started", "other", turn_attribution={"turn_trigger": "queue"}),
                    self.completed_user("other", text),
                    self.event("task_complete", "other"),
                ):
                    self.assertFalse(bridge.process_rollout_object(record, state))
                self.assertIsNone(state.target_turn_id)
                self.assertFalse(bridge.process_rollout_object(self.completed_user("ours", marker), state))
                self.assertTrue(bridge.process_rollout_object(self.event("task_complete", "ours"), state))
        for record in (self.completed_user("", marker), self.completed_user("ours", marker)):
            if record["payload"]["turn_id"]:
                record["payload"]["item"]["type"] = "AgentMessage"
            state = bridge.TurnWatchState(run_token=token)
            self.assertFalse(bridge.process_rollout_object(record, state))
            self.assertFalse(state.saw_target_marker)

    def test_native_user_message_proves_queue_acceptance_and_copied_cursor(self) -> None:
        self.log.write_text('{"type":"session_meta","payload":{"id":"thread-a","history_mode":"paginated"}}\n')
        run = subprocess.run

        def fail_after_native_marker(argv, **options):
            if argv[:2] != ["/usr/bin/true", "queue"]:
                return run(argv, **options)
            receipt = self.read_receipt("dispatch.json")
            token = receipt["run_token"]
            self.append_events(self.completed_user("ours", bridge.format_run_marker(token)))
            with self.log.open("rb") as stream:
                self.assertIsNotNone(bridge._fd_recovery_evidence(stream.fileno(), receipt["start_offset"], token, "ours"))
                self.assertIsNone(bridge._fd_recovery_evidence(stream.fileno(), receipt["start_offset"], token, "other"))
            return subprocess.CompletedProcess(argv, 1, "", "Error: queue rejected before enqueue")

        with mock.patch.object(bridge.subprocess, "run", side_effect=fail_after_native_marker):
            self.assertEqual(self.cli("dispatch", "--task-text", "Fixture", "--no-wait", "--rework"), 0)
        self.assertEqual(self.read_receipt("dispatch.json")["phase"], "queued_after_nonzero_exit")
        self.assertEqual(bridge.load_state(self.handoff, "project")["batch_loops"], {"default": 1})

    def test_queue_failure_after_compression_keeps_unresolved_ownership(self) -> None:
        run = subprocess.run

        def compress_after_queue(argv, **options):
            if argv[:2] != ["/usr/bin/true", "queue"]:
                return run(argv, **options)
            self.log.rename(self.log.with_suffix(".jsonl.zst"))
            return subprocess.CompletedProcess(argv, 1, "", "Error: queue rejected before enqueue")

        with mock.patch.object(bridge.subprocess, "run", side_effect=compress_after_queue):
            self.assertEqual(self.cli("dispatch", "--round-id", "round-001", "--raw-message", "fixture",
                                      "--rework", "--batch-id", "batch", "--no-wait"), 6)
        self.assertEqual(self.read_receipt("dispatch.json")["phase"], "unknown")
        state = bridge.load_state(self.handoff, "project")
        self.assertEqual(state["batch_loops"]["batch"], 1)
        self.assertIn("round-001", state["in_flight_rounds"])
        self.assertFalse((self.rdir / "result.json").exists())

    def test_queue_failure_can_prove_acceptance_on_the_open_fd_after_compression(self) -> None:
        run = subprocess.run

        def compress_after_acceptance(argv, **options):
            if argv[:2] != ["/usr/bin/true", "queue"]:
                return run(argv, **options)
            token = self.read_receipt("dispatch.json")["run_token"]
            self.append_events(self.message(token, "ours"), self.event("task_complete", "ours"))
            self.log.unlink()
            self.log.with_suffix(".jsonl.zst").write_bytes(b"opaque compressed fixture")
            return subprocess.CompletedProcess(argv, 9, "", "fixture lost acknowledgement")

        with mock.patch.object(bridge.subprocess, "run", side_effect=compress_after_acceptance):
            self.assertEqual(self.cli("dispatch", "--round-id", "round-001", "--raw-message", "fixture", "--rework"), 0)
        self.assertEqual(self.read_receipt("result.json")["turn_id"], "ours")
        self.assertEqual(self.read_receipt("dispatch.json")["phase"], "finalized")
        self.assertEqual(bridge.load_state(self.handoff, "project")["batch_loops"], {"default": 1})

    def test_queue_failure_with_malformed_materialized_history_cannot_prove_rejection(self) -> None:
        header = {"type": "session_meta", "payload": {"id": "thread-a", "history_mode": "legacy"}}
        self.log.write_text(json.dumps(header) + "\n")
        run = subprocess.run

        def fail_with_bad_twin(argv, **options):
            if argv[:2] != ["/usr/bin/true", "queue"]:
                return run(argv, **options)
            twin = self.log.with_suffix(".jsonl.zst")
            twin.write_bytes(b"opaque compressed fixture")
            with self.log.open("ab") as stream:
                stream.write(b"malformed fixture record\n")
            stamp = twin.stat().st_mtime_ns + 10_000
            os.utime(self.log, ns=(stamp, stamp))
            return subprocess.CompletedProcess(argv, 1, "", "Error: queue rejected before enqueue")

        with mock.patch.object(bridge.subprocess, "run", side_effect=fail_with_bad_twin):
            self.assertEqual(self.cli("dispatch", "--task-text", "Fixture", "--no-wait", "--rework"), 6)
        self.assertEqual(self.read_receipt("dispatch.json")["phase"], "unknown")
        state = bridge.load_state(self.handoff, "project")
        self.assertEqual(state["batch_loops"], {"default": 1})
        self.assertIn("round-001", state["in_flight_rounds"])

    def test_standalone_watch_from_offset_reports_task_error(self) -> None:
        self.append_events(self.event("task_started", "ours", started_at=1767225660))
        offset = self.log.stat().st_size
        self.append_events(self.event(
            "turn_complete", "ours", error=self.POLICY_ERROR, started_at=1767225660,
            completed_at=1767226800, duration_ms=1140000,
        ))
        args = ("--from-offset", str(offset), "--timeout", "0")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(self.cli("watch", *args, "--json"), 8)
        result = json.loads(stdout.getvalue())
        self.assert_policy_error(result)
        self.assertIsNone(result["dispatched_at"])
        self.assertEqual(result["turn_started_at"], "2026-01-01T00:01:00+00:00")
        self.assertEqual(result["turn_completed_at"], "2026-01-01T00:20:00+00:00")
        self.assertEqual(result["elapsed_sec"], 1140.0)
        self.assertGreaterEqual(result["watch_elapsed_sec"], 0)
        self.assertEqual(result["duration_ms"], 1140000)

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(self.cli("watch", *args), 8)
        self.assertRegex(stdout.getvalue(), r"- error_code:\s+cyber_policy")
        self.assertIn("- error_message:", stdout.getvalue())
        self.assertIn(result["error_message"], stdout.getvalue())

    def test_anonymous_bridge_messages_cannot_both_own_one_completion(self) -> None:
        tokens = ["project:r1:a", "project:r2:b"]
        events = [
            *(self.message(token) for token in tokens),
            self.event("task_started", "one", turn_attribution={"turn_trigger": "queue"}),
            self.event("task_complete", "one"),
        ]
        owners = []
        for token in tokens:
            state = bridge.TurnWatchState(run_token=token)
            if any(bridge.process_rollout_object(event, state) for event in events):
                owners.append(token)
        self.assertLessEqual(len(owners), 1, f"one completion was attributed to {owners}")

    def test_resumed_watch_reports_round_elapsed_and_distinct_timestamps(self) -> None:
        dispatched_at = "2026-01-01T00:00:00+00:00"
        started_at = "2026-01-01T08:01:00.123456+08:00"
        finished_at = "2026-01-01T00:30:00.670Z"
        observed_at = "2026-01-01T01:09:00+00:00"
        with mock.patch.object(bridge, "now_iso", return_value=dispatched_at):
            token = self.dispatch()
        report = self.rdir / "report.md"
        report.write_text("Completed work", encoding="utf-8")
        self.append_events(
            {**self.event("task_started", "ours", started_at=0), "timestamp": started_at},
            self.message(token, "ours"),
            {**self.event("task_complete", "ours", completed_at=0, duration_ms=1739123),
             "timestamp": finished_at},
        )
        ticks = itertools.count(100.0, 0.01)
        with (mock.patch.object(bridge, "now_iso", return_value=observed_at),
              mock.patch.object(bridge.time, "monotonic", side_effect=lambda: next(ticks))):
            self.assertEqual(self.watch("--timeout", "0"), 0)

        result = self.read_receipt("result.json")
        self.assertEqual(result["dispatched_at"], dispatched_at)
        self.assertEqual(result["turn_started_at"], started_at)
        self.assertEqual(result["turn_completed_at"], finished_at)
        self.assertEqual(result["completed_at"], observed_at)
        self.assertGreater(result["watch_elapsed_sec"], 0)
        self.assertLess(result["watch_elapsed_sec"], 1)
        self.assertEqual(result["elapsed_sec"], 1800.67)
        self.assertEqual(result["duration_ms"], 1739123)
        self.assertEqual(result["report_digest"], bridge.stat_file_digest(report))

    def test_watch_checkpoints_timing_across_resumes_and_delayed_correlation(self) -> None:
        started_at = "2026-01-01T00:01:00+00:00"
        with mock.patch.object(bridge, "now_iso", return_value="2026-01-01T00:00:00+00:00"):
            token = self.dispatch()
        self.append_events(
            {**self.event("task_started", "other", client_turn_id="unrelated-client"),
             "timestamp": "2026-01-01T00:00:45Z"},
            self.event("turn_started", "ours", started_at=1767225660, client_turn_id="resumed-client"),
            self.message(token, "ours"),
        )
        with mock.patch.object(bridge, "now_iso", return_value="2026-01-01T00:04:00+00:00"):
            self.assertEqual(self.watch("--timeout", "0"), 3)
            self.assertEqual(self.watch("--timeout", "0"), 3)
        checkpoint = self.read_receipt("dispatch.json")["checkpoint"]
        self.assertEqual(checkpoint["turn_start_times"]["ours"], started_at)
        self.assertEqual(checkpoint["turn_client_ids"]["ours"], "resumed-client")
        timed_out = self.read_receipt("result.json")
        self.assertEqual(timed_out["turn_started_at"], started_at)
        self.assertIsNone(timed_out["turn_completed_at"])
        self.assertEqual(timed_out["elapsed_sec"], 240.0)

        self.append_events(self.event("task_complete", "ours", completed_at=1767226800))
        self.assertEqual(self.watch("--timeout", "0"), 0)
        result = self.read_receipt("result.json")
        self.assertEqual(result["turn_started_at"], started_at)
        self.assertEqual(result["client_turn_id"], "resumed-client")
        self.assertEqual(result["turn_completed_at"], "2026-01-01T00:20:00+00:00")
        self.assertEqual(result["elapsed_sec"], 1200.0)

    def test_watch_checkpoints_start_seen_after_the_matching_marker(self) -> None:
        token = self.dispatch()
        self.append_events(self.message(token, "ours"))
        self.assertEqual(self.watch("--timeout", "0"), 3)
        self.append_events({**self.event("task_started", "ours"), "timestamp": "2026-01-01T00:01:00Z"})
        self.assertEqual(self.watch("--timeout", "0"), 3)
        checkpoint = self.read_receipt("dispatch.json")["checkpoint"]
        self.assertEqual(checkpoint["offset"], self.log.stat().st_size)
        self.assertEqual(checkpoint["turn_start_times"]["ours"], "2026-01-01T00:01:00Z")

    def test_checkpoint_resume_preserves_unkeyed_abort_client_turn_id(self) -> None:
        header = self.log.read_bytes()

        def reset_round(implicit_marker: bool = False) -> str:
            self.log.write_bytes(header)
            shutil.rmtree(self.handoff / "projects" / "project" / "rounds", ignore_errors=True)
            state_path = self.handoff / "projects" / "project" / "state.json"
            state = json.loads(state_path.read_bytes())
            state.update(round_seq=0, dispatch_seq=0, in_flight_rounds={}, last_round=None)
            bridge._write_json_atomic(state_path, state)
            token = self.dispatch()
            opening = self.event(
                "turn_started", "queued", clientTurnId="own", started_at=1767225600,
                turn_attribution={"turn_trigger": "queue"},
            )
            if implicit_marker:
                self.append_events(self.message(token), opening)
            else:
                self.append_events(opening, self.message(token, "queued"))
            return token

        # 1. Active checkpoint resume (default and --no-loop-guard) matches continuous attribution.
        for extra_flags in ((), ("--no-loop-guard",)):
            for peer_stage, terminal_id, expected in (
                (None, None, "own"),
                (None, "conflicting-terminal", None),
                ("after", None, None),
                ("after", "terminal", "terminal"),
                ("before", None, None),
                ("before", "terminal", "terminal"),
            ):
                with self.subTest(phase="active", flags=extra_flags, peer=peer_stage, end=terminal_id):
                    if peer_stage == "before":
                        self.log.write_bytes(header)
                        shutil.rmtree(self.handoff / "projects" / "project" / "rounds", ignore_errors=True)
                        state_path = self.handoff / "projects" / "project" / "state.json"
                        state = json.loads(state_path.read_bytes())
                        state.update(round_seq=0, dispatch_seq=0, in_flight_rounds={}, last_round=None)
                        bridge._write_json_atomic(state_path, state)
                        token = self.dispatch()
                        self.append_events(
                            self.event("turn_started", None, clientTurnId="peer"),
                            self.event("turn_started", "queued", clientTurnId="own", started_at=1767225600,
                                       turn_attribution={"turn_trigger": "queue"}),
                            self.message(token, "queued"),
                        )
                    else:
                        reset_round(implicit_marker=False)
                    self.assertEqual(self.watch("--timeout", "0", *extra_flags), 3)
                    cp = self.read_receipt("dispatch.json")["checkpoint"]
                    self.assertEqual(cp["turn_client_ids"]["queued"], "own")
                    self.assertTrue(cp["telemetry_history_v1"]["prefix_complete"])
                    if peer_stage == "after":
                        self.append_events(self.event("turn_started", None, clientTurnId="peer"))
                    self.append_events(self.event("turn_aborted", None, clientTurnId=terminal_id))
                    self.assertEqual(self.watch(*extra_flags), 4)
                    result = self.read_receipt("result.json")
                    self.assertEqual((result["status"], result["turn_id"], result["client_turn_id"]),
                                     ("turn_aborted", "queued", expected))

        # 2. Interrupted terminal checkpoint resume preserves both explicit null and terminal IDs.
        for peer, terminal_id, expected in (
            (False, None, "own"),
            (True, None, None),
            (True, "terminal", "terminal"),
        ):
            with self.subTest(phase="interrupted-terminal", peer=peer, end=terminal_id):
                reset_round(implicit_marker=True)
                if peer:
                    self.append_events(self.event("turn_started", None, clientTurnId="peer"))
                self.append_events(self.event("turn_aborted", None, clientTurnId=terminal_id))
                with mock.patch.object(bridge, "commit_round_result", side_effect=OSError("fixture interrupted")) as fault:
                    self.assertEqual(self.watch(), 1)
                    before_id = fault.call_args.kwargs["result"].get("client_turn_id")
                self.assertEqual(before_id, expected)
                cp = self.read_receipt("dispatch.json")["checkpoint"]
                self.assertIn("terminal_client_turn_id", cp)
                self.assertEqual(cp["terminal_client_turn_id"], expected)
                self.assertEqual(self.watch(), 4)
                result = self.read_receipt("result.json")
                self.assertEqual((result["status"], result["turn_id"], result["client_turn_id"]),
                                 ("turn_aborted", "queued", expected))

        # 3. Legacy terminal checkpoint without terminal_client_turn_id preserves compatibility fallback.
        with self.subTest(phase="legacy-terminal-checkpoint"):
            reset_round(implicit_marker=True)
            self.append_events(self.event("turn_aborted", None))
            with mock.patch.object(bridge, "commit_round_result", side_effect=OSError("fixture interrupted")):
                self.assertEqual(self.watch(), 1)
            dispatch = self.read_receipt("dispatch.json")
            dispatch["checkpoint"].pop("terminal_client_turn_id", None)
            bridge._write_json_atomic(self.rdir / "dispatch.json", dispatch)
            state_path = self.handoff / "projects" / "project" / "state.json"
            state = json.loads(state_path.read_bytes())
            state["in_flight_rounds"][self.rdir.name] = dispatch
            bridge._write_json_atomic(state_path, state)
            self.assertEqual(self.watch(), 4)
            self.assertEqual(self.read_receipt("result.json")["client_turn_id"], "own")

        # 4. Pending unkeyed abort deserialized across active checkpoint resolves by value equality.
        with self.subTest(phase="pending-abort-across-checkpoint"):
            self.log.write_bytes(header)
            shutil.rmtree(self.handoff / "projects" / "project" / "rounds", ignore_errors=True)
            state_path = self.handoff / "projects" / "project" / "state.json"
            state = json.loads(state_path.read_bytes())
            state.update(round_seq=0, dispatch_seq=0, in_flight_rounds={}, last_round=None)
            bridge._write_json_atomic(state_path, state)
            token = self.dispatch()
            self.append_events(
                self.event("turn_started", "other", clientTurnId="other-id"),
                self.event("turn_started", "queued", clientTurnId="own", started_at=1767225600),
                self.event("turn_aborted", None),
                self.message(token, "queued"),
            )
            self.assertEqual(self.watch("--timeout", "0"), 3)
            cp = self.read_receipt("dispatch.json")["checkpoint"]
            self.assertTrue(cp["pending_null_aborts"])
            self.assertTrue(cp["telemetry_history_v1"]["pending"])
            self.append_events(self.event("task_complete", "other"))
            self.assertEqual(self.watch(), 4)
            result = self.read_receipt("result.json")
            self.assertEqual((result["status"], result["turn_id"], result["client_turn_id"]),
                             ("turn_aborted", "queued", "own"))

    def test_active_alias_prevents_wrong_anonymous_abort_and_settled_aliases_clear(self) -> None:
        self.append_events(self.event("turn_started", "settled"), self.event("turn_complete", "settled"))
        with mock.patch.object(bridge, "now_iso", return_value="2026-01-01T00:00:00+00:00"):
            token = self.dispatch()
        self.assertEqual(self.read_receipt("dispatch.json")["pre_active_turns"], [])
        self.append_events(
            {**self.event("task_started", "ours"), "timestamp": "2026-01-01T00:01:00Z"},
            self.message(token, "ours"),
            self.event("turn_started", "other"),
            {**self.event("turn_aborted", None), "timestamp": "2026-01-01T00:15:00Z"},
            {**self.event("turn_complete", "ours"), "timestamp": "2026-01-01T00:20:00Z"},
        )
        self.assertEqual(self.watch("--timeout", "0"), 0)
        result = self.read_receipt("result.json")
        self.assertEqual(result["turn_id"], "ours")
        self.assertEqual(result["turn_completed_at"], "2026-01-01T00:20:00Z")
        self.assertEqual(result["elapsed_sec"], 1200.0)

    def use_legacy_checkpoint(self) -> None:
        dispatch = self.read_receipt("dispatch.json")
        checkpoint = dispatch["checkpoint"]
        checkpoint.pop("turn_start_times", None)
        checkpoint.pop("requires_explicit_abort", None)
        checkpoint["active_turns"] = ["ours"]
        dispatch["pre_active_turns"] = []
        bridge._write_json_atomic(self.rdir / "dispatch.json", dispatch)
        state_path = self.rdir.parents[1] / "state.json"
        state = json.loads(state_path.read_bytes())
        state["in_flight_rounds"][self.rdir.name] = dispatch
        bridge._write_json_atomic(state_path, state)

    def test_legacy_checkpoint_replays_turn_history_before_attributing_an_abort(self) -> None:
        self.append_events(self.event("turn_started", "foreign"))
        token = self.dispatch(allow_queue_while_active=True)
        self.append_events(self.event("task_started", "ours", started_at=1767225600), self.message(token, "ours"))
        self.assertEqual(self.watch("--timeout", "0"), 3)
        self.use_legacy_checkpoint()

        self.append_events(self.event("turn_aborted", None), self.event("turn_complete", "ours"))
        self.assertEqual(self.watch("--timeout", "0"), 0)
        result = self.read_receipt("result.json")
        self.assertEqual(result["turn_id"], "ours")
        self.assertEqual(result["turn_started_at"], "2026-01-01T00:00:00+00:00")

    def test_legacy_resume_with_missing_history_requires_a_keyed_terminal(self) -> None:
        self.check_legacy_resume_without_checkpoint_history(keep_dispatch_prefix=False)

    def test_legacy_resume_with_only_dispatch_prefix_requires_a_keyed_terminal(self) -> None:
        self.check_legacy_resume_without_checkpoint_history(keep_dispatch_prefix=True)

    def check_legacy_resume_without_checkpoint_history(self, *, keep_dispatch_prefix: bool) -> None:
        prefix = self.log.read_bytes() if keep_dispatch_prefix else b""
        token = self.dispatch()
        self.append_events(self.event("turn_started", "foreign"), self.message(token, "ours"))
        self.assertEqual(self.watch("--timeout", "0"), 3)
        self.use_legacy_checkpoint()
        dispatch = self.read_receipt("dispatch.json")

        self.log.write_bytes(prefix)
        self.append_events(self.message(token, "ours"), self.event("turn_aborted", None))
        self.assertEqual(bridge.verify_file_fingerprint(self.log, dispatch["start_fingerprint"]), keep_dispatch_prefix)
        self.assertFalse(bridge.verify_file_fingerprint(self.log, dispatch["checkpoint"]["fingerprint"]))
        self.assertEqual(self.watch("--timeout", "0"), 3)
        self.append_events(self.event("turn_aborted", None))
        self.assertEqual(self.watch("--timeout", "0"), 3)
        self.append_events(self.event("turn_aborted", "ours"))
        self.assertEqual(self.watch("--timeout", "0"), 4)
        self.assertEqual(self.read_receipt("result.json")["turn_id"], "ours")

    def test_resume_keeps_confirmed_start_after_rollout_rewrite(self) -> None:
        token = self.dispatch()
        started = "2026-01-01T00:01:00Z"
        self.append_events(
            {**self.event("task_started", "unrelated"), "timestamp": "2026-01-01T00:00:20Z"},
            {**self.event("task_started", "ours"), "timestamp": started},
            self.message(token, "ours"),
        )
        self.assertEqual(self.watch("--timeout", "0"), 3)
        self.log.write_bytes(b"")
        self.append_events(self.event("task_complete", "unrelated"), self.event("task_complete", "ours"))
        self.assertEqual(self.watch("--timeout", "0"), 0)
        result = self.read_receipt("result.json")
        self.assertEqual(result["turn_id"], "ours")
        self.assertEqual(result["turn_started_at"], started)

    def test_online_cursor_loss_keeps_only_the_previously_confirmed_start(self) -> None:
        token = self.dispatch()
        state = bridge.TurnWatchState(run_token=token)
        for turn_id in ("unrelated", "ours"):
            bridge.process_rollout_object(self.event("task_started", turn_id, started_at=1767225660), state)
        bridge.process_rollout_object(self.message(token, "ours"), state)
        state.lose_cursor()
        bridge.process_rollout_object(self.event("task_started", "unrelated", turn_attribution={"turn_trigger": "queue"}), state)
        bridge.process_rollout_object(self.message(token), state)
        self.assertIsNone(state.tentative_turn_id)
        bridge.process_rollout_object(self.completed_user("unrelated", bridge.format_run_marker(token)), state)
        self.assertFalse(bridge.process_rollout_object(self.event("task_complete", "unrelated"), state))
        self.assertEqual(state.turn_start_times, {"ours": "2026-01-01T00:01:00+00:00"})
        self.assertTrue(bridge.process_rollout_object(self.event("task_complete", "ours"), state))
        self.assertEqual(TestResultTiming.summary(state)["turn_started_at"], "2026-01-01T00:01:00+00:00")

    def test_standalone_watch_from_offset_uses_terminal_payload_start_and_report_digest(self) -> None:
        self.append_events(self.event("task_started", "ours", started_at=1767225600.25))
        offset = self.log.stat().st_size
        self.append_events(self.event("task_complete", "ours", started_at=1767225600.25,
                                      completed_at=1767226207.75))
        report = self.repo / "standalone-report.md"
        report.write_text("Standalone report", encoding="utf-8")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = self.cli("watch", "--from-offset", str(offset), "--report-file", str(report), "--timeout", "0", "--json")

        self.assertEqual(rc, 0)
        result = json.loads(stdout.getvalue())
        self.assertIsNone(result["dispatched_at"])
        self.assertEqual(result["turn_started_at"], "2026-01-01T00:00:00.250000+00:00")
        self.assertEqual(result["turn_completed_at"], "2026-01-01T00:10:07.750000+00:00")
        self.assertEqual(result["elapsed_sec"], 607.5)
        self.assertEqual(result["report_digest"], bridge.stat_file_digest(report))

    def test_blocking_dispatch_uses_dispatch_receipt_time_and_report_digest(self) -> None:
        self.assertEqual(self.cli("prepare-round", "--round-id", "round-001", "--mode", "review"), 0)
        report = self.rdir / "report.md"
        run = subprocess.run

        def enqueue(argv, **kwargs):
            if argv[:2] == ["/usr/bin/true", "queue"]:
                token = self.read_receipt("dispatch.json")["run_token"]
                report.write_text("Review report", encoding="utf-8")
                self.append_events(
                    self.event("task_started", "ours", started_at=1767225660),
                    self.message(token, "ours"),
                    self.event("task_complete", "ours", completed_at=1767226800),
                )
            return run(argv, **kwargs)

        dispatched_at = "2026-01-01T00:00:00+00:00"
        with (mock.patch.object(bridge, "now_iso", side_effect=[dispatched_at, "2026-01-01T01:00:00+00:00"]),
              mock.patch.object(bridge.subprocess, "run", side_effect=enqueue)):
            self.assertEqual(self.cli("dispatch", "--round-id", "round-001", "--timeout", "0", "--json"), 0)
        result = self.read_receipt("result.json")
        self.assertEqual(result["dispatched_at"], dispatched_at)
        self.assertEqual(result["elapsed_sec"], 1200.0)
        self.assertGreaterEqual(result["watch_elapsed_sec"], 0)
        self.assertEqual(result["report_digest"], bridge.stat_file_digest(report))

    def test_reverify_preserves_original_timing_and_refreshes_report_digest(self) -> None:
        with mock.patch.object(bridge, "now_iso", return_value="2026-01-01T00:00:00+00:00"):
            token = self.dispatch(mode="review")
        self.append_events(
            self.event("task_started", "ours", started_at=1767225660),
            self.message(token, "ours"),
            self.event("task_complete", "ours", completed_at=1767226800),
        )
        self.assertEqual(self.watch("--timeout", "0"), 7)
        original = self.read_receipt("result.json")
        report = self.rdir / "report.md"
        report.write_text("Completed review", encoding="utf-8")
        self.assertEqual(self.watch("--reverify-report"), 0)
        result = self.read_receipt("result.json")
        for field in ("dispatched_at", "turn_started_at", "turn_completed_at", "completed_at",
                      "elapsed_sec", "watch_elapsed_sec"):
            self.assertEqual(result[field], original[field], field)
        self.assertEqual(result["initial_delivery_status"], "missing_or_stale_report")
        self.assertEqual(result["delivery_status"], "verified")
        self.assertNotEqual(result["report_digest"], original["report_digest"])
        self.assertEqual(result["report_digest"], bridge.stat_file_digest(report))

    def test_resume_after_interrupted_terminal_commit(self) -> None:
        token = self.dispatch()
        self.append_events(
            self.message(token),
            self.event("task_started", "ours", turn_attribution={"turn_trigger": "queue"}, started_at=1767225660),
            self.event("turn_complete", "ours", completed_at=1767226800),
        )
        with mock.patch.object(bridge, "commit_round_result", side_effect=OSError("interrupted")) as commit:
            self.assertEqual(self.watch(), 1)
            self.assertEqual(commit.call_args.kwargs["result"]["status"], "task_complete")
        self.assertEqual(self.watch(), 0)
        result = self.read_receipt("result.json")
        self.assertEqual(result["turn_id"], "ours")
        self.assertEqual(result["turn_started_at"], "2026-01-01T00:01:00+00:00")
        self.assertEqual(result["turn_completed_at"], "2026-01-01T00:20:00+00:00")

    def test_watch_surfaces_post_replace_checkpoint_sync_failure(self) -> None:
        token = self.dispatch()
        (self.rdir / "report.md").write_text("Synthetic report", encoding="utf-8")
        create_checkpoint = bridge._make_checkpoint_callback
        wait_for_terminal = bridge.RolloutFollower.wait_for_terminal
        failed_barriers = []
        stderr = io.StringIO()

        def wait_with_new_events(follower, **options):
            self.append_events(self.message(token, "ours"), self.event("task_complete", "ours"))
            return wait_for_terminal(follower, **options)

        def fail_directory_sync(directory):
            self.assertEqual(directory, self.rdir)
            failed_barriers.append(self.read_receipt("dispatch.json")["target_turn_id"])
            raise OSError("injected checkpoint directory fsync")

        def create_checkpoint_with_sync_failure(*args, **options):
            checkpoint = create_checkpoint(*args, **options)

            def persist(data):
                with mock.patch.object(bridge, "_sync_directory", side_effect=fail_directory_sync):
                    checkpoint(data)

            return persist

        with (contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()),
              mock.patch.object(bridge.RolloutFollower, "wait_for_terminal", wait_with_new_events),
              mock.patch.object(bridge, "_make_checkpoint_callback", create_checkpoint_with_sync_failure)):
            code = self.watch()

        self.assertEqual(code, 1, stderr.getvalue())
        self.assertEqual(failed_barriers, ["ours"])
        self.assertIn("directory durability is unconfirmed", stderr.getvalue())
        self.assertIn("may already be visible", stderr.getvalue())
        self.assertIn("injected checkpoint directory fsync", stderr.getvalue())
        dispatch = self.read_receipt("dispatch.json")
        self.assertEqual((dispatch["phase"], dispatch["run_token"]), ("queued", token))
        self.assertEqual(dispatch["checkpoint"]["target_turn_id"], "ours")
        self.assertFalse((self.rdir / "result.json").exists())
        state = bridge.load_state(self.handoff, "project")
        self.assertEqual(state["in_flight_rounds"][self.rdir.name]["run_token"], token)

    def test_copytruncate_recovery_does_not_assign_an_old_abort_to_the_target(self) -> None:
        token = self.dispatch()
        self.append_events(self.event("turn_aborted", None), self.message(token, "ours"))
        self.assertEqual(self.watch("--timeout", "0.06"), 3)
        self.assertEqual(self.read_receipt("dispatch.json")["target_turn_id"], "ours")
        shutil.copyfile(self.log, self.log.with_suffix(".jsonl.1"))
        self.log.write_text("", encoding="utf-8")
        self.append_events(self.event("task_complete", "ours"))
        self.assertEqual(self.watch(), 0)
        self.assertEqual(self.read_receipt("result.json")["turn_id"], "ours")

    def test_online_watcher_reads_the_middle_of_two_rotations(self) -> None:
        token = self.dispatch()
        state = bridge.TurnWatchState(run_token=token)
        follower = bridge.RolloutFollower(self.log, self.log.stat().st_size, self.home, "thread-a")
        follower.open()
        self.addCleanup(follower.close)
        self.log.rename(self.log.with_suffix(".jsonl.2"))
        self.append_events(self.message(token, "ours"))
        self.log.rename(self.log.with_suffix(".jsonl.1"))
        self.append_events(self.event("task_complete", "ours"))
        self.assertEqual(follower.wait_for_terminal(state, timeout_sec=0.35, start_timeout_sec=0), "task_complete")
        self.assertEqual(state.target_turn_id, "ours")

    def test_numbered_archives_follow_rotation_order_after_copying(self) -> None:
        self.check_numbered_archives_after_copying()

    def test_numbered_archives_with_identical_session_timestamps_keep_rotation_order(self) -> None:
        self.check_numbered_archives_after_copying(shared_timestamp=True)

    def check_numbered_archives_after_copying(self, shared_timestamp: bool = False) -> None:
        prefix = ""
        if shared_timestamp:
            header = {"type": "session_meta", "timestamp": "2026-12-01T08:00:00Z", "payload": {"id": "thread-a"}}
            prefix = json.dumps(header) + "\n"
            self.log.write_text(prefix)
        token = self.dispatch()
        self.log.rename(self.log.with_suffix(".jsonl.3"))
        newer = self.log.with_suffix(".jsonl.1")
        finish = self.event("task_complete", "ours")
        older = self.log.with_suffix(".jsonl.2")
        start = self.message(token, "ours")
        if shared_timestamp:
            start["timestamp"] = "2026-12-01T08:01:00Z"
            finish["timestamp"] = "2026-12-01T08:02:00Z"
        newer.write_text(prefix + json.dumps(finish) + "\n")
        older.write_text(prefix + json.dumps(start) + "\n")
        # The copies arrived newest-first. Birth time and mtime disagree with rotation order.
        os.utime(older, (1_900_000_000, 1_900_000_000))
        self.log.write_text(prefix)
        self.assertEqual(self.watch(), 0)
        self.assertEqual(self.read_receipt("result.json")["turn_id"], "ours")

    def test_online_copytruncate_recovers_an_unread_marker_from_the_archive(self) -> None:
        token = self.dispatch()
        follower = bridge.RolloutFollower(self.log, self.log.stat().st_size, self.home, "thread-a")
        follower.open()
        self.addCleanup(follower.close)
        self.append_events(self.message(token, "ours"))
        shutil.copyfile(self.log, self.log.with_suffix(".jsonl.1"))
        self.log.write_text("", encoding="utf-8")
        self.append_events(self.event("task_complete", "ours"))
        state = bridge.TurnWatchState(run_token=token)
        self.assertEqual(follower.wait_for_terminal(state, timeout_sec=0.35, start_timeout_sec=0), "task_complete")
        self.assertEqual(state.target_turn_id, "ours")

    def test_copytruncate_preserves_a_shared_pre_dispatch_prefix_across_both_watch_modes(self) -> None:
        self.append_events(self.event("turn_aborted", None, reason="historical"))
        original = self.log.read_bytes()
        token = self.dispatch()
        follower = bridge.RolloutFollower(self.log, len(original), self.home, "thread-a")
        follower.open()
        self.addCleanup(follower.close)
        self.append_events(self.event("task_started", "ours", turn_attribution={"turn_trigger": "queue"}),
                           self.message(token, "ours"))
        shutil.copyfile(self.log, self.log.with_suffix(".jsonl.1"))
        self.log.write_bytes(original)
        self.append_events(self.event("task_complete", "ours"))
        with self.subTest(watcher="already open"):
            state = bridge.TurnWatchState(run_token=token)
            self.assertEqual(follower.wait_for_terminal(state, timeout_sec=0.4, start_timeout_sec=0), "task_complete")
            self.assertEqual(state.target_turn_id, "ours")
        with self.subTest(watcher="resumed"):
            self.assertEqual(self.watch(), 0)
            self.assertEqual(self.read_receipt("result.json")["turn_id"], "ours")

    def test_dispatch_retains_queue_acceptance_witnessed_by_a_concurrent_watcher(self) -> None:
        saved_run = subprocess.run
        queue_id = "00000000-0000-4000-8000-000000000001"

        def finish_queue(argv, **options):
            if argv[0] != "/usr/bin/true":
                return saved_run(argv, **options)
            text = argv[argv.index("--message") + 1]
            _seed_queue_db(self.home, [(queue_id, "thread-a", json.dumps({"text": text}), 1)])
            self.assertEqual(self.watch("--start-timeout", "0.01"), 2)
            self.assertEqual(self.read_receipt("dispatch.json")["queued_message_id"], queue_id)
            _seed_queue_db(self.home, [])
            return subprocess.CompletedProcess(argv, 1, "", "after enqueue")

        with mock.patch.object(bridge.subprocess, "run", side_effect=finish_queue):
            rc = self.cli("dispatch", "--round-id", "round-001", "--raw-message", "fixture",
                          "--rework", "--batch-id", "batch", "--no-wait")
        self.assertEqual(rc, 0)
        state = bridge.load_state(self.handoff, "project")
        self.assertEqual(state["batch_loops"]["batch"], 1)
        self.assertEqual(state["in_flight_rounds"]["round-001"]["queued_message_id"], queue_id)

    def test_observed_queue_id_and_rejection_are_serialized(self) -> None:
        saved_run = subprocess.run
        read_queue = bridge.check_target_queue_state
        queue_id = "00000000-0000-4000-8000-000000000002"
        observed, release = threading.Event(), threading.Event()
        listener = threading.Thread(target=self.watch, args=("--timeout", "0.15"))

        def pause_after_observing(*args, **kwargs):
            result = read_queue(*args, **kwargs)
            if threading.current_thread() is listener and result == ("present", queue_id):
                observed.set()
                release.wait(3)
            return result

        def reject_after_consumption(argv, **options):
            if argv[0] != "/usr/bin/true":
                return saved_run(argv, **options)
            text = argv[argv.index("--message") + 1]
            _seed_queue_db(self.home, [(queue_id, "thread-a", json.dumps({"text": text}), 1)])
            listener.start()
            self.assertTrue(observed.wait(2))
            _seed_queue_db(self.home, [])
            timer.start()
            return subprocess.CompletedProcess(argv, 9, "", "queue rejected")

        # With atomic discovery the sender waits for the watcher. With a split
        # read and write the sender can refund before the watcher is released.
        timer = threading.Timer(0.5, release.set)
        try:
            with mock.patch.object(bridge, "check_target_queue_state", side_effect=pause_after_observing), \
                 mock.patch.object(bridge.subprocess, "run", side_effect=reject_after_consumption):
                rc = self.cli("dispatch", "--round-id", "round-001", "--raw-message", "fixture",
                              "--rework", "--batch-id", "batch", "--no-wait")
        finally:
            release.set()
            timer.cancel()
            if listener.ident is not None:
                listener.join(3)
        self.assertEqual(rc, 0)
        state = bridge.load_state(self.handoff, "project")
        self.assertEqual(state["in_flight_rounds"]["round-001"]["queued_message_id"], queue_id)
        self.assertEqual(state["batch_loops"]["batch"], 1)

    def dispatch_rework_with_queue_reply(self, round_id, batch_id, queue_reply):
        run = subprocess.run

        def with_queue_reply(argv, **options):
            if argv[:2] == ["/usr/bin/true", "queue"]:
                return queue_reply(argv)
            return run(argv, **options)

        with mock.patch.object(bridge.subprocess, "run", side_effect=with_queue_reply):
            return self.cli(
                "dispatch", "--round-id", round_id, "--raw-message", "fixture",
                "--rework", "--batch-id", batch_id, "--no-wait",
            )

    def test_queue_cli_pre_write_rejections_release_only_their_rework_reservation(self) -> None:
        required_arguments = (
            "error: the following required arguments were not provided:\n"
            "  --thread <THREAD>\n  --message <TEXT>\n\n"
            "Usage: codex queue --thread <THREAD> --message <TEXT>"
        )
        cases = {
            "missing-thread": (1, self.MISSING_THREAD_DIAGNOSTIC),
            "unexpected-argument": (
                2, f"error: unexpected argument '--bad-flag' found\n\n{self.QUEUE_USAGE}\n\n"
                "For more information, try '--help'.\n"
            ),
            "similar-argument": (
                2, "error: unexpected argument '--messag' found\n\n"
                "  tip: a similar argument exists: '--message'\n\n"
                "Usage: codex queue --thread <THREAD> --message <TEXT>\n\n"
                "For more information, try '--help'.\n"
            ),
            "invalid-value": (
                2, f"error: invalid value 'other' for '--remote <ADDR>': expected a WebSocket URL\n\n{self.QUEUE_USAGE}"
            ),
            "invalid-value-without-reason": (
                2, f"error: invalid value 'other' for '--remote <ADDR>'\n\n{self.QUEUE_USAGE}"
            ),
            "required-arguments": (2, required_arguments + "\n"),
            "required-with-remote": (2, required_arguments + " --remote <ADDR>\n"),
            "required-with-resume": (2, required_arguments + " --resume\n"),
            "required-with-resume-and-remote": (2, required_arguments + " --resume --remote <ADDR>\n"),
            "unexpected-with-remote-and-resume": (
                2, "error: unexpected argument '--bad-flag' found\n\n"
                "Usage: codex queue --thread <THREAD> --message <TEXT> --remote <ADDR> --resume\n"
            ),
            "legacy": (9, "Queue rejected"),
        }
        for round_id, (returncode, diagnostic) in cases.items():
            with self.subTest(round_id=round_id):
                accepted_round = f"{round_id}-accepted"
                self.assertEqual(self.cli(
                    "dispatch", "--round-id", accepted_round, "--raw-message", "fixture",
                    "--rework", "--batch-id", round_id, "--no-wait",
                ), 0)
                state = bridge.load_state(self.handoff, "project")
                accepted_token = state["in_flight_rounds"][accepted_round]["run_token"]
                rc = self.dispatch_rework_with_queue_reply(
                    round_id, round_id, lambda argv: subprocess.CompletedProcess(argv, returncode, "", diagnostic)
                )
                receipt = json.loads((self.rdir.with_name(round_id) / "dispatch.json").read_text())
                self.assertEqual((rc, receipt["phase"]), (1, "rejected"))
                state = bridge.load_state(self.handoff, "project")
                self.assertNotIn(round_id, state["in_flight_rounds"])
                self.assertEqual(state["batch_rework_tokens"][round_id], [accepted_token])
                self.assertEqual(state["batch_loops"][round_id], 1)

    def test_ambiguous_queue_failures_keep_rework_reservations(self) -> None:
        clap_error = "error: unexpected argument '--bad-flag' found"
        value_error = "error: invalid value 'fixture' for '--remote <ADDR>'"
        cases = {
            "thread-mismatch": (1, self.MISSING_THREAD_DIAGNOSTIC.replace("thread-a", "other")),
            "rpc-extra-error": (1, self.MISSING_THREAD_DIAGNOSTIC + "\nI/O error"),
            "no-usage": (2, clap_error),
            "other-usage": (2, f"{clap_error}\n\nUsage: codex queued"),
            "wrong-exit": (1, f"{clap_error}\n\n{self.QUEUE_USAGE}"),
            "signalled": (-9, "Queue rejected"),
            "mixed-diagnostics": (2, f"{clap_error}\n  Caused by: I/O error while writing\n\n{self.QUEUE_USAGE}"),
            "inline-permission-error": (2, f"{value_error}: Permission denied (os error 13)\n\n{self.QUEUE_USAGE}"),
            "inline-full-disk": (2, f"{value_error}: No space left on device (os error 28)\n\n{self.QUEUE_USAGE}"),
            "inline-queue-write-error": (2, f"{value_error}: failed to save the queue storage\n\n{self.QUEUE_USAGE}"),
            "conflicting-output": (1, "Queue rejected", "Message written to queue, did not get a receipt"),
            "locked-db": (1, "error: database is locked"),
            "io-error": OSError("I/O error"),
            "timeout": subprocess.TimeoutExpired("codex queue", 30, stderr=clap_error),
            "unreadable-db": (1, self.MISSING_THREAD_DIAGNOSTIC),
            "unavailable-after-launch-failure": PermissionError("could not launch codex"),
        }
        db = self.home / "queue_1.sqlite"
        for round_id, failure in cases.items():
            with self.subTest(round_id=round_id):
                if round_id in ("unreadable-db", "unavailable-after-launch-failure"):
                    db.write_bytes(b"unreadable SQLite file")

                def fail(argv):
                    if isinstance(failure, Exception):
                        raise failure
                    returncode, diagnostic, *output = failure
                    return subprocess.CompletedProcess(argv, returncode, "".join(output), diagnostic)

                rc = self.dispatch_rework_with_queue_reply(round_id, round_id, fail)
                state = bridge.load_state(self.handoff, "project")
                receipt = json.loads((self.rdir.with_name(round_id) / "dispatch.json").read_text())
                self.assertEqual((rc, receipt["phase"]), (6, "unknown"))
                self.assertEqual(state["in_flight_rounds"][round_id]["run_token"], receipt["run_token"])
                self.assertEqual(state["batch_rework_tokens"][round_id], [receipt["run_token"]])
                self.assertEqual(state["batch_loops"][round_id], 1)

    def test_unavailable_sqlite_snapshots_cannot_refund_rework(self) -> None:
        path = self.home / "queue_1.sqlite"
        for condition in ("snapshot_busy", "unreadable", "corrupt", "wrong-schema"):
            with self.subTest(condition=condition), contextlib.ExitStack() as cleanup:
                path.unlink(missing_ok=True)
                if condition == "snapshot_busy":
                    _seed_queue_db(self.home, [("other", "thread-a", "{}", 1)])
                    writer = cleanup.enter_context(contextlib.closing(sqlite3.connect(path)))
                    writer.execute("BEGIN IMMEDIATE")
                    writer.execute("UPDATE queued_items SET queue_order = 2")
                elif condition == "unreadable":
                    path.mkdir()
                    cleanup.callback(path.rmdir)
                elif condition == "corrupt":
                    path.write_bytes(b"malformed SQLite fixture")
                else:
                    with contextlib.closing(sqlite3.connect(path)) as writer:
                        writer.execute("CREATE TABLE unrelated(x INT)")
                if condition != "wrong-schema":
                    with self.assertRaises(bridge.SQLiteSnapshotError) as captured:
                        with bridge.open_ro_sqlite_snapshot(path):
                            self.fail("Expected the snapshot to be unavailable")
                    self.assertEqual(captured.exception.code, condition)
                rc = self.dispatch_rework_with_queue_reply(
                    condition, condition, lambda argv: subprocess.CompletedProcess(argv, 1, "", "Queue rejected"),
                )
                receipt = json.loads((self.rdir.with_name(condition) / "dispatch.json").read_text())
                self.assertEqual((rc, receipt["phase"]), (6, "unknown"))
                self.assertEqual(bridge.get_queued_items_for_thread(self.home, "thread-a"), (False, []))
                self.assertEqual(bridge.check_target_queue_state(self.home, "thread-a", None, receipt["run_token"]),
                                 ("unavailable", None))
                state = bridge.load_state(self.handoff, "project")
                self.assertEqual(state["in_flight_rounds"][condition]["run_token"], receipt["run_token"])
                self.assertEqual(state["batch_rework_tokens"][condition], [receipt["run_token"]])
                self.assertEqual(state["batch_loops"][condition], 1)

    def test_missing_queue_in_valid_home_is_known_empty(self) -> None:
        queue = self.home / "queue_1.sqlite"
        queue.unlink()
        rc = self.dispatch_rework_with_queue_reply(
            "absent", "batch", lambda argv: subprocess.CompletedProcess(argv, 1, "", "Queue rejected"),
        )
        receipt = json.loads((self.rdir.with_name("absent") / "dispatch.json").read_text())
        self.assertEqual((rc, receipt["phase"]), (1, "rejected"))
        self.assertEqual(bridge.get_queued_items_for_thread(self.home, "thread-a"), (True, []))
        self.assertEqual(bridge.check_target_queue_state(self.home, "thread-a", None, receipt["run_token"]),
                         ("absent", None))
        state = bridge.load_state(self.handoff, "project")
        self.assertNotIn("absent", state["in_flight_rounds"])
        self.assertFalse(state["batch_rework_tokens"].get("batch"))
        queue.with_name(queue.name + "-wal").touch()
        self.assertEqual(bridge.get_queued_items_for_thread(self.home, "thread-a"), (False, []))

    def test_queue_acceptance_evidence_overrides_known_rejection_diagnostics(self) -> None:
        queue_id = "00000000-0000-4000-8000-000000000003"
        for source in ("stdout", "sqlite", "rollout"):
            with self.subTest(source=source):
                _seed_queue_db(self.home, [])

                def fail_after_acceptance(argv):
                    payload = argv[argv.index("--message") + 1]
                    output = ""
                    if source == "sqlite":
                        _seed_queue_db(self.home, [(queue_id, "thread-a", json.dumps({"text": payload}), 1)])
                    elif source == "rollout":
                        token = bridge.extract_bridge_header_token(payload)
                        self.append_events(self.message(token, "ours"))
                    else:
                        output = f"Queued message {queue_id} for thread thread-a.\n"
                    return subprocess.CompletedProcess(argv, 1, output, self.MISSING_THREAD_DIAGNOSTIC)

                self.assertEqual(self.dispatch_rework_with_queue_reply(source, source, fail_after_acceptance), 0)
                state = bridge.load_state(self.handoff, "project")
                receipt = json.loads((self.rdir.with_name(source) / "dispatch.json").read_text())
                self.assertEqual(receipt["phase"], "queued_after_nonzero_exit")
                self.assertEqual(receipt["queued_message_id"], None if source == "rollout" else queue_id)
                self.assertEqual(state["in_flight_rounds"][source]["phase"], receipt["phase"])
                self.assertEqual(state["batch_rework_tokens"][source], [receipt["run_token"]])

    def test_dispatch_and_watch_report_queue_ids_first_seen_during_wait(self) -> None:
        wait_for_terminal = bridge.RolloutFollower.wait_for_terminal
        queue_id = "00000000-0000-4000-8000-000000000004"
        for entrypoint in ("dispatch", "watch"):
            with self.subTest(entrypoint=entrypoint):
                round_id = f"late-{entrypoint}"
                directory = self.rdir.with_name(round_id)
                _seed_queue_db(self.home, [])
                options = ("--round-id", round_id, "--raw-message", "fixture")
                if entrypoint == "watch":
                    self.assertEqual(self.cli("dispatch", *options, "--no-wait"), 0)
                    options = ("--round-id", round_id, "--resume-inflight")

                def wait(follower, **kwargs):
                    self.assertIsNone(kwargs["queued_msg_id"])
                    probe = kwargs["queue_probe"]

                    def first_wait_probe():
                        receipt = json.loads((directory / "dispatch.json").read_text())
                        self.assertIsNone(receipt["queued_message_id"])
                        payload = json.dumps({"text": bridge.format_run_marker(receipt["run_token"])})
                        _seed_queue_db(self.home, [(queue_id, "thread-a", payload, 1)])
                        return probe()

                    kwargs["queue_probe"] = first_wait_probe
                    return wait_for_terminal(follower, **kwargs)

                with mock.patch.object(bridge.RolloutFollower, "wait_for_terminal", new=wait), \
                     mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                    rc = self.cli(entrypoint, *options, "--timeout", "1", "--start-timeout", "0.01", "--json")
                self.assertEqual(rc, 2)
                result = json.loads((directory / "result.json").read_text())
                dispatch = json.loads((directory / "dispatch.json").read_text())
                self.assertEqual(result, json.loads(stdout.getvalue()))
                self.assertEqual(result["queued_message_id"], dispatch["queued_message_id"])
                self.assertEqual(result["queued_message_id"], queue_id)
                self.assertIn(queue_id, result["note"])

    def test_result_commit_uses_queue_id_persisted_by_another_watcher(self) -> None:
        token = self.dispatch()
        queue_id = "00000000-0000-4000-8000-000000000005"
        commit_round_result = bridge.commit_round_result

        def commit_after_another_probe(**kwargs):
            self.assertEqual(kwargs["result"]["status"], "queue_consumed_uncorrelated")
            self.assertIsNone(kwargs["result"]["queued_message_id"])
            text = json.dumps({"text": bridge.format_run_marker(token)})
            _seed_queue_db(self.home, [(queue_id, "thread-a", text, 1)])
            self.assertEqual(
                bridge._observe_round_queue(self.handoff, "project", "round-001", self.rdir, self.home, "thread-a", token),
                ("present", queue_id),
            )
            _seed_queue_db(self.home, [])
            return commit_round_result(**kwargs)

        with mock.patch.object(bridge, "commit_round_result", side_effect=commit_after_another_probe):
            self.assertEqual(self.watch("--start-timeout", "0.01", "--correlation-grace", "0.01"), 5)
        self.assertEqual(self.read_receipt("dispatch.json")["queued_message_id"], queue_id)
        result = self.read_receipt("result.json")
        self.assertEqual(result["queued_message_id"], queue_id)
        self.assertIn(queue_id, result["note"])

    def test_old_review_receipt_inherits_its_delivery_requirement(self) -> None:
        token = self.dispatch(mode="review")
        self.append_events(self.message(token, "ours"), self.event("task_complete", "ours"))
        self.assertEqual(self.watch(), 7)
        result = self.read_receipt("result.json")
        for key in ("mode", "delivery_status", "report_updated"):
            result.pop(key, None)
        bridge._write_json_atomic(self.rdir / "result.json", result)
        self.assertEqual(self.watch(), 7)
        self.assertEqual(self.watch("--reverify-report"), 7)
        (self.rdir / "report.md").write_text("Completed review", encoding="utf-8")
        self.assertEqual(self.watch("--reverify-report"), 0)

    def test_archived_acceptance_prevents_refund_after_a_nonzero_queue_exit(self) -> None:
        saved_run = subprocess.run

        def rotate_before_exit(argv, **options):
            if argv[0] != "/usr/bin/true":
                return saved_run(argv, **options)
            token = self.read_receipt("dispatch.json")["run_token"]
            self.append_events(self.message(token, "ours"))
            self.log.rename(self.log.with_suffix(".jsonl.1"))
            self.append_events(self.event("task_complete", "ours"))
            return subprocess.CompletedProcess(argv, 9, "", "after enqueue")

        with mock.patch.object(bridge.subprocess, "run", side_effect=rotate_before_exit):
            rc = self.cli("dispatch", "--round-id", "round-001", "--raw-message", "fixture",
                          "--rework", "--batch-id", "batch", "--no-wait")
        self.assertEqual(rc, 0)
        self.assertEqual(bridge.load_state(self.handoff, "project")["batch_loops"]["batch"], 1)
        self.assertNotEqual(self.cli("dispatch", "--round-id", "round-001", "--raw-message", "duplicate"), 0)
        self.assertEqual(self.watch(), 0)
        self.assertEqual(self.read_receipt("result.json")["turn_id"], "ours")

    def test_interrupted_initial_intent_rebuilds_the_index_sequence_and_quota_once(self) -> None:
        save_state = bridge._write_state_unlocked

        def interrupt_state(directory, project, state):
            if self.rdir.joinpath("dispatch.json").is_file() and "round-001" in state["in_flight_rounds"]:
                raise OSError("lost process after writing dispatch.json")
            return save_state(directory, project, state)

        with mock.patch.object(bridge, "_write_state_unlocked", side_effect=interrupt_state):
            rc = self.cli("dispatch", "--round-id", "round-001", "--raw-message", "fixture",
                          "--rework", "--batch-id", "batch", "--no-wait")
        self.assertEqual(rc, 1)
        intent = self.read_receipt("dispatch.json")
        for _ in range(2):
            state = bridge.load_state(self.handoff, "project")
            self.assertIn("round-001", state["in_flight_rounds"])
            self.assertEqual(state["in_flight_rounds"]["round-001"]["run_token"], intent["run_token"])
            self.assertEqual(state["dispatch_seq"], intent["dispatch_seq"])
            self.assertEqual(state["batch_rework_tokens"]["batch"], [intent["run_token"]])
            self.assertEqual(state["batch_loops"]["batch"], 1)
        self.assertEqual(self.cli("watch", "--resume-inflight", "--timeout", "1.2",
                                  "--start-timeout", "0.01", "--correlation-grace", "0.02", "--json"), 6)
        self.assertEqual(self.cli("dispatch", "--round-id", "next", "--raw-message", "fixture", "--no-wait"), 0)
        self.assertGreater(bridge.load_state(self.handoff, "project")["dispatch_seq"], intent["dispatch_seq"])

    def test_plain_queued_message_cannot_complete_a_pending_bridge_round(self) -> None:
        token = "project:round:fixture"
        for other_id in ("ordinary", None):
            with self.subTest(other_id=other_id):
                other = self.message("", other_id)
                other["payload"]["content"] = "Ordinary user input"
                events = (
                    self.message(token),
                    self.event("task_started", "ordinary", turn_attribution={"turn_trigger": "queue"}),
                    other, self.event("task_complete", "ordinary"),
                    self.message(token, "ours"), self.event("task_complete", "ours"),
                )
                state = bridge.TurnWatchState(run_token=token)
                self.assertTrue(any(bridge.process_rollout_object(event, state) for event in events))
                self.assertEqual(state.target_turn_id, "ours")

    def test_cached_review_checks_home_and_ignores_invisible_report_text(self) -> None:
        token = self.dispatch(mode="review")
        report = self.rdir / "report.md"
        report.write_text("\u200e\u2063", encoding="utf-8")
        self.append_events(self.message(token, "ours"), self.event("task_complete", "ours"))
        self.assertEqual(self.watch(), 7)
        cached = self.read_receipt("result.json")
        report.write_text("Completed review", encoding="utf-8")
        self.assertEqual(self.watch("--reverify-report", home=self.home / "different-home"), 1)
        self.assertEqual(self.read_receipt("result.json"), cached)
        self.assertEqual(self.watch("--reverify-report"), 0)

    def test_report_delivery_requires_visible_content_when_unicode_modifiers_are_present(self) -> None:
        token = self.dispatch(mode="review")
        self.append_events(self.message(token, "ours"), self.event("task_complete", "ours"))
        self.assertEqual(self.watch(), 7)
        report = self.rdir / "report.md"
        for content, expected_rc in (
            ("\u0301", 7), ("\ufe0f", 7), ("\U000e0100", 7), ("\u200d\u0301 \ufe0f", 7),
            ("e\u0301", 0), ("复核", 0), ("☀\ufe0f", 0), ("。", 0),
        ):
            with self.subTest(content=ascii(content)):
                report.write_text(content, encoding="utf-8")
                self.assertEqual(self.watch("--reverify-report"), expected_rc)
                receipt = self.read_receipt("result.json")
                self.assertIs(receipt["report_digest"]["non_empty"], expected_rc == 0)
                self.assertEqual(receipt["delivery_status"], "verified" if expected_rc == 0 else "missing_or_stale_report")
        for raw, visible in (
            (b"\xff\xfe", False), (b"\x00\x00\xfe\xff", False), (b"\xff", False),
            ("\u3000".encode("utf-16"), False), ("\ufe0f".encode("utf-32"), False),
            ("审阅".encode("utf-16"), True), ("完成".encode("utf-32"), True),
            (b"\xff" + "正文".encode(), True), ("\ufffd".encode(), True),
        ):
            with self.subTest(raw=raw.hex()):
                report.write_bytes(raw)
                self.assertEqual(self.watch("--reverify-report"), 0 if visible else 7)
                self.assertIs(self.read_receipt("result.json")["report_digest"]["non_empty"], visible)

    def test_status_previews_a_reverification_interrupted_after_its_result_write(self) -> None:
        token = self.dispatch(mode="review")
        self.append_events(self.message(token, "ours"), self.event("task_complete", "ours"))
        self.assertEqual(self.watch(), 7)
        (self.rdir / "report.md").write_text("Completed review", encoding="utf-8")
        save_state = bridge._write_state_unlocked

        def interrupt_state(directory, project, state):
            if (state.get("last_round") or {}).get("delivery_status") == "verified":
                raise OSError("lost process after writing result.json")
            return save_state(directory, project, state)

        with mock.patch.object(bridge, "_write_state_unlocked", side_effect=interrupt_state):
            self.assertEqual(self.watch("--reverify-report"), 1)
        self.assertEqual(self.read_receipt("result.json")["delivery_status"], "verified")
        files = {path: path.read_bytes() for path in self.rdir.parent.parent.rglob("*.json")}
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(self.cli("status"), 0)
        last = json.loads(output.getvalue())["last_round"]
        self.assertEqual(last["delivery_status"], "verified")
        self.assertIs(last["report_updated"], True)
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_reverification_cannot_restore_a_superseded_report_snapshot(self) -> None:
        token = self.dispatch(mode="review")
        self.append_events(self.message(token, "ours"), self.event("task_complete", "ours"))
        self.assertEqual(self.watch(), 7)
        report = self.rdir / "report.md"
        report.write_text("Valid when the first reviewer looked", encoding="utf-8")
        sampled, release, second_done = threading.Event(), threading.Event(), threading.Event()
        read_bytes = Path.read_bytes
        codes = {}

        def pause_first_snapshot(path):
            value = read_bytes(path)
            if path == report and threading.current_thread() is first and not sampled.is_set():
                sampled.set()
                if not release.wait(3):
                    raise TimeoutError("timed out waiting to resume the older snapshot")
            return value

        def verify(name):
            codes[name] = self.watch("--reverify-report")
            if name == "second":
                second_done.set()

        first = threading.Thread(target=verify, args=("first",))
        second = threading.Thread(target=verify, args=("second",))
        with mock.patch.object(Path, "read_bytes", new=pause_first_snapshot):
            first.start()
            try:
                self.assertTrue(sampled.wait(2))
                report.unlink()
                second.start()
                # A serialized verifier may be waiting for the first verifier's lock.
                second_done.wait(0.35)
            finally:
                release.set()
                first.join(3)
                if second.ident is not None:
                    second.join(3)
        self.assertEqual(codes["second"], 7)
        self.assertEqual(self.watch(), 7)
        self.assertFalse(self.read_receipt("result.json")["report_exists"])

    def test_prepared_repo_lock_survives_a_rebind_with_no_known_repo(self) -> None:
        self.assertEqual(self.cli("prepare-round", "--mode", "review", "--round-id", "round-001"), 0)
        old_task = (self.rdir / "task.md").read_text(encoding="utf-8")
        self.log.with_name("rollout-thread-b.jsonl").write_text('{"type":"session_meta","payload":{"id":"thread-b"}}\n')
        with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
            rc = self.cli("bind", "--thread", "thread-b")
        if rc == 0:
            self.assertNotEqual(self.cli("dispatch", "--round-id", "round-001", "--no-wait"), 0)
            self.cli("prepare-round", "--mode", "review", "--round-id", "round-001")
        self.assertEqual(self.read_receipt("round_meta.json")["repo_path"], str(self.repo.resolve()))
        self.assertEqual((self.rdir / "task.md").read_text(encoding="utf-8"), old_task)
        self.assertFalse((self.rdir / "dispatch.json").exists())

    def test_legacy_task_header_keeps_its_repo_until_an_explicit_override(self) -> None:
        other = self.home / "repo-b"
        other.mkdir()
        log = self.log.with_name("rollout-thread-b.jsonl")
        log.write_text('{"type":"session_meta","payload":{"id":"thread-b"}}\n')
        rounds = {}
        for field, value in (("missing", None), ("null", None), ("empty", "")):
            for operation in ("reprepare", "dispatch", "override"):
                rid = f"{field}-{operation}"
                self.assertEqual(self.cli("prepare-round", "--mode", "review", "--round-id", rid), 0)
                directory = self.rdir.parent / rid
                original_task = (directory / "task.md").read_bytes()
                self.assertIn(os.fsencode(self.repo.resolve()), original_task)
                meta = json.loads((directory / "round_meta.json").read_text())
                meta.pop("thread_id", None)
                if field == "missing":
                    del meta["repo_path"]
                else:
                    meta["repo_path"] = value
                bridge._write_json_atomic(directory / "round_meta.json", meta)
                rounds[field, operation] = (directory, original_task, meta)

        _seed_state_db(self.home, [("thread-b", "B", str(log), str(other))])
        with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
            self.assertEqual(self.cli("bind", "--thread", "thread-b"), 0)
        for (field, operation), (directory, original_task, meta) in rounds.items():
            args = ("--mode", "review", "--round-id", directory.name)
            with self.subTest(repo_field=field, operation=operation):
                if operation == "override":
                    self.assertEqual(self.cli("dispatch", *args, "--allow-repo-mismatch", "--no-wait"), 0)
                    receipt = json.loads((directory / "dispatch.json").read_text())
                    self.assertEqual((receipt["repo_path"], receipt["thread_id"]), (str(other.resolve()), "thread-b"))
                else:
                    command = ("prepare-round", *args) if operation == "reprepare" else ("dispatch", *args, "--no-wait")
                    self.assertEqual(self.cli(*command), 1)
                    self.assertFalse((directory / "dispatch.json").exists())
                    self.assertEqual((directory / "task.md").read_bytes(), original_task)
                    self.assertEqual(json.loads((directory / "round_meta.json").read_text()), meta)

    def test_body_repository_reference_does_not_lock_a_legacy_round(self) -> None:
        args = ("--mode", "review", "--round-id", "round-001")
        self.assertEqual(self.cli("prepare-round", *args), 0)
        meta = self.read_receipt("round_meta.json")
        meta["repo_path"] = None
        bridge._write_json_atomic(self.rdir / "round_meta.json", meta)
        task = self.rdir / "task.md"
        original = task.read_text()
        header = f"- **目标仓库**：`{self.repo.resolve()}`"
        self.assertIn(header, original)
        example = f"- **目标仓库**：`{self.home / 'referenced-only'}`"
        task.write_text(original.replace(header, "") + "\n" + example + "\n")
        self.assertEqual(self.cli("dispatch", *args, "--no-wait"), 0)
        self.assertEqual(self.read_receipt("dispatch.json")["repo_path"], str(self.repo.resolve()))


if __name__ == "__main__":
    unittest.main()


class TestReconcile(unittest.TestCase):
    catalog_snapshot_supported = hasattr(sqlite3.Connection, "deserialize")
    event = staticmethod(TestConcurrentRoundRecovery.event)
    message = staticmethod(TestConcurrentRoundRecovery.message)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.home = self.base / "home"
        self.root = self.base / "bridge runtime"
        self.repo = self.base / "workspace"
        self.repo.mkdir()
        self.project = "fixture project"
        self.pdir = self.root / "projects" / self.project
        self.thread = str(uuid.uuid4())
        self.log = self.home / "sessions" / "2026" / "12" / "01" / f"rollout-fixture-{self.thread}.jsonl"
        self.log.parent.mkdir(parents=True)
        self.header = self.record({"type": "session_meta", "payload": {"id": self.thread}})
        self.log.write_bytes(self.header)
        _seed_state_db(self.home, [(self.thread, "Fixture thread", str(self.log), str(self.repo))])
        _seed_queue_db(self.home, [])
        with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
            rc, _, err = self.cli("bind", "--thread", self.thread, "--repo", str(self.repo))
        self.assertEqual(rc, 0, err)

    @staticmethod
    def record(event):
        return (json.dumps(event) + "\n").encode()

    def append(self, *events, path=None):
        with (path or self.log).open("ab") as stream:
            for event in events:
                stream.write(self.record(event))

    def cli(self, command, *args, project=True):
        return invoke_bridge(
            ["--bridges-dir", str(self.root), "--codex-home", str(self.home),
             command, *(("--project", self.project) if project else ()), *args],
            cwd=self.base, env=dict(os.environ, CODEX_HOME=str(self.home), CODEX_BRIDGE_SIDEBAR_BADGE="0"),
        )

    def reconcile(self, *args, project=True, expected=0):
        guarded = ("find_codex_binary", "_probe_codex_cli", "get_queued_items_for_thread", "KqueueWatcher",
                   "open_ro_sqlite_snapshot")
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(tempfile, "TemporaryDirectory", side_effect=AssertionError("temp snapshot")))
            for name in guarded:
                stack.enter_context(mock.patch.object(bridge, name, side_effect=AssertionError(name)))
            rc, out, err = self.cli("reconcile", "--json", *args, project=project)
        self.assertEqual(rc, expected, out + err)
        return {item.get("round_id", item["project"]): item for item in json.loads(out)["rounds"]}

    def rdir(self, round_id):
        return self.pdir / "rounds" / round_id

    def dispatch(self, round_id):
        rc, _, err = self.cli("prepare-round", "--round-id", round_id, "--mode", "review")
        self.assertEqual(rc, 0, err)
        with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
            rc, _, err = self.cli("dispatch", "--round-id", round_id, "--no-wait")
        self.assertEqual(rc, 0, err)
        return self.read(self.rdir(round_id) / "dispatch.json")

    @staticmethod
    def read(path):
        return json.loads(path.read_bytes())

    def image(self):
        return {p.relative_to(self.base): p.read_bytes() if p.is_file() else None for p in self.base.rglob("*")}

    def legacy_receipt(self, round_id, turn, *, thread=None, path=None):
        rdir = self.rdir(round_id)
        rdir.mkdir(parents=True)
        report = rdir / "report.md"
        report.write_text("Fixture report")
        dispatch = {"project": self.project, "round_id": round_id, "run_token": f"fixture-{round_id}",
                    "phase": "finalized", "mode": "review", "thread_id": thread or self.thread,
                    "target_turn_id": turn, "codex_home": str(self.home), "rollout_path": str(path or self.log),
                    "report_path": str(report), "report_before_meta": {"exists": False, "sha256": None}}
        bridge._write_json_atomic(rdir / "dispatch.json", dispatch)
        result = {"project": self.project, "round_id": round_id, "run_token": dispatch["run_token"],
                  "status": "task_complete", "thread_id": dispatch["thread_id"], "turn_id": turn,
                  "delivery_status": "missing_or_stale_report", "report_path": str(report)}
        result_path = rdir / "result.json"
        bridge._write_json_atomic(result_path, result)
        return result_path

    def test_zstd_reconcile_never_applies_inflight_compressed_proof(self):
        self.dispatch("active")
        source = self.log.with_suffix(".jsonl.zst")
        source.write_bytes(_zstd_frame(self.log.read_bytes()))
        self.log.unlink()
        before = self.image()
        with mock.patch.object(bridge, "_zstd_command", side_effect=AssertionError("inflight decoder")):
            row = self.reconcile("--apply", expected=1)["active"]
        self.assertEqual(row["reason"], "rollout_compressed_only")
        self.assertEqual(self.image(), before)

    def test_zstd_reconcile_only_audits_settled_receipts(self):
        self.legacy_receipt("done", "ours")
        self.append(self.event("turn_aborted", "ours", reason="Cancelled"))
        source = self.log.with_suffix(".jsonl.zst")
        source.write_bytes(_zstd_frame(self.log.read_bytes()))
        self.log.unlink()
        with mock.patch.object(bridge, "_zstd_command", return_value=_RAW_DECODER):
            before = self.image()
            row = self.reconcile()["done"]
            self.assertEqual((row["status"], row["observed_status"]), ("mismatch", "turn_aborted"))
            self.assertEqual(self.reconcile("--apply")["done"], row)
            self.assertEqual(self.image(), before)
            rc, _, _ = self.cli("watch", "--resume-inflight", "--round-id", "done", "--reverify-report")
            self.assertEqual(rc, 1)
            archive = self.home / "archived_sessions" / source.name
            archive.parent.mkdir()
            source.rename(archive)
            self.assertEqual(self.reconcile()["done"]["rollout_path"], str(archive))
            source.write_bytes(archive.read_bytes())
            self.assertEqual(self.reconcile(expected=1)["done"]["status"], "unverifiable")

    def test_reverify_and_audit_exact_receipts_across_active_and_archived_sessions(self):
        archived_thread = str(uuid.uuid4())
        archive = self.home / "archived_sessions" / f"rollout-fixture-{archived_thread}.jsonl"
        archive.parent.mkdir()
        archive.write_bytes(self.record({"type": "session_meta", "payload": {"id": archived_thread}}))
        old_path = self.log.with_name(archive.name)
        failures = (
            ("invalid", "invalid_prompt", self.log, self.thread, self.log),
            ("policy", "cyber_policy", archive, archived_thread, old_path),
            ("aborted", None, self.log, self.thread, self.log),
        )
        for rid, code, rollout, thread, old in failures:
            result = self.legacy_receipt(rid, rid, thread=thread, path=old)
            event = (self.event("task_complete", rid, error={"codex_error_info": code}) if code else
                     self.event("turn_aborted", rid, reason="Fixture cancelled"))
            self.append(event, path=rollout)
            before = result.read_bytes()
            rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", rid, "--reverify-report")
            self.assertEqual(rc, 1, err)
            self.assertIn("recorded=task_complete", err)
            self.assertIn("observed=task_error" if code else "observed=turn_aborted", err)
            if code:
                self.assertIn(f"error_code={code}", err)
            self.assertEqual(result.read_bytes(), before)

        clean = self.legacy_receipt("clean", "clean")
        self.append(self.event("error", "clean", code="irrelevant"), self.event("task_complete", "clean"))
        rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", "clean", "--reverify-report", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.read(clean)["delivery_status"], "verified")
        before = self.image()
        rows = self.reconcile()
        self.assertEqual(set(rows), {"invalid", "policy", "aborted"})
        self.assertEqual(rows["policy"]["rollout_path"], str(archive))
        self.assertEqual(rows["aborted"]["abort_reason"], "Fixture cancelled")
        self.assertEqual(rows["invalid"]["error_code"], "invalid_prompt")
        self.assertEqual(self.reconcile("--apply"), rows)
        self.assertEqual(self.image(), before)

        bridge_archive = self.pdir / "archive"
        bridge_archive.mkdir()
        self.rdir("aborted").rename(bridge_archive / "aborted")
        state_path = self.pdir / "state.json"
        bridge._write_json_atomic(state_path, {**self.read(state_path), **bridge._UNBOUND_FIELDS})
        before = self.image()
        self.assertEqual(set(self.reconcile("--all", project=False)), {"invalid", "policy"})
        self.assertEqual(self.image(), before)

    def append_large_tool_output(self, mib):
        context = self.record({"type": "response_item", "payload": {
            "type": "function_call_output",
            "output": 'Quoted example: {"type":"event_msg","payload":{"type":"turn_aborted"}}',
        }})
        block = b"x" * (1024 * 1024)
        with self.log.open("ab") as stream:
            # Leave the quoted sample intact and extend its enclosing output string.
            stream.write(context[:-4])
            for _ in range(mib):
                stream.write(block)
            stream.write(context[-4:])

    def test_receipt_reverify_streams_large_history_and_quoted_tool_text(self):
        receipt = self.legacy_receipt("legacy-large", "ours")
        self.append(self.event("task_started", "ours"))
        self.append_large_tool_output(21)
        self.append(self.event("task_complete", "ours"))
        self.assertGreater(self.log.stat().st_size, 20 * 1024 * 1024)
        self.assertEqual(self.reconcile(), {})
        rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", "legacy-large", "--reverify-report", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.read(receipt)["delivery_status"], "verified")

    def test_inflight_replays_large_prefix_and_output_without_a_supplemental_digest(self):
        self.append(self.event("task_started", "before"), self.event("task_complete", "before"))
        self.append_large_tool_output(2)
        dispatch = self.dispatch("large")
        self.assertEqual(dispatch["start_offset"], self.log.stat().st_size)
        self.append(self.event("task_started", "ours"), self.message(dispatch["run_token"], "ours"))
        self.append_large_tool_output(2)
        self.append(
            {"type": "token_usage_record", "payload": {"thread_id": self.thread, "turn_id": "ours",
             "session_id": self.thread, "response_id": "sample", "usage": {"input_tokens": 2, "output_tokens": 1}}},
            self.event("task_complete", "ours"),
        )
        before = self.image()
        self.assertEqual(self.reconcile()["large"]["status"], "settleable")
        self.assertEqual(self.image(), before)
        eof = self.log.stat().st_size
        self.append(self.event("turn_aborted", "ours"))
        self.assertEqual(self.reconcile("--apply", expected=1)["large"]["status"], "unverifiable")
        self.assertFalse((self.rdir("large") / "result.json").exists())
        with self.log.open("r+b") as stream:
            stream.truncate(eof)
        self.assertEqual(self.reconcile("--apply")["large"]["status"], "settled")
        result = self.read(self.rdir("large") / "result.json")
        self.assertEqual((result["status"], result["turn_id"]), ("task_complete", "ours"))
        self.assertIsNone(result.get("token_usage"))
        checkpoint = self.read(self.rdir("large") / "dispatch.json").get("checkpoint") or {}
        self.assertNotIn("terminal_observation_v1", checkpoint)

    def test_apply_and_reverify_reject_invalid_round_metadata_before_writes(self):
        rdir = self.rdir("audit")
        dispatch = self.dispatch(rdir.name)
        self.append(self.message(dispatch["run_token"], "ours"), self.event("task_complete", "ours"))
        meta_path = rdir / "round_meta.json"
        metadata = self.read(meta_path)
        self.assertIsNone(metadata["inline_directive"])
        invalid = {
            "wrong JSON type": (self.record({**metadata, "inline_directive": 42}), "inline_directive"),
            "wrong directive": (self.record({**metadata, "inline_directive": "Unpinned text"}), "inline_directive"),
            "duplicate directive": (br'{"inline_directiv\u0065":null,' + meta_path.read_bytes().lstrip()[1:],
                                    "Duplicate JSON key"),
            "duplicate profile key": (
                meta_path.read_bytes().replace(b'"name": "default"', b'"name": "default", "name": "default"'),
                "Duplicate JSON key",
            ),
        }
        for label, (raw, reason) in invalid.items():
            with self.subTest(path="reconcile", case=label):
                meta_path.write_bytes(raw)
                before = self.image()
                row = self.reconcile("--apply", expected=1)[rdir.name]
                self.assertEqual(row["status"], "unverifiable")
                self.assertIn(reason, row["reason"])
                self.assertEqual(self.image(), before)

        # A legacy round can settle and reverify with the field absent.
        del metadata["inline_directive"]
        meta_path.write_bytes(self.record(metadata))
        state_path, dispatch_path = self.pdir / "state.json", rdir / "dispatch.json"
        inflight_state, inflight_dispatch = state_path.read_bytes(), dispatch_path.read_bytes()
        self.assertEqual(self.reconcile("--apply")[rdir.name]["status"], "settled")
        receipt = rdir / "result.json"
        self.assertEqual(self.read(receipt)["delivery_status"], "missing_or_stale_report")
        (rdir / "report.md").write_text("Completed fixture review")

        for label, (raw, reason) in invalid.items():
            with self.subTest(path="reverify", case=label):
                meta_path.write_bytes(raw)
                before = self.image()
                rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", rdir.name, "--reverify-report")
                self.assertEqual(rc, 1, err)
                self.assertIn(reason, err)
                self.assertEqual(self.image(), before)

        # Simulate interruption after result.json was written but before activation
        # recovery updated dispatch.json and the index. Test automatic selection too.
        finalized_state, finalized_dispatch = state_path.read_bytes(), dispatch_path.read_bytes()
        state_path.write_bytes(inflight_state)
        dispatch_path.write_bytes(inflight_dispatch)
        before = self.image()
        rc, _, err = self.cli("watch", "--resume-inflight", "--reverify-report")
        self.assertEqual(rc, 1, err)
        self.assertIn("Duplicate JSON key", err)
        self.assertEqual(self.image(), before)

        state_path.write_bytes(finalized_state)
        dispatch_path.write_bytes(finalized_dispatch)
        meta_path.write_bytes(self.record(metadata))
        rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", rdir.name, "--reverify-report")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.read(receipt)["delivery_status"], "verified")

    def test_multipart_assistant_output_is_discarded_before_and_within_the_turn(self):
        text = 'Quoted lifecycle example {"type":"event_msg","payload":{"type":"task_complete"}}'
        response = {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": text.ljust(4096, "x")} for _ in range(256)
        ]}}
        self.assertGreater(len(self.record(response)), bridge.APP_SERVER_LINE_LIMIT)
        self.append(response)
        dispatch = self.dispatch("multipart")
        self.append(self.message(dispatch["run_token"], "ours"), response, self.event("task_complete", "ours"))
        self.assertEqual(self.reconcile("--apply")["multipart"]["status"], "settled")
        self.assertEqual(self.read(self.rdir("multipart") / "result.json")["turn_id"], "ours")
        checkpoint = self.read(self.rdir("multipart") / "dispatch.json").get("checkpoint") or {}
        self.assertNotIn("terminal_observation_v1", checkpoint)

    def test_multipart_output_proof_does_not_depend_on_the_length_of_each_text_part(self):
        for width, physical_bytes in ((128, 1056092), (129, 1062492)):
            with self.subTest(width=width):
                round_id = f"multipart-{width}"
                dispatch = self.dispatch(round_id)
                turn = f"turn-{width}"
                response = {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "a" * width} for _ in range(6400)
                ]}}
                self.assertEqual(len(self.record(response)), physical_bytes)
                self.append(self.message(dispatch["run_token"], turn), response, self.event("task_complete", turn))
                self.assertEqual(self.reconcile("--apply")[round_id]["status"], "settled")
                result_path = self.rdir(round_id) / "result.json"
                self.assertEqual(self.read(result_path)["turn_id"], turn)
                self.assertEqual(self.read(result_path)["delivery_status"], "missing_or_stale_report")

                (self.rdir(round_id) / "report.md").write_text("Completed fixture review")
                rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", round_id, "--reverify-report")
                self.assertEqual(rc, 0, err)
                self.assertEqual(self.read(result_path)["delivery_status"], "verified")

    def test_oversized_suffix_never_hides_lifecycle_correlation_or_malformed_json(self):
        dispatch = self.dispatch("inflight")
        receipt = self.legacy_receipt("receipt", "ours")
        self.append(self.event("task_started", "ours"), self.message(dispatch["run_token"], "ours"),
                    self.event("task_complete", "ours"))
        prefix = self.log.read_bytes()
        long = b"x" * bridge.APP_SERVER_LINE_LIMIT
        head = b'{"padding":"' + long + b'",'
        tool = b'"type":"response_item","payload":{"type":"function_call_output"}'
        cases = {
            "event first": b'{"type":"event_msg","payload":{"type":"turn_aborted","detail":"' + long + b'"}}\n',
            "event late": head + b'"payload":{"type":"task_complete"},"type":"event_msg"}\n',
            "escaped event": head + br'"ty\u0070e":"event_\u006dsg","payload":{"type":"turn_aborted"}}' + b"\n",
            "duplicate root type": head + tool + br',"ty\u0070e":"event_msg"}' + b"\n",
            "duplicate root benign last": head + b'"type":"event_msg",' + tool + b"}\n",
            "session": head + b'"type":"session_meta","payload":{"id":"unexpected"}}\n',
            "payload alias": head + br'"type":"response_item","paylo\u0061d":{"ty\u0070e":"turn_\u0063omplete"}}' + b"\n",
            "payload start alias": head + b'"type":"fixture","payload":{"type":"turn_started"}}\n',
            "shortened payload type": b'{"type":"response_item","payload":{"type":"' + long + b'"}}\n',
            "shortened root type": b'{"type":"' + long + b'","payload":{}}\n',
            "observation record": head + b'"type":"token_usage_record","payload":{}}\n',
            "long key": b'{"' + long + b'":"value",' + tool + b"}\n",
            "duplicate retained keys": head + tool + b',"extra":{"' + b"k" * 512 + b'a":0,"'
            + b"k" * 512 + br'\u0061":1}}' + b"\n",
            "structural budget": b'{' + tool + b',"extra":[' + b"0," * (bridge.APP_SERVER_LINE_LIMIT // 2)
            + b"0]}\n",
            "nesting budget": head + tool + b',"extra":' + b"[" * bridge._question_wire()._ROLLOUT_AUDIT_DEPTH_LIMIT + b"]"
            * bridge._question_wire()._ROLLOUT_AUDIT_DEPTH_LIMIT + b"}\n",
            "injected constant": head + tool + b',"other":NaN}\n',
            "invalid escape": b'{"padding":"' + long + br'\u12w4",' + tool + b"}\n",
            "invalid UTF-8": b'{"padding":"' + long + b'\xff",' + tool + b"}\n",
            "broken structure": head + tool + b",}\n",
            "missing delimiter": head + tool + b',"other":["short" "text"]}\n',
            "incomplete line": head + tool + b"}",
        }
        user = self.message(dispatch["run_token"], "other")
        user["payload"]["extra"] = "x" * bridge.APP_SERVER_LINE_LIMIT
        cases["possible user marker"] = self.record(user).replace(b'"role": "user"', br'"ro\u006ce": "\u0075ser"')
        for label, suffix in cases.items():
            with self.subTest(case=label):
                self.log.write_bytes(prefix + suffix)
                before = self.image()
                rows = self.reconcile("--apply", expected=1)
                self.assertEqual(rows["inflight"]["status"], "unverifiable")
                self.assertEqual(rows["receipt"]["status"], "unverifiable")
                if label == "structural budget":
                    self.assertIn("too much JSON structure", rows["inflight"]["reason"])
                self.assertEqual(self.image(), before)
        self.assertEqual(self.read(receipt)["delivery_status"], "missing_or_stale_report")

    def test_oversized_line_keeps_original_offsets_validates_chunked_escapes_and_counts_records(self):
        head = (br'{"ty\u0070e":"response_\u0069tem","paylo\u0061d":{"ty\u0070e":"m\u0065ssage",'
                br'"ro\u006ce":"ass\u0069stant","content":"')
        terminal = self.record(self.event("task_complete", "ours"))
        edge = 131072
        pieces = (
            (b"x", br'\u0061'),
            (b"x", br'\"'),
            (b"x", "字".encode()),
        )
        with self.log.open("ab") as stream:
            stream.write(head)
            for index, (char, spelling) in enumerate(pieces, 1):
                stream.write(char * (edge * index - stream.tell() - 1))
                stream.write(spelling)
            stream.write(b"x" * bridge.APP_SERVER_LINE_LIMIT)
            stream.write(b'"}}\n')
            terminal_offset = stream.tell()
            stream.write(terminal)
        with self.log.open("rb") as stream:
            def records(maximum, deadline=None):
                return bridge._snapshot_rollout_records(
                    stream.fileno(), terminal_offset + len(terminal), strict=True, deadline=deadline,
                    expected_thread=self.thread, record_limit=maximum,
                )

            with mock.patch.object(os, "pread", wraps=os.pread) as read_chunk:
                first, oversized, last = records(3)
                self.assertEqual((first[:2], oversized[:2], last[:2]),
                                 ((0, len(self.header)), (len(self.header), terminal_offset),
                                  (terminal_offset, terminal_offset + len(terminal))))
                self.assertEqual(oversized[2], {"type": "response_item", "payload": {
                    "type": "message", "role": "assistant", "content": "",
                }})
                self.assertIsNone(oversized[3])
                self.assertEqual(last[3] + b"\n", terminal)
                self.assertTrue(all(call.args[1] <= edge for call in read_chunk.call_args_list))
            with self.assertRaisesRegex(ValueError, "record limit"):
                list(records(2))
            with mock.patch.object(bridge.time, "monotonic", return_value=1.0) as clock:
                scan = records(3, deadline=2.0)
                for _ in range(3):
                    next(scan)
                clock.return_value = 2.0
                with self.assertRaisesRegex(bridge.DesktopTaskError, "deadline expired"):
                    next(scan)

        with self.log.open("r+b") as stream:
            stream.seek(2 * edge)
            stream.write(b"q")  # Turns the escape straddling the chunk boundary into backslash-q.
        self.legacy_receipt("bad-escape", "ours")
        self.assertEqual(self.reconcile(expected=1)["bad-escape"]["status"], "unverifiable")

    def test_rollout_aggregate_cap_and_oversized_header_fail_closed(self):
        self.legacy_receipt("bounds", "ours")
        rotated = self.log.with_suffix(".jsonl.1")
        cap = bridge._RECONCILE_ROLLOUT_BYTES
        self.assertEqual(cap, 128 * 1024 * 1024)
        self.assertEqual(bridge._RECONCILE_REPORT_BYTES, 16 * 1024 * 1024)
        self.assertEqual((bridge._RECONCILE_SECONDS, bridge._RECONCILE_RECORDS), (5.0, 131072))
        for path in (rotated, self.log):
            path.write_bytes(self.header)
            with path.open("r+b") as stream:
                stream.truncate(cap // 2 + 1)
        row = self.reconcile(expected=1)["bounds"]
        self.assertEqual(row["status"], "unverifiable")
        self.assertIn("oversized", row["reason"])
        rotated.unlink()
        self.log.write_bytes(self.record({
            "type": "session_meta", "payload": {"id": self.thread, "padding": "x" * bridge.APP_SERVER_LINE_LIMIT},
        }))
        self.append(self.event("task_complete", "ours"))
        self.assertEqual(self.reconcile(expected=1)["bounds"]["status"], "unverifiable")

    def test_reverify_requires_historical_thread_for_known_turn(self):
        result = self.legacy_receipt("legacy", "ours")
        dispatch = self.rdir("legacy") / "dispatch.json"
        originals = {path: self.read(path) for path in (result, dispatch)}
        self.append(self.event("task_complete", "ours", error={"code": "invalid_prompt"}))
        command = [sys.executable, "-B", bridge.__file__, "--bridges-dir", str(self.root),
                   "--codex-home", str(self.home), "watch", "--project", self.project,
                   "--resume-inflight", "--round-id", "legacy", "--reverify-report", "--json"]

        for source in (None, dispatch, result):
            with self.subTest(thread_source=source.name if source else None):
                for path, original in originals.items():
                    record = original.copy()
                    if path != source:
                        del record["thread_id"]
                    bridge._write_json_atomic(path, record)
                before = self.image()
                proc = subprocess.run(command, capture_output=True, text=True, timeout=5)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                if source is None:
                    self.assertIn("Rollout unverifiable", proc.stderr)
                    self.assertIn("Missing historical thread ID", proc.stderr)
                else:
                    self.assertIn("recorded=task_complete, observed=task_error, error_code=invalid_prompt", proc.stderr)
                rows = self.reconcile()
                self.assertEqual(set(rows), {"legacy"} if source == result else set())
                self.assertEqual(self.image(), before)

    def test_reverify_requires_agreement_between_recorded_report_paths(self):
        result = self.legacy_receipt("paths", "ours")
        self.append(self.event("task_complete", "ours"))
        dispatch_path = self.rdir("paths") / "dispatch.json"
        current, dispatch = self.read(result), self.read(dispatch_path)
        original = result.read_bytes()
        alternate = self.rdir("paths") / "alternate.md"
        bridge._write_json_atomic(dispatch_path, {**dispatch, "report_path": str(alternate)})

        options = ("--resume-inflight", "--round-id", "paths", "--reverify-report", "--json")
        with mock.patch.object(bridge, "evaluate_report_freshness", side_effect=AssertionError("report read")):
            rc, _, err = self.cli("watch", *options)
        self.assertEqual(rc, 1, err)
        self.assertIn("different report paths", err)
        self.assertEqual(result.read_bytes(), original)

        for missing in (result, dispatch_path):
            with self.subTest(missing=missing.name):
                bridge._write_json_atomic(result, {key: value for key, value in current.items()
                                                   if missing != result or key != "report_path"})
                bridge._write_json_atomic(dispatch_path, {key: value for key, value in dispatch.items()
                                                          if missing != dispatch_path or key != "report_path"})
                rc, _, err = self.cli("watch", *options)
                self.assertEqual(rc, 0, err)
                receipt = self.read(result)
                self.assertEqual(receipt["delivery_status"], "verified")
                self.assertEqual(receipt["report_preview"], "Fixture report")

    def test_reconcile_client_turn_id_preview_apply_and_cached_status(self):
        for rid, end, expected in (("matching", "fixture-client", "fixture-client"),
                                   ("conflict", "other-client", None)):
            with self.subTest(round=rid):
                dispatched = self.dispatch(rid)
                self.append(self.event("turn_started", rid, turn_attribution={"clientTurnId": "fixture-client"}),
                            self.message(dispatched["run_token"], rid),
                            self.event("turn_complete", rid, client_turn_id=end))
                before = self.image()
                row = self.reconcile()[rid]
                self.assertEqual((row["status"], row["client_turn_id"]), ("settleable", expected))
                self.assertEqual(self.image(), before)
                row = self.reconcile("--apply")[rid]
                self.assertEqual((row["status"], row["client_turn_id"]), ("settled", expected))
                path = self.rdir(rid) / "result.json"
                self.assertEqual(self.read(path)["client_turn_id"], expected)
                rc, out, err = self.cli("status", "--json")
                self.assertEqual(rc, 0, err)
                self.assertEqual(json.loads(out)["last_round"]["client_turn_id"], expected)
                rc, out, err = self.cli("watch", "--resume-inflight", "--round-id", rid, "--json")
                self.assertEqual(rc, 7, err)
                self.assertEqual(json.loads(out)["client_turn_id"], expected)

        # Foreign thread_id or conflicting turnId alias on opening must never leak client_turn_id in watch or reconcile.
        for label, opening in (
            ("foreign-thread", {"thread_id": "other", "clientTurnId": "foreign"}),
            ("conflicting-turn-alias", {"turnId": "other", "clientTurnId": "foreign"}),
        ):
            with self.subTest(case=label):
                for flags, rid in (((), f"watch-def-{label}"), (("--no-loop-guard",), f"watch-off-{label}")):
                    token = self.dispatch(rid)["run_token"]
                    self.append(self.event("turn_started", f"T-{rid}", **opening),
                                self.message(token, f"T-{rid}"),
                                self.event("turn_complete", f"T-{rid}"))
                    rc, out, err = self.cli("watch", "--resume-inflight", "--round-id", rid, "--json", *flags)
                    self.assertEqual(rc, 7, err)
                    self.assertIsNone(json.loads(out)["client_turn_id"])
                rid = f"rec-{label}"
                token = self.dispatch(rid)["run_token"]
                self.append(self.event("turn_started", f"T-{rid}", **opening),
                            self.message(token, f"T-{rid}"),
                            self.event("turn_complete", f"T-{rid}"))
                before = self.image()
                preview = self.reconcile()[rid]
                self.assertEqual(self.image(), before)
                applied = self.reconcile("--apply")[rid]
                result = self.read(self.rdir(rid) / "result.json")
                rc, out, err = self.cli("status", "--json")
                self.assertEqual(rc, 0, err)
                last = json.loads(out)["last_round"]
                self.assertEqual((preview["status"], applied["status"], result["status"], result["turn_id"]),
                                 ("settleable", "settled", "task_complete", f"T-{rid}"))
                self.assertEqual(tuple(row.get("client_turn_id") for row in (preview, applied, result, last)),
                                 (None, None, None, None))

        # Cached watch JSON and text outputs share identical str | null validation.
        cached_path = self.rdir("matching") / "result.json"
        base_cached = self.read(cached_path)
        for patch_fields, expected in (
            ({"client_turn_id": {"unexpected": "cached-field"}}, None),
            ({"client_turn_id": "x" * 257}, None),
            ({"client_turn_id": "first", "clientTurnId": "second"}, None),
            ({"client_turn_id": None}, None),
            ({"client_turn_id": "valid-cached-id"}, "valid-cached-id"),
        ):
            with self.subTest(cached_client_turn_id=patch_fields):
                bridge._write_json_atomic(cached_path, {**base_cached, **patch_fields})
                rc_j, out_j, err_j = self.cli("watch", "--resume-inflight", "--round-id", "matching", "--json")
                rc_t, out_t, err_t = self.cli("watch", "--resume-inflight", "--round-id", "matching")
                self.assertEqual((rc_j, rc_t), (7, 7), (err_j, err_t))
                self.assertEqual(json.loads(out_j)["client_turn_id"], expected)
                if expected is None:
                    self.assertNotIn("client_turn_id:", out_t)
                else:
                    self.assertIn(f'- client_turn_id: "{expected}"', out_t)

    def test_reconcile_sidebar_badges_are_global_and_nonblocking(self):
        folder = self.root / ".sidebar_badges"
        folder.mkdir()
        mixed, empty, busy, unsafe = (folder / (ch * 64 + ".json") for ch in "abcd")
        live = {"detached": {"pid": os.getpid(), "ppid": 1}, "legacy": os.getpid()}
        mixed.write_text(json.dumps({**live, "dead": 1050, "orphan": {"pid": 1051, "ppid": 1052}}))
        empty.write_text('{"dead":1050}')
        busy.write_text('{"dead":1050}')
        outside = self.base / "lease-target.json"
        outside.write_text('{"dead":1050}')
        unsafe.symlink_to(outside)
        kill = os.kill

        def probe(pid, sig):
            if pid in (1050, 1052):
                raise ProcessLookupError
            if pid == 1051:
                return None
            return kill(pid, sig)

        with (mock.patch.object(bridge.os, "kill", side_effect=probe),
              mock.patch.object(bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b" 1\n"))):
            before = self.image()
            rc, out, err = self.cli("reconcile", "--json")
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(out), {"rounds": []})
            rc, out, err = self.cli("reconcile", "--json", project=False)
            self.assertEqual(rc, 0, err)
            self.assertEqual({Path(row["lease_path"]) for row in json.loads(out)["sidebar_badges"]},
                             {mixed, empty, busy})
            self.assertEqual(self.image(), before)
            with bridge._file_lock(busy.with_suffix(".lock"), create=True):
                rc, out, err = self.cli("reconcile", "--all", "--apply", "--json", project=False)
            self.assertEqual(rc, 0, err)
            self.assertEqual({Path(row["lease_path"]): row["status"] for row in json.loads(out)["sidebar_badges"]},
                             {mixed: "pruned", empty: "pruned", busy: "busy"})
        self.assertEqual(self.read(mixed), live)
        self.assertFalse(empty.exists())
        self.assertTrue(busy.is_file())
        self.assertEqual(outside.read_text(), '{"dead":1050}')
        self.assertTrue(unsafe.is_symlink())

    def test_first_reconcile_settlement_samples_once_and_cached_watch_preserves_it(self):
        dispatched = self.dispatch("telemetry")
        opened = self.event("task_started", "ours")
        closed = self.event("task_complete", "ours")
        opened["timestamp"] = "1970-01-01T00:00:01.100Z"
        closed["timestamp"] = "1970-01-01T00:00:07.000Z"
        self.append(opened, self.message(dispatched["run_token"], "ours"), closed)
        with contextlib.closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            _seed_subagent_schema(db)
            _add_subagent(db, self.home, self.thread, "ours", "ours", native_path="/root/plan_reviewer")
        with mock.patch.object(bridge, "_subagent_telemetry", wraps=bridge._subagent_telemetry) as sampled:
            rc, _, err = self.cli("reconcile", "--json", "--apply")
        self.assertEqual(rc, 0, err)
        sampled.assert_called_once()
        path = self.rdir("telemetry") / "result.json"
        first = path.read_bytes()
        self.assertEqual(json.loads(first)["subagent_telemetry"]["role_counts"]["reviewer"], 1)
        with mock.patch.object(bridge, "_subagent_telemetry", side_effect=AssertionError("resampled")):
            rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", "telemetry", "--json")
        self.assertEqual(rc, 7, err)  # The original review delivery had no report.
        self.assertEqual(path.read_bytes(), first)

    def test_dry_run_and_apply_settle_three_statuses_preserving_other_rounds(self):
        ids = ("complete", "error", "stop", "active", "queued", "relay", "partial", "partial-terminal")
        dispatched = {rid: self.dispatch(rid) for rid in ids}
        relay_meta = self.rdir("relay") / "round_meta.json"
        bridge._write_json_atomic(relay_meta, {**self.read(relay_meta), "desktop_relay": {}})
        partial = self.rdir("partial") / "result.json"
        bridge._write_json_atomic(partial, {"status": "timeout", "run_token": dispatched["partial"]["run_token"]})
        bridge._write_json_atomic(self.rdir("partial-terminal") / "result.json", {
            "status": "task_complete", "thread_id": self.thread, "turn_id": "partial-terminal",
            "run_token": dispatched["partial-terminal"]["run_token"],
        })
        (self.rdir("complete") / "report.md").write_text("Fixture report")
        for rid in ids:
            if rid == "queued":
                continue
            self.append(self.event("task_started", rid), self.message(dispatched[rid]["run_token"], rid))
            if rid == "active":
                continue
            elif rid == "stop":
                self.append(self.event("turn_aborted", rid, reason="Fixture cancelled"))
            elif rid == "error":
                self.append(self.event("task_complete", rid, error={"code": "invalid_prompt"}))
            else:
                self.append(self.event("task_complete", rid))
        before = self.image()
        rows = self.reconcile()
        statuses = {"complete": "task_complete", "error": "task_error", "stop": "turn_aborted"}
        for rid, status in statuses.items():
            self.assertEqual((rows[rid]["status"], rows[rid]["observed_status"]), ("settleable", status))
            self.assertIn(f"--project={self.project}", shlex.split(rows[rid]["settle_command"]))
        self.assertEqual(set(rows), set(ids) - {"relay", "partial-terminal"})
        self.assertEqual([rows[rid]["status"] for rid in ("active", "queued", "partial")],
                         ["active", "unsettled", "unsettled"])
        self.assertEqual(self.image(), before)
        applied = self.reconcile("--apply")
        for rid, status in statuses.items():
            self.assertEqual(applied[rid]["status"], "settled")
            self.assertEqual(self.read(self.rdir(rid) / "result.json")["status"], status)
            self.assertEqual(self.read(self.rdir(rid) / "dispatch.json")["phase"], "finalized")
        state = self.read(self.pdir / "state.json")
        self.assertEqual(set(state["in_flight_rounds"]), {"active", "queued", "relay", "partial", "partial-terminal"})
        self.assertEqual(state["last_round"]["round_id"], "stop")
        self.assertEqual(self.read(self.rdir("complete") / "result.json")["delivery_status"], "verified")
        for rid in ("active", "queued", "relay", "partial", "partial-terminal"):
            for path in self.rdir(rid).glob("*"):
                self.assertEqual(path.read_bytes(), before[path.relative_to(self.base)])

    def test_reconcile_accepts_owned_dispatch_after_explicit_repo_override(self):
        round_id = "moved"
        new_repo = self.base / "new workspace"
        new_repo.mkdir()
        rc, _, err = self.cli("prepare-round", "--round-id", round_id, "--mode", "review")
        self.assertEqual(rc, 0, err)
        rdir = self.rdir(round_id)
        self.assertEqual(self.read(rdir / "round_meta.json")["repo_path"], str(self.repo))
        with mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"):
            rc, _, err = self.cli("bind", "--thread", self.thread, "--repo", str(new_repo))
            self.assertEqual(rc, 0, err)
            rc, _, err = self.cli("dispatch", "--round-id", round_id, "--allow-repo-mismatch", "--no-wait")
            self.assertEqual(rc, 0, err)

        dpath, state_path = rdir / "dispatch.json", self.pdir / "state.json"
        dispatch, state = self.read(dpath), self.read(state_path)
        self.assertEqual(dispatch["repo_path"], str(new_repo))
        self.assertEqual(state["in_flight_rounds"][round_id], dispatch)
        self.append(self.message(dispatch["run_token"], "ours"), self.event("task_complete", "ours"))
        (rdir / "report.md").write_text("Fixture report")

        for path, original in ((dpath, dispatch), (state_path, state)):
            with self.subTest(disagreement=path.name):
                bridge._write_json_atomic(path, {**original, "repo_path": str(self.repo)})
                before = self.image()
                row = self.reconcile("--apply", expected=1)[round_id]
                self.assertEqual(row["status"], "unverifiable")
                self.assertEqual(self.image(), before)
                bridge._write_json_atomic(path, original)

        before = self.image()
        self.assertEqual(self.reconcile()[round_id]["status"], "settleable")
        self.assertEqual(self.image(), before)
        with mock.patch.object(bridge, "capture_git_snapshot", wraps=bridge.capture_git_snapshot) as snapshot:
            self.assertEqual(self.reconcile("--apply")[round_id]["status"], "settled")
        snapshot.assert_called_once_with(str(new_repo), dispatch["pre_head"])
        self.assertEqual(self.read(rdir / "result.json")["delivery_status"], "verified")
        self.assertEqual(self.read(dpath)["phase"], "finalized")
        self.assertEqual(self.read(state_path)["in_flight_rounds"], {})

    def test_reconcile_accepts_owned_dispatch_after_same_repo_thread_rebind(self):
        round_id = "rebound"
        thread = str(uuid.uuid4())
        rollout = self.log.with_name(f"rollout-fixture-{thread}.jsonl")
        rollout.write_bytes(self.record({"type": "session_meta", "payload": {"id": thread}}))
        _seed_state_db(self.home, [(self.thread, "First", str(self.log), str(self.repo)),
                                   (thread, "Second", str(rollout), str(self.repo))])
        for command, *args in (
            ("prepare-round", "--round-id", round_id, "--mode", "review"),
            ("bind", "--thread", thread, "--repo", str(self.repo)),
            ("dispatch", "--round-id", round_id, "--no-wait"),
        ):
            proc = subprocess.run(
                [sys.executable, "-B", bridge.__file__, "--bridges-dir", str(self.root),
                 "--codex-home", str(self.home), command, "--project", self.project, *args],
                env=dict(os.environ, CODEX_BIN="/usr/bin/true"), capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
        rdir = self.rdir(round_id)
        dpath, state_path = rdir / "dispatch.json", self.pdir / "state.json"
        dispatch, state = self.read(dpath), self.read(state_path)
        self.assertEqual(self.read(rdir / "round_meta.json")["thread_id"], self.thread)
        self.assertEqual((dispatch["thread_id"], state["thread_id"]), (thread, thread))
        self.assertEqual(state["in_flight_rounds"][round_id], dispatch)
        self.append(self.message(dispatch["run_token"], "ours"), self.event("task_complete", "ours"), path=rollout)
        (rdir / "report.md").write_text("Fixture report")

        former_thread = {**dispatch, "thread_id": self.thread}
        for path, original, conflicting in (
            (dpath, dispatch, former_thread),
            (state_path, state, {**state, "in_flight_rounds": {round_id: former_thread}}),
            (state_path, state, {**state, "thread_id": self.thread}),
        ):
            with self.subTest(conflicting=conflicting):
                bridge._write_json_atomic(path, conflicting)
                before = self.image()
                self.assertEqual(self.reconcile("--apply", expected=1)[round_id]["status"], "unverifiable")
                self.assertEqual(self.image(), before)
                bridge._write_json_atomic(path, original)

        before = self.image()
        row = self.reconcile()[round_id]
        self.assertEqual((row["status"], row["thread_id"], row["turn_id"]), ("settleable", thread, "ours"))
        self.assertEqual(self.image(), before)
        self.assertEqual(self.reconcile("--apply")[round_id]["status"], "settled")
        result = self.read(rdir / "result.json")
        self.assertEqual((result["delivery_status"], result["thread_id"], result["turn_id"]),
                         ("verified", thread, "ours"))
        self.assertEqual(self.read(dpath)["phase"], "finalized")
        self.assertEqual(self.read(state_path)["in_flight_rounds"], {})

    def test_reconcile_preserves_watch_metrics_at_the_terminal(self):
        receipts = {}
        for method in ("watch", "apply"):
            dispatch = self.dispatch(method)
            (self.rdir(method) / "report.md").write_text("Fixture report")
            self.append(
                self.event("task_started", method, started_at="2026-01-01T00:00:00Z"),
                self.message(dispatch["run_token"], method),
                {"type": "compacted", "payload": {"message": "during"}},
                {"type": "token_usage_record", "payload": {"thread_id": self.thread, "turn_id": method,
                 "session_id": self.thread, "response_id": "before", "usage": {"input_tokens": 2, "output_tokens": 1}}},
                self.event("task_complete", method, completed_at="2026-01-01T00:00:01Z", duration_ms=1000),
                self.event("task_started", f"{method}-later"),
                {"type": "compacted", "payload": {"message": "after"}},
                {"type": "token_usage_record", "payload": {"thread_id": self.thread, "turn_id": f"{method}-later",
                 "session_id": self.thread, "response_id": "after", "usage": {"input_tokens": 5, "output_tokens": 4}}},
                self.event("task_complete", f"{method}-later"),
            )
            if method == "watch":
                rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", method, "--json")
                self.assertEqual(rc, 0, err)
            else:
                self.assertEqual(self.reconcile("--apply")[method]["status"], "settled")
            receipts[method] = self.read(self.rdir(method) / "result.json")

        for field in ("status", "delivery_status", "turn_started_at", "turn_completed_at", "duration_ms",
                      "compactions_during_turn", "non_object_lines_skipped", "token_usage"):
            self.assertEqual(receipts["apply"][field], receipts["watch"][field], field)
        self.assertEqual(receipts["apply"]["compactions_during_turn"], 1)
        self.assertEqual(receipts["apply"]["token_usage"]["totals"]["total_tokens"], 3)

    def test_reconcile_rejects_conflicts_and_unreadable_records_after_terminal(self):
        dispatch = self.dispatch("suffix")
        self.append(self.event("task_started", "ours"), self.message(dispatch["run_token"], "ours"),
                    self.event("task_complete", "ours"))
        terminal_prefix = self.log.read_bytes()
        self.assertEqual(self.reconcile()["suffix"]["status"], "settleable")
        for suffix in (
            self.record(self.message(dispatch["run_token"], "later")),
            self.record(self.message("different-run", "ours")),
            self.record(self.event("task_started", "ours")),
            self.record(self.event("turn_aborted", "ours", reason="Conflicts with completion")),
            b"invalid JSON\n",
            b'{"type":',
        ):
            with self.subTest(suffix=suffix):
                self.log.write_bytes(terminal_prefix + suffix)
                before = self.image()
                row = self.reconcile("--apply", expected=1)["suffix"]
                self.assertEqual(row["status"], "unverifiable")
                self.assertEqual(self.image(), before)

    def test_rotation_and_git_snapshot_settle_without_leaving_an_inflight_blocker(self):
        repo = self.repo
        for command in (["init", "-q"], ["-c", "user.name=Fixture", "-c", "user.email=fixture",
                                         "commit", "--allow-empty", "-qm", "Fixture"]):
            subprocess.run(["git", "-C", str(repo), *command], check=True)
        dispatch = self.dispatch("rotate")
        self.append(self.message(dispatch["run_token"], "ours"))
        self.log.rename(self.log.with_suffix(".jsonl.1"))
        self.log.write_bytes(self.header)
        self.append(self.event("task_complete", "ours"))
        before = self.image()
        self.assertEqual(self.reconcile()["rotate"]["status"], "settleable")
        self.assertEqual(self.image(), before)
        self.assertEqual(self.reconcile("--apply")["rotate"]["status"], "settled")
        self.assertTrue(self.read(self.rdir("rotate") / "result.json")["git"]["is_git_repo"])
        self.assertEqual(self.read(self.pdir / "state.json")["in_flight_rounds"], {})
        repo_dir = repo.relative_to(self.base)
        self.assertEqual({path: raw for path, raw in self.image().items() if path.is_relative_to(repo_dir)},
                         {path: raw for path, raw in before.items() if path.is_relative_to(repo_dir)})
        with mock.patch.object(bridge, "_status_direct_archive", return_value="app_server") as archive_check:
            _, out, err = self.cli("status", "--json")
        self.assertTrue(json.loads(out)["direct_archive_eligible"], err)
        archive_check.assert_called_once()

    def test_reconcile_never_settles_after_newer_rollout_generations_disappear(self):
        dispatch = self.dispatch("rotate")
        self.append(self.message(dispatch["run_token"], "ours"), self.event("task_complete", "ours"))
        (self.rdir("rotate") / "report.md").write_text("Fixture report")
        self.log.rename(self.log.with_suffix(".jsonl.2"))
        middle = self.log.with_suffix(".jsonl.1")
        middle.write_bytes(self.header)
        self.append(self.event("turn_aborted", "ours", reason="Conflicts with completion"), path=middle)
        self.log.write_bytes(self.header)
        command = [sys.executable, "-B", bridge.__file__, "--bridges-dir", str(self.root),
                   "--codex-home", str(self.home), "reconcile", "--project", self.project, "--json"]

        for removed, reason in (
            (None, "Conflicting terminal evidence"),
            (self.log, "Ambiguous or incomplete rollout generations"),
            (middle, "Ambiguous or incomplete rollout generations"),
        ):
            if removed is not None:
                removed.unlink()
            before = self.image()
            for args in ((), ("--apply",)):
                with self.subTest(removed=removed, args=args):
                    proc = subprocess.run([*command, *args], capture_output=True, text=True, timeout=5)
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    row, = json.loads(proc.stdout)["rounds"]
                    self.assertEqual((row["round_id"], row["status"], row["mutated"]),
                                     ("rotate", "unverifiable", False))
                    self.assertIn(reason, row["reason"])
                    self.assertEqual(self.image(), before)

    def test_reverify_refuses_incomplete_rotation_and_accepts_contiguous_old(self):
        result = self.legacy_receipt("legacy", "ours")
        self.append(self.event("task_complete", "ours"))
        numbered = self.log.with_suffix(".jsonl.2")
        self.log.rename(numbered)
        self.log.write_bytes(self.header)
        command = ("--resume-inflight", "--round-id", "legacy", "--reverify-report", "--json")

        for missing in (".1", "current"):
            with self.subTest(missing=missing):
                if missing == "current":
                    self.log.unlink()
                    numbered.rename(self.log.with_suffix(".jsonl.old"))
                before = self.image()
                rc, _, err = self.cli("watch", *command)
                self.assertEqual(rc, 1, err)
                self.assertIn("Rollout unverifiable", err)
                self.assertIn("Ambiguous or incomplete rollout generations", err)
                self.assertEqual(self.image(), before)

        self.log.write_bytes(self.header)
        rc, _, err = self.cli("watch", *command)
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.read(result)["delivery_status"], "verified")

    def test_reconcile_reports_busy_missing_scope_and_conflicting_scope(self):
        before = self.image()
        with bridge.state_lock(self.root, self.project):
            row = self.reconcile("--all", project=False, expected=1)[self.project]
        self.assertEqual(row["status"], "busy")
        self.assertEqual(self.reconcile("--apply", project=False, expected=1)[None]["status"], "blocked")
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
            self.cli("reconcile", "--all")
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.image(), before)
        bad = self.root / "projects" / "no-lock"
        bad.mkdir()
        row = self.reconcile("--all", project=False, expected=1)["no-lock"]
        self.assertEqual(row["status"], "blocked")
        self.assertFalse((bad / ".state.lock").exists())

    def test_unsafe_and_incomplete_rollout_evidence_fails_closed(self):
        result = self.legacy_receipt("legacy", "ours")
        terminal = self.record(self.event("task_complete", "ours", error={"code": "invalid_prompt"}))
        outside = self.base / self.log.name
        outside.write_bytes(self.header + terminal)
        original = result.read_bytes()

        def rejected(reason=None, reverify_detail=None):
            before = self.image()
            for args in ((), ("--apply",)):
                row = self.reconcile(*args, expected=1)["legacy"]
                self.assertEqual(row["status"], "unverifiable")
                if reason:
                    self.assertEqual(row["reason"], reason)
                self.assertEqual(self.image(), before)
            rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", "legacy", "--reverify-report")
            self.assertEqual(rc, 1, err)
            self.assertIn("Rollout unverifiable", err)
            if reverify_detail:
                self.assertIn(reverify_detail, err)
            self.assertEqual(result.read_bytes(), original)

        self.log.unlink()
        self.log.symlink_to(outside)
        rejected()
        self.log.unlink()
        os.link(outside, self.log)
        rejected()
        self.log.unlink()
        real_parent = self.log.parent
        moved = self.base / "outside session"
        real_parent.rename(moved)
        (moved / self.log.name).write_bytes(self.header + terminal)
        real_parent.symlink_to(moved, target_is_directory=True)
        rejected()
        real_parent.unlink()
        moved.rename(real_parent)
        for raw in (
            self.record({"type": "session_meta", "payload": {"id": str(uuid.uuid4())}}) + terminal,
            self.header + terminal + b'{"type":',
            self.header + terminal + b'not JSON\n',
            self.header + terminal + self.record(self.event("task_complete", "ours")),
        ):
            self.log.write_bytes(raw)
            rejected()
        self.log.unlink()
        compressed = self.log.with_suffix(".jsonl.zst")
        compressed.write_bytes(b"fixture")
        rejected("rollout_compressed_only")
        compressed.unlink()
        with contextlib.closing(sqlite3.connect(self.home / "state_5.sqlite")) as db, db:
            db.execute("ALTER TABLE threads ADD COLUMN history_mode TEXT DEFAULT 'paginated'")
        rejected("rollout_paginated_only" if self.catalog_snapshot_supported else
                 "No plaintext rollout and no stable catalog for the exact thread.",
                 reverify_detail=str(bridge._RolloutFormatError("paginated_only")))

    def test_reverify_accepts_genuinely_missing_rollout_with_stable_ordinary_catalog(self):
        result = self.legacy_receipt("legacy", "ours")
        self.log.unlink()
        before = self.image()
        for args in ((), ("--apply",)):
            self.assertEqual(self.reconcile(*args, expected=1)["legacy"]["status"], "unverifiable")
            self.assertEqual(self.image(), before)

        with mock.patch.object(tempfile, "TemporaryDirectory", wraps=tempfile.TemporaryDirectory) as scratch:
            rc, out, err = self.cli("watch", "--resume-inflight", "--round-id", "legacy", "--reverify-report", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["delivery_status"], "verified")
        self.assertEqual(self.read(result)["delivery_status"], "verified")
        self.assertEqual(scratch.call_count, 0 if self.catalog_snapshot_supported else 1)
        self.assertEqual({path: raw for path, raw in self.image().items() if path.is_relative_to("home")},
                         {path: raw for path, raw in before.items() if path.is_relative_to("home")})

    def test_unavailable_catalog_never_opens_substituted_paths_or_vetoes_plaintext(self):
        result = self.legacy_receipt("legacy", "legacy")
        dispatch = self.dispatch("stale")
        self.append(self.event("task_complete", "legacy"), self.message(dispatch["run_token"], "stale"),
                    self.event("task_complete", "stale"))
        self.legacy_receipt("mismatch", "mismatch")
        self.append(self.event("task_complete", "mismatch", error={"code": "invalid_prompt"}))
        db = self.home / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(db)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE unrelated (id INT)")
            connection.commit()
            self.assertGreater(db.with_name(db.name + "-wal").stat().st_size, 0)
            before = self.image()
            rows = self.reconcile()
            self.assertEqual(rows["stale"]["status"], "settleable")
            self.assertEqual(rows["mismatch"]["status"], "mismatch")
            self.assertEqual(self.image(), before)
            rc, _, err = self.cli("watch", "--resume-inflight", "--round-id", "legacy", "--reverify-report", "--json")
            self.assertEqual(rc, 0, err)
            self.assertEqual(self.reconcile("--apply")["stale"]["status"], "settled")
        self.assertEqual(self.read(result)["delivery_status"], "verified")
        outside = self.base / "outside catalog"
        read = bridge._read_bounded_regular_file

        def replace_catalog(anchor, path, *args):
            if path == db and not db.is_symlink():
                db.rename(outside)
                db.symlink_to(outside)
            return read(anchor, path, *args)

        with (mock.patch.object(bridge, "_read_bounded_regular_file", side_effect=replace_catalog) as read_file,
              mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect):
            self.assertEqual(self.reconcile()["mismatch"]["status"], "mismatch")
        catalog_reads = [call for call in read_file.call_args_list if call.args[1] == db]
        self.assertEqual(bool(catalog_reads), self.catalog_snapshot_supported)
        self.assertEqual(db.is_symlink(), self.catalog_snapshot_supported)
        self.assertTrue(connect.call_args_list)
        self.assertTrue(all(call.args == (":memory:",) for call in connect.call_args_list))
        db.unlink()
        with db.open("wb") as stream:
            stream.truncate(bridge._RECONCILE_REPORT_BYTES + 1)
        self.assertEqual(self.reconcile()["mismatch"]["status"], "mismatch")

    def test_forged_checkpoint_ownership_and_rollout_replacement_cannot_settle(self):
        dispatch = self.dispatch("target")
        dpath = self.rdir("target") / "dispatch.json"
        state_path = self.pdir / "state.json"
        state = self.read(state_path)
        self.append(self.message(dispatch["run_token"], "ours"))

        def save(current):
            bridge._write_json_atomic(dpath, current)
            bridge._write_json_atomic(state_path, {**state, "in_flight_rounds": {"target": current}})

        cursor = bridge.compute_file_fingerprint(self.log, self.log.stat().st_size)
        event = self.event("turn_aborted", "ours", reason="Fabricated checkpoint")
        saved = {**dispatch, "target_turn_id": "ours", "checkpoint": {
            "rollout_path": str(self.log), "offset": cursor["offset"], "fingerprint": cursor,
            "target_turn_id": "ours", "terminal_event": event, "terminal_status": "turn_aborted",
        }}
        save(saved)
        self.assertEqual(self.reconcile("--apply", expected=1)["target"]["status"], "unverifiable")
        save(dispatch)
        self.append(event)
        bridge._write_json_atomic(dpath, {**dispatch, "run_token": dispatch["run_token"] + "-other"})
        self.assertEqual(self.reconcile("--apply", expected=1)["target"]["status"], "unverifiable")
        save(dispatch)
        conflicting = self.home / "archived_sessions" / "rollout-conflict.jsonl"
        conflicting.parent.mkdir()
        conflicting.write_bytes(self.header)
        outside = self.base / self.log.name
        outside.write_bytes(self.log.read_bytes())
        for hint, reason in ((conflicting, "Conflicting plaintext rollout candidates."),
                             (outside, "Unsafe rollout path outside")):
            with self.subTest(hint=hint):
                save({**dispatch, "rollout_path": str(hint)})
                row = self.reconcile("--apply", expected=1)["target"]
                self.assertEqual(row["status"], "unverifiable")
                self.assertIn(reason, row["reason"])
        save(dispatch)

        if self.catalog_snapshot_supported:
            catalog = self.home / "state_5.sqlite"
            for pointer, reason in ((conflicting, "Conflicting plaintext rollout candidates."),
                                    (outside, "Unsafe rollout path outside")):
                with self.subTest(catalog_pointer=pointer):
                    with contextlib.closing(sqlite3.connect(catalog)) as db, db:
                        db.execute("UPDATE threads SET rollout_path=? WHERE id=?", (str(pointer), self.thread))
                    row = self.reconcile("--apply", expected=1)["target"]
                    self.assertEqual(row["status"], "unverifiable")
                    self.assertIn(reason, row["reason"])
            with contextlib.closing(sqlite3.connect(catalog)) as db, db:
                db.execute("UPDATE threads SET rollout_path=? WHERE id=?", (str(self.log), self.thread))
        conflicting.unlink()
        before = self.log.read_bytes()
        scan = bridge._snapshot_rollout_records

        def replace_during_scan(*args, **kwargs):
            for item in scan(*args, **kwargs):
                yield item
                if item[2] == event:
                    replacement = self.log.with_suffix(".tmp")
                    replacement.write_bytes(before)
                    replacement.replace(self.log)

        with mock.patch.object(bridge, "_snapshot_rollout_records", side_effect=replace_during_scan):
            self.assertEqual(self.reconcile("--apply", expected=1)["target"]["status"], "unverifiable")
        # The dispatch cursor belonged to the replaced inode.
        self.assertFalse((self.rdir("target") / "result.json").exists())

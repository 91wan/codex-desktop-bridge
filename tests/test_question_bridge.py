"""Offline CLI and native macOS kqueue coverage of question cards and replies."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import select
import shlex
import signal
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from _loader import BRIDGE, PACKAGE_DIR, ROOT, bridge
from test_bridge import _RAW_DECODER, _zstd_frame
import test_watch_live as live


event = live.event
START = live.START
THREAD = "fixture-thread"
TURN = "demo-turn"
CALL = "demo-call"
OTHER = "other-call"
ASYNC = "request_user_input_async"
HOOK = PACKAGE_DIR / "templates" / "hooks" / "question_reply.py"
HOOK_CODE = runpy.run_path(str(HOOK))
DESKTOP_CARD_NOTE = (
    "Answer injected into the active turn via hook. The Codex Desktop question card may remain "
    "visible until the turn completes or is dismissed; do not click options or Send in Desktop "
    "(ignore it or click Skip/×)."
)


def response(kind, **fields):
    return {"type": "response_item", "timestamp": START, "payload": dict(type=kind, **fields)}


def function_call(call=CALL, tool=ASYNC, questions=None, **fields):
    questions = questions if questions is not None else [{"title": "Choose?", "options": ["Yes", "No"]}]
    return response("function_call", name=tool, call_id=call, arguments=json.dumps({"questions": questions}), **fields)


def completion(call=CALL, turn=TURN):
    return event("item_completed", turn, START, item={"type": "AgentMessage", "id": call, "delivery": "async"})


def manual(call=CALL, turn=TURN):
    return event("user_message", turn, START, message=bridge._question_reply_xml(call, 0, "Choose?", "Yes"))


def marker(call=CALL):
    return response("message", role="developer", content=[
        {"type": "input_text", "text": f"[CODEX-BRIDGE-QUESTION-REPLY:{call}]\nAnswer: Yes"},
    ])


class QuestionTrackerTests(unittest.TestCase):
    def test_delayed_items_use_exact_turn_and_terminal_is_not_an_answer(self):
        tracker = bridge._QuestionTracker()
        for record in (event("task_started", "historical", START), function_call(),
                       event("task_complete", "historical"), event("task_started", TURN, START),
                       completion(turn="historical"), function_call(OTHER), completion(OTHER),
                       response("function_call_output", call_id=OTHER, output='{"accepted":true}')):
            tracker.observe(record)
        self.assertTrue(tracker.entries[CALL]["ended"])
        self.assertFalse(tracker.entries[CALL]["answered"])
        self.assertEqual([q["call_id"] for q in tracker.pending(TURN)], [OTHER])
        tracker.observe(event("turn_aborted", "foreign"))
        self.assertEqual([q["call_id"] for q in tracker.pending(TURN)], [OTHER])
        tracker.observe(event("task_complete", TURN))
        self.assertEqual(tracker.pending(TURN), [])
        self.assertTrue(tracker.entries[OTHER]["ended"])

    def test_async_acceptance_and_both_reply_sources(self):
        tracker = bridge._QuestionTracker()
        questions = [{"title": "One", "options": ["A"]}, {"question": "Two", "id": "demo-id", "header": "Choice"}]
        for record in (event("task_started", TURN), function_call(questions=questions), completion(),
                       function_call(OTHER), completion(OTHER), manual("foreign")):
            tracker.observe(record)
        first, second = tracker.pending(TURN)
        self.assertEqual(first["questions"], [
            {"title": "One", "options": [{"label": "A", "description": None}], "id": None, "header": None},
            {"title": "Two", "options": [], "id": "demo-id", "header": "Choice"},
        ])
        tracker.observe(manual())
        tracker.observe(marker(OTHER))
        self.assertEqual(tracker.pending(TURN), [])
        self.assertEqual((first["answered_by"], second["answered_by"]), ("desktop_user", "bridge_hook"))

    def test_manual_reply_projections_require_exact_structured_call(self):
        payload = bridge._question_reply_xml(CALL, 0, "Choose?", "Yes")
        projections = (
            response("message", role="user", content=[{"type": "input_text", "text": payload}]),
            manual(),
            event("item_completed", TURN, item={"type": "UserMessage", "content": [{"type": "text", "text": payload}]}),
        )
        for obj in projections:
            with self.subTest(kind=obj["payload"]["type"]):
                tracker = bridge._QuestionTracker()
                for record in (event("task_started", TURN), function_call(), completion(), obj):
                    tracker.observe(record)
                self.assertEqual(tracker.entries[CALL]["answered_by"], "desktop_user")
        self.assertEqual(bridge._question_wire().native_reply_ids("quoted <send_user_message_question_reply> [invalid]"), set())
        self.assertEqual(bridge._question_wire().native_reply_ids("prefix " + payload + " suffix"), {CALL})

    def test_native_reply_limits_apply_to_envelopes_and_propagate_uncertainty(self):
        wire = bridge._question_wire()
        native = bridge._question_reply_xml(CALL, 0, "Choose?", "Yes")
        long_prefix = "x" * wire.ENVELOPE_LIMIT
        self.assertEqual(wire.native_replies(long_prefix + native).calls, {CALL})
        self.assertFalse(wire.native_replies(long_prefix * 3).uncertain)

        foreign = bridge._question_reply_xml(OTHER, 0, "Choose?", "Yes")
        within_limit = wire.native_replies(foreign * wire.MAX_ENVELOPES)
        self.assertEqual(within_limit.calls, {OTHER})
        self.assertFalse(within_limit.uncertain)
        beyond_limit = wire.native_replies(foreign * wire.MAX_ENVELOPES + native)
        self.assertEqual(beyond_limit.calls, {OTHER})
        self.assertTrue(beyond_limit.uncertain)

        oversized = native.replace("Choose?", long_prefix)
        self.assertTrue(wire.native_replies(oversized).uncertain)
        self.assertEqual(wire.native_replies(oversized + native).calls, {CALL})

    def test_sidecar_names_are_injective_on_case_insensitive_filesystems(self):
        wire = bridge._question_wire()
        calls = (CALL, CALL.upper(), CALL + ".hook", CALL + ".delivered", CALL + ".queue",
                 CALL + ".DELIVERED", "A" * 128, "a" * 128)
        names = [wire.sidecar_name(call, kind) for call in calls for kind in ("reply", "ack", "hook", "queue")]
        self.assertEqual(len(names), len({name.casefold() for name in names}))
        self.assertTrue(all(len(name.encode("ascii")) <= 255 for name in names))
        self.assertEqual(wire.sidecar_name(CALL), CALL + ".json")
        self.assertEqual(wire.sidecar_name(CALL, "ack"), CALL + ".delivered.json")
        self.assertTrue(wire.sidecar_name(CALL + ".delivered").startswith("~"))


    def test_async_item_and_reply_projections_require_consistent_owners(self):
        tracker = bridge._QuestionTracker()
        metadata_key = "internal_chat_message_metadata_passthrough"
        for record in (event("task_started", TURN), function_call(**{metadata_key: {"threadId": THREAD, "turnId": TURN}}),
                       completion(turn="other-turn"), completion(), function_call(OTHER)):
            tracker.observe(record, thread=THREAD)
        wrong_item = completion(OTHER)
        wrong_item["payload"]["item"]["threadId"] = "foreign-thread"
        tracker.observe(wrong_item, thread=THREAD)
        self.assertIsNone(tracker.entries[OTHER]["turn_id"])
        tracker.observe(completion(OTHER), thread=THREAD)

        for record in (manual(turn="other-turn"), manual(OTHER), marker(), marker(OTHER)):
            if record["payload"].get("message") and record["payload"]["turn_id"] == TURN:
                record["payload"][metadata_key] = {"threadId": "foreign-thread", "turnId": TURN}
            if record["payload"].get("role") == "developer":
                record["payload"][metadata_key] = {"threadId": THREAD, "turnId": "other-turn"}
            tracker.observe(record, thread=THREAD)
        self.assertEqual([entry["call_id"] for entry in tracker.pending(TURN)], [CALL, OTHER])
        for record in (event("task_complete", TURN), event("task_started", "next"), manual(turn="next")):
            tracker.observe(record, thread=THREAD)
        self.assertEqual(tracker.entries[CALL]["answered_by"], "desktop_user")
        self.assertFalse(tracker.entries[OTHER]["answered"])

    def test_deferred_foreign_turn_reply_requires_closure_proof_before_the_reply(self):
        tracker = bridge._QuestionTracker()
        for record in (event("task_started", TURN), function_call(),
                       event("task_started", "other-turn"), manual(turn="other-turn"),
                       event("task_complete", TURN, threadId="foreign-thread"),
                       manual(turn="other-turn"), event("task_complete", TURN), completion()):
            tracker.observe(record, thread=THREAD)
        self.assertTrue(tracker.entries[CALL]["ended"])
        self.assertFalse(tracker.entries[CALL]["answered"])

    def test_blocking_requires_explicit_or_uniquely_active_turn(self):
        tracker = bridge._QuestionTracker()
        options = [{"label": "One", "description": "Detail"}]
        questions = [{"question": "Blocking?", "options": options}]
        for record in (event("task_started", "foreign"), event("task_started", TURN),
                       function_call(tool="request_user_input", questions=questions),
                       function_call(OTHER, tool="request_user_input", questions=questions, turn_id=TURN)):
            tracker.observe(record)
        self.assertIsNone(tracker.entries[CALL]["turn_id"])
        self.assertEqual(tracker.pending(TURN)[0]["questions"][0]["options"], options)
        tracker.observe(response("function_call_output", call_id=OTHER, output="done"))
        self.assertEqual(tracker.entries[OTHER]["answered_by"], "tool_output")
        self.assertEqual(tracker.pending(TURN), [])


@unittest.skipUnless(hasattr(select, "kqueue"), "requires macOS kqueue")
class LiveQuestions(live.LiveWatchFixture):
    @property
    def replies(self):
        return self.state_file.parent / "question_replies"

    def open_card(self, call=CALL, turn=TURN, *, tool=ASYNC, questions=None):
        self.append(event("task_started", turn, START), function_call(call, tool, questions=questions))
        if tool == ASYNC:
            self.append(completion(call, turn))

    def answer(self, *flags, call=CALL, answer="Yes", **env):
        return self.launch("answer-question", "--project", "fixture", f"--call-id={call}",
                           f"--answer={answer}", *flags, **env)

    def answer_sync(self, *flags, call=CALL, answer="Yes", rc=0, json_output=True, **env):
        return self.run_inprocess("answer-question", "--project", "fixture", f"--call-id={call}",
                                  f"--answer={answer}", *flags, rc=rc, json_output=json_output, **env)

    def answer_batch(self, *flags, in_process=False):
        args = ("answer-question", "--project", "fixture", f"--call-id={CALL}", *flags)
        if in_process:
            return self.run_inprocess(*args, rc=1)
        return self.launch(*args)

    def answer_batch_sync(self, *flags, rc=0, json_output=True, **env):
        return self.run_inprocess("answer-question", "--project", "fixture", f"--call-id={CALL}",
                                  *flags, rc=rc, json_output=json_output, **env)

    def write_record(self, name, record, mode=0o600):
        self.replies.mkdir(mode=0o700, exist_ok=True)
        path = self.replies / name
        with bridge._question_reply_dir(self.state_file.parent) as fd:
            bridge._question_wire().write_json_file(fd, name, record)
        if mode != 0o600:
            # Only malformed fixtures prepared before hook launch change mode.
            path.chmod(mode)
        return path

    def reply_record(self, call=CALL, **fields):
        return {"schema_version": 1, "project": "fixture", "thread_id": THREAD, "turn_id": TURN,
                "call_id": call, "question_index": 0, "question": "Choose?", "answer": "Yes",
                "submitted_at": bridge.now_iso(), **fields}

    def start_hook(self, *, timeout="4", ack_barrier=None, **fields):
        hook_input = {"session_id": THREAD, "turn_id": TURN, "transcript_path": str(self.rollout),
                      "hook_event_name": "PostToolUse", "tool_name": ASYNC, "tool_use_id": CALL, **fields}
        command = [sys.executable, "-I", str(HOOK), "--bridges-dir", str(self.runtime), "--wait-timeout", timeout]
        if ack_barrier is not None:
            ready, proceed = ack_barrier
            command = [sys.executable, "-I", "-c", """
import json
from pathlib import Path
import runpy
import sys
import time

hook, root, timeout, ready, proceed = sys.argv[1:]
run = runpy.run_path(hook)["run"]
scope = run.__globals__
publish = scope["write_json_file"]

def write_with_barrier(fd, name, record, **options):
    publish(fd, name, record, **options)
    if name.endswith(".delivered.json"):
        Path(ready).touch()
        deadline = time.monotonic() + 5
        while not Path(proceed).exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("Synthetic acknowledgment barrier timed out.")
            time.sleep(0.01)

scope["write_json_file"] = write_with_barrier
run(Path(root), json.loads(sys.stdin.read()), float(timeout))
""", str(HOOK), str(self.runtime), timeout, str(ready), str(proceed)]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

        self.addCleanup(cleanup)
        process.stdin.write(json.dumps(hook_input).encode())
        process.stdin.close()
        process.stdin = None
        return process

    def start_watch_badge(self):
        server = self.start_server()
        return server, {
            "CODEX_BRIDGE_SIDEBAR_BADGE": "1",
            "ANTIGRAVITY_LS_ADDRESS": server.address,
            "ANTIGRAVITY_CSRF_TOKEN": "demo-csrf",
            "ANTIGRAVITY_CONVERSATION_ID": live.CONVERSATION_ID,
        }

    def until(self, test, child=None):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if test():
                return
            if child is not None and child.poll() is not None:
                self.fail(f"Child exited before readiness: {child.communicate()}")
            time.sleep(0.01)
        self.fail("Synthetic fixture did not reach readiness.")

    def finish_hook(self, process, *, delivered=False):
        stdout, stderr = process.communicate(timeout=6)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertFalse((self.replies / (CALL + ".hook.json")).exists())
        self.assertEqual((self.replies / (CALL + ".delivered.json")).exists(), delivered)
        if not delivered:
            self.assertEqual(stdout, b"")
        return stdout

    def queue_script(self, behavior):
        script = Path(self.env["CODEX_BIN"])
        program = script.with_suffix(".py")
        program.write_text('''import json, os, sys
from pathlib import Path
payload = sys.argv[sys.argv.index("--message") + 1]
thread = sys.argv[sys.argv.index("--thread") + 1]
rollout = Path(os.environ["FIXTURE_ROLLOUT"])
with rollout.with_suffix(".sent").open("a") as log:
    log.write(json.dumps(payload) + "\\n")
def emit(kind, turn, **extra):
    with rollout.open("a") as stream:
        stream.write(json.dumps({"type": "event_msg", "payload": {"type": kind, "turn_id": turn, **extra}}) + "\\n")
def item(turn, text):
    emit("item_completed", turn, item={"type": "UserMessage", "content": [{"type": "text", "text": text}]})
def begin(turn):
    emit("task_started", turn, turn_attribution={"turn_trigger": "queue"})
''' + behavior, encoding="utf-8")
        script.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-B", str(program)]) + ' "$@"\n')
        script.chmod(0o700)
        return self.rollout.with_suffix(".sent")

    def test_status_projection_probes_private_reply_ack_and_actually_live_pid(self):
        self.open_card()
        self.assertIsNone(self.status("--all")["projects"][0]["pending_questions"])
        pending = self.status()["pending_questions"][0]
        self.assertEqual((pending["call_id"], pending["question_kind"], pending["turn_id"]), (CALL, "async", TURN))
        self.assertFalse(pending["hook_acknowledged"])
        self.write_record(CALL + ".json", self.reply_record())
        self.write_record(CALL + ".hook.json", {"pid": 2**31 - 1, "session_id": THREAD, "turn_id": TURN,
                                                "call_id": CALL, "started_at": bridge.now_iso()})
        self.assertFalse(self.status()["pending_questions"][0]["hook_active"])
        # Matching live pid, session, turn, and timestamp are all required.
        self.write_record(CALL + ".hook.json", {"pid": os.getpid(), "session_id": THREAD, "turn_id": TURN,
                                                "call_id": CALL, "started_at": bridge.now_iso()})
        ack = {"thread_id": THREAD, "turn_id": TURN, "call_id": CALL, "delivered_at": bridge.now_iso()}
        self.write_record(CALL + ".delivered.json", ack)
        pending = self.status()["pending_questions"][0]
        self.assertTrue(pending["reply_submitted"])
        self.assertTrue(pending["hook_active"])
        self.assertFalse(pending["hook_acknowledged"])
        (self.replies / (CALL + ".hook.json")).unlink()
        pending = self.status()["pending_questions"][0]
        self.assertFalse(pending["hook_active"])
        self.assertTrue(pending["hook_acknowledged"])
        for bad in ({"thread_id": "foreign-thread"}, {"turn_id": "other-turn"}, {"call_id": OTHER},
                    {"delivered_at": START}):
            with self.subTest(bad=bad):
                self.write_record(CALL + ".delivered.json", {**ack, **bad})
                self.assertFalse(self.status()["pending_questions"][0]["hook_acknowledged"])
        self.append(marker())
        self.assertEqual(self.status()["pending_questions"], [])

    def test_multipart_developer_markers_prevent_active_and_idle_duplicate_answers(self):
        self.open_card()
        self.append(function_call(OTHER), completion(OTHER))
        self.assertEqual({card["call_id"] for card in self.status()["pending_questions"]}, {CALL, OTHER})
        parts = [marker(call)["payload"]["content"][0] for call in (CALL, OTHER)]
        ignored = marker("ignored-call")["payload"]["content"][0]
        parts[1:1] = [{**ignored, "type": "output_text"},
                      {**ignored, "text": "Unrelated text\n" + ignored["text"]}]
        record = response("message", role="developer", content=parts,
                          internal_chat_message_metadata_passthrough={"thread_id": THREAD, "turn_id": TURN})
        source, evidence = bridge._question_wire().question_message(record)
        self.assertEqual(source, "bridge_hook")
        self.assertEqual(evidence.calls, {CALL, OTHER})
        self.append(record)
        self.assertEqual(self.status()["pending_questions"], [])

        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        for active in (True, False):
            with self.subTest(active=active):
                if not active:
                    self.append(event("task_complete", TURN))
                for call in (CALL, OTHER):
                    answer = self.answer_sync(call=call, rc=1)
                    self.assertEqual((answer["status"], answer["answered_by"]), ("already_answered", "bridge_hook"))
                self.assertFalse(self.replies.exists())
                self.assertFalse(log.exists())

    def test_status_acknowledges_only_settled_live_hook_emission(self):
        self.open_card()
        self.append(function_call(OTHER), completion(OTHER))
        wire = bridge._question_wire()
        for call, suppress in ((CALL, False), (OTHER, True)):
            with self.subTest(suppress=suppress):
                ready, proceed = self.base / (call + "-ready"), self.base / (call + "-proceed")
                process = self.start_hook(ack_barrier=(ready, proceed), tool_use_id=call)
                hook = self.replies / wire.sidecar_name(call, "hook")
                ack = self.replies / wire.sidecar_name(call, "ack")
                self.until(hook.exists, process)
                self.write_record(wire.sidecar_name(call), self.reply_record(call))
                self.until(ready.exists, process)
                self.assertTrue(ack.exists())
                pending = {q["call_id"]: q for q in self.status()["pending_questions"]}
                self.assertTrue(pending[call]["hook_active"])
                self.assertFalse(pending[call]["hook_acknowledged"])
                if suppress:
                    self.append(manual(call))
                proceed.touch()
                output, stderr = process.communicate(timeout=6)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertFalse(hook.exists())
                pending = {q["call_id"]: q for q in self.status()["pending_questions"]}
                if suppress:
                    self.assertEqual(output, b"")
                    self.assertFalse(ack.exists())
                    self.assertNotIn(call, pending)
                else:
                    self.assertTrue(ack.exists())
                    self.assertTrue(json.loads(output)["hookSpecificOutput"]["additionalContext"])
                    self.assertFalse(pending[call]["hook_active"])
                    self.assertTrue(pending[call]["hook_acknowledged"])

    def test_answer_watch_uses_the_same_reviewer_guard_on_all_delivery_routes(self):
        for index, route in enumerate(("prepared", "reserved", "idle")):
            with self.subTest(route=route):
                call = f"reviewer-question-{index}"
                turn = f"reviewer-turn-{index}"
                if route == "reserved":
                    records = [event("task_started", turn, START), function_call(call), completion(call, turn)]
                    self.queue_script(f"""
with rollout.open("a") as stream:
    print(json.dumps({records[0]!r}), file=stream)
item({turn!r}, payload)
with rollout.open("a") as stream:
    for row in {records[1:]!r}:
        print(json.dumps(row), file=stream)
print("Queued message aaaa for thread " + thread + ".")
""")
                    paused = self.dispatch_sync("--max-reviewers=1", rc=9)
                    for field in ("watch_command", "answer_command"):
                        self.assertIn("--max-reviewers=1", shlex.split(paused[field]))
                    target = turn
                elif route == "idle":
                    self.open_card(call, turn)
                    self.append(event("task_complete", turn))
                    target = "queued-answer"
                    opening = event("task_started", target, START, turn_attribution={"turn_trigger": "queue"})
                    self.queue_script(f"""
with rollout.open("a") as stream:
    print(json.dumps({opening!r}), file=stream)
item({target!r}, payload)
print("Queued message bbbb for thread " + thread + ".")
""")
                else:
                    self.open_card(call, turn)
                    target = turn

                with (mock.patch.dict(os.environ, self.env),
                      mock.patch.object(bridge, "_subagent_telemetry", return_value={
                          "scope": "active_turn", "role_counts": {"reviewer": 2},
                      }) as sample,
                      contextlib.redirect_stdout(io.StringIO()) as out):
                    code = bridge.main([
                        *self.cli_args, "answer-question", "--project", "fixture", "--call-id", call,
                        "--answer", "Yes", "--watch", "--timeout", "0.75", "--max-reviewers=1", "--json",
                    ])
                self.assertEqual(code, 10, out.getvalue())
                receipt = json.loads(out.getvalue())
                self.assertEqual((receipt["turn_id"], sample.call_args.kwargs["turn"]), (target, target))
                self.assertEqual(receipt["answer_receipt"]["call_id"], call)
                resume = shlex.split(receipt["resume_watch_command"])
                self.assertIn("--no-loop-guard", resume)
                self.assertIn("--ignore-call-id=" + call, resume)
                self.assertIn("--resume-inflight" if route == "reserved" else "--attach-active", resume)
                self.append(event("task_complete", target))
                if route == "reserved":
                    self.watch_sync("--resume-inflight", "--no-loop-guard")

    def test_watch_ignores_selected_or_submitted_call_and_pauses_on_second(self):
        self.open_card()
        self.append(function_call(OTHER), completion(OTHER))
        for args in (("--ignore-call-id", CALL), ()):
            if not args:
                self.write_record(CALL + ".json", self.reply_record())
            paused = self.watch_sync("--attach-active", *args, rc=9)
            self.assertEqual(paused["call_id"], OTHER)
            self.assertEqual([q["call_id"] for q in paused["pending_questions"]], [CALL, OTHER])
        self.assertEqual(self.watch_sync(rc=9)["call_id"], OTHER)
        self.assertFalse(self.round_dir.exists())

    def test_dispatch_pauses_yellow_and_persists_checkpoint_through_reconcile(self):
        server = self.start_server()
        self.env.update(CODEX_BRIDGE_SIDEBAR_BADGE="1", ANTIGRAVITY_LS_ADDRESS=server.address,
                        ANTIGRAVITY_CSRF_TOKEN="demo-csrf", ANTIGRAVITY_CONVERSATION_ID=live.CONVERSATION_ID)
        self.queue_script('''
begin("demo-turn")
item("demo-turn", payload)
with rollout.open("a") as stream:
    for call in ("demo-call", "other-call"):
        stream.write(json.dumps({"type":"response_item", "payload":{"type":"function_call",
            "name":"request_user_input_async", "call_id":call,
            "arguments":json.dumps({"questions":[{"title":"Choose?"}]})}}) + "\\n")
        stream.write(json.dumps({"type":"event_msg", "payload":{"type":"item_completed", "turn_id":"demo-turn",
            "item":{"type":"AgentMessage", "id":call, "delivery":"async"}}}) + "\\n")
print("Queued message aaaa for thread " + thread + ".")
''')
        paused = self.result(self.dispatch("--timeout", "3"), 9)
        self.assertEqual(paused["call_id"], CALL)
        self.assertTrue(server.title.startswith(bridge.SIDEBAR_BADGE_QUESTION))
        self.assertFalse((self.round_dir / "result.json").exists())
        state = json.loads(self.state_file.read_bytes())
        checkpoint = state["in_flight_rounds"]["round-001"]["checkpoint"]
        self.assertEqual(checkpoint["target_turn_id"], TURN)
        self.assertEqual(set(checkpoint["question_entries_v1"]), {CALL, OTHER})
        self.result(self.launch("reconcile", "--project", "fixture"))
        self.assertIn("round-001", json.loads(self.state_file.read_bytes())["in_flight_rounds"])
        next_pause = self.result(self.answer("--watch"), 9)
        self.assertEqual(next_pause["round_id"], paused["round_id"])
        self.assertEqual(next_pause["answer_receipt"]["delivery_mode"], "active_turn_file_only")
        self.assertEqual(next_pause["call_id"], OTHER)
        self.assertFalse((self.round_dir / "result.json").exists())
        self.append(event("task_complete", TURN))
        result = self.result(self.watch("--resume-inflight", "--round-id", "round-001"))
        self.assertEqual((result["status"], result["turn_id"]), ("task_complete", TURN))
        self.assertNotIn("round-001", json.loads(self.state_file.read_bytes())["in_flight_rounds"])

    def test_zstd_settled_question_explicit_abort_audit(self):
        self.check_compressed_abort_audit(TURN)

    def test_zstd_settled_question_anonymous_abort_audit(self):
        self.check_compressed_abort_audit(None)

    def check_compressed_abort_audit(self, turn):
        records = [function_call(), completion()]
        self.queue_script(f"""
begin({TURN!r})
item({TURN!r}, payload)
with rollout.open("a") as stream:
    for row in {records!r}:
        stream.write(json.dumps(row) + "\\n")
print("Queued message aaaa for thread " + thread + ".")
""")
        self.assertEqual(self.result(self.dispatch("--timeout", "3"), 9)["turn_id"], TURN)
        self.append(event("turn_aborted", turn))
        audit = ("reconcile", "--project", "fixture")
        self.assertEqual(self.run_inprocess(*audit, "--apply")["rounds"][0]["status"], "settled")
        self.assertEqual(self.run_inprocess(*audit)["rounds"], [])
        dispatch = self.round_dir / "dispatch.json"
        original = dispatch.read_bytes()
        result = self.round_dir / "result.json"
        receipt = result.read_bytes()
        raw = self.rollout.read_bytes()
        source = self.rollout.with_suffix(".jsonl.zst")
        source.write_bytes(_zstd_frame(raw))
        self.rollout.unlink()
        archive = self.home / "archived_sessions" / source.name
        archive.parent.mkdir()
        with mock.patch.object(bridge, "_zstd_command", return_value=_RAW_DECODER):
            for path in (source, archive):
                if path == archive:
                    source.rename(archive)
                with self.subTest(store=path.parent.name):
                    self.assertEqual(self.run_inprocess(*audit)["rounds"], [])
                    self.assertEqual(self.run_inprocess(*audit, "--apply")["rounds"], [])
                    self.assertEqual(dispatch.read_bytes(), original)
                    self.assertEqual(result.read_bytes(), receipt)
            for record, field in (("fingerprint", "dev"), ("terminal_observation_v1", "ino"),
                                  ("terminal_observation_v1", "range_sha256")):
                changed = json.loads(original)
                evidence = changed["checkpoint"][record]
                evidence[field] = "0" * 64 if field == "range_sha256" else evidence[field] + 1
                dispatch.write_text(json.dumps(changed))
                self.assertEqual(self.run_inprocess(*audit, rc=1)["rounds"][0]["status"], "unverifiable")
            dispatch.write_bytes(original)
            altered = raw.replace(b"Choose?", b"Change?")
            self.assertNotEqual(altered, raw)
            archive.write_bytes(_zstd_frame(altered))
            self.assertEqual(self.run_inprocess(*audit, rc=1)["rounds"][0]["status"], "unverifiable")
            self.assertEqual(result.read_bytes(), receipt)

    def test_checkpoint_preserves_competing_anonymous_opening_and_abort_ownership(self):
        records = [function_call(), completion(), event("task_started", None)]
        self.queue_script(f'''
begin({TURN!r})
item({TURN!r}, payload)
with rollout.open("a") as stream:
    for row in {records!r}:
        stream.write(json.dumps(row) + "\\n")
print("Queued message aaaa for thread " + thread + ".")
''')
        self.assertEqual(self.result(self.dispatch("--timeout", "3"), 9)["turn_id"], TURN)
        self.append(event("turn_aborted", None))
        self.assertEqual(self.status()["active_turn_count"], 1)
        resume = ("--resume-inflight", "--round-id", "round-001", "--ignore-call-id", CALL)
        for _ in range(2):
            watched = self.result(self.watch(*resume, timeout="0.5"), 3)
            self.assertEqual((watched["status"], watched["turn_id"]), ("timeout", TURN))
            self.assertFalse((self.round_dir / "result.json").exists())
            checkpoint = json.loads(self.state_file.read_bytes())["in_flight_rounds"]["round-001"]["checkpoint"]
            history = checkpoint["question_history_v1"]
            self.assertEqual(set(history["active"]), {0, TURN})
            self.assertEqual(set(history["pending"][0]["candidates"]), {0, TURN})
        # Unkeyed completion can only close the anonymous opening. The
        # earlier ambiguous abort now has exactly one remaining owner.
        self.append(event("task_complete", None, thread_id="foreign-thread"))
        pending = self.result(self.launch("reconcile", "--project", "fixture"))["rounds"][0]
        self.assertEqual(pending["status"], "active")
        self.append(event("task_complete", None))
        reconciled = self.result(self.launch("reconcile", "--project", "fixture"))["rounds"][0]
        self.assertEqual((reconciled["status"], reconciled["observed_status"], reconciled["turn_id"]),
                         ("settleable", "turn_aborted", TURN))
        settled = self.result(self.launch("reconcile", "--apply", "--project", "fixture"))["rounds"][0]
        self.assertEqual(settled["status"], "settled")
        self.assertEqual(self.result(self.launch("reconcile", "--project", "fixture"))["rounds"], [])
        resolved = self.result(self.watch(*resume), 4)
        self.assertEqual((resolved["status"], resolved["turn_id"]), ("turn_aborted", TURN))
        self.assertEqual(self.status()["active_turn_count"], 0)

    def test_foreign_blocking_calls_and_outputs_are_ignored_in_status_and_watch(self):
        self.append(event("task_started", TURN),
                    function_call("foreign-call", "request_user_input", threadId="foreign-thread"),
                    function_call("conflicting-call", "request_user_input", turn_id=TURN, turnId="other-turn"))
        self.assertEqual(self.status()["pending_questions"], [])
        self.assertEqual(self.watch_sync("--attach-active", timeout="0.6", rc=3)["turn_id"], TURN)

        self.append(function_call(CALL, "request_user_input", turnId=TURN, threadId=THREAD),
                    response("function_call_output", call_id=CALL, output="done", thread_id="foreign-thread"),
                    response("function_call_output", call_id=CALL, output="done",
                             internal_chat_message_metadata_passthrough={"turnId": "other-turn", "threadId": THREAD}))
        self.assertEqual([q["call_id"] for q in self.status()["pending_questions"]], [CALL])
        self.assertEqual(self.watch_sync("--attach-active", rc=9)["call_id"], CALL)
        self.append(response("function_call_output", call_id=CALL, output="done", threadId=THREAD, turnId=TURN))
        self.assertEqual(self.status()["pending_questions"], [])

    def test_status_attach_and_answer_watch_share_verified_openings(self):
        self.open_card()
        self.append(event("task_started", "foreign-opening", threadId="foreign-thread"))
        status = self.status()
        self.assertEqual(status["active_turn_id"], TURN)
        self.assertEqual([q["call_id"] for q in status["pending_questions"]], [CALL])
        attach = self.watch_sync("--attach-active", rc=9)
        self.assertEqual((attach["turn_id"], attach["call_id"]), (TURN, CALL))
        process = self.answer("--watch", "--timeout", "4")
        self.until(lambda: (self.replies / (CALL + ".json")).exists(), process)
        self.append(event("task_complete", TURN))
        result = self.result(process)
        self.assertEqual((result["status"], result["turn_id"]), ("task_complete", TURN))

    def test_attach_replays_provisional_async_call_from_before_the_opening(self):
        self.append(event("task_started", "earlier-turn"), function_call(),
                    event("task_started", TURN), completion())
        self.assertEqual([entry["call_id"] for entry in self.status()["pending_questions"]], [CALL])
        attached = self.watch_sync("--attach-active", rc=9)
        self.assertEqual((attached["turn_id"], attached["call_id"]), (TURN, CALL))

    def test_foreign_session_header_rejects_snapshot_attach_and_live_watch(self):
        self.open_card()
        follower, watch_state = bridge._open_active_turn_watch(self.rollout, self.home, THREAD)
        with contextlib.closing(follower):
            self.append({"type": "session_meta", "payload": {"id": "foreign-session"}},
                        event("task_started", "foreign-turn"), function_call(OTHER), completion(OTHER, "foreign-turn"),
                        event("turn_aborted", None))
            with self.assertRaises(bridge._RolloutFormatError) as error:
                follower.wait_for_terminal(watch_state, 1, 0)
            self.assertEqual(error.exception.reason, "rollout_session_mismatch")
            self.assertIsNone(watch_state.terminal_status)
        status = self.status()
        self.assertIsNone(status["pending_questions"])
        self.assertIsNone(status["active_turn_id"])
        self.assertEqual(status["rollout_observation"]["reason"], "rollout_session_mismatch")
        self.assertEqual(self.watch_sync("--attach-active", rc=1)["reason"], "rollout_session_mismatch")
        self.assertEqual(self.answer_sync(call=OTHER, rc=1)["status"], "rejected")

    def test_resume_recovers_questions_from_a_v24_dispatch_checkpoint(self):
        parent = "d2dce2bfdd45d249a232a9642e3a7089f19bf8ea"
        historical = None
        for spec in (
            "v2.4.0:skills/codex-desktop-bridge/bridge.py",
            f"{parent}:skills/codex-desktop-bridge/bridge.py",
            "8b83100220a004052fe2648eaed66647729928bc",
        ):
            candidate = subprocess.run(["git", "show", spec], cwd=ROOT, capture_output=True)
            if candidate.returncode == 0 and candidate.stdout:
                historical = candidate
                break
        if historical is None:
            self.skipTest("The v2.4 Bridge source is unavailable in this checkout")
        source = self.base / "bridge-v24.py"
        source.write_bytes(historical.stdout)
        bootstrap = (
            "from pathlib import Path; import sys; source, entry = sys.argv[1:3]; del sys.argv[1:3]; "
            "exec(compile(Path(source).read_bytes(), entry, 'exec'), {'__name__': '__main__', '__file__': entry})"
        )
        report = self.runtime / "legacy report.md"
        original = b"Original fixture report.\n"
        report.write_bytes(original)
        records = [function_call(), completion()]
        self.queue_script(f'''
begin({TURN!r})
with rollout.open("a") as stream:
    for row in {records!r}:
        print(json.dumps(row), file=stream)
item({TURN!r}, payload)
print("Queued message abcd for thread " + thread + ".")
''')
        parent_cli = [sys.executable, "-B", "-c", bootstrap, str(source), str(BRIDGE)]
        with mock.patch.object(self, "cli", parent_cli):
            self.assertEqual(self.result(self.dispatch("--timeout", "0.5", "--report-file", str(report)), 3)["status"],
                             "timeout")
        record = json.loads(self.state_file.read_bytes())["in_flight_rounds"]["round-001"]
        checkpoint = record["checkpoint"]
        self.assertNotIn("question_entries_v1", checkpoint)
        self.assertEqual(checkpoint["offset"], self.rollout.stat().st_size)
        self.assertEqual(record["report_before_meta"]["sha256"], hashlib.sha256(original).hexdigest())

        paused = self.watch_sync("--resume-inflight", "--round-id", "round-001", rc=9)
        self.assertEqual((paused["turn_id"], paused["call_id"], paused["round_id"]), (TURN, CALL, "round-001"))
        updated = b"Updated fixture report.\n"
        report.write_bytes(updated)
        other_report = self.runtime / "unrelated report.md"
        other_report.write_bytes(b"Unrelated fixture.\n")
        child = self.answer("--watch", "--report-file", str(other_report), "--timeout", "4")
        self.until(lambda: (self.replies / (CALL + ".json")).exists(), child)
        self.append(event("task_complete", TURN))
        result = self.result(child)
        self.assertEqual((result["status"], result["delivery_status"]), ("task_complete", "verified"))
        self.assertEqual(result["report_path"], str(report))
        self.assertEqual(result["report_digest"]["sha256"], hashlib.sha256(updated).hexdigest())

    def test_resume_rejects_foreign_session_in_suffix_or_in_the_skipped_checkpoint_prefix(self):
        for where in ("suffix", "prefix"):
            with self.subTest(where=where):
                pristine = self.rollout.read_bytes().splitlines(keepends=True)[0]
                self.rollout.write_bytes(pristine)
                records = [response("message", role="assistant", content="x" * 1024),
                           {"type": "session_meta", "payload": {"id": THREAD}},
                           response("message", role="assistant", content="x" * 1024),
                           function_call(), completion()]
                self.queue_script(f'''
begin({TURN!r})
item({TURN!r}, payload)
with rollout.open("a") as stream:
    for row in {records!r}:
        stream.write(json.dumps(row) + "\\n")
print("Queued message aaaa for thread " + thread + ".")
''')
                round_id = f"fixture-{where}"
                round_dir = self.state_file.parent / "rounds" / round_id
                paused = self.dispatch_sync("--round-id", round_id, "--timeout", "3", rc=9)
                self.assertEqual(paused["turn_id"], TURN)
                prior = json.loads(self.state_file.read_bytes())["in_flight_rounds"][round_id]
                if where == "prefix":
                    # Alter only the skipped middle of the exact cursor. Its
                    # original head and anchor digests still verify.
                    prefix = self.rollout.read_bytes()
                    pos = prefix.rindex(THREAD.encode())
                    replacement = b"foreign-thread"
                    self.assertEqual(len(replacement), len(THREAD))
                    self.rollout.write_bytes(prefix[:pos] + replacement + prefix[pos + len(replacement):])
                    with self.rollout.open("rb") as stream:
                        self.assertTrue(bridge.verify_fd_fingerprint(stream.fileno(), prior["checkpoint"]["fingerprint"]))
                else:
                    self.append({"type": "session_meta", "payload": {"id": "foreign-session"}})
                self.append(event("turn_aborted", None))
                watched = self.watch_sync("--resume-inflight", "--round-id", round_id, rc=1)
                self.assertEqual(watched["reason"], "rollout_session_mismatch")
                self.assertFalse((round_dir / "result.json").exists())
                state = json.loads(self.state_file.read_bytes())
                self.assertEqual(state["in_flight_rounds"][round_id], prior)

    def test_watch_no_pause_waits_for_terminal(self):
        self.open_card()
        server, badge_env = self.start_watch_badge()
        process = self.watch("--attach-active", "--no-question-pause", **badge_env)
        self.until(lambda: server.title.startswith(bridge.SIDEBAR_BADGE_RUNNING), process)
        self.append(event("task_complete", TURN, threadId="foreign-thread"))
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=0.25)
        self.append(event("task_complete", TURN))
        self.assertEqual(self.result(process)["status"], "task_complete")

    def test_blocking_unknown_invalid_and_already_answered_refuse(self):
        self.open_card(tool="request_user_input")
        self.assertEqual(self.watch_sync("--attach-active", rc=9)["answer_command"], None)
        self.assertEqual(self.answer_sync(rc=1)["status"], "blocking_desktop_required")
        self.assertFalse(self.replies.exists())
        self.append(response("function_call_output", call_id=CALL, output="fixture"))
        self.assertEqual(self.answer_sync(rc=1)["answered_by"], "tool_output")
        self.assertEqual(self.answer_sync(call="unknown", rc=1)["status"], "question_not_found")
        for call in ("../demo", ".", "demo..call", "☃", "a" * 129):
            self.assertEqual(self.answer_sync(call=call, rc=1)["reason"], "invalid_call_id")
        for answer in (" ", "answer\u202e", "[AGY-BRIDGE-RUN:demo]", "[CODEX-BRIDGE-demo]", "x" * 8193):
            self.assertEqual(self.answer_sync(answer=answer, rc=1)["reason"], "invalid_answer")

    def test_active_ack_from_real_hook_and_duplicate_submission(self):
        self.open_card()
        hook = self.start_hook()
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        self.assertTrue(self.status()["pending_questions"][0]["hook_active"])
        result = self.result(self.answer())
        self.assertEqual(result["delivery_mode"], "active_turn_hook")
        self.assertTrue(result["hook_acknowledged"])
        path = Path(result["reply_file"])
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_bytes())["schema_version"], 1)
        self.assertEqual(json.loads(path.read_bytes())["answer"], "Yes")
        self.assertEqual(result["answered_questions"], [{"question_index": 0, "question": "Choose?"}])
        self.assertEqual(result["desktop_card_note"], DESKTOP_CARD_NOTE)
        hook_out = json.loads(self.finish_hook(hook, delivered=True))["hookSpecificOutput"]
        self.assertEqual(hook_out["hookEventName"], "PostToolUse")
        self.assertTrue(hook_out["additionalContext"].startswith(f"[CODEX-BRIDGE-QUESTION-REPLY:{CALL}]\n"))
        self.assertEqual(self.result(self.answer(answer="No"), 1)["status"], "already_submitted")
        self.assertEqual(json.loads(path.read_bytes())["answer"], "Yes")
        self.assertEqual(self.finish_hook(self.start_hook(), delivered=True), b"")

    def test_live_multi_answer_items_and_pending_template(self):
        titles = ["Choose?", "Choose again?", "Optional?"]
        self.open_card(questions=[{"title": title} for title in titles])
        hook = self.start_hook()
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        pending = self.result(self.launch("watch", "--project", "fixture", "--attach-active"), 9)
        command = shlex.split(pending["answer_command"])
        self.assertEqual([arg for arg in command if arg.startswith("--answer")],
                         [f"--answer-item={i}=<ANSWER_{i}>" for i in range(len(titles))])
        process = self.answer_batch("--answer-item", "2=  x=y z", "--answer-item=0=Yes\nPlease")
        receipt = self.result(process)
        self.assertEqual(receipt["delivery_mode"], "active_turn_hook")
        self.assertEqual(receipt["desktop_card_note"], DESKTOP_CARD_NOTE)
        expected = [{"question_index": 0, "question": titles[0]}, {"question_index": 2, "question": titles[2]}]
        self.assertEqual(receipt["answered_questions"], expected)
        path = Path(receipt["reply_file"])
        raw = json.loads(path.read_bytes())
        self.assertEqual(raw["schema_version"], 2)
        self.assertEqual(raw["answers"], [dict(expected[0], answer="Yes\nPlease"), dict(expected[1], answer="  x=y z")])
        self.assertNotIn("answer", raw)
        context = json.loads(self.finish_hook(hook, delivered=True))["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context, f"[CODEX-BRIDGE-QUESTION-REPLY:{CALL}]\n"
                                  "Question 0: Choose?\nAnswer 0: Yes\nPlease\n\n"
                                  "Question 2: Optional?\nAnswer 2:   x=y z\n"
                                  "The user/orchestrator answered these pending async questions via Codex Desktop Bridge. "
                                  "Treat these answers as authoritative for these questions and continue immediately without asking again.")
        flags = self.status()["pending_questions"][0]
        self.assertTrue(flags["reply_submitted"])
        self.assertTrue(flags["hook_acknowledged"])
        self.assertEqual(self.result(self.answer("--question-index", "1"), 1)["status"], "already_submitted")
        self.assertEqual(json.loads(path.read_bytes()), raw)
        self.assertEqual(self.finish_hook(self.start_hook(), delivered=True), b"")

    def test_live_multi_answers_json_watch_receipt(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "第二题"}])
        hook = self.start_hook()
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        items = [{"question_index": 1, "answer": "是"}, {"question_index": 0, "answer": "Yes"}]
        process = self.answer_batch("--answers-json", json.dumps(items), "--watch", "--timeout", "3")
        context = json.loads(self.finish_hook(hook, delivered=True))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Question 0: Choose?\nAnswer 0: Yes\n\nQuestion 1: 第二题\nAnswer 1: 是\n", context)
        self.append(marker(), event("task_complete", TURN))
        result = self.result(process)
        self.assertEqual((result["status"], result["turn_id"]), ("task_complete", TURN))
        receipt = result["answer_receipt"]
        self.assertEqual(receipt["delivery_mode"], "active_turn_hook")
        self.assertEqual(receipt["desktop_card_note"], DESKTOP_CARD_NOTE)
        self.assertEqual(receipt["answered_questions"], [
            {"question_index": 0, "question": "Choose?"}, {"question_index": 1, "question": "第二题"},
        ])

    def test_one_item_batch_keeps_schema_one_and_single_context(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        hook = self.start_hook()
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        receipt = self.result(self.answer_batch("--answer-item=1=Yes"))
        reply = json.loads(Path(receipt["reply_file"]).read_bytes())
        self.assertEqual(set(reply), set(self.reply_record()))
        self.assertEqual((reply["schema_version"], reply["question_index"], reply["question"], reply["answer"]),
                         (1, 1, "Choose again?", "Yes"))
        context = json.loads(self.finish_hook(hook, delivered=True))["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(context, f"[CODEX-BRIDGE-QUESTION-REPLY:{CALL}]\n"
                                  "Question: Choose again?\nAnswer: Yes\n"
                                  "The user/orchestrator answered this pending async question via Codex Desktop Bridge. "
                                  "Treat this answer as authoritative for this question and continue immediately without asking again.")

    def assert_batch_cli_conflicts_refused(self, *, idle):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        if idle:
            self.append(event("task_complete", TURN))
        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        first = '[{"question_index":0,"answer":"Yes"}]'
        second = '[{"question_index":1,"answer":"No"}]'
        for flags in (
            ("--question-index=x", "--answer-item=0=Yes"),
            ("--answers-json", first, "--question-index", "x"),
            ("--answers-json=" + first, "--answers-json", second),
        ):
            with self.subTest(flags=flags):
                rejected = self.answer_batch(*flags, in_process=True)
                self.assertEqual((rejected["status"], rejected["reason"]), ("rejected", "invalid_answer_options"))
                self.assertFalse(self.replies.exists())
                self.assertFalse(log.exists())

        accepted = self.result(self.answer_batch("--answers-json", first))
        expected_mode = "idle_turn_queue_fallback" if idle else "active_turn_file_only"
        self.assertEqual(accepted["delivery_mode"], expected_mode)
        self.assertEqual(accepted["answered_questions"], [{"question_index": 0, "question": "Choose?"}])

    def test_batch_cli_conflicts_before_active_reply(self):
        self.assert_batch_cli_conflicts_refused(idle=False)

    def test_batch_cli_conflicts_before_idle_queue(self):
        self.assert_batch_cli_conflicts_refused(idle=True)

    def test_legacy_question_index_keeps_argparse_errors_and_int_syntax(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        for flags in (("--question-index=x",), ("--question-index=x", "--question-index=1")):
            with self.subTest(flags=flags):
                stdout, stderr = self.result(self.answer(*flags, raw_source=True), 2, json_output=False)
                self.assertEqual(stdout, "")
                self.assertIn("usage: bridge.py answer-question", stderr)
                self.assertIn("argument --question-index: invalid int value: 'x'", stderr)
                self.assertFalse(self.replies.exists())
        rejected = self.result(self.answer("--question-index=-1"), 1)
        self.assertEqual(rejected["reason"], "invalid_question_index")
        self.assertFalse(self.replies.exists())
        accepted = self.result(self.answer("--question-index=0", "--question-index", "+01"))
        reply = json.loads(Path(accepted["reply_file"]).read_bytes())
        self.assertEqual((reply["schema_version"], reply["question_index"], reply["question"]), (1, 1, "Choose again?"))

    def test_invalid_multi_answer_options_never_write_or_enqueue(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        valid_json = '[{"question_index":1,"answer":"test answer"}]'
        invalid_options = [
            (), ("--answer=Yes", "--answer-item=1=Yes"), ("--answer=Yes", "--answers-json", valid_json),
            ("--answer-item=0=Yes", "--answers-json", valid_json),
            ("--question-index=0", "--answer-item=1=Yes"),
            ("--question-index=0", "--answers-json", valid_json),
            ("--answer-item=0",), ("--answers-json=[]",), ("--answers-json={}",),
            ('--answers-json=[{"question_index":0,"answer":"Yes","extra":1}]',),
            ('--answers-json=[{"question_index":0,"question_index":1,"answer":"Yes"}]',),
            ("--answers-json=" + "[" * 2000 + "]" * 2000,),
        ]
        invalid_indices = [(f"--answer-item={index}=Yes",) for index in ("-1", "01", "+1", "１", " 1", "9" * 5000)]
        invalid_indices.extend([
            ('--answers-json=[{"question_index":true,"answer":"Yes"}]',),
            ('--answers-json=[{"question_index":0.5,"answer":"Yes"}]',),
            ("--answer-item=0=Yes", "--answer-item=2=No"),
        ])
        malformed = [
            ("invalid_answer_options", invalid_options),
            ("invalid_question_index", invalid_indices),
            ("duplicate_question_index", [("--answer-item=0=Yes", "--answer-item=0=No"),
                                          ("--answers-json=" + "[" + ",".join([valid_json[1:-1]] * 2) + "]",)]),
            ("invalid_answer", [("--answer-item=0=Yes", "--answer-item=1=[CODEX-BRIDGE-demo]"),
                                ("--answer-item=0=Yes", "--answer-item=1="),
                                (r'--answers-json=[{"question_index":1,"answer":"x\ud800"}]',),
                                ('--answers-json=[{"question_index":1,"answer":true}]',)]),
        ]
        for reason, cases in malformed:
            for flags in cases:
                with self.subTest(reason=reason, mode=flags[0].split("=")[0] if flags else None):
                    receipt = self.answer_batch(*flags, in_process=True)
                    self.assertEqual((receipt["status"], receipt["reason"]), ("rejected", reason))
                    self.assertNotIn("desktop_card_note", receipt)
                    self.assertFalse(self.replies.exists())
        # Python versions and settings differ on whether decoding this
        # integer itself fails. An out-of-range decoded index is also refused.
        huge = '--answers-json=[{"question_index":' + "9" * 5000 + ',"answer":"Yes"}]'
        receipt = self.answer_batch(huge, in_process=True)
        self.assertEqual(receipt["status"], "rejected")
        self.assertIn(receipt["reason"], {"invalid_answer_options", "invalid_question_index"})
        self.assertFalse(self.replies.exists())
        self.append(event("task_complete", TURN))
        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        receipt = self.answer_batch("--answer-item=0=Yes", "--answer-item=1=[CODEX-BRIDGE-demo]", in_process=True)
        self.assertEqual(receipt["reason"], "invalid_answer")
        self.assertFalse(self.replies.exists())
        self.assertFalse(log.exists())

    def test_batch_status_and_hook_require_all_titles_indices_and_matching_card_owner(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        batch = self.reply_record(schema_version=2)
        for key in ("question_index", "question", "answer"):
            del batch[key]
        first = {"question_index": 0, "question": "Choose?", "answer": "Yes"}
        second = {"question_index": 1, "question": "Choose again?", "answer": "No"}
        wrong_items = [dict(second, question="Wrong title"), dict(second, question_index=2)]
        path = self.replies / (CALL + ".json")
        for wrong in wrong_items:
            with self.subTest(item=wrong):
                self.write_record(path.name, dict(batch, answers=[first, wrong]))
                self.assertFalse(self.status()["pending_questions"][0]["reply_submitted"])
                self.assertEqual(self.finish_hook(self.start_hook(timeout="1")), b"")
        self.write_record(path.name, dict(batch, answers=[first, second]))
        self.append(completion(turn="foreign-turn"))
        self.assertEqual(self.finish_hook(self.start_hook(timeout="1")), b"")

    def test_batch_hook_rechecks_card_owner_after_ack_publication(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        ready, proceed = self.base / "ack-ready", self.base / "ack-proceed"
        hook = self.start_hook(timeout="3", ack_barrier=(ready, proceed))
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        process = self.answer_batch("--answer-item=0=Yes", "--answer-item=1=No")
        self.until(ready.exists, hook)
        self.append(completion(turn="foreign-turn"))
        proceed.touch()
        receipt = self.result(process)
        self.assertEqual(receipt["delivery_mode"], "active_turn_file_only")
        self.assertNotIn("desktop_card_note", receipt)
        self.assertEqual(self.finish_hook(hook), b"")

    def test_printed_standalone_answer_and_watch_preserve_report_path_and_original_baseline(self):
        report = self.base / "handoff report.md"
        original = b"Original fixture report.\n"
        report.write_bytes(original)
        self.open_card()
        paused = self.result(self.watch("--attach-active", "--report-file", str(report)), 9)

        updated = b"Updated while paused.\n"
        report.write_bytes(updated)
        hook = self.start_hook()
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        server, badge_env = self.start_watch_badge()
        children = []
        for kind in ("answer_command", "watch_command"):
            command = shlex.split(paused[kind])
            self.assertIn("--report-file=" + str(report), command)
            self.assertIn("--report-baseline=" + hashlib.sha256(original).hexdigest(), command)
            env = self.env.copy()
            if kind == "answer_command":
                command[command.index("--answer=<ANSWER>")] = "--answer=Yes"
            else:
                command.append("--no-question-pause")
                env.update(badge_env)
            child = subprocess.Popen([*command, "--timeout", "4"], env=env, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)

            def cleanup(process=child):
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

            self.addCleanup(cleanup)
            children.append(child)
        self.until(lambda: server.title.startswith(bridge.SIDEBAR_BADGE_RUNNING), children[-1])
        self.assertTrue(self.finish_hook(hook, delivered=True))
        self.append(event("task_complete", TURN))
        answer, watch = (self.result(child) for child in children)
        self.assertEqual(answer["answer_receipt"]["delivery_mode"], "active_turn_hook")
        for result in (answer, watch):
            self.assertEqual((result["status"], result["turn_id"]), ("task_complete", TURN))
            self.assertEqual((result["report_path"], result["delivery_status"]), (str(report), "verified"))
            self.assertEqual(result["report_digest"]["sha256"], hashlib.sha256(updated).hexdigest())

    def test_printed_standalone_report_is_not_used_by_idle_fallback(self):
        report = self.base / "previous report.md"
        report.write_bytes(b"Previous fixture report.\n")
        self.open_card()
        paused = self.watch_sync("--attach-active", "--report-file", str(report), rc=9)
        self.append(event("task_complete", TURN))
        self.queue_script('''
begin("followup")
item("followup", payload)
emit("task_complete", "followup")
print("Queued message abcd for thread " + thread + ".")
''')
        command = shlex.split(paused["answer_command"])
        command[command.index("--answer=<ANSWER>")] = "--answer=Yes"
        watched = subprocess.run([*command, "--timeout", "3"], env=self.env, capture_output=True,
                                 text=True, timeout=9)
        self.assertEqual(watched.returncode, 0, (watched.stdout, watched.stderr))
        result = json.loads(watched.stdout)
        self.assertEqual((result["turn_id"], result["report_path"], result["delivery_status"]),
                         ("followup", None, "not_applicable"))

    def test_printed_answer_command_preserves_option_shaped_and_multiline_offered_values(self):
        self.append(event("task_started", TURN, START))
        values = ((CALL, "--dry-run"), (OTHER, "Use '案 A'\n& B"))
        for call, answer in values:
            self.append(function_call(call, questions=[{"title": "Choose?", "options": [answer]}]), completion(call))
        self.append(function_call("next-card"), completion("next-card"))
        paused = self.watch_sync("--attach-active", rc=9)
        for (call, answer), next_call in zip(values, (OTHER, "next-card")):
            with self.subTest(call=call):
                self.assertEqual(paused["call_id"], call)
                offered = paused["questions"][0]["options"][0]["label"]
                self.assertEqual(offered, answer)
                command = shlex.split(paused["answer_command"])
                command[command.index("--answer=<ANSWER>")] = "--answer=" + offered
                watched = subprocess.run([*command, "--timeout", "2"], env=self.env, capture_output=True,
                                         text=True, timeout=9)
                self.assertEqual(watched.returncode, 9, (watched.stdout, watched.stderr))
                paused = json.loads(watched.stdout)
                self.assertEqual(paused["call_id"], next_call)
                receipt = paused["answer_receipt"]
                self.assertEqual(receipt["delivery_mode"], "active_turn_file_only")
                self.assertEqual(json.loads(Path(receipt["reply_file"]).read_bytes())["answer"], answer)

    def test_reserved_suffix_and_case_variants_have_isolated_live_hook_sidecars(self):
        self.open_card()
        aliases = (CALL + ".delivered", CALL.upper())
        for call in aliases:
            self.append(function_call(call), completion(call))
        wire = bridge._question_wire()
        base_hook = self.start_hook()
        self.until(lambda: (self.replies / wire.sidecar_name(CALL, "hook")).exists(), base_hook)
        for call in aliases:
            hook = self.start_hook(tool_use_id=call)
            self.until(lambda: (self.replies / wire.sidecar_name(call, "hook")).exists(), hook)
            receipt = self.result(self.answer(call=call))
            self.assertTrue(receipt["hook_acknowledged"])
            output, stderr = hook.communicate(timeout=5)
            self.assertEqual(hook.returncode, 0, stderr)
            context = json.loads(output)["hookSpecificOutput"]["additionalContext"]
            self.assertTrue(context.startswith(f"[CODEX-BRIDGE-QUESTION-REPLY:{call}]"))
            path = Path(receipt["reply_file"])
            self.assertEqual((path.name, json.loads(path.read_bytes())["call_id"]), (wire.sidecar_name(call), call))
            self.assertIsNone(base_hook.poll())
        base = self.result(self.answer())
        self.assertTrue(base["hook_acknowledged"])
        self.finish_hook(base_hook, delivered=True)

    def test_answer_receipt_watch_command_resumes_owning_round_after_later_turn_starts(self):
        records = [function_call(), completion()]
        self.queue_script(f'''
begin({TURN!r})
item({TURN!r}, payload)
with rollout.open("a") as stream:
    for row in {records!r}:
        print(json.dumps(row), file=stream)
print("Queued message aaaa for thread " + thread + ".")
''')
        paused = self.dispatch_sync("--round-id=-review", "--timeout", "3", rc=9)
        receipt = self.answer_sync()
        command = shlex.split(receipt["watch_command"])
        self.assertIn("--resume-inflight", command)
        self.assertEqual(paused["round_id"], "-review")
        self.assertIn("--round-id=-review", command)
        self.assertNotIn("--attach-active", command)
        self.append(event("task_complete", TURN), event("task_started", "later"),
                    function_call(OTHER), completion(OTHER, "later"))
        watched = subprocess.run(
            [*command, "--timeout", "2"], env=self.env, capture_output=True, text=True, timeout=9,
        )
        self.assertEqual(watched.returncode, 0, (watched.stdout, watched.stderr))
        resolved = json.loads(watched.stdout)
        self.assertEqual((resolved["status"], resolved["turn_id"], resolved["round_id"]),
                         ("task_complete", TURN, paused["round_id"]))
        self.assertTrue((self.round_dir.parent / "-review" / "result.json").is_file())
        self.assertFalse(json.loads(self.state_file.read_bytes())["in_flight_rounds"])
        self.assertEqual([card["call_id"] for card in self.status()["pending_questions"]], [OTHER])

    def test_from_offset_skips_large_structured_tool_output_in_either_key_order(self):
        self.append(response("function_call", name="list_records", call_id="ordinary-read", arguments="{}"))
        prefix = self.rollout.read_bytes()
        output = response("function_call_output", call_id="ordinary-read",
                          output=[{"type": "input_text", "text": f"{i:04d}-" + "x" * 1000} for i in range(1100)])
        for sorted_keys in (False, True):
            record = (json.dumps(output, sort_keys=sorted_keys) + "\n").encode()
            self.assertGreater(len(record), bridge.APP_SERVER_LINE_LIMIT)
            self.rollout.write_bytes(prefix + record)
            self.append(event("task_started", TURN, START))
            cursor = self.rollout.stat().st_size
            self.append(event("task_complete", TURN))
            for flags in ((), ("--no-question-pause",)):
                with self.subTest(sorted_keys=sorted_keys, flags=flags):
                    completed = self.watch_sync("--from-offset", str(cursor), *flags)
                    self.assertEqual((completed["status"], completed["turn_id"]), ("task_complete", TURN))

        sorted_output = json.dumps(output, sort_keys=True)
        for case, rejected in (
            ("duplicate header", sorted_output[:-1] + ', "type":"session_meta"}'),
            ("unknown payload", sorted_output.replace('"function_call_output"', '"message"')),
            ("conflicting metadata", sorted_output.replace('"payload": {', '"payload": {'
                 '"thread_id":"fixture-thread","internal_chat_message_metadata_passthrough":{"threadId":"foreign-thread"},')),
            ("malformed output", sorted_output.replace("}, {", "} {", 1)),
        ):
            with self.subTest(case=case):
                self.rollout.write_bytes(prefix + (rejected + "\n").encode())
                refused = self.watch_sync("--from-offset", str(self.rollout.stat().st_size), "--no-question-pause", rc=1)
                self.assertEqual(refused["reason"], "rollout_history_unavailable")

    def test_from_offset_skips_oversized_custom_tool_call_output(self):
        call = "fixture-read"
        metadata = {"turn_id": TURN}
        self.append(event("task_started", TURN, START),
                    response("custom_tool_call", name="exec", call_id=call, status="completed", id="ctc_fixture",
                             input="read fixture", internal_chat_message_metadata_passthrough=metadata))
        prefix = self.rollout.read_bytes()
        output = response("custom_tool_call_output", call_id=call, id="ctco_fixture",
                          internal_chat_message_metadata_passthrough=metadata,
                          output=[{"type": "input_text", "text": "x" * (1024 * 1024)}])
        for sorted_keys in (False, True):
            record = (json.dumps(output, sort_keys=sorted_keys) + "\n").encode()
            self.assertGreater(len(record), bridge.APP_SERVER_LINE_LIMIT)
            self.rollout.write_bytes(prefix + record)
            cursor = self.rollout.stat().st_size
            self.append(event("task_complete", TURN))
            for flags in ((), ("--no-question-pause",)):
                with self.subTest(sorted_keys=sorted_keys, flags=flags):
                    completed = self.watch_sync("--from-offset", str(cursor), *flags)
                    self.assertEqual((completed["status"], completed["turn_id"]), ("task_complete", TURN))

    def test_plain_watch_skips_long_question_free_prefix_with_or_without_question_pause(self):
        record = response("message", role="assistant", content="Ordinary output")
        line = (json.dumps(record) + "\n").encode()
        with self.rollout.open("ab") as stream:
            batch = line * 1024
            for _ in range(128):
                stream.write(batch)
        self.append(event("task_started", "plain", START))
        cursor = self.rollout.stat().st_size
        self.append(event("task_complete", "plain"))
        for flags in ((), ("--no-question-pause",)):
            with self.subTest(flags=flags):
                watched = self.watch_sync("--from-offset", str(cursor), *flags, timeout="1")
                self.assertEqual((watched["status"], watched["turn_id"]), ("task_complete", "plain"))

    def test_plain_watch_pauses_on_verified_new_calls_in_a_turn_open_at_the_cursor(self):
        self.open_card("old-card", "old-turn")
        self.append(event("task_complete", "old-turn"), completion("old-projection", "old-turn"))
        line = b'{"type":"response_item","payload":{"type":"message","role":"assistant","content":"OK"}}\n'
        with self.rollout.open("ab") as stream:
            for _ in range(128):
                stream.write(line * 1024)
        self.append(event("task_started", TURN, START))
        cursor = self.rollout.stat().st_size

        server, badge_env = self.start_watch_badge()
        default = self.watch(**badge_env)
        self.until(lambda: server.title.startswith(bridge.SIDEBAR_BADGE_RUNNING), default)
        questions = [{"title": "Fresh question?", "header": "Fixture", "options": ["First", "Second"]}]
        self.append(function_call("old-card"), completion("old-card"),
                    function_call("old-projection"), completion("old-projection"),
                    function_call("foreign-card", thread_id="foreign-thread"), completion("foreign-card"),
                    function_call(CALL, questions=questions), completion())
        offset = self.watch("--from-offset", str(cursor))
        for child in (default, offset):
            paused = self.result(child, 9)
            self.assertEqual((paused["turn_id"], paused["call_id"]), (TURN, CALL))
            self.assertEqual([card["call_id"] for card in paused["pending_questions"]], [CALL])
            self.assertEqual(paused["questions"][0]["title"], "Fresh question?")
            self.assertEqual(paused["questions"][0]["header"], "Fixture")
            self.assertEqual([option["label"] for option in paused["questions"][0]["options"]], ["First", "Second"])
        opt_out = self.watch_sync("--from-offset", str(cursor), "--no-question-pause", timeout="0.3", rc=3)
        self.assertEqual(opt_out["status"], "timeout")

        with self.rollout.open("r+b") as stream:
            stream.truncate(cursor)
        self.append(event("task_complete", TURN, turnId="conflicting-turn"))
        cursor = self.rollout.stat().st_size
        self.append(function_call(), completion())
        refused = self.watch_sync("--from-offset", str(cursor), timeout="0.3", rc=3)
        self.assertEqual(refused["status"], "timeout")

    def test_attach_long_question_free_prefix_with_or_without_question_pause(self):
        pristine = self.rollout.read_bytes()
        line = (json.dumps(response("message", role="assistant", content="OK")) + "\n").encode()
        batch = line * 1024
        for earlier_text in ("Ordinary output", "request_user_input"):
            with self.subTest(earlier_text=earlier_text):
                self.rollout.write_bytes(pristine)
                self.append(response("message", role="assistant", content=earlier_text))
                with self.rollout.open("ab") as stream:
                    for _ in range(128):
                        stream.write(batch)
                self.open_card()
                watched = self.watch_sync("--attach-active", rc=9)
                self.assertEqual((watched["turn_id"], watched["call_id"]), (TURN, CALL))
                passive = self.watch_sync("--attach-active", "--no-question-pause", timeout="0.3", rc=3)
                self.assertEqual((passive["status"], passive["turn_id"]), ("timeout", TURN))

    def test_attach_with_limited_question_history_ignores_old_calls_and_pauses_on_fresh_calls(self):
        self.append(function_call(), completion("earlier-projection", "earlier"), event("task_started", TURN),
                    completion(), function_call(), completion(),
                    function_call("earlier-projection"), completion("earlier-projection"))
        with mock.patch.object(bridge, "_RECONCILE_RECORDS", 1):
            follower, state = bridge._open_active_turn_watch(self.rollout, self.home, THREAD)
        with contextlib.closing(follower):
            def probe(tracker, turn):
                return tracker.pending(turn)

            self.assertEqual(follower.wait_for_terminal(state, 0.1, 0, question_probe=probe), "timeout")
            self.assertFalse(state.question_tracker.entries)
            self.append(function_call(OTHER), completion(OTHER))
            self.assertEqual(follower.wait_for_terminal(state, 1, 0, question_probe=probe), "question_pending")
            self.assertEqual([entry["call_id"] for entry in state.pending_questions], [OTHER])
            self.append(event("task_complete", TURN))
            self.assertEqual(follower.wait_for_terminal(state, 1, 0, question_probe=probe), "task_complete")
            self.assertEqual(state.terminal_event["payload"]["turn_id"], TURN)

    def test_attach_with_unverifiable_question_prefix_still_follows_the_turn(self):
        with self.rollout.open("ab") as stream:
            stream.write(b'{"type":"response_item","payload":{"name":"request_user_input_async"\n')
        self.open_card()
        watched = self.watch_sync("--attach-active", timeout="0.3", rc=3)
        self.assertEqual((watched["status"], watched["turn_id"]), ("timeout", TURN))

    def test_printed_standalone_commands_quote_option_shaped_project_and_runtime_with_spaces(self):
        runtime = self.base / "runtime with spaces"
        runtime_arg = "--bridges-dir=" + str(runtime)
        project_arg = "--project=-team"
        self.result(self.launch(runtime_arg, "bind", project_arg, "--thread", THREAD, CODEX_BIN="/usr/bin/true"))
        self.open_card()
        pause = self.result(self.launch(runtime_arg, "watch", project_arg, "--attach-active", "--timeout", "1"), 9)
        for key, code, status in (("watch_command", 9, "question_pending"),
                                  ("answer_command", 3, "timeout")):
            with self.subTest(command=key):
                command = shlex.split(pause[key])
                self.assertIn(runtime_arg, command)
                self.assertIn(project_arg, command)
                if key == "answer_command":
                    command[command.index("--answer=<ANSWER>")] = "--answer=Yes"
                watched = subprocess.run([*command, "--timeout", "0.3"], env=self.env, capture_output=True,
                                         text=True, timeout=9)
                self.assertEqual(watched.returncode, code, (watched.stdout, watched.stderr))
                result = json.loads(watched.stdout)
                self.assertEqual((result["status"], result["turn_id"]), (status, TURN))
                if key == "answer_command":
                    reply = runtime / "projects" / "-team" / "question_replies" / (CALL + ".json")
                    self.assertEqual(json.loads(reply.read_bytes())["answer"], "Yes")

    def test_generated_standalone_commands_keep_question_owner_when_a_later_turn_opens(self):
        self.open_card()
        pause = self.watch_sync("--attach-active", rc=9)
        self.open_card(OTHER, "later")
        self.assertEqual(self.watch_sync("--attach-active", rc=9)["call_id"], OTHER)
        command = shlex.split(pause["watch_command"])
        self.assertIn("--attach-active", command)
        self.assertIn("--turn-id=" + TURN, command)
        watched = subprocess.run(
            [*command, "--timeout", "0.8"], env=self.env, capture_output=True, text=True, timeout=9,
        )
        self.assertEqual(watched.returncode, 9, (watched.stdout, watched.stderr))
        card = json.loads(watched.stdout)
        self.assertEqual((card["status"], card["turn_id"], card["call_id"]), ("question_pending", TURN, CALL))
        receipt = self.answer_sync()
        command = shlex.split(receipt["watch_command"])
        watched = subprocess.run(
            [*command, "--timeout", "0.3"], env=self.env, capture_output=True, text=True, timeout=9,
        )
        self.assertEqual(watched.returncode, 3, (watched.stdout, watched.stderr))
        self.assertEqual(json.loads(watched.stdout)["turn_id"], TURN)
        self.append(event("task_complete", TURN))
        for source in (pause, receipt):
            with self.subTest(source=source["status"]):
                watched = subprocess.run(
                    [*shlex.split(source["watch_command"]), "--timeout", "0.8"], env=self.env,
                    capture_output=True, text=True, timeout=9,
                )
                self.assertEqual(watched.returncode, 1, (watched.stdout, watched.stderr))
                error = json.loads(watched.stdout)
                self.assertEqual((error["reason"], error["turn_id"]), ("attach_turn_unavailable", TURN))

    def test_ack_rechecks_marker_unlinked_after_open_or_during_directory_entry_check(self):
        wire = bridge._question_wire()
        marker_name, ack_name = wire.sidecar_name(CALL, "hook"), wire.sidecar_name(CALL, "ack")
        self.replies.mkdir(mode=0o700)
        with bridge._question_reply_dir(self.state_file.parent) as fd:
            for when in ("after_open", "directory_entry"):
                with self.subTest(when=when):
                    submitted_at = wire.timestamp()
                    ack = {"call_id": CALL, "thread_id": THREAD, "turn_id": TURN, "delivered_at": wire.timestamp()}
                    wire.write_json_file(fd, ack_name, ack)
                    wire.write_json_file(fd, marker_name, {"call_id": CALL, "session_id": THREAD, "turn_id": TURN,
                                                           "pid": os.getpid(), "started_at": submitted_at})
                    original_open, original_stat = os.open, os.stat
                    removed = False

                    def remove(path, dir_fd):
                        nonlocal removed
                        if path == marker_name and dir_fd == fd and not removed:
                            os.unlink(marker_name, dir_fd=fd)
                            removed = True

                    def interleave_open(path, *args, **kwargs):
                        child = original_open(path, *args, **kwargs)
                        if when == "after_open":
                            remove(path, kwargs.get("dir_fd"))
                        return child

                    def interleave_stat(path, *args, **kwargs):
                        if when == "directory_entry":
                            remove(path, kwargs.get("dir_fd"))
                        return original_stat(path, *args, **kwargs)

                    with mock.patch.object(os, "open", interleave_open), mock.patch.object(os, "stat", interleave_stat):
                        acknowledged = bridge._wait_question_ack(
                            fd, {"thread_id": THREAD}, {"call_id": CALL, "turn_id": TURN}, submitted_at,
                        )
                    self.assertTrue(removed)
                    self.assertTrue(acknowledged)
                    self.assertEqual(wire.read_json_file(fd, ack_name), ack)

    def test_ack_refuses_present_unsafe_marker_or_ack_retracted_during_cleanup(self):
        wire = bridge._question_wire()
        marker_name, ack_name = wire.sidecar_name(CALL, "hook"), wire.sidecar_name(CALL, "ack")
        self.replies.mkdir(mode=0o700)
        with bridge._question_reply_dir(self.state_file.parent) as fd:
            for case in ("malformed", "symlink", "replacement", "retracted"):
                with self.subTest(case=case):
                    submitted_at = wire.timestamp()
                    wire.write_json_file(fd, ack_name, {"call_id": CALL, "thread_id": THREAD, "turn_id": TURN,
                                                        "delivered_at": wire.timestamp()})
                    marker = {"call_id": CALL, "session_id": THREAD, "turn_id": TURN,
                              "pid": os.getpid(), "started_at": submitted_at}
                    original_stat = os.stat
                    if case == "symlink":
                        os.symlink(ack_name, marker_name, dir_fd=fd)
                    elif case == "malformed":
                        with os.fdopen(os.open(marker_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd),
                                       "wb") as stream:
                            stream.write(b"{")
                    else:
                        wire.write_json_file(fd, marker_name, marker)

                    def interleave(path, *args, **kwargs):
                        if path == marker_name and kwargs.get("dir_fd") == fd:
                            if case == "replacement":
                                os.unlink(marker_name, dir_fd=fd)
                                os.symlink(ack_name, marker_name, dir_fd=fd)
                            elif case == "retracted":
                                with contextlib.suppress(FileNotFoundError):
                                    os.unlink(ack_name, dir_fd=fd)
                                    os.unlink(marker_name, dir_fd=fd)
                        return original_stat(path, *args, **kwargs)

                    watcher = mock.Mock()
                    watcher.wait.return_value = [mock.Mock(invalidated=True)]
                    with mock.patch.object(bridge, "KqueueWatcher", return_value=watcher), mock.patch.object(os, "stat", interleave):
                        acknowledged = bridge._wait_question_ack(
                            fd, {"thread_id": THREAD}, {"call_id": CALL, "turn_id": TURN}, submitted_at,
                        )
                    self.assertFalse(acknowledged)
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(marker_name, dir_fd=fd)

    def test_active_watch_file_only_continues_on_pinned_turn(self):
        self.open_card()
        refused = self.answer_sync("--watch", "--round-id", "round-999", rc=1)
        self.assertEqual(refused["status"], "rejected")
        self.assertFalse(self.replies.exists())
        process = self.answer("--watch", "--timeout", "4")
        self.until(lambda: (self.replies / (CALL + ".json")).exists(), process)
        self.append(event("task_complete", TURN))
        result = self.result(process)
        self.assertEqual((result["status"], result["turn_id"]), ("task_complete", TURN))
        receipt = result["answer_receipt"]
        self.assertEqual(receipt["delivery_mode"], "active_turn_file_only")
        self.assertIn("templates/hooks/README.md", receipt["warnings"][0])
        self.assertNotIn("desktop_card_note", receipt)

    def test_answer_watch_follows_older_open_owner_and_ignores_later_question_and_terminal(self):
        self.open_card()
        self.open_card(OTHER, "later")
        server, badge_env = self.start_watch_badge()
        process = self.answer("--watch", "--timeout", "6", **badge_env)
        self.until(lambda: (self.replies / (CALL + ".json")).exists(), process)
        self.until(lambda: server.title.startswith(bridge.SIDEBAR_BADGE_RUNNING), process)
        self.append(event("task_complete", "later"))
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=0.25)
        self.append(event("task_complete", TURN))
        watched = self.result(process)
        self.assertEqual((watched["status"], watched["turn_id"]), ("task_complete", TURN))
        self.assertEqual(watched["answer_receipt"]["turn_id"], TURN)

    def test_empty_and_null_lifecycle_remain_anonymous_for_status_dispatch_watch_and_answer(self):
        pristine = self.rollout.read_bytes()
        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        for anonymous in ("", None):
            with self.subTest(anonymous=anonymous):
                self.rollout.write_bytes(pristine)
                self.open_card()
                self.append(event("task_complete", TURN))
                offset = self.rollout.stat().st_size
                self.append(event("task_started", anonymous, threadId="foreign-thread"),
                            event("task_started", anonymous, turnId="conflicting-turn"))
                self.assertEqual(self.status()["active_turn_count"], 0)
                self.append(event("task_started", anonymous, START))
                self.assertEqual(self.status()["active_turn_count"], 1)
                preview = self.dispatch_sync("--dry-run", rc=1)
                self.assertEqual(preview["reason"], "active_turn_in_progress")
                answer = self.answer_sync(rc=1)
                self.assertEqual(answer["reason"], "different_active_turn")
                self.assertFalse(log.exists())

                server, badge_env = self.start_watch_badge()
                watched = self.watch("--from-offset", str(offset), timeout="6", **badge_env)
                self.until(lambda: server.title.startswith(bridge.SIDEBAR_BADGE_RUNNING), watched)
                self.append(event("task_complete", anonymous, thread_id="foreign-thread"),
                            event("task_complete", anonymous, turnId="conflicting-turn"))
                with self.assertRaises(subprocess.TimeoutExpired):
                    watched.wait(timeout=0.25)
                self.assertEqual(self.status()["active_turn_count"], 1)
                self.append(event("task_complete", anonymous))
                completed = self.result(watched)
                self.assertEqual((completed["status"], completed["turn_id"]), ("task_complete", None))
                self.assertEqual(self.status()["active_turn_count"], 0)

    def test_later_native_reply_blocks_idle_queue_with_early_or_delayed_projection(self):
        pristine = self.rollout.read_bytes()
        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        for delayed in (False, True):
            with self.subTest(delayed=delayed):
                self.rollout.write_bytes(pristine)
                foreign_hook = marker()
                foreign_hook["payload"]["threadId"] = "foreign-thread"
                correct_hook = marker()
                correct_hook["payload"]["turn_id"] = TURN
                self.append(event("task_started", TURN), function_call())
                if not delayed:
                    self.append(completion())
                self.append(foreign_hook, event("task_started", "early"), manual(turn="early"),
                            event("task_complete", "early"), event("task_complete", TURN),
                            event("task_started", "later"), manual(turn="later"), correct_hook,
                            event("task_complete", "later"))
                if delayed:
                    self.append(completion())
                answer = self.answer_sync(rc=1)
                self.assertEqual((answer["status"], answer["answered_by"]), ("already_answered", "desktop_user"))
                self.assertFalse(log.exists())

    def test_idle_exact_wire_fresh_anchor_and_positive_correlation(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        log = self.queue_script('''
begin("wrong-turn")
item("wrong-turn", "Unrelated")
emit("task_complete", "wrong-turn")
begin("new-turn")
item("new-turn", payload)
emit("task_complete", "new-turn")
print("Queued message abcd for thread " + thread + ".")
''')
        result = self.answer_sync("--watch", "--timeout", "3")
        self.assertEqual((result["status"], result["turn_id"]), ("task_complete", "new-turn"))
        self.assertEqual(result["answer_receipt"]["delivery_mode"], "idle_turn_queue_fallback")
        self.assertEqual(result["queued_message_id"], "abcd")
        self.assertEqual(json.loads(log.read_text()),
                         '<send_user_message_question_reply>\n'
                         '[{"questionItemId":"[\\"request_user_input_async\\",\\"demo-call\\",0]",'
                         '"question":"Choose?","answer":"Yes"}]\n</send_user_message_question_reply>')

    def test_idle_multi_reply_watch_matches_only_the_complete_envelope(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        self.append(event("task_complete", TURN))
        log = self.queue_script("""
opening, encoded, closing = payload.splitlines()
items = json.loads(encoded)
begin("partial-turn")
item("partial-turn", opening + "\\n" + json.dumps(items[:1]) + "\\n" + closing)
item("partial-turn", opening + "\\n" + json.dumps(items[1:]) + "\\n" + closing)
emit("task_complete", "partial-turn")
begin("changed-turn")
items[1]["answer"] = "different"
item("changed-turn", opening + "\\n" + json.dumps(items) + "\\n" + closing)
emit("task_complete", "changed-turn")
item("complete-turn", payload)
begin("complete-turn")
emit("task_complete", "complete-turn")
print("Queued message abcd for thread " + thread + ".")
""")
        items = [{"question_index": 1, "answer": "x = y\nSecond line"}, {"question_index": 0, "answer": "Yes"}]
        proc = self.answer_batch("--answers-json", json.dumps(items), "--watch", "--timeout", "3")
        result = self.result(proc)
        self.assertEqual((result["status"], result["turn_id"], result["queued_message_id"]),
                         ("task_complete", "complete-turn", "abcd"))
        receipt = result["answer_receipt"]
        self.assertEqual(receipt["delivery_mode"], "idle_turn_queue_fallback")
        self.assertNotIn("desktop_card_note", receipt)
        self.assertNotIn("reply_file", receipt)
        expected_titles = [{"question_index": 0, "question": "Choose?"}, {"question_index": 1, "question": "Choose again?"}]
        self.assertEqual(receipt["answered_questions"], expected_titles)
        payload = json.loads(log.read_text())
        wire = bridge._question_wire()
        self.assertEqual(payload.splitlines()[::2], [wire.REPLY_OPEN, wire.REPLY_CLOSE])
        evidence = wire.native_replies(payload)
        self.assertEqual(evidence.calls, {CALL})
        self.assertFalse(evidence.uncertain)
        self.assertEqual(evidence.envelopes, [[
            {"questionItemId": json.dumps([ASYNC, CALL, item["question_index"]], separators=(",", ":")),
             "question": item["question"], "answer": answer}
            for item, answer in zip(expected_titles, ("Yes", "x = y\nSecond line"))
        ]])
        self.assertEqual(self.answer_batch_sync("--answer-item=0=No", rc=1)["status"], "already_answered")
        self.assertEqual(log.read_text().count("\n"), 1)

    def test_idle_batch_reserves_once_and_refuses_replay_without_watch(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        self.append(event("task_complete", TURN))
        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        receipt = self.answer_batch_sync("--answer-item=1=a=b", "--answer-item=0=Yes")
        self.assertEqual(receipt["delivery_mode"], "idle_turn_queue_fallback")
        self.assertNotIn("desktop_card_note", receipt)
        self.assertEqual(self.answer_batch_sync("--answer-item=0=No", "--answer-item=1=No", rc=1)["status"],
                         "already_submitted")
        # Even if the owner is later observed as open again, the queue
        # reservation still excludes a second submission through the hook rail.
        self.append(event("task_started", TURN))
        self.assertEqual(self.answer_batch_sync("--answer-item=0=No", rc=1)["status"], "already_submitted")
        self.assertEqual({p.name for p in self.replies.iterdir()}, {CALL + ".queue.json"})
        self.assertEqual(log.read_text().count("\n"), 1)

    def test_idle_native_preflight_refuses_incomplete_envelopes_before_any_fence(self):
        self.open_card(questions=[{"title": "Choose?"}, {"title": "Choose again?"}])
        self.append(event("task_complete", TURN))
        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        for flags in (("--answer=Yes",), ("--answer-item=0=Yes", "--answer-item=1=No", "--watch")):
            argv = ["answer-question", "--project", "fixture", f"--call-id={CALL}",
                    f"--bridges-dir={self.runtime}", *flags]
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(bridge, "_question_replies_xml", return_value="torn"):
                self.assertEqual(bridge.main(argv), 1)
            self.assertEqual(json.loads(out.getvalue())["reason"], "invalid_native_reply")
            self.assertFalse(self.replies.exists())
            self.assertFalse(log.exists())

    def test_printed_answer_command_follows_new_turn_after_owning_round_settles(self):
        records = [function_call(), completion()]
        log = self.queue_script(f'''
begin({TURN!r})
item({TURN!r}, payload)
with rollout.open("a") as stream:
    for row in {records!r}:
        stream.write(json.dumps(row) + "\\n")
print("Queued message aaaa for thread " + thread + ".")
''')
        paused = self.dispatch_sync("--timeout", "3", rc=9)
        self.assertEqual((paused["turn_id"], paused["round_id"]), (TURN, "round-001"))
        self.append(event("task_complete", TURN))
        self.queue_script('''
begin("new-turn")
item("new-turn", payload)
emit("task_complete", "new-turn")
print("Queued message bbbb for thread " + thread + ".")
''')
        refused = self.answer_sync("--watch", "--round-id", "round-001", rc=1)
        self.assertEqual(refused["reason"], "different_round")
        self.assertEqual(len(log.read_text().splitlines()), 1)
        command = shlex.split(paused["answer_command"])
        command[command.index("--answer=<ANSWER>")] = "--answer=Yes"
        watched = subprocess.run([*command, "--timeout", "3"], env=self.env, capture_output=True,
                                 text=True, timeout=9)
        self.assertEqual(watched.returncode, 0, (watched.stdout, watched.stderr))
        self.assertNotIn("--round-id", command)
        followed = json.loads(watched.stdout)
        self.assertEqual((followed["status"], followed["turn_id"], followed["queued_message_id"]),
                         ("task_complete", "new-turn", "bbbb"))
        self.assertIsNone(followed["round_id"])
        self.assertIsNone(followed["report_path"])
        self.assertEqual(followed["answer_receipt"]["queued_message_id"], "bbbb")
        sent = log.read_text().splitlines()
        self.assertEqual(len(sent), 2)
        self.assertEqual(json.loads(sent[-1]), bridge._question_reply_xml(CALL, 0, "Choose?", "Yes"))

    def test_idle_fallback_watch_correlates_keyed_reply_before_or_after_queue_opening(self):
        pristine = self.rollout.read_bytes()
        statement = 'print("Queued message bbbb for thread " + thread + ".")'
        for reply_first in (False, True):
            with self.subTest(reply_first=reply_first):
                self.rollout.write_bytes(pristine)
                call = "reply-first" if reply_first else "start-first"
                self.open_card(call)
                self.append(event("task_complete", TURN))
                pair = ['begin("followup")', 'item("followup", payload)']
                if reply_first:
                    pair.reverse()
                script = [
                    pair[0],
                    'begin("unrelated")',
                    'item("unrelated", "Ordinary input")',
                    'emit("task_complete", "unrelated")',
                    pair[1],
                    'emit("task_complete", "followup")',
                    statement,
                ]
                log = self.queue_script("\n".join(script))
                before = len(log.read_text().splitlines()) if log.exists() else 0
                watch = self.answer_sync("--watch", "--timeout", "1", call=call)
                self.assertEqual((watch["status"], watch["turn_id"], watch["queued_message_id"]),
                                 ("task_complete", "followup", "bbbb"))
                self.assertEqual(len(log.read_text().splitlines()), before + 1)

    def test_idle_fallback_does_not_reuse_early_reply_after_terminal_or_for_foreign_or_manual_open(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        self.queue_script('''
item("never-opened", payload)
emit("item_completed", "foreign", thread_id="foreign-thread",
     item={"type": "UserMessage", "content": [{"type": "text", "text": payload}]})
begin("foreign")
emit("task_complete", "foreign")
item("conflicting", payload)
emit("task_started", "conflicting", turnId="different-turn", turn_attribution={"turn_trigger": "queue"})
emit("task_complete", "conflicting")
item("manual", payload)
emit("task_started", "manual")
begin("manual")
emit("task_complete", "manual")
item("replayed", payload)
emit("task_complete", "replayed")
begin("replayed")
item("replayed", payload)
emit("task_complete", "replayed")
begin("demo-turn")
item("demo-turn", payload)
emit("task_complete", "demo-turn")
print("Queued message bbbb for thread " + thread + ".")
''')
        watched = self.answer_sync("--watch", "--timeout", "0.6", rc=3)
        self.assertEqual((watched["status"], watched["turn_id"]), ("timeout", None))

    def test_idle_fallback_rejects_exact_reply_correlated_to_two_queue_openings(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        log = self.queue_script('''
item("first", payload)
begin("first")
item("second", payload)
begin("second")
emit("task_complete", "first")
emit("task_complete", "second")
print("Queued message bbbb for thread " + thread + ".")
''')
        watched = self.answer_sync("--watch", "--timeout", "1", rc=1)
        self.assertEqual(watched["status"], "error")
        self.assertIn("more than one queued turn", watched["note"])
        self.assertEqual(len(log.read_text().splitlines()), 1)

    def test_idle_fallback_attributes_anonymous_abort_only_to_a_proven_turn(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        self.queue_script('''
begin("new-turn")
item("new-turn", payload)
emit("turn_aborted", None)
print("Queued message bbbb for thread " + thread + ".")
''')
        result = self.answer_sync("--watch", "--timeout", "1", rc=4)
        self.assertEqual((result["status"], result["turn_id"]), ("turn_aborted", "new-turn"))
        self.assertEqual(self.status()["active_turn_count"], 0)

    def test_idle_fallback_does_not_attribute_anonymous_abort_with_competing_openings(self):
        for index, competing in enumerate(("other-turn", None)):
            with self.subTest(competing=competing):
                # Clear the unresolved synthetic timeline between independent cases.
                self.rollout.write_bytes(self.rollout.read_bytes().splitlines(keepends=True)[0])
                call = f"fixture-competing-{index}"
                self.open_card(call)
                self.append(event("task_complete", TURN))
                self.queue_script(f'''
begin("new-turn")
item("new-turn", payload)
begin({competing!r})
emit("turn_aborted", None)
print("Queued message bbbb for thread " + thread + ".")
''')
                result = self.answer_sync("--watch", "--timeout", "0.5", call=call, rc=3)
                self.assertEqual((result["status"], result["turn_id"]), ("timeout", "new-turn"))
                self.assertEqual(self.status()["active_turn_count"], 1)

    def test_idle_watch_does_not_select_unrelated_turn_on_queue_disappearance(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        self.queue_script('''
begin("other-turn")
item("other-turn", "Unrelated input")
emit("task_complete", "other-turn")
print("Queued message abcd for thread " + thread + ".")
''')
        result = self.answer_sync("--watch", "--timeout", "0.7", rc=3)
        self.assertEqual(result["status"], "timeout")
        self.assertIsNone(result["turn_id"])
        self.assertEqual(result["answer_receipt"]["queued_message_id"], "abcd")

    def test_proven_foreign_anonymous_abort_leaves_bound_question_available(self):
        prefix = self.rollout.read_bytes()
        for fields in ({"thread_id": "foreign-thread"}, {"threadId": "foreign-thread"},
                       {"internal_chat_message_metadata_passthrough": {"thread_id": "foreign-thread"}}):
            with self.subTest(fields=fields):
                self.rollout.write_bytes(prefix)
                self.open_card()
                self.append(event("turn_aborted", None, **fields))
                status = self.status()
                self.assertEqual(status["active_turn_count"], 1)
                self.assertEqual([card["call_id"] for card in status["pending_questions"]], [CALL])
                paused = self.watch_sync("--attach-active", rc=9)
                self.assertEqual((paused["turn_id"], paused["call_id"]), (TURN, CALL))
                receipt = self.answer_sync()
                self.assertEqual((receipt["turn_id"], receipt["delivery_mode"]), (TURN, "active_turn_file_only"))
                reply = Path(receipt["reply_file"])
                self.assertEqual(json.loads(reply.read_bytes())["answer"], "Yes")
                reply.unlink()

        self.rollout.write_bytes(prefix)
        self.open_card()
        cursor = self.rollout.stat().st_size
        self.append(event("turn_aborted", None, thread_id=THREAD))
        status = self.status()
        self.assertEqual((status["active_turn_count"], status["pending_questions"]), (0, []))
        stopped = self.watch_sync("--from-offset", str(cursor), rc=4)
        self.assertEqual(stopped["status"], "turn_aborted")

    def test_conflicting_terminal_identity_cannot_close_card_or_enable_queue(self):
        terminals = (
            event("task_complete", TURN, thread_id="foreign-thread"),
            event("task_complete", TURN, turnId="different-turn"),
            event("turn_aborted", None, thread_id="foreign-thread", turnId=TURN),
            event("turn_aborted", None, thread_id="foreign-thread", threadId=THREAD),
        )
        for terminal in terminals:
            with self.subTest(terminal=terminal):
                self.rollout.write_bytes(self.rollout.read_bytes().splitlines(keepends=True)[0])
                self.open_card()
                self.append(terminal)
                queue = self.queue_script('raise SystemExit("Unexpected enqueue")')
                answer = self.answer_sync(rc=1)
                self.assertEqual(answer["reason"], "unverified_question_turn")
                status = self.status()
                self.assertEqual((status["active_turn_count"], status["pending_questions"]), (1, []))
                self.assertFalse(queue.exists())
                self.assertFalse(self.replies.exists())

    def test_fallback_watch_ignores_terminals_with_conflicting_thread_or_turn_ids(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        self.queue_script('''
begin("next")
item("next", payload)
emit("task_complete", "next", thread_id="foreign-thread")
emit("task_complete", "next", turnId="different-turn")
print("Queued message bbbb for thread " + thread + ".")
''')
        watch = self.answer_sync("--watch", "--timeout", "0.6", rc=3)
        self.assertEqual((watch["status"], watch["turn_id"]), ("timeout", "next"))

    def test_fallback_watch_correlates_exact_parsed_reply_within_keyed_multipart_message(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        self.queue_script('''
begin("wrong-turn")
item("wrong-turn", payload.replace('"answer":"Yes"', '"answer":"Other"'))
emit("task_complete", "wrong-turn")
begin("next")
emit("item_completed", "next", item={"type": "UserMessage", "content": [
    {"type": "text", "text": "Environment context"},
    {"type": "text", "text": "Reply context " + payload},
]})
emit("task_complete", "next")
print("Queued message bbbb for thread " + thread + ".")
''')
        watch = self.answer_sync("--watch", "--timeout", "2")
        self.assertEqual((watch["status"], watch["turn_id"]), ("task_complete", "next"))

    def test_idle_queue_reservation_blocks_replay_for_accepted_or_ambiguous_submission(self):
        for index, behavior in enumerate(('print("Queued message abcd for thread " + thread + ".")', 'pass')):
            with self.subTest(behavior=behavior):
                turn, call = f"fixture-turn-{index}", f"fixture-call-{index}"
                self.open_card(call, turn)
                self.append(event("task_complete", turn))
                log = self.queue_script(behavior)
                self.answer_sync(call=call, rc=int(index != 0))
                self.assertEqual(self.answer_sync(call=call, rc=1)["status"], "already_submitted")
        self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_idle_queue_explicit_refusal_releases_reservation_for_retry(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        log = self.queue_script('print("rejected", file=sys.stderr)\nsys.exit(1)')
        refused = self.answer_sync(rc=1)
        self.assertEqual(refused["reason"], "queue_rejected")
        fence = self.replies / (CALL + ".queue.json")
        self.assertFalse(fence.exists())
        self.queue_script('print("Queued message abcd for thread " + thread + ".")')
        self.assertEqual(self.answer_sync()["queued_message_id"], "abcd")
        self.assertEqual(json.loads(fence.read_bytes())["state"], "accepted")
        self.assertEqual(len(log.read_text().splitlines()), 2)

    def test_idle_queue_refusal_with_possible_acceptance_keeps_reservation(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        native = bridge._question_reply_xml(CALL, 0, "Choose?", "Yes")
        queued = json.dumps({"input": [{"text": "Environment context"}, {"text": native}]})
        live._seed_queue_db(self.home, [("demo-queue-item", THREAD, queued, 1)])
        log = self.queue_script('print("rejected", file=sys.stderr)\nsys.exit(1)')
        refused = self.answer_sync(rc=1)
        self.assertEqual(refused["reason"], "queue_outcome_unknown")
        self.assertEqual(self.answer_sync(rc=1)["status"], "already_submitted")
        self.assertEqual(len(log.read_text().splitlines()), 1)

    def test_idle_queue_retains_fence_for_multipart_or_torn_queue_reply(self):
        for index, torn in enumerate((False, True)):
            with self.subTest(torn=torn):
                self.rollout.write_bytes(self.rollout.read_bytes().splitlines(keepends=True)[0])
                call = f"fixture-queued-{index}"
                self.open_card(call)
                self.append(event("task_complete", TURN))
                native = bridge._question_reply_xml(call, 0, "Choose?", "Yes")
                parts = [{"type": "text", "text": part} for part in native.splitlines()]
                body = json.dumps({"input": parts})
                queued = body[:-1] + ', "input":[]}' if torn else body
                live._seed_queue_db(self.home, [("fixture-queue-row", THREAD, queued, 1)])
                log = self.queue_script('print("rejected", file=sys.stderr)\nsys.exit(1)')
                self.assertEqual(self.answer_sync(call=call, rc=1)["reason"], "queue_outcome_unknown")
                self.assertEqual(self.answer_sync(call=call, rc=1)["status"], "already_submitted")
                self.assertEqual(len(log.read_text().splitlines()), index + 1)

    def test_idle_queue_retains_fence_for_late_or_uninspectable_native_reply(self):
        wire = bridge._question_wire()
        for index, prefix in enumerate(("x" * wire.ENVELOPE_LIMIT,
                                        bridge._question_reply_xml(OTHER, 0, "Choose?", "Yes") * wire.MAX_ENVELOPES)):
            with self.subTest(index=index):
                self.rollout.write_bytes(self.rollout.read_bytes().splitlines(keepends=True)[0])
                call = f"fixture-long-{index}"
                self.open_card(call)
                self.append(event("task_complete", TURN))
                native = prefix + bridge._question_reply_xml(call, 0, "Choose?", "Yes")
                queued = json.dumps([{"type": "text", "text": native}])
                live._seed_queue_db(self.home, [("demo-queue-item", THREAD, queued, 1)])
                log = self.queue_script('print("rejected", file=sys.stderr)\nsys.exit(1)')
                self.assertEqual(self.answer_sync(call=call, rc=1)["reason"], "queue_outcome_unknown")
                self.assertEqual(self.answer_sync(call=call, rc=1)["status"], "already_submitted")
                self.assertEqual(len(log.read_text().splitlines()), index + 1)

    def test_idle_preexisting_active_reply_and_different_active_turn_refused(self):
        self.open_card()
        self.write_record(CALL + ".json", self.reply_record())
        self.append(event("task_complete", TURN))
        log = self.queue_script('raise SystemExit("Unexpected enqueue")')
        self.assertEqual(self.answer_sync(rc=1)["status"], "already_submitted")
        self.append(event("task_started", "other-turn"))
        result = self.answer_sync(rc=1)
        self.assertEqual(result["reason"], "different_active_turn")
        self.assertFalse(log.exists())

    def test_unknown_owner_is_not_eligible_for_fallback(self):
        self.append(function_call(), completion(turn="unknown-turn"))
        log = self.queue_script('raise SystemExit("Unexpected enqueue")')
        self.assertEqual(self.answer_sync(rc=1)["reason"], "unverified_question_turn")
        self.assertFalse(log.exists())

    def test_symlink_reply_directory_and_fifo_sidecar_refuse_without_blocking(self):
        self.open_card()
        other = self.base / "other"
        other.mkdir(mode=0o700)
        self.replies.symlink_to(other, target_is_directory=True)
        self.assertEqual(self.answer_sync(rc=1)["status"], "rejected")
        self.assertEqual(list(other.iterdir()), [])
        self.replies.unlink()
        self.replies.mkdir(mode=0o700)
        os.mkfifo(self.replies / (CALL + ".json"), mode=0o600)
        self.assertFalse(self.status()["pending_questions"][0]["reply_submitted"])
        self.assertEqual(self.answer_sync(rc=1)["status"], "rejected")

    def test_unbound_hook_has_no_side_effects(self):
        self.open_card()
        self.assertEqual(self.finish_hook(self.start_hook(session_id="ordinary-session")), b"")
        self.assertFalse(self.replies.exists())

    def test_hook_suppresses_manual_or_terminal_already_in_transcript(self):
        self.open_card()
        self.append(manual())
        self.assertEqual(self.finish_hook(self.start_hook()), b"")
        self.assertFalse(self.replies.exists())
        self.append(event("task_complete", TURN))
        self.assertEqual(self.finish_hook(self.start_hook()), b"")

    def test_hook_manual_or_terminal_on_same_wakeup_wins_over_reply(self):
        for suppression in (manual(), event("task_complete", TURN), event("turn_aborted", TURN)):
            with self.subTest(event=suppression["payload"]["type"]):
                pristine = self.rollout.read_bytes().splitlines(keepends=True)[0]
                self.rollout.write_bytes(pristine)
                self.open_card()
                hook = self.start_hook()
                self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
                # Publish the transcript record and reply in one wake cycle.
                hook.send_signal(signal.SIGSTOP)
                self.append(suppression)
                self.write_record(CALL + ".json", self.reply_record())
                hook.send_signal(signal.SIGCONT)
                self.assertEqual(self.finish_hook(hook), b"")
                (self.replies / (CALL + ".json")).unlink()

    def test_hook_waits_for_partial_record_and_checks_completed_content(self):
        normal = response("message", role="assistant", content="Working")
        for record in (normal, manual(), event("task_complete", TURN)):
            with self.subTest(record=record["payload"]["type"]):
                self.rollout.write_bytes(self.rollout.read_bytes().splitlines(keepends=True)[0])
                self.open_card()
                hook = self.start_hook()
                marker_path = self.replies / (CALL + ".hook.json")
                ack_path = self.replies / (CALL + ".delivered.json")
                self.until(marker_path.exists, hook)
                encoded = (json.dumps(record) + "\n").encode()
                with self.rollout.open("ab", buffering=0) as stream:
                    stream.write(encoded[:12])
                    self.write_record(CALL + ".json", self.reply_record())
                    with self.assertRaises(subprocess.TimeoutExpired):
                        hook.wait(timeout=0.25)
                    self.assertTrue(marker_path.exists())
                    self.assertFalse(ack_path.exists())
                    stream.write(encoded[12:])
                delivered = record == normal
                result = self.finish_hook(hook, delivered=delivered)
                if delivered:
                    context = json.loads(result)["hookSpecificOutput"]["additionalContext"]
                    self.assertIn("Answer: Yes", context)
                    ack_path.unlink()
                (self.replies / (CALL + ".json")).unlink()

    def test_hook_honors_late_manual_reply_and_envelope_cutoff_in_large_context(self):
        wire = bridge._question_wire()
        texts = (("x" * wire.ENVELOPE_LIMIT, True),
                 (bridge._question_reply_xml(OTHER, 0, "Choose?", "Yes") * wire.MAX_ENVELOPES, True),
                 ("x" * (wire.ENVELOPE_LIMIT * 3), False))
        for prefix, has_reply in texts:
            with self.subTest(has_reply=has_reply, prefix_length=len(prefix)):
                self.rollout.write_bytes(self.rollout.read_bytes().splitlines(keepends=True)[0])
                self.open_card()
                hook = self.start_hook()
                self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
                text = prefix + (manual()["payload"]["message"] if has_reply else "")
                self.append(event("user_message", TURN, message=text))
                self.write_record(CALL + ".json", self.reply_record(answer="No"))
                self.finish_hook(hook, delivered=not has_reply)
                for name in (CALL + ".json", CALL + ".delivered.json"):
                    (self.replies / name).unlink(missing_ok=True)

    def test_hook_distinguishes_peer_and_foreign_aborts_from_possible_own_aborts(self):
        prefix = self.rollout.read_bytes()
        peer = "peer-turn"
        metadata = "internal_chat_message_metadata_passthrough"
        cases = (
            ("peer snake", event("turn_aborted", peer), True),
            ("peer camel", event("turn_aborted", None, turnId=peer), True),
            ("peer metadata", event("turn_aborted", None, **{metadata: {"turn_id": peer}}), True),
            ("foreign thread", event("turn_aborted", None, threadId="foreign-thread"), True),
            ("foreign metadata", event("turn_aborted", None, **{metadata: {"thread_id": "foreign-thread"}}), True),
            ("own snake", event("turn_aborted", TURN), False),
            ("own camel", event("turn_aborted", None, turnId=TURN), False),
            ("own metadata", event("turn_aborted", None, **{metadata: {"turn_id": TURN}}), False),
            ("anonymous", event("turn_aborted", None), False),
            ("conflicting thread", event("turn_aborted", None, threadId="foreign-thread", thread_id=THREAD), False),
            ("conflicting turn", event("turn_aborted", peer, turnId=TURN), False),
        )
        for case, record, delivers in cases:
            with self.subTest(case=case):
                self.rollout.write_bytes(prefix)
                self.append(event("task_started", peer))
                self.open_card()
                hook = self.start_hook()
                marker = self.replies / (CALL + ".hook.json")
                self.until(marker.exists, hook)
                self.append(record)
                if delivers:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        hook.wait(timeout=0.1)
                    self.assertTrue(marker.exists())
                self.write_record(CALL + ".json", self.reply_record())
                output = self.finish_hook(hook, delivered=delivers)
                if delivers:
                    self.assertIn("Answer: Yes", json.loads(output)["hookSpecificOutput"]["additionalContext"])
                (self.replies / (CALL + ".json")).unlink()
                (self.replies / (CALL + ".delivered.json")).unlink(missing_ok=True)

    def test_hook_suppresses_unprovable_matching_terminal_boundary(self):
        for fields in ({"thread_id": "foreign-thread"}, {"turnId": "different-turn"}):
            with self.subTest(fields=fields):
                self.rollout.write_bytes(self.rollout.read_bytes().splitlines(keepends=True)[0])
                self.open_card()
                hook = self.start_hook()
                self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
                self.append(event("task_complete", TURN, **fields))
                self.write_record(CALL + ".json", self.reply_record())
                self.assertEqual(self.finish_hook(hook), b"")
                (self.replies / (CALL + ".json")).unlink()

    def test_hook_invalidated_transcript_and_foreign_turn(self):
        self.open_card()
        hook = self.start_hook()
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        self.append(event("task_complete", "foreign-turn"))
        self.assertIsNone(hook.poll())
        previous = self.rollout.with_suffix(".previous")
        self.rollout.rename(previous)
        self.rollout.write_bytes(previous.read_bytes())
        self.write_record(CALL + ".json", self.reply_record())
        self.assertEqual(self.finish_hook(hook), b"")

    def test_hook_bad_sidecar_mode_identity_fifo_and_symlink(self):
        self.open_card()
        for case in ("mode", "thread", "turn", "call", "fifo", "symlink"):
            with self.subTest(case=case):
                self.replies.mkdir(mode=0o700, exist_ok=True)
                reply = self.replies / (CALL + ".json")
                if case == "fifo":
                    os.mkfifo(reply, mode=0o600)
                elif case == "symlink":
                    reply.symlink_to(self.state_file)
                else:
                    mismatch = {"thread": "thread_id", "turn": "turn_id", "call": "call_id"}.get(case)
                    self.write_record(reply.name, self.reply_record(**({mismatch: "foreign"} if mismatch else {})),
                                      0o644 if case == "mode" else 0o600)
                self.assertEqual(self.finish_hook(self.start_hook(timeout="1")), b"")
                reply.unlink()

    def test_hook_scans_large_rollout_incrementally_and_rejects_oversized_record(self):
        record = response("message", role="assistant", content="x" * (64 * 1024))
        self.append(*[record] * 40)
        self.open_card()
        hook = self.start_hook()
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        for _ in range(3):
            self.append(record)
        self.write_record(CALL + ".json", self.reply_record())
        self.finish_hook(hook, delivered=True)
        (self.replies / (CALL + ".delivered.json")).unlink()
        self.append(response("message", role="assistant", content="x" * (1024 * 1024)))
        self.assertEqual(self.finish_hook(self.start_hook()), b"")

    def test_known_oversized_tool_output_allows_status_attach_answer_and_hook(self):
        self.append(event("task_started", "previous", START),
                    response("function_call", name="read_document", call_id="doc-read", arguments="{}",
                             turnId="previous", threadId=THREAD),
                    response("function_call_output", call_id="doc-read", output="page text\n" * 110000,
                             internal_chat_message_metadata_passthrough={"threadId": THREAD, "turnId": "previous"}),
                    event("task_complete", "previous"))
        self.open_card()
        self.assertEqual([entry["call_id"] for entry in self.status()["pending_questions"]], [CALL])
        self.assertEqual(self.result(self.watch("--attach-active"), 9)["call_id"], CALL)
        hook = self.start_hook()
        self.until(lambda: (self.replies / (CALL + ".hook.json")).exists(), hook)
        answer = self.result(self.answer())
        self.assertEqual(answer["delivery_mode"], "active_turn_hook")
        self.finish_hook(hook, delivered=True)

    def test_unknown_or_contradictory_oversized_tool_output_remains_unverifiable(self):
        for fields in ({}, {"internal_chat_message_metadata_passthrough": {"threadId": "foreign-thread"}}):
            with self.subTest(fields=fields):
                self.rollout.write_bytes(self.rollout.read_bytes().splitlines(keepends=True)[0])
                self.open_card()
                if fields:
                    self.append(response("function_call", name="read_document", call_id="doc-read", arguments="{}"))
                self.append(response("function_call_output", call_id="doc-read", output="x" * (1024 * 1024), **fields))
                self.assertIsNone(self.status()["pending_questions"])
                self.assertEqual(self.result(self.answer(), 1)["status"], "rejected")
                self.assertEqual(self.finish_hook(self.start_hook()), b"")

    def test_active_reply_checks_serialized_size_before_write_and_accepts_16_kib(self):
        self.open_card()
        wire = bridge._question_wire()
        too_large = '"' * 8192
        refused = self.answer_sync(answer=too_large, rc=1)
        self.assertEqual((refused["reason"], refused["reply_limit_bytes"]), ("reply_too_large", 16384))
        self.assertIn("Shorten the answer", refused["note"])
        self.assertFalse(self.replies.exists())
        remaining = wire.REPLY_LIMIT - len(wire.encode_reply_json(self.reply_record(answer="")))
        boundary_answer = '"' * (remaining // 2) + "a" * (remaining % 2)
        result = self.answer_sync(answer=boundary_answer)
        data = Path(result["reply_file"]).read_bytes()
        self.assertEqual(len(data), wire.REPLY_LIMIT)
        self.assertEqual(json.loads(data)["answer"], boundary_answer)

    def test_active_batch_limit_counts_serialized_utf8_and_escaping(self):
        self.open_card(questions=[{"title": "选择"}, {"title": "Continue?"}])
        wire = bridge._question_wire()
        batch = self.reply_record(schema_version=2, answers=[
            {"question_index": 0, "question": "选择", "answer": "界" * 2700},
            {"question_index": 1, "question": "Continue?", "answer": ""},
        ])
        for key in ("question_index", "question", "answer"):
            del batch[key]
        remaining = wire.REPLY_LIMIT - len(wire.encode_reply_json(batch))
        boundary = '"' * (remaining // 2) + "z" * (remaining % 2)
        common = "--answer-item=0=" + batch["answers"][0]["answer"]
        receipt = self.answer_batch_sync(common, "--answer-item=1=" + boundary + "z", rc=1)
        self.assertEqual(receipt["reason"], "reply_too_large")
        self.assertFalse(self.replies.exists())
        receipt = self.answer_batch_sync(common, "--answer-item=1=" + boundary)
        self.assertEqual(len(Path(receipt["reply_file"]).read_bytes()), wire.REPLY_LIMIT)
        self.assertNotIn("desktop_card_note", receipt)

    def test_idle_batch_limit_counts_native_utf8_and_includes_one_item_batches(self):
        self.open_card(questions=[{"title": "选择"}, {"title": "Continue?"}])
        self.append(event("task_complete", TURN))
        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        wire = bridge._question_wire()
        quote_answer = '"' * 8192
        for mode in (("--answer-item=0=" + quote_answer,),
                     ("--answers-json=" + json.dumps([{"question_index": 0, "answer": quote_answer}]),)):
            receipt = self.answer_batch_sync(*mode, rc=1)
            self.assertEqual(receipt["reason"], "reply_too_large")
            self.assertFalse(self.replies.exists())
            self.assertFalse(log.exists())
        items = [{"question_index": 0, "question": "选择", "answer": "界" * 2700},
                 {"question_index": 1, "question": "Continue?", "answer": ""}]
        remaining = wire.REPLY_LIMIT - len(bridge._question_replies_xml(CALL, items).encode("utf-8"))
        boundary = '"' * (remaining // 2) + "z" * (remaining % 2)
        common = "--answer-item=0=" + items[0]["answer"]
        receipt = self.answer_batch_sync(common, "--answer-item=1=" + boundary + "z", rc=1)
        self.assertEqual(receipt["reason"], "reply_too_large")
        self.assertFalse(self.replies.exists())
        self.assertFalse(log.exists())
        self.answer_batch_sync(common, "--answer-item=1=" + boundary)
        self.assertEqual(len(json.loads(log.read_text()).encode("utf-8")), wire.REPLY_LIMIT)

    def test_idle_native_wire_keeps_independent_8_kib_answer_limit(self):
        self.open_card()
        self.append(event("task_complete", TURN))
        log = self.queue_script('print("Queued message bbbb for thread " + thread + ".")')
        answer = '"' * 8192
        self.assertEqual(self.answer_sync(answer=answer)["delivery_mode"], "idle_turn_queue_fallback")
        native = json.loads(log.read_text())
        self.assertEqual(bridge._question_wire().native_replies(native).envelopes[0][0]["answer"], answer)
        self.assertFalse((self.replies / (CALL + ".json")).exists())

    def test_hook_clears_ack_when_final_transcript_validation_raises(self):
        self.open_card()
        record = self.reply_record()
        self.write_record(CALL + ".json", record)
        run = HOOK_CODE["run"]
        real_write = run.__globals__["write_json_file"]

        def invalidate_after_ack(fd, name, payload, **kwargs):
            real_write(fd, name, payload, **kwargs)
            if name.endswith(".delivered.json"):
                self.rollout.write_bytes(b"")

        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), mock.patch.dict(run.__globals__, write_json_file=invalidate_after_ack):
            with self.assertRaisesRegex(ValueError, "transcript changed"):
                run(self.runtime, {"session_id": THREAD, "turn_id": TURN, "transcript_path": str(self.rollout),
                                   "hook_event_name": "PostToolUse", "tool_name": ASYNC, "tool_use_id": CALL}, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertFalse((self.replies / (CALL + ".delivered.json")).exists())
        self.assertFalse((self.replies / (CALL + ".hook.json")).exists())

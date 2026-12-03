"""Workflow profile and read-only dispatch acceptance through the bridge CLI."""

import contextlib
import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import threading
import unicodedata
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from _loader import PACKAGE_DIR, bridge
from test_bridge import _seed_queue_db, _seed_state_db


def profile_record(name, text):
    return {"name": name, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "text": text}


def tree_image(root):
    image = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        payload = (
            os.readlink(path) if stat.S_ISLNK(info.st_mode) else
            path.read_bytes() if stat.S_ISREG(info.st_mode) else None
        )
        image[path.relative_to(root)] = (
            info.st_mode, info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns, payload,
        )
    return image


class DispatchProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.codex = self.base / "codex"
        self.codex.mkdir()
        self.runtime = self.base / "runtime"
        self.repo = self.base / "workspace"
        self.repo.mkdir()
        self.tid = str(uuid.uuid4())
        self.queue_id = str(uuid.uuid4())
        self.rollout = self.codex / "sessions" / f"rollout-fixture-{self.tid}.jsonl"
        self.rollout.parent.mkdir()
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": self.tid}}) + "\n", encoding="utf-8")
        _seed_state_db(self.codex, [(self.tid, "Fixture chat", str(self.rollout), str(self.repo))])
        _seed_queue_db(self.codex, [])
        self.slot = self.runtime / "projects" / "batch"
        self.state = self.slot / "state.json"
        self.results = self.slot / "rounds"
        self.profiles = self.runtime / "profiles"
        self.bound()

    def invoke(self, command, *options, queue=None, lsof=None):
        out, err = io.StringIO(), io.StringIO()
        dry = command == "dispatch" and "--dry-run" in options
        forbidden = []
        calls = []

        def launch(argv, **kwargs):
            calls.append(argv)
            if argv[0] == "lsof" and lsof is not None:
                return lsof
            if len(argv) > 1 and argv[:2] == ["/usr/bin/true", "queue"] and queue is not None and not dry:
                return queue(argv)
            raise AssertionError(f"Unexpected subprocess: {argv[:2]}")

        def guard(target, name, stack):
            forbid = mock.patch.object(target, name, side_effect=AssertionError(f"Preview called {name}"))
            forbidden.append(stack.enter_context(forbid))

        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            stack.enter_context(mock.patch.object(bridge.subprocess, "run", side_effect=launch))
            popen = stack.enter_context(mock.patch.object(
                bridge.subprocess, "Popen", side_effect=AssertionError("Unexpected child process"),
            ))
            if dry:
                for name in (
                    "find_codex_binary", "_probe_codex_cli", "capture_git_head",
                    "_write_json_atomic", "_write_state_unlocked", "_write_task_atomic", "RolloutFollower",
                ):
                    guard(bridge, name, stack)
                guard(Path, "mkdir", stack)
                guard(Path, "write_bytes", stack)
                guard(Path, "write_text", stack)
            else:
                stack.enter_context(mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"))
                stack.enter_context(mock.patch.object(bridge, "capture_git_head", return_value=None))
            rc = bridge.main([
                "--bridges-dir", str(self.runtime), "--codex-home", str(self.codex),
                command, "--project", "batch", *options,
            ])
        popen.assert_not_called()
        for effect in forbidden:
            effect.assert_not_called()
        for argv in calls:
            if argv[0] == "lsof":
                self.assertIsNotNone(lsof)
                self.assertEqual(argv, ["lsof", "-t", str(self.codex / "thread-writer-locks" / f"{self.tid}.lock")])
            else:
                self.assertIsNotNone(queue)
                self.assertFalse(dry)
                self.assertEqual(argv[:4], ["/usr/bin/true", "queue", "--thread", self.tid])
        return SimpleNamespace(rc=rc, stdout=out.getvalue(), stderr=err.getvalue(), calls=calls)

    def accepted(self, argv):
        return subprocess.CompletedProcess(argv, 0, f"Queued message {self.queue_id} for thread {self.tid}.\n", "")

    def json_ok(self, result):
        self.assertEqual(result.rc, 0, result.stderr)
        return json.loads(result.stdout)

    def bound(self, *options, repo=None):
        return self.json_ok(self.invoke("bind", "--thread", self.tid, "--repo", str(repo or self.repo), *options))

    def prepare(self, *options):
        return self.json_ok(self.invoke("prepare-round", "--task-text", "Fixture task", *options))

    def live(self, *options, queue=None):
        return self.invoke("dispatch", "--no-wait", *options, queue=queue or self.accepted)

    def dry(self, *options, json_output=True, **context):
        before = tree_image(self.base)
        result = self.invoke("dispatch", "--dry-run", *(("--json",) if json_output else ()), *options, **context)
        self.assertEqual(tree_image(self.base), before)
        return result

    def install_profile(self, name, data):
        self.profiles.mkdir(exist_ok=True)
        path = self.profiles / f"{name}.md"
        path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
        return path

    def round_meta(self, rid):
        return self.results / rid / "round_meta.json"

    @staticmethod
    def receipt_read(path):
        return json.loads(path.read_bytes())

    @staticmethod
    def receipt_write(path, data):
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def append_rollout(self, *payloads):
        with self.rollout.open("ab") as stream:
            for payload in payloads:
                event = {"type": "event_msg", "timestamp": "2026-01-01T00:00:00Z", "payload": payload}
                stream.write(json.dumps(event).encode("utf-8") + b"\n")

    def active_rollout_replacement(self):
        replacement = self.base / "replacement.jsonl"
        record = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "resumed"}}
        replacement.write_bytes(self.rollout.read_bytes() + json.dumps(record).encode("utf-8") + b"\n")
        return replacement

    def assert_readonly_rejection(self, command, *options, contains=None):
        before = tree_image(self.base)
        result = self.invoke(command, *options)
        self.assertNotEqual(result.rc, 0, result.stdout)
        if contains:
            self.assertIn(contains, result.stderr.lower())
        self.assertEqual(tree_image(self.base), before)
        return result

    def assert_dry_rejection(self, *options, contains=None, **context):
        result = self.dry(*options, **context)
        self.assertNotEqual(result.rc, 0, result.stdout)
        if contains:
            self.assertIn(contains, result.stderr.lower())

    def test_builtins_ignore_user_profile_files_and_default_prompt_stays_exact(self):
        self.install_profile("default", b"\xff")
        self.install_profile("pr-review-loop", "Shadow fixture")
        a = self.prepare("--profile", "default")
        b = self.prepare("--profile", "pr-review-loop")
        self.assertEqual(self.receipt_read(self.round_meta(a["round_id"]))["profile"], profile_record("default", ""))
        builtin = (PACKAGE_DIR / "templates" / "profiles" / "pr-review-loop.md").read_text(encoding="utf-8")
        self.assertEqual(self.receipt_read(self.round_meta(b["round_id"]))["profile"], profile_record("pr-review-loop", builtin))
        preview = self.json_ok(self.dry("--round-id", a["round_id"]))
        marker, body = preview["message"].split("\n", 1)
        self.assertRegex(marker, r"^\[AGY-BRIDGE-RUN:batch:round-\d+:[0-9a-f]{8}\]$")
        self.assertEqual(body, bridge.MODE_PROMPTS["impl"].format(task_path=a["task_path"], report_path=a["report_path"]))

    def test_custom_profile_pins_exact_utf8_bom_newlines_and_literal_markdown(self):
        literal = "$" + "{HOME}"
        source = f"\ufeff# 工具流程\r\nUse {literal} and " + "{{PROJECT}} as literal examples.\n"
        self.install_profile("workspace-flow", source)
        made = self.prepare("--profile", "workspace-flow")
        metadata = self.round_meta(made["round_id"])
        self.assertEqual(self.receipt_read(metadata)["profile"], profile_record("workspace-flow", source))
        self.assertEqual((metadata.parent / "task.md").read_bytes(), b"Fixture task")
        preview = self.json_ok(self.dry("--round-id", made["round_id"]))
        self.assertEqual(preview["profile"], profile_record("workspace-flow", source))
        self.assertIn(str(metadata), preview["message"])
        self.assertIn("profile.text", preview["message"])
        self.assertNotIn(source, preview["message"])
        self.assertNotIn(literal, preview["message"])

    def test_profile_accepts_64k_and_rejects_larger_content_before_any_write(self):
        exact = ("工" * (65536 // 3) + "x" * (65536 % 3)).encode("utf-8")
        self.assertEqual(len(exact), 65536)
        self.install_profile("limit", exact)
        made = self.prepare("--profile", "limit")
        self.assertEqual(self.receipt_read(self.round_meta(made["round_id"]))["profile"]["sha256"], hashlib.sha256(exact).hexdigest())
        self.install_profile("limit", exact + b"x")
        self.assert_readonly_rejection("prepare-round", "--profile", "limit", "--task-text", "do not write")
        self.assert_readonly_rejection("dispatch", "--profile", "limit", "--task-text", "do not write")

    def test_invalid_custom_profile_text_or_file_type_changes_no_runtime_files(self):
        for name, data in (
            ("empty", b""), ("whitespace", "  \r\n"), ("bom", "\ufeff\n"), ("invisible", "\u200b\u200d"),
            ("bad-utf8", b"\xff\xfe"),
        ):
            self.install_profile(name, data)
            with self.subTest(profile=name):
                self.assert_readonly_rejection("prepare-round", "--profile", name, "--task-text", "do not write")
        outside = self.base / "outside.md"
        outside.write_text("Outside source", encoding="utf-8")
        (self.profiles / "symlink.md").symlink_to(outside)
        (self.profiles / "directory.md").mkdir()
        for name in ("symlink", "directory", "missing"):
            with self.subTest(profile=name):
                self.assert_readonly_rejection("dispatch", "--profile", name, "--task-text", "do not write")
        restricted = self.install_profile("unreadable", "Protected fixture")
        read_fd = os.open

        def open_profile(path, flags, *args, **kwargs):
            if path == restricted.name and kwargs.get("dir_fd") is not None:
                raise PermissionError("Fixture access denied")
            return read_fd(path, flags, *args, **kwargs)

        with mock.patch.object(bridge.os, "open", side_effect=open_profile):
            self.assert_readonly_rejection("dispatch", "--profile", "unreadable", "--task-text", "do not write")
        self.assertFalse(self.results.exists())

    def test_profile_identifiers_reject_traversal_controls_and_case_unicode_aliases(self):
        self.install_profile("flow", "Case witness")
        source = self.install_profile("café", "Unicode witness")
        actual = next(path.stem for path in self.profiles.iterdir() if unicodedata.normalize("NFC", path.stem) == source.stem)
        nfc, nfd = (unicodedata.normalize(form, actual) for form in ("NFC", "NFD"))
        unicode_alias = nfd if actual == nfc else nfc
        for name in (
            "../flow", "path/flow", "path\\flow", "..", ".flow", "flow.", " flow", "flow ", "flow\0",
            "flow\nnext", "Flow", unicode_alias, "Default", "PR-REVIEW-LOOP",
        ):
            with self.subTest(profile=name):
                self.assert_readonly_rejection("prepare-round", "--profile", name)
        self.assertEqual(self.prepare("--profile", actual)["round_id"], "round-001")

    def test_default_profile_persists_and_explicit_round_choice_wins(self):
        one = self.install_profile("one", "Project default")
        self.install_profile("two", "Explicit selection")
        self.assertEqual(self.bound("--default-profile", "one")["state"]["default_profile"], "one")
        normal = self.prepare()
        override = self.prepare("--profile", "two")
        self.assertEqual(self.receipt_read(self.round_meta(normal["round_id"]))["profile"]["name"], "one")
        self.assertEqual(self.receipt_read(self.round_meta(override["round_id"]))["profile"]["name"], "two")
        preview = self.json_ok(self.dry("--task-text", "Inline with bound default"))
        self.assertEqual(preview["profile"]["name"], "one")
        override = self.json_ok(self.dry("--profile", "two", "--task-text", "Explicit preview selection"))
        self.assertEqual(override["profile"]["name"], "two")
        self.assertEqual(self.invoke("unbind").rc, 0)
        self.assertEqual(self.receipt_read(self.state)["default_profile"], "one")
        one.unlink()
        self.assertEqual(self.bound()["state"]["default_profile"], "one")
        self.assertEqual(self.json_ok(self.dry("--round-id", normal["round_id"]))["profile"]["text"], "Project default")
        self.assert_readonly_rejection("bind", "--thread", self.tid, "--default-profile", "missing")

    def test_load_rejects_unsafe_persisted_default_profile_name(self):
        state = self.receipt_read(self.state)
        for value in ("../profile", "Default", None, {"unexpected": "object"}):
            with self.subTest(value=value):
                self.receipt_write(self.state, {**state, "default_profile": value})
                self.assert_dry_rejection("--task-text", "Not valid")

    def test_prepared_profile_ignores_later_edits_and_conflicting_selector(self):
        path = self.install_profile("flow", "Pinned first value")
        made = self.prepare("--profile", "flow")
        rid = made["round_id"]
        before = self.receipt_read(self.round_meta(rid))["profile"]
        path.write_text("Changed external profile", encoding="utf-8")
        self.assert_readonly_rejection("prepare-round", "--round-id", rid, "--profile", "default", contains="profile")
        self.assert_dry_rejection("--round-id", rid, "--profile", "default", contains="profile")
        self.assert_readonly_rejection("dispatch", "--round-id", rid, "--profile", "default", contains="profile")
        path.unlink()
        changed_task = self.prepare("--round-id", rid, "--profile", "flow")
        self.assertEqual(changed_task["round_id"], rid)
        self.assertEqual(self.receipt_read(self.round_meta(rid))["profile"], before)
        seen = []

        def queue(argv):
            seen.append(argv[argv.index("--message") + 1])
            return self.accepted(argv)

        self.assertEqual(self.live("--round-id", rid, queue=queue).rc, 0)
        self.assertIn(str(self.round_meta(rid)), seen[0])
        self.assertNotIn("Changed external profile", seen[0])

    def test_dispatch_fails_on_malformed_or_tampered_profile_snapshot(self):
        self.install_profile("flow", "Original")
        made = self.prepare("--profile", "flow")
        rid = made["round_id"]
        path = self.round_meta(rid)
        meta = self.receipt_read(path)
        original = meta["profile"]
        invalid = [
            None, {**original, "text": "Tampered"}, {**original, "sha256": "a" * 63},
            {**original, "name": "../flow"}, profile_record("default", "Unwanted instructions"),
        ]
        for pin in invalid:
            with self.subTest(pin=pin):
                self.receipt_write(path, {**meta, "profile": pin})
                self.assert_dry_rejection("--round-id", rid, "--task-text", "do not write")
                self.assert_readonly_rejection("dispatch", "--round-id", rid, "--task-text", "do not write")

    def test_legacy_metadata_absent_profile_pins_implicit_default_despite_binding_override(self):
        self.install_profile("overridden", "Project default for new rounds")
        made = self.prepare()
        rid = made["round_id"]
        path = self.round_meta(rid)
        meta = self.receipt_read(path)
        meta.pop("profile")
        self.receipt_write(path, meta)
        self.bound("--default-profile", "overridden")
        preview = self.json_ok(self.dry("--round-id", rid, "--raw-message", "exact literal"))
        self.assertEqual(preview["profile"], profile_record("default", ""))
        self.assertEqual(preview["message"].split("\n", 1)[1], "exact literal")
        self.assert_dry_rejection("--round-id", rid, "--profile", "overridden", contains="profile")
        self.assertEqual(self.live("--round-id", rid, "--raw-message", "exact literal").rc, 0)

    def test_pre_profile_rejected_receipt_retries_with_implicit_default(self):
        rid = "round-077"
        meta = self.round_meta(rid)
        meta.parent.mkdir(parents=True)
        # A pre-profile unprepared dispatch wrote only its receipt and project state.
        self.receipt_write(meta.with_name("dispatch.json"), {
            "project": "batch", "round_id": rid, "phase": "rejected", "dispatch_seq": 3,
            "run_token": f"batch:{rid}:ab12cd34", "thread_id": self.tid,
            "mode": "custom", "batch_id": None, "report_path": str(meta.with_name("report.md")),
            "task_path": None, "rollout_path": str(self.rollout), "repo_path": str(self.repo),
            "codex_home": str(self.codex), "queued_message_id": None, "target_turn_id": None,
        })
        self.receipt_write(self.state, {**self.receipt_read(self.state), "dispatch_seq": 3, "round_seq": 77})
        self.assertFalse(meta.exists())
        self.bound("--default-profile", "pr-review-loop")
        options = ("--round-id", rid, "--mode", "custom", "--raw-message", "Retry the same literal")
        preview = self.json_ok(self.dry(*options))
        self.assertEqual(preview["profile"], profile_record("default", ""))
        self.assertEqual(preview["message"].split("\n", 1)[1], "Retry the same literal")
        self.assert_dry_rejection(*options, "--profile", "pr-review-loop", contains="profile")
        self.assertFalse(meta.exists())
        self.assertEqual(self.live(*options).rc, 0)
        self.assertEqual(self.receipt_read(meta)["profile"], profile_record("default", ""))
        self.assertEqual(self.json_ok(self.dry("--task-text", "Fresh request"))["profile"]["name"], "pr-review-loop")

    def test_nondefault_profile_refuses_a_raw_message_in_each_entry_point(self):
        self.install_profile("flow", "User instructions")
        made = self.prepare("--profile", "flow")
        self.assert_dry_rejection("--round-id", made["round_id"], "--raw-message", "literal", contains="raw-message")
        self.assert_readonly_rejection("dispatch", "--round-id", made["round_id"], "--raw-message", "literal", contains="raw-message")
        for raw in ("", "literal"):
            with self.subTest(raw=raw):
                self.assert_dry_rejection("--profile", "flow", "--raw-message", raw, contains="raw-message")
                self.assert_readonly_rejection("dispatch", "--profile", "flow", "--raw-message", raw, contains="raw-message")
        read_only = self.prepare("--mode", "review")
        self.assert_dry_rejection("--round-id", read_only["round_id"], "--raw-message", "literal", contains="read-only")

    def test_unprepared_dispatch_writes_pin_before_intent_and_retry_reuses_it(self):
        source = self.install_profile("flow", "Pin before first intent")
        rid = "round-009"
        location = self.round_meta(rid)
        publish = bridge._write_json_atomic
        at_intent = []

        def interrupted(path, data, *args, **kwargs):
            if path.name == "dispatch.json" and data.get("phase") == "intent":
                at_intent.append(self.receipt_read(location)["profile"])
                raise OSError("Fixture interruption before intent")
            return publish(path, data, *args, **kwargs)

        with mock.patch.object(bridge, "_write_json_atomic", side_effect=interrupted):
            failed = self.invoke("dispatch", "--round-id", rid, "--task-text", "Fixture retry", "--profile", "flow")
        self.assertNotEqual(failed.rc, 0)
        self.assertEqual(at_intent, [profile_record("flow", "Pin before first intent")])
        self.assertFalse((location.parent / "dispatch.json").exists())
        source.write_text("Wrong new value", encoding="utf-8")
        outcome = self.live("--round-id", rid, "--task-text", "Fixture retry")
        self.assertEqual(outcome.rc, 0, outcome.stderr)
        self.assertEqual(self.receipt_read(location)["profile"], at_intent[0])
        self.assertEqual(self.receipt_read(location.parent / "dispatch.json")["phase"], "queued")

    @staticmethod
    def refused(argv):
        return subprocess.CompletedProcess(
            argv, 2, "", "error: unexpected argument '--bad-flag' found\n\nUsage: codex queue [OPTIONS]\n",
        )

    def test_default_raw_retry_on_dispatch_pinned_read_only_mode_keeps_legacy_behavior(self):
        rid = "round-017"
        request = ("--round-id", rid, "--mode", "design", "--raw-message", "Literal fixture")
        failed = self.live(*request, queue=self.refused)
        self.assertNotEqual(failed.rc, 0)
        self.assertEqual(self.receipt_read(self.round_meta(rid).parent / "dispatch.json")["phase"], "rejected")
        retry = (*request, "--batch-id", "new-batch")
        preview = self.json_ok(self.dry(*retry))
        self.assertEqual(preview["message"].split("\n", 1)[1], "Literal fixture")
        self.assertIsNone(preview["task_path"])
        self.assertEqual(preview["batch_id"], "new-batch")
        self.assertEqual(self.json_ok(self.live(*retry))["dispatch"]["batch_id"], "new-batch")

    def test_preview_and_live_serialize_identical_named_and_provisional_envelopes(self):
        self.install_profile("scope", "# Scoped fixture")
        for explicit in (("--round-id", "round-008"), ()):
            with self.subTest(explicit=explicit), mock.patch.object(bridge.uuid, "uuid4", return_value=uuid.UUID(int=9)):
                options = (*explicit, "--task-text", "Inline fixture", "--profile", "scope", "--rework", "--batch-id", "batch-01")
                proposed = self.json_ok(self.dry(*options))
                self.assertTrue(proposed["dry_run"])
                self.assertEqual(proposed["round_provisional"], not explicit)
                self.assertTrue(proposed["run_token_provisional"])
                self.assertEqual(proposed["thread_id"], self.tid)
                self.assertEqual(proposed["project"], "batch")
                self.assertEqual(proposed["repo_path"], str(self.repo))
                self.assertEqual((proposed["mode"], proposed["batch_id"]), ("impl", "batch-01"))
                self.assertTrue(proposed["rework"])
                actual = self.live(*options)
                dispatch = self.json_ok(actual)["dispatch"]
                self.assertEqual(proposed["round_id"], dispatch["round_id"])
                self.assertEqual(proposed["task_path"], dispatch["task_path"])
                self.assertEqual(proposed["report_path"], dispatch["report_path"])
                self.assertEqual(self.receipt_read(self.round_meta(dispatch["round_id"]))["profile"], proposed["profile"])
                argv = actual.calls[0]
                self.assertEqual(proposed["message"].encode("utf-8"), argv[argv.index("--message") + 1].encode("utf-8"))
        plain = self.dry("--task-text", "", json_output=False)
        self.assertEqual(plain.rc, 0, plain.stderr)
        self.assertIn("[AGY-BRIDGE-RUN:", plain.stdout)
        self.assertIn("provisional", plain.stdout.lower())

    def test_preview_enforces_mode_batch_repo_and_archive_fences(self):
        made = self.prepare("--mode", "design", "--batch-id", "locked-batch")
        rid = made["round_id"]
        self.assert_dry_rejection("--round-id", rid, "--mode", "review", contains="locked mode")
        self.assert_dry_rejection("--round-id", rid, "--batch-id", "other", contains="locked batch")
        moved = self.base / "different-repo"
        moved.mkdir()
        self.bound(repo=moved)
        self.assert_dry_rejection("--round-id", rid, contains="prepared for repo")
        override = self.json_ok(self.dry("--round-id", rid, "--allow-repo-mismatch"))
        self.assertEqual(override["repo_path"], str(moved))
        archived = self.slot / "archive" / "round-019"
        archived.mkdir(parents=True)
        self.assert_dry_rejection("--round-id", archived.name, "--task-text", "No new round", contains="archived")

    def test_legacy_file_only_task_preserves_mode_and_inferred_repo_guard(self):
        recorded = self.repo
        moved = self.base / "different-repo"
        moved.mkdir()
        rid = "round-008"
        task = self.round_meta(rid).with_name("task.md")
        task.parent.mkdir(parents=True)
        tick = chr(96)
        task.write_text(f"# 任务\n\n- **目标仓库**：{tick}{recorded}{tick}\n\n## 范围\nFixture\n", encoding="utf-8")
        self.bound(repo=moved)
        self.assert_dry_rejection("--round-id", rid, "--allow-repo-mismatch", contains="explicit")
        attempt = self.live("--round-id", rid, "--mode", "impl", "--allow-repo-mismatch", queue=self.refused)
        self.assertNotEqual(attempt.rc, 0)
        self.assertEqual(self.receipt_read(self.round_meta(rid))["repo_path"], str(recorded))
        self.assertEqual(self.receipt_read(task.with_name("dispatch.json"))["repo_path"], str(moved))
        self.assert_dry_rejection("--round-id", rid, "--mode", "impl", contains="prepared for repo")

    def test_preview_enforces_rework_quota_and_unbound_state_without_inline_writes(self):
        self.bound("--max-auto-loops", "0")
        options = ("--task-text", "Must stay in memory", "--rework", "--batch-id", "batch-01")
        self.assert_dry_rejection(*options, contains="circuit breaker")
        self.assert_readonly_rejection("dispatch", *options, contains="circuit breaker")
        self.assertFalse(self.results.exists())
        self.assertEqual(self.invoke("unbind").rc, 0)
        self.assert_dry_rejection("--task-text", "Must stay in memory", contains="unbound")

    def test_active_dispatch_rejects_keyless_openings_and_pending_null_aborts(self):
        initial = self.rollout.read_bytes()
        cases = (
            ([{"type": "task_started"}], 1, "2026-01-01T00:00:00Z", [], 0),
            ([{"type": "task_started", "turn_id": "z"}, {"type": "task_started", "turn_id": "a"},
              {"type": "turn_aborted", "turn_id": None}], 2, None, ["a", "z"], 1),
        )
        for events, count, started_at, candidates, pending in cases:
            with self.subTest(events=events):
                self.rollout.write_bytes(initial)
                self.append_rollout(*events)
                result = self.assert_readonly_rejection("dispatch", "--task-text", "Fixture", "--json")
                self.assertEqual((result.rc, result.stderr, result.calls), (1, "", []))
                rejection = json.loads(result.stdout)
                self.assertEqual(rejection["reason"], "active_turn_in_progress")
                self.assertEqual(rejection["active_turn_count"], count)
                self.assertIsNone(rejection["active_turn_id"])
                self.assertEqual(rejection["active_turn_started_at"], started_at)
                self.assertEqual(rejection["active_turns"], candidates)
                self.assertEqual(rejection["pending_null_abort_count"], pending)

    def test_active_dispatch_preview_refuses_unless_explicitly_allowed(self):
        self.append_rollout({"type": "task_started", "turn_id": "fixture-active"})
        for json_output in (False, True):
            with self.subTest(json_output=json_output):
                options = ("--task-text", "Preview fixture")
                result = self.dry(*options, json_output=json_output)
                self.assertEqual((result.rc, result.calls), (1, []))
                if json_output:
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(json.loads(result.stdout)["reason"], "active_turn_in_progress")
                else:
                    self.assertEqual(result.stdout, "")
                    self.assertIn("fixture-active", result.stderr)
                    self.assertIn("watch --project batch --attach-active", result.stderr)
                preview = self.dry(*options, "--allow-queue-while-active", json_output=json_output)
                self.assertEqual((preview.rc, preview.stderr, preview.calls), (0, "", []))
                self.assertIn("AGY-BRIDGE-RUN", preview.stdout)

    def test_active_dispatch_opt_in_preserves_the_pre_dispatch_boundary(self):
        self.append_rollout(
            {"type": "task_started", "turn_id": "z"},
            {"type": "task_started", "turn_id": "a"},
            {"type": "turn_aborted", "turn_id": None},
        )
        boundary = self.rollout.stat().st_size
        with self.rollout.open("ab") as stream:
            stream.write(b'{"type":"event_msg","payload":{"type":"task_started","turn_id":"partial"}}')
        result = self.live("--task-text", "Queue intentionally", "--allow-queue-while-active", "--json")
        receipt = self.json_ok(result)["dispatch"]
        self.assertEqual(len(result.calls), 1)
        self.assertEqual(receipt["queued_message_id"], self.queue_id)
        self.assertEqual(receipt["start_offset"], boundary)
        self.assertEqual(receipt["pre_active_turns"], ["a", "z"])
        self.assertEqual(receipt["pre_pending_null_aborts"], [{
            "candidates": ["a", "z"],
            "event": {"type": "event_msg", "timestamp": "2026-01-01T00:00:00Z",
                      "payload": {"type": "turn_aborted", "turn_id": None}},
        }])

    def test_active_dispatch_allows_prior_completed_aborted_and_errored_turns(self):
        initial = self.rollout.read_bytes()
        for terminal in (
            {"type": "task_complete"},
            {"type": "turn_aborted", "reason": "interrupted"},
            {"type": "task_complete", "error": {"code": "fixture_limit", "message": "Fixture error"}},
        ):
            with self.subTest(terminal=terminal):
                self.rollout.write_bytes(initial)
                self.append_rollout({"type": "task_started", "turn_id": "previous"}, {**terminal, "turn_id": "previous"})
                result = self.live("--task-text", "Fixture after terminal", "--json")
                self.assertEqual(self.json_ok(result)["dispatch"]["pre_active_turns"], [])
                self.assertEqual(len(result.calls), 1)

    def test_active_dispatch_allows_closed_anonymous_turn_with_empty_start_id(self):
        self.append_rollout({"type": "task_started", "turn_id": ""}, {"type": "task_complete"})
        result = self.live("--task-text", "Fixture after anonymous terminal", "--json")
        self.assertEqual(self.json_ok(result)["dispatch"]["queued_message_id"], self.queue_id)
        self.assertEqual(len(result.calls), 1)

    def test_active_dispatch_allows_resolved_abort_with_empty_id_or_escaped_terminal(self):
        initial = self.rollout.read_bytes()
        cases = (
            ({"type": "task_started", "turn_id": ""}, {"type": "task_complete"},
             {"type": "task_started", "turn_id": "a"}, {"type": "turn_aborted"}),
            ({"type": "task_started", "turn_id": "a"}, {"type": "task_started", "turn_id": "b"},
             {"type": "turn_aborted"}, {"type": "task_complete", "turn_id": "a"}),
        )
        for index, events in enumerate(cases):
            with self.subTest(events=events):
                self.rollout.write_bytes(initial)
                self.append_rollout(*events)
                if index == 1:
                    self.rollout.write_bytes(self.rollout.read_bytes().replace(b"task_complete", br"task\u005fcomplete"))
                options = ("--task-text", "Fixture after resolved abort")
                self.json_ok(self.dry(*options))
                result = self.live(*options, "--json")
                self.assertEqual(self.json_ok(result)["dispatch"]["queued_message_id"], self.queue_id)
                self.assertEqual(len(result.calls), 1)

    def test_active_dispatch_preserves_prepared_rework_and_allows_retry(self):
        self.bound("--max-auto-loops", "1")
        rid = self.prepare("--mode", "impl", "--batch-id", "rework")["round_id"]
        self.append_rollout({"type": "task_started", "turn_id": "fixture-active"})
        options = ("--round-id", rid, "--rework", "--task-text", "Updated fixture task", "--json")
        result = self.assert_readonly_rejection("dispatch", *options)
        self.assertEqual((result.rc, result.calls), (1, []))
        self.assertEqual(json.loads(result.stdout)["reason"], "active_turn_in_progress")
        self.assertFalse(self.round_meta(rid).with_name("dispatch.json").exists())

        self.append_rollout({"type": "task_complete", "turn_id": "fixture-active"})
        receipt = self.json_ok(self.live(*options))["dispatch"]
        state = self.receipt_read(self.state)
        self.assertEqual(state["batch_rework_tokens"], {"rework": [receipt["run_token"]]})
        self.assertEqual(state["batch_loops"], {"rework": 1})
        self.assertEqual(self.round_meta(rid).with_name("task.md").read_text(), "Updated fixture task")

    def test_active_dispatch_does_not_reconcile_an_orphan_receipt_until_allowed(self):
        before = self.state.read_bytes()
        orphan = self.json_ok(self.live("--task-text", "First fixture", "--rework", "--json"))["dispatch"]
        self.state.write_bytes(before)
        self.append_rollout({"type": "task_started", "turn_id": "fixture-active"})
        options = ("--task-text", "Second fixture", "--json")
        for mode in ((), ("--dry-run",)):
            result = self.assert_readonly_rejection("dispatch", *options, *mode)
            self.assertEqual((result.rc, result.calls), (1, []))
            self.assertEqual(json.loads(result.stdout)["reason"], "active_turn_in_progress")

        self.append_rollout({"type": "task_complete", "turn_id": "fixture-active"})
        new = self.json_ok(self.live(*options))["dispatch"]
        state = self.receipt_read(self.state)
        self.assertEqual(new["dispatch_seq"], orphan["dispatch_seq"] + 1)
        self.assertEqual(set(state["in_flight_rounds"]), {orphan["round_id"], new["round_id"]})
        self.assertEqual(state["batch_rework_tokens"], {"default": [orphan["run_token"]]})

    def test_active_dispatch_scans_the_fingerprinted_fd_at_the_complete_line_boundary(self):
        self.append_rollout({"type": "task_started", "turn_id": "fixture-active"})
        boundary = self.rollout.stat().st_size
        original_inode = self.rollout.stat().st_ino
        with self.rollout.open("ab") as stream:
            stream.write(b'{"type":"event_msg","payload":{"type":"task_complete","turn_id":"fixture-active"}')
        fingerprint = bridge.compute_fd_fingerprint
        moved = self.rollout.with_suffix(".previous")

        def rotate(fd, offset):
            self.assertEqual((os.fstat(fd).st_ino, offset), (original_inode, boundary))
            self.rollout.rename(moved)
            self.rollout.write_text("{}\n", encoding="utf-8")
            with moved.open("ab") as stream:
                stream.write(b"}\n")
            return fingerprint(fd, offset)

        before = tree_image(self.runtime)
        with mock.patch.object(bridge, "compute_fd_fingerprint", side_effect=rotate) as compute:
            result = self.invoke("dispatch", "--task-text", "Fixture", "--json")
        self.assertEqual((result.rc, result.calls), (1, []))
        self.assertEqual(json.loads(result.stdout)["active_turn_id"], "fixture-active")
        compute.assert_called_once()
        self.assertEqual(tree_image(self.runtime), before)

    def test_active_dispatch_rejects_replacement_of_the_scanned_idle_rollout(self):
        initial = self.rollout.read_bytes()
        fingerprint = bridge.compute_fd_fingerprint

        def rotate(fd, offset):
            original_inode = os.fstat(fd).st_ino
            replacement.replace(self.rollout)
            self.assertNotEqual(self.rollout.stat().st_ino, original_inode)
            return fingerprint(fd, offset)

        for flags in (("--dry-run",), ()):
            with self.subTest(flags=flags):
                self.rollout.write_bytes(initial)
                replacement = self.active_rollout_replacement()
                before = tree_image(self.runtime)
                with mock.patch.object(bridge, "compute_fd_fingerprint", side_effect=rotate):
                    result = self.invoke("dispatch", "--task-text", "Fixture", *flags, queue=self.accepted)
                self.assertEqual((result.rc, result.stdout, result.calls), (1, "", []))
                self.assertIn("Rollout path changed", result.stderr)
                self.assertEqual(tree_image(self.runtime), before)

    def test_active_dispatch_detects_a_turn_started_during_read_only_preparation(self):
        initial = self.rollout.read_bytes()
        digest = bridge.stat_file_digest

        for replace in (False, True):
            with self.subTest(replace=replace):
                self.rollout.write_bytes(initial)
                replacement = self.active_rollout_replacement()

                def start_turn(path):
                    if replace:
                        replacement.replace(self.rollout)
                    else:
                        self.append_rollout({"type": "task_started", "turn_id": "resumed"})
                    return digest(path)

                before = tree_image(self.runtime)
                with mock.patch.object(bridge, "stat_file_digest", side_effect=start_turn):
                    result = self.live("--task-text", "Fixture", "--json")
                self.assertEqual((result.rc, result.stderr, result.calls), (1, "", []))
                self.assertEqual(json.loads(result.stdout)["active_turn_id"], "resumed")
                self.assertEqual(tree_image(self.runtime), before)

    def test_active_dispatch_releases_rework_if_rollout_is_replaced_after_reservation(self):
        self.bound("--max-auto-loops", "1")
        rid = self.prepare("--mode", "impl", "--batch-id", "rework")["round_id"]
        replacement = self.active_rollout_replacement()
        write_state = bridge._write_state_unlocked

        def rotate_after_intent(root, project, state):
            path = write_state(root, project, state)
            if replacement.exists():
                replacement.replace(self.rollout)
            return path

        options = ("--round-id", rid, "--rework", "--json")
        with mock.patch.object(bridge, "_write_state_unlocked", side_effect=rotate_after_intent):
            result = self.live(*options)
        self.assertEqual((result.rc, result.stdout, result.calls), (1, "", []))
        state = self.receipt_read(self.state)
        self.assertEqual(state["batch_rework_tokens"], {"rework": []})
        self.assertEqual(state["batch_loops"], {"rework": 0})
        self.assertEqual(state["in_flight_rounds"], {})
        receipt = self.receipt_read(self.round_meta(rid).with_name("dispatch.json"))
        self.assertEqual(receipt["phase"], "rejected")
        self.assertIn("before queueing", receipt["queue_error"])

        self.append_rollout({"type": "task_complete", "turn_id": "resumed"})
        retry = self.live(*options)
        self.assertEqual(self.json_ok(retry)["dispatch"]["queued_message_id"], self.queue_id)
        self.assertEqual(len(retry.calls), 1)

    def test_active_dispatch_checks_turns_appended_after_reservation_before_queueing(self):
        initial = self.rollout.read_bytes()
        write_state = bridge._write_state_unlocked
        cases = (
            ({"type": "task_started", "turn_id": "resumed"}, False, False),
            ({"type": "task_started"}, False, False),
            ({"type": "task_started", "turn_id": "resumed"}, True, False),
            ({"type": "task_started", "turn_id": "resumed"}, False, True),
        )
        for index, (opening, opt_in, closed) in enumerate(cases):
            with self.subTest(opening=opening, opt_in=opt_in, closed=closed):
                self.rollout.write_bytes(initial)
                batch = f"fixture-batch-{index}"
                rid = self.prepare("--mode", "impl", "--batch-id", batch)["round_id"]
                inode = self.rollout.stat().st_ino
                events_written = False

                def append_after_intent(root, project, state):
                    nonlocal events_written
                    path = write_state(root, project, state)
                    if not events_written and state["in_flight_rounds"][rid]["phase"] == "intent":
                        self.append_rollout(opening)
                        if closed:
                            self.append_rollout({"type": "task_complete", "turn_id": "resumed"})
                        self.assertEqual(self.rollout.stat().st_ino, inode)
                        events_written = True
                    return path

                options = ("--allow-queue-while-active",) if opt_in else ()
                with mock.patch.object(bridge, "_write_state_unlocked", side_effect=append_after_intent):
                    result = self.live("--round-id", rid, "--rework", "--json", *options)
                self.assertTrue(events_written)
                if opt_in or closed:
                    self.assertEqual(self.json_ok(result)["dispatch"]["queued_message_id"], self.queue_id)
                    self.assertEqual(len(result.calls), 1)
                else:
                    self.assertEqual((result.rc, result.stderr, result.calls), (1, "", []))
                    rejection = json.loads(result.stdout)
                    self.assertEqual(rejection["reason"], "active_turn_in_progress")
                    self.assertEqual(rejection["active_turn_id"], opening.get("turn_id"))
                    self.assertIn("reservation was rejected", rejection["detail"])
                    self.assertEqual(rejection["attach_command"], "bridge.py watch --project batch --attach-active --json")
                    receipt = self.receipt_read(self.round_meta(rid).with_name("dispatch.json"))
                    self.assertEqual(receipt["phase"], "rejected")
                    self.assertIn("--attach-active", receipt["queue_error"])
                    state = self.receipt_read(self.state)
                    self.assertNotIn(rid, state["in_flight_rounds"])
                    self.assertEqual(state["batch_rework_tokens"][batch], [])
                    self.assertEqual(state["batch_loops"][batch], 0)

    def test_active_dispatch_fails_closed_on_read_errors_and_malformed_complete_lines(self):
        read = os.pread
        inode = self.rollout.stat().st_ino

        def fail_history_read(fd, size, offset):
            if os.fstat(fd).st_ino == inode and mock_scan.called:
                raise OSError("Fixture rollout read error")
            return read(fd, size, offset)

        scan = bridge._scan_open_rollout_turns
        with mock.patch.object(bridge, "_scan_open_rollout_turns", wraps=scan) as mock_scan:
            with mock.patch.object(bridge.os, "pread", side_effect=fail_history_read):
                self.assert_readonly_rejection("dispatch", "--task-text", "Fixture", contains="read error")
                self.assert_dry_rejection("--task-text", "Fixture", contains="read error")
        initial = self.rollout.read_bytes()
        for bad in (
            b'{"type":"event_msg","payload":{"type":"task_started"}\n', b'{"text":"\xff"}\n',
            b'{"payload":{"type":"task_started","turn_id":"untyped"}}\n', b"[]\n", b"null\n",
            b'{"type":"response_item"}\n', b'{"type":"turn_context","payload":null}\n',
            b'{"type":"event_msg","payload":{"type":""}}\n',
        ):
            self.rollout.write_bytes(initial + bad)
            self.assert_readonly_rejection("dispatch", "--task-text", "Fixture", contains="malformed rollout")
            self.assert_dry_rejection("--task-text", "Fixture", contains="malformed rollout")

    def test_active_dispatch_does_not_follow_rollout_symlinks(self):
        alternate = self.base / "outside.jsonl"
        self.rollout.rename(alternate)
        self.rollout.symlink_to(alternate)
        self.assert_readonly_rejection("dispatch", "--task-text", "Fixture", contains="rollout")
        self.assert_dry_rejection("--task-text", "Fixture", contains="rollout")

        self.rollout.unlink()
        alternate.rename(self.rollout)
        sessions = self.rollout.parent
        backup = self.base / "outside-sessions"
        sessions.rename(backup)
        sessions.symlink_to(backup, target_is_directory=True)
        self.assert_readonly_rejection("dispatch", "--task-text", "Fixture", contains="rollout")
        self.assert_dry_rejection("--task-text", "Fixture", contains="rollout")

    def test_preview_and_live_require_an_observable_rollout(self):
        hidden = self.base / "fixture-rollout"
        self.rollout.rename(hidden)
        self.assert_dry_rejection("--task-text", "Read-only plan", contains="rollout")
        self.assert_readonly_rejection("dispatch", "--task-text", "Read-only plan", contains="rollout")
        fallback = self.rollout.parent / "2040" / "01" / "02" / f"rollout-moved-{self.tid}.jsonl"
        fallback.parent.mkdir(parents=True)
        hidden.rename(fallback)
        before = self.receipt_read(self.state)
        self.json_ok(self.dry("--task-text", "Read-only plan"))
        self.assertEqual(self.receipt_read(self.state)["rollout_path"], before["rollout_path"])
        actual = self.json_ok(self.live("--task-text", "Read-only plan"))
        self.assertEqual(actual["dispatch"]["rollout_path"], str(fallback))

    def test_preview_and_live_reject_unreadable_and_nonregular_rollouts(self):
        open_fd = os.open

        def denied(path, flags, *args, **kwargs):
            if path == self.rollout.name and kwargs.get("dir_fd") is not None:
                raise PermissionError("Fixture access denied")
            return open_fd(path, flags, *args, **kwargs)

        with mock.patch.object(bridge.os, "open", side_effect=denied):
            self.assert_dry_rejection("--task-text", "Fixture", contains="readable regular")
            self.assert_readonly_rejection("dispatch", "--task-text", "Fixture", contains="readable regular")
        self.rollout.unlink()
        fallback = self.rollout.parent / "2040" / "01" / "02" / f"rollout-moved-{self.tid}.jsonl"
        fallback.parent.mkdir(parents=True)
        for invalid in (self.rollout, fallback):
            with self.subTest(path=invalid):
                invalid.mkdir()
                for is_directory in (True, False):
                    if not is_directory:
                        invalid.rmdir()
                        os.mkfifo(invalid)
                    self.assert_dry_rejection("--task-text", "Fixture", contains="rollout")
                    with mock.patch.object(bridge, "_capture_rollout_boundary") as capture:
                        self.assert_readonly_rejection("dispatch", "--task-text", "Fixture", contains="rollout")
                    capture.assert_not_called()
                invalid.unlink()

    def test_preview_and_live_reject_unencodable_inline_task_before_writing_meta(self):
        rid = "round-021"
        options = ("--round-id", rid, "--task-text", "Unencodable fixture " + chr(0xdc80))
        self.assert_dry_rejection(*options, contains="utf-8")
        self.assert_readonly_rejection("dispatch", *options, contains="utf-8")
        self.assertFalse(self.round_meta(rid).exists())

    def test_preview_checks_same_writer_lock_state_as_live_and_only_lsof_is_allowed(self):
        lock = self.codex / "thread-writer-locks" / f"{self.tid}.lock"
        lock.parent.mkdir()
        lock.touch()
        for rc, stdout in ((0, "321\n"), (2, "")):
            probe = subprocess.CompletedProcess([], rc, stdout, "")
            with self.subTest(rc=rc):
                self.assert_dry_rejection("--task-text", "Inline", "--allow-resume", contains="confirmed", lsof=probe)
        idle = subprocess.CompletedProcess([], 1, "", "")
        preview = self.json_ok(self.dry("--task-text", "Inline", "--allow-resume", lsof=idle))
        self.assertIn("[AGY-BRIDGE-RUN:", preview["message"])

    def test_preview_uses_shared_nonblocking_existing_lock_and_never_creates_missing_lock(self):
        pathname = self.slot / ".state.lock"
        with pathname.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            self.json_ok(self.dry("--task-text", "Shared readers are allowed"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            timer = threading.Timer(2.0, lambda: fcntl.flock(lock, fcntl.LOCK_UN))
            timer.start()
            try:
                self.assert_dry_rejection("--task-text", "Busy lock is rejected")
            finally:
                timer.cancel()
                timer.join()
        pathname.unlink()
        self.assert_dry_rejection("--task-text", "Missing lock is not created")
        self.assertFalse(pathname.exists())

    def test_preview_fences_same_inflight_and_finalized_rounds_but_allows_healthy_other_rounds(self):
        original = self.json_ok(self.live("--task-text", "Live"))["dispatch"]
        rid = original["round_id"]
        self.assert_dry_rejection("--round-id", rid, contains="in-flight")
        self.json_ok(self.dry("--task-text", "Other healthy round"))
        state = self.receipt_read(self.state)
        state["in_flight_rounds"].pop(rid)
        self.receipt_write(self.state, state)
        dpath = self.round_meta(rid).with_name("dispatch.json")
        self.receipt_write(dpath, {**original, "phase": "finalized"})
        self.receipt_write(dpath.with_name("result.json"), {
            "project": "batch", "round_id": rid, "run_token": original["run_token"],
            "dispatch_seq": original["dispatch_seq"], "status": "task_complete",
        })
        self.assert_dry_rejection("--round-id", rid, contains="finalized")

    def test_preview_rejects_sidecar_and_state_reconciliation_without_mutating_any_receipt(self):
        original = self.json_ok(self.live("--task-text", "Fixture"))["dispatch"]
        rid = original["round_id"]
        dpath = self.round_meta(rid).with_name("dispatch.json")
        original_state = self.receipt_read(self.state)
        orphan_state = json.loads(json.dumps(original_state))
        orphan_state["in_flight_rounds"].clear()
        scenarios = [
            ("orphan index", orphan_state, original),
            ("richer sidecar", original_state, {**original, "target_turn_id": "fixture-turn"}),
            ("rejected with proof", original_state, {**original, "phase": "rejected"}),
        ]
        for label, state, sidecar in scenarios:
            with self.subTest(label=label):
                self.receipt_write(self.state, state)
                self.receipt_write(dpath, sidecar)
                self.assert_dry_rejection("--task-text", "No repair", contains="reconcil")

        self.receipt_write(self.state, orphan_state)
        self.receipt_write(dpath, original)
        self.assert_readonly_rejection("dispatch", "--profile", "missing", "--task-text", "No repair")
        self.assert_readonly_rejection("prepare-round", "--profile", "missing", "--task-text", "No repair")
        self.assert_readonly_rejection("bind", "--thread", self.tid, "--default-profile", "missing")

    def test_preview_rejects_stale_finalized_summary_before_planning_another_round(self):
        run = self.json_ok(self.live("--task-text", "Fixture"))["dispatch"]
        rid = run["round_id"]
        dpath = self.round_meta(rid).with_name("dispatch.json")
        rpath = dpath.with_name("result.json")
        self.receipt_write(dpath, {**run, "phase": "finalized"})
        result = {
            "project": "batch", "round_id": rid, "run_token": run["run_token"], "dispatch_seq": run["dispatch_seq"],
            "status": "task_complete", "delivery_status": "verified", "report_updated": True,
        }
        self.receipt_write(rpath, result)
        state = self.receipt_read(self.state)
        state["in_flight_rounds"].clear()
        state["last_round"] = {**result, "result_path": str(rpath), "delivery_status": "unverified", "report_updated": False}
        self.receipt_write(self.state, state)
        self.assert_dry_rejection("--task-text", "No repair", contains="reconcil")


if __name__ == "__main__":
    unittest.main()

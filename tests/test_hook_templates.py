"""Contract tests for the standalone, manually activated Codex hook assets."""

import copy
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

from _loader import PACKAGE_DIR, ROOT


ASSETS = PACKAGE_DIR / "templates" / "hooks"
EXAMPLE = json.loads((ASSETS / "guard-policy.example.json").read_bytes())
READ = "mcp__fixture__read_entry"
STATIC = "mcp__fixture__read_status"
GIT = "mcp__fixture__structured_git"
UPLOAD = "mcp__fixture__send_text"
OID = "a" * 40
PRIVATE = "fixture-private-value"
INPUT_LIMIT = 128 * 1024
POLICY_LIMIT = 64 * 1024
TEXT_LIMIT = 32 * 1024


class HookTemplateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.allowed = self.root / "approved"
        self.allowed.mkdir()
        self.readable = self.allowed / "entry.txt"
        self.readable.write_text("fixture", encoding="utf-8")
        self.outside = self.root / "approved-other"
        self.outside.mkdir()
        self.secret = self.outside / "entry.txt"
        self.secret.write_text(PRIVATE, encoding="utf-8")
        self.policy_path = self.root / "policy.json"
        self.policy = copy.deepcopy(EXAMPLE)

    def event(self, name, args):
        return {"session_id": "fixture-session", "turn_id": "fixture-turn", "tool_use_id": "fixture-call",
                "hook_event_name": "PreToolUse", "cwd": str(self.allowed), "transcript_path": None,
                "model": "fixture", "permission_mode": "default", "tool_name": name, "tool_input": args}

    def invoke(self, name=STATIC, args=None, *, raw_input=None, raw_policy=None, policy_path=None):
        if policy_path is None:
            policy_path = self.policy_path
            policy_path.write_bytes(json.dumps(self.policy).encode() if raw_policy is None else raw_policy)
        if raw_input is None:
            raw_input = json.dumps(self.event(name, {} if args is None else args)).encode()
        return subprocess.run(
            [sys.executable, "-I", str(ASSETS / "guard.py"), "--policy", str(policy_path)],
            cwd=self.root, input=raw_input, capture_output=True, timeout=4,
        )

    def check(self, code, reason=b"", **kwargs):
        outcome = self.invoke(**kwargs)
        self.assertEqual(outcome.returncode, code, outcome.stderr)
        self.assertEqual(outcome.stdout, b"")
        self.assertEqual(outcome.stderr, reason + b"\n" if reason else b"")

    def test_exact_assets_and_handler(self):
        self.assertEqual({file.name for file in ASSETS.iterdir()}, {
            "README.md", "hooks.example.json", "guard.py", "guard-policy.example.json",
            "question_reply.py", "question-hooks.example.json",
        })
        self.assertEqual(json.loads((ASSETS / "hooks.example.json").read_bytes()), {
            "hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{
                "type": "command", "command": "/absolute/python3 -I /absolute/guard.py --policy /absolute/guard-policy.json",
                "timeout": 3, "async": False, "onFailure": "block",
            }]}]},
        })
        self.assertEqual(self.policy, {
            "version": 1, "mode": "design", "guards": ["read_only", "protected_branch", "upload_privacy"],
            "read_tools": [], "repository": None, "git_tool": None, "protected_grants": [],
            "upload_tools": [], "deny_literals": [], "deny_regex": [],
        })
        self.check(2, b"read_only.tool")

    def test_optional_async_question_hook_example(self):
        self.assertEqual(json.loads((ASSETS / "question-hooks.example.json").read_bytes()), {
            "hooks": {"PostToolUse": [{"matcher": "^request_user_input_async$", "hooks": [{
                "type": "command", "command": "/absolute/python3 -I /absolute/question_reply.py",
                "timeout": 600, "async": True,
            }]}]},
        })

    def test_question_reply_schema_validates_legacy_and_strict_batch(self):
        wire = runpy.run_path(str(ASSETS / "question_reply.py"))
        identity = ("fixture", "fixture-call", "fixture-session", "fixture-turn")
        shared = dict(zip(("project", "call_id", "thread_id", "turn_id"), identity))
        shared["submitted_at"] = wire["timestamp"]()
        first = {"question_index": 0, "question": "Choose?", "answer": "Yes"}
        second = {"question_index": 1, "question": "Continue?", "answer": "Go"}
        legacy = dict(shared, schema_version=1, **first)
        single = dict(shared, schema_version=2, answers=[first])
        batch = dict(shared, schema_version=2, answers=[second, first])
        validate = wire["reply_valid"]
        for reply in (legacy, single, batch):
            self.assertTrue(validate(reply, *identity))
        self.assertEqual(wire["reply_answers"](batch), [first, second])
        self.assertEqual(wire["format_reply_context"](identity[1], single),
                         wire["format_reply_context"](identity[1], legacy))
        for malformed in (
            dict(batch, schema_version=True), dict(batch, answers=[]), dict(batch, answers=None),
            dict(batch, answers=[first, dict(second, question_index=0)]),
            dict(batch, answers=[dict(first, question_index=True)]),
            dict(batch, answers=[dict(first, question_index=-1)]),
            dict(batch, answers=[dict(first, question_index="0")]),
            dict(batch, answers=[dict(first, question=" ")]),
            dict(batch, answers=[dict(first, question="x\ud800")]),
            dict(batch, answers=[dict(first, answer="x\ud800")]),
            dict(batch, answers=[dict(first, answer="\t ")]),
            dict(batch, answers=[dict(first, answer="[CODEX-BRIDGE-demo]")]),
            dict(batch, answers=[dict(first, answer="a" * 8193)]),
            dict(batch, answers=[dict(first, other="unexpected")]),
            dict(batch, answers=[{"question_index": 0, "answer": "Yes"}]),
            dict(batch, answers=[False]), dict(batch, question_index=0),
            dict(batch, extra=True), dict(batch, turn_id="foreign-turn"),
        ):
            with self.subTest(fields=tuple(malformed)):
                self.assertFalse(validate(malformed, *identity))
        with self.assertRaises(ValueError):
            wire["decode_json"]('{"answers":[{"question_index":0,"question_index":1}]}')

    def test_read_only_requires_exact_tool_and_arguments(self):
        self.policy["read_tools"] = [
            {"name": READ, "path_arg": "path", "root": str(self.allowed)},
            {"name": STATIC, "path_arg": None, "root": None},
        ]
        for mode in ("design", "review"):
            with self.subTest(mode=mode):
                self.policy["mode"] = mode
                self.check(0)
                self.check(0, name=READ, args={"path": str(self.readable)})
                self.check(0, name=READ, args={"path": "entry.txt"})
                self.check(2, b"read_only.tool", args={"extra": True})
                self.check(2, b"read_only.tool", name=READ, args={"path": "entry.txt", "extra": None})
        link = self.allowed / "outside-link"
        link.symlink_to(self.secret)
        hardlink = self.allowed / "hard-link"
        os.link(self.secret, hardlink)
        nested_link = self.allowed / "inside-link"
        nested_link.symlink_to(self.readable)
        for path in (self.secret, link, hardlink, nested_link, "../approved/entry.txt", "missing", ["entry.txt"]):
            with self.subTest(path=path):
                self.check(2, b"read_only.tool", name=READ,
                           args={"path": str(path) if isinstance(path, Path) else path})
        for name in ("Bash", "apply_patch", "spawn_agent", "mcp__unknown__read_entry", READ.upper()):
            with self.subTest(name=name):
                self.check(2, b"read_only.tool", name=name)

    def test_raw_execution_cannot_be_declared_as_a_safe_tool(self):
        for name in ("Bash", "apply_patch", "spawn_agent", "collaborationspawn_agent", "mcp__fixture__exec_command",
                     "write_file", "git", "python3"):
            with self.subTest(name=name):
                self.policy["read_tools"] = [{"name": name, "path_arg": None, "root": None}]
                self.check(1, b"guard.invalid_or_unavailable", name=name)

    def test_read_only_rule_is_scoped_to_design_and_review(self):
        self.policy.update(mode="impl", guards=["read_only"])
        self.check(0, name="Bash", args={"command": "fixture"})
        self.policy["mode"] = "custom"
        self.check(0, name="apply_patch", args={"command": "fixture"})

    def git_fixture(self):
        (self.allowed / ".git").mkdir()
        repo = str(self.allowed)
        ref = "refs/heads/main"
        self.policy.update(mode="impl", repository=repo, git_tool={"name": GIT}, protected_grants=[
            {"operation": "commit", "repository": repo, "target_ref": ref, "remote": None},
            {"operation": "push", "repository": repo, "target_ref": ref, "remote": "fixture-origin"},
        ])
        commit = {"operation": "commit", "repo_path": repo, "target_ref": ref, "expected_head": OID}
        push = {**commit, "operation": "push", "remote": "fixture-origin", "source_oid": "b" * 40}
        return commit, push

    def test_protected_branches_require_exact_trusted_git_grants(self):
        commit, push = self.git_fixture()
        self.policy["guards"] = ["protected_branch"]
        for args in (commit, push):
            self.check(0, name=GIT, args=args)
        for args in (
            {**commit, "target_ref": "refs/heads/master"}, {**commit, "target_ref": "main"},
            {**commit, "target_ref": "refs/heads/*"}, {**commit, "target_ref": "refs/heads/../main"},
            {**commit, "repo_path": str(self.outside)}, {**commit, "expected_head": "HEAD"},
            {**commit, "expected_head": "0" * 40}, {**commit, "operation": "checkout"},
            {**commit, "remote": None}, {**push, "remote": "other"}, {**push, "remote": "fixture-origin:main"},
            {**push, "source_oid": "HEAD"}, {**push, "source_oid": "b" * 64},
            {key: value for key, value in push.items() if key != "source_oid"},
        ):
            with self.subTest(args=args):
                self.check(2, b"protected_branch.git", name=GIT, args=args)
        for tool in ("Bash", "apply_patch", "git", "python", "mcp__fixture__unlisted_git"):
            self.check(2, b"protected_branch.tool", name=tool, args=commit)
        self.policy["protected_grants"][0]["remote"] = "fixture-origin"
        self.check(1, b"guard.invalid_or_unavailable", name=GIT, args=commit)

    def test_combined_guards_take_the_intersection(self):
        commit, push = self.git_fixture()
        self.check(0, name=GIT, args=commit)
        self.check(2, b"upload.git_push", name=GIT, args=push)
        self.enable_uploads()
        self.check(0, name=UPLOAD, args={"text": "fixture", "channel": "approved", "format": 1})
        self.policy["mode"] = "review"
        self.check(2, b"read_only.tool", name=GIT, args=commit)
        self.check(2, b"read_only.tool", name=UPLOAD, args={"text": "fixture", "channel": "approved", "format": 1})

    def enable_uploads(self):
        fixed = {"channel": "approved", "format": 1}
        self.policy.update(mode="impl", upload_tools=[{"name": UPLOAD, "text_arg": "text", "fixed_args": fixed}])
        return fixed

    def test_upload_checks_destination_literal_regex_and_unicode_without_disclosure(self):
        fixed = self.enable_uploads()
        self.policy.update(guards=["upload_privacy"], deny_literals=[PRIVATE, "caf\u00e9"],
                           deny_regex=[r"fixture-secret-[0-9]+", "pi\u00f1ata"])
        for text in ("ordinary message", "inline https://example.invalid/readme", "\u00e9" * (TEXT_LIMIT // 2)):
            self.check(0, name=UPLOAD, args={**fixed, "text": text})
        for text, rule in ((PRIVATE, b"upload.literal"), ("cafe\u0301", b"upload.literal"),
                           ("fixture-secret-123", b"upload.regex"), ("pin\u0303ata", b"upload.regex")):
            self.check(2, rule, name=UPLOAD, args={**fixed, "text": text})
        for args in (
            {**fixed, "text": "fixture", "file": PRIVATE}, {**fixed, "text": "fixture", "url": PRIVATE},
            {**fixed, "text": "fixture", "blob": PRIVATE}, {**fixed, "text": "fixture", "directory": PRIVATE},
            {**fixed, "text": "fixture", "archive": PRIVATE}, {**fixed, "text": "fixture", "channel": "other"},
            {**fixed, "text": "fixture", "format": True}, fixed,
        ):
            self.check(2, b"upload.arguments", name=UPLOAD, args=args)
        for text in ({"path": PRIVATE}, [PRIVATE], None, "\u00e9" * (TEXT_LIMIT // 2 + 1)):
            self.check(2, b"upload.text", name=UPLOAD, args={**fixed, "text": text})
        self.check(2, b"upload.tool", name="mcp__fixture__upload_file", args={"path": PRIVATE})
        self.policy["upload_tools"][0]["fixed_args"] = {"filePath": "fixture"}
        self.check(1, b"guard.invalid_or_unavailable", name=UPLOAD)

    def test_bounded_pattern_counts_sizes_invalid_pattern_and_timeout(self):
        fixed = self.enable_uploads()
        for key in ("deny_literals", "deny_regex"):
            self.policy[key] = [str(i) + "X" for i in range(31)] + ["\u00e9" * 128]
            self.check(0, name=UPLOAD, args={**fixed, "text": "fixture"})
            self.policy[key].append("too-many")
            self.check(1, b"guard.invalid_or_unavailable", name=UPLOAD)
            self.policy[key] = ["\u00e9" * 129]
            self.check(1, b"guard.invalid_or_unavailable", name=UPLOAD)
            self.policy[key] = []
        self.policy["deny_regex"] = ["[" + PRIVATE]
        self.check(1, b"guard.invalid_or_unavailable", name=UPLOAD)
        self.policy["deny_regex"] = [r"^(a+)+$"]
        self.check(1, b"guard.regex_timeout", name=UPLOAD, args={**fixed, "text": "a" * 100 + "!"})

    def test_bounded_json_reads_and_strict_wire_schema(self):
        self.policy["read_tools"] = [{"name": STATIC, "path_arg": None, "root": None}]
        policy = json.dumps(self.policy).encode()
        event = json.dumps(self.event(STATIC, {})).encode()
        self.check(0, raw_policy=policy.ljust(POLICY_LIMIT), raw_input=event.ljust(INPUT_LIMIT))
        for invalid in (policy.ljust(POLICY_LIMIT + 1), b"\xff", b'{"version":1,"version":1}',
                        policy[:-1] + b',"unknown":true}', policy[:-1] + b',"mode":"design"}'):
            self.check(1, b"guard.invalid_or_unavailable", raw_policy=invalid)
        for invalid in (event.ljust(INPUT_LIMIT + 1), b"\xff", event[:-1] + b',"unknown":true}',
                        event[:-1] + b',"cwd":"duplicate"}', event.replace(b'"tool_input": {}', b'"tool_input": {"a":1,"a":1}'),
                        event.replace(b'"tool_input": {}', b'"tool_input": {"a":NaN}'),
                        event.replace(b'"tool_input": {}', b'"tool_input": {"a":1e999}'),
                        event.replace(b'"tool_input": {}', br'"tool_input": {"a":"\ud800"}'),
                        event.replace(b'PreToolUse', b'PostToolUse')):
            self.check(1, b"guard.invalid_or_unavailable", raw_input=invalid)

    def test_policy_rejects_unsafe_files_and_bad_configurations(self):
        self.policy_path.write_text(json.dumps(self.policy), encoding="utf-8")
        link = self.root / "link"
        link.symlink_to(self.policy_path)
        parent_link = self.root / "parent-link"
        parent_link.symlink_to(self.root)
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        for path in (link, parent_link / self.policy_path.name, fifo, self.root, self.root / "missing", self.policy_path.name):
            self.check(1, b"guard.invalid_or_unavailable", policy_path=path)
        hardlink = self.root / "another"
        os.link(self.policy_path, hardlink)
        self.check(1, b"guard.invalid_or_unavailable", policy_path=self.policy_path)
        hardlink.unlink()
        for mutation in ({"version": True}, {"mode": "unknown"}, {"guards": []}, {"guards": ["unknown"]},
                         {"guards": ["read_only", "read_only"]}, {"repository": str(self.allowed)},
                         {"guards": ["read_only"], "deny_literals": [PRIVATE]},
                         {"read_tools": [{"name": STATIC, "path_arg": None, "root": str(self.allowed)}]},
                         {"read_tools": [{"name": STATIC, "path_arg": None, "root": None, "unknown": True}]}):
            self.policy = {**EXAMPLE, **mutation}
            self.check(1, b"guard.invalid_or_unavailable")

    def test_no_default_registration_or_runtime_dependency_on_assets(self):
        self.assertFalse((ROOT / "hooks" / "hooks.json").exists())
        self.assertFalse((PACKAGE_DIR / "hooks" / "hooks.json").exists())
        self.assertNotIn("hooks", json.loads((ROOT / "plugin.json").read_bytes()))
        package = self.root / "installed-skill"
        templates = package / "templates"
        templates.mkdir(parents=True)
        bridge = package / "bridge.py"
        shutil.copyfile(PACKAGE_DIR / "bridge.py", bridge)
        shutil.copyfile(PACKAGE_DIR / "templates" / "impl_task.md", templates / "impl_task.md")
        # A FIFO exposes accidental attempts to open the optional subtree as a file.
        os.mkfifo(templates / "hooks")
        detached_home = self.root / "codex-home"
        detached_home.mkdir()
        state = self.root / "state"
        env = {"HOME": str(self.root), "CODEX_HOME": str(detached_home), "PATH": os.defpath}
        result = subprocess.run([sys.executable, "-I", str(bridge), "--bridges-dir", str(state), "status", "--all", "--json"],
                                cwd=self.root, env=env, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(detached_home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

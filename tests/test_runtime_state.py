import contextlib
import errno
import fcntl
import io
import json
import os
import select
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
import uuid
from pathlib import Path
from unittest import mock

from _loader import bridge
from test_bridge import _add_subagent, _seed_state_db, _seed_subagent_schema


class RuntimeStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir(parents=True)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.root = self.base / "runtime 状态"
        self.rollout = self.codex_home / "rollout-test.jsonl"
        self.rollout.write_text('{"type":"session_meta","payload":{"id":"thread-a"}}\n', encoding="utf-8")
        mocks = (
            mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home),
                                         "CODEX_DESKTOP_BRIDGE_HOME": "", "CODEX_BRIDGE_HOME": ""}),
            mock.patch.object(bridge, "DEFAULT_CODEX_HOME", self.codex_home),
            mock.patch.object(bridge, "REPO_ROOT", self.base / "checkout"),
            mock.patch.object(bridge, "find_codex_binary", return_value="/usr/bin/true"),
            mock.patch.object(bridge, "writer_lock_state", return_value="idle"),
            mock.patch.object(bridge, "resolve_thread_info", return_value={
                "id": "thread-a", "name": "Thread", "title": "Test", "cwd": str(self.repo),
                "rollout_path": str(self.rollout),
            }),
        )
        for patcher in mocks:
            patcher.start()
            self.addCleanup(patcher.stop)

    def cli(self, *args, root=None, implicit=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        base = ["--codex-home", str(self.codex_home)]
        if not implicit:
            base.extend(("--bridges-dir", str(self.root if root is None else root)))
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = bridge.main([*base, *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def json_cli(self, *args, expected=0, **options):
        code, output, error = self.cli(*args, "--json", **options)
        self.assertEqual(code, expected, error or output)
        return json.loads(output)

    def bind(self, project="alpha", *options, **settings):
        code, output, error = self.cli("bind", "--project", project, *options, **settings)
        self.assertEqual(code, 0, error)
        return Path(json.loads(output)["state_file"]).parent

    @staticmethod
    def read(path):
        return json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def footprint(directory):
        return {path.relative_to(directory): path.read_bytes() if path.is_file() else None
                for path in directory.rglob("*")}

    @staticmethod
    def directory_chain(directory):
        paths = [directory]
        while not os.path.ismount(paths[-1]):
            paths.append(paths[-1].parent)
        return paths

    def round(self, project, rid, *, phase="finalized", delivery="verified", date="2025-01-01T00:00:00+00:00"):
        rdir = project / "rounds" / rid
        rdir.mkdir(parents=True)
        fields = {"project": project.name, "round_id": rid, "mode": "review"}
        bridge._write_json_atomic(rdir / "round_meta.json", fields)
        ownership = {**fields, "dispatch_seq": 3, "run_token": f"fixture-{rid}"}
        bridge._write_json_atomic(rdir / "dispatch.json", {**ownership, "phase": phase})
        if phase == "finalized":
            bridge._write_json_atomic(rdir / "result.json", {
                **ownership, "status": "task_complete", "delivery_status": delivery,
                "report_updated": delivery == "verified", "completed_at": date,
            })
        return rdir

    def legacy_project(self, source, name="alpha"):
        project = source / name
        project.mkdir(parents=True)
        (project / ".state.lock").touch()
        bridge._write_json_atomic(project / "state.json", {
            "project": name, "repo_path": str(self.repo), "codex_home": str(self.codex_home),
            "thread_id": "thread-a", "rollout_path": str(self.rollout), "round_seq": 3,
            "dispatch_seq": 3, "in_flight_rounds": {},
        })
        return project

    def test_root_resolution_precedence_mode_and_empty_values(self):
        current, compat = self.base / "current", self.base / "compat"
        with mock.patch.dict(os.environ, {"CODEX_DESKTOP_BRIDGE_HOME": str(current), "CODEX_BRIDGE_HOME": str(compat)}):
            self.assertEqual(self.bind().parent.parent, self.root)
            self.assertEqual(self.bind(implicit=True).parent.parent, current)
            with mock.patch.dict(os.environ, {"CODEX_DESKTOP_BRIDGE_HOME": ""}):
                self.assertEqual(self.bind(implicit=True).parent.parent, compat)
        self.assertEqual(self.bind(implicit=True).parent.parent, self.home / ".local/share/codex-desktop-bridge")
        for directory in (self.root, current, compat):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        code, _, error = self.cli("status", "--all", root="")
        self.assertEqual(code, 1)
        self.assertIn("Empty --bridges-dir", error)

    def test_unsafe_roots_and_bound_repo_are_refused(self):
        git = self.base / "worktree"
        git.mkdir()
        (git / ".git").write_text("gitdir: synthetic\n", encoding="utf-8")
        plugin = self.base / "plugin"
        plugin.mkdir()
        (plugin / "plugin.json").write_text("{}", encoding="utf-8")
        another_home = self.base / "another-codex-home"
        another_home.mkdir()
        link = self.base / "outside-link"
        link.symlink_to(git, target_is_directory=True)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(another_home)}):
            for path in (git, git / "nested", plugin, plugin / "nested", self.codex_home,
                         self.codex_home / "runtime", another_home / "runtime", link / "runtime",
                         link / ".." / "runtime"):
                with self.subTest(path=path):
                    code, _, error = self.cli("status", "--all", root=path)
                    self.assertEqual(code, 1)
                    self.assertIn("unsafe", error.lower())
        code, _, error = self.cli("bind", "--project", "alpha", root=self.repo / "runtime")
        self.assertEqual(code, 1)
        self.assertIn("bound repository", error)
        self.assertFalse((self.repo / "runtime").exists())
        safe_relative = self.repo / ".." / "external"
        self.assertEqual(self.bind(root=safe_relative).parent.parent, self.base / "external")

    def test_profiles_and_literal_project_and_round_identifiers(self):
        self.root.mkdir()
        profile_store = self.root / "profiles"
        profile_store.mkdir()
        (profile_store / "keep.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.bind("profiles"), self.root / "projects" / "profiles")
        self.assertEqual(list(profile_store.iterdir()), [profile_store / "keep.json"])
        project = self.bind("Équipe")
        for alias in ("équipe", "E\u0301quipe"):
            code, _, error = self.cli("bind", "--project", alias)
            self.assertEqual(code, 1)
            self.assertIn("collision", error)
        for bad in ("..", ".alpha", "alpha.", "alpha ", "a/b", "a\\b", "/absolute", "a\x00b", "a\nb"):
            with self.subTest(identifier=bad):
                code, _, _ = self.cli("bind", "--project", bad)
                self.assertEqual(code, 1)
                code, _, _ = self.cli("prepare-round", "--project", "Équipe", "--round-id", bad)
                self.assertEqual(code, 1)
        self.assertFalse((project / "rounds").exists())
        code, _, _ = self.cli("prepare-round", "--project", "Équipe", "--round-id", "Révision")
        self.assertEqual(code, 0)
        code, _, error = self.cli("prepare-round", "--project", "Équipe", "--round-id", "révision")
        self.assertEqual(code, 1)
        self.assertIn("collision", error)
        state = self.read(project / "state.json")
        bridge._write_json_atomic(project / "state.json", {**state, "project": "équipe"})
        code, _, error = self.cli("status", "--project", "Équipe")
        self.assertEqual(code, 1)
        self.assertIn("identity mismatch", error)

    def test_legacy_default_guard_and_empty_read_only_commands(self):
        self.assertEqual(self.json_cli("status", "--all"), {"projects": []})
        self.assertEqual(self.json_cli("gc"), {"rounds": []})
        self.assertFalse(self.root.exists())
        legacy = bridge.REPO_ROOT / "bridges"
        (bridge.REPO_ROOT / ".git").mkdir(parents=True)
        self.legacy_project(legacy)
        default = self.home / ".local/share/codex-desktop-bridge"
        code, _, error = self.cli("status", "--all", implicit=True)
        self.assertEqual(code, 1)
        self.assertIn("migration_required", error)
        self.assertFalse(default.exists())
        (default / "projects" / "damaged").mkdir(parents=True)
        (default / "projects" / "damaged" / "state.json").write_text("bad json", encoding="utf-8")
        code, _, error = self.cli("status", "--all", implicit=True)
        self.assertEqual(code, 1)
        self.assertIn("migration_required", error)
        self.assertEqual(self.json_cli("list", implicit=True), [])
        self.assertEqual(self.json_cli("status", "--all"), {"projects": []})
        self.assertEqual(self.json_cli("migrate", "--from", str(legacy), implicit=True)["projects"][0]["status"], "candidate")

    def test_checkout_legacy_guard_is_ignored_by_copied_dev_clone_and_wheel_layouts(self):
        brand = "codex-desktop-bridge"
        plugins = self.home / ".gemini" / "config" / "plugins"
        plugins.mkdir(parents=True)
        native = plugins / brand

        def skill_script(root):
            script = root / "skills" / brand / "bridge.py"
            script.parent.mkdir(parents=True)
            shutil.copyfile(bridge.SOURCE_FILE, script)
            self.legacy_project(root / "bridges")
            return script

        def check(script, *, migration_required=False):
            result = subprocess.run(
                [sys.executable, "-B", str(script), "--codex-home", str(self.codex_home), "status", "--all", "--json"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
                env={"HOME": str(self.home), "CODEX_HOME": str(self.codex_home), "PATH": os.defpath},
            )
            self.assertEqual(result.returncode, int(migration_required), result.stderr)
            if migration_required:
                self.assertIn("migration_required", result.stderr)
            else:
                self.assertEqual(json.loads(result.stdout), {"projects": []})

        checkout = self.base / "source-checkout"
        source = skill_script(checkout)
        (checkout / ".git").write_text("gitdir: synthetic worktree\n", encoding="utf-8")
        check(source, migration_required=True)
        native.symlink_to(checkout, target_is_directory=True)
        check(native / source.relative_to(checkout))
        native.unlink()
        copied = skill_script(native)
        check(copied)
        (native / ".git").mkdir()
        check(copied)
        site = self.base / "site-packages"
        wheel = site / "codex_desktop_bridge" / "bridge.py"
        wheel.parent.mkdir(parents=True)
        shutil.copyfile(bridge.SOURCE_FILE, wheel)
        self.legacy_project(site / "bridges")
        check(wheel)
        self.assertFalse((self.home / ".local").exists())

    def test_hardlinked_reports_are_readable_archivable_and_migratable(self):
        shared = self.base / "hardlinked-report.md"
        shared.write_text("Verified handoff\n", encoding="utf-8")
        project = self.bind()
        active = self.round(project, "settled")
        os.link(shared, active / "report.md")
        self.assertEqual(self.json_cli("status", "--all")["projects"][0]["status"], "ok")
        self.assertEqual(bridge.read_report_snapshot(active / "report.md")[1], "Verified handoff\n")
        self.assertEqual(self.json_cli("gc", "--older-than-days", "0")["rounds"][0]["status"], "candidate")
        self.assertEqual(self.json_cli("gc", "--all", "--apply", "--older-than-days", "0")["rounds"][0]["status"], "archived")
        archived = project / "archive" / active.name / "report.md"
        self.assertTrue(archived.samefile(shared))
        legacy = self.base / "legacy"
        source = self.legacy_project(legacy, "old-project")
        historical = self.round(source, "historic") / "report.md"
        os.link(shared, historical)
        self.assertEqual(self.json_cli("migrate", "--from", str(legacy))["projects"][0]["status"], "candidate")
        self.assertEqual(self.json_cli("migrate", "--from", str(legacy), "--apply")["projects"][0]["status"], "migrated")
        copied = self.root / "projects" / source.name / "rounds" / "historic" / "report.md"
        self.assertEqual(copied.read_bytes(), shared.read_bytes())
        self.assertFalse(copied.samefile(shared))
        self.assertTrue(historical.samefile(shared))

    def test_hardlinked_binary_attachments_still_block_gc_and_migration(self):
        attachment = self.base / "shared.bin"
        attachment.write_bytes(b"fixture attachment")
        project = self.bind()
        active = self.round(project, "settled")
        os.link(attachment, active / "unrelated.bin")
        for flags in ((), ("--apply",)):
            row = self.json_cli("gc", "--project", "alpha", "--older-than-days", "0", *flags,
                                expected=1)["rounds"][0]
            self.assertEqual(row["status"], "blocked")
            self.assertIn("unrelated.bin", row["reason"])
        self.assertTrue((active / "unrelated.bin").samefile(attachment))
        self.assertFalse((project / "archive").exists())

        legacy = self.base / "legacy"
        source = self.legacy_project(legacy, "old-project")
        historical = self.round(source, "historic") / "unrelated.bin"
        os.link(attachment, historical)
        for flags in ((), ("--apply",)):
            row = self.json_cli("migrate", "--from", str(legacy), *flags, expected=1)["projects"][0]
            self.assertEqual(row["status"], "blocked")
            self.assertIn("unrelated.bin", row["reason"])
        self.assertTrue(historical.samefile(attachment))
        self.assertFalse((self.root / "projects" / source.name).exists())

    def test_task_writes_replace_hardlinks_and_control_files_stay_single_link(self):
        project = self.bind()
        self.assertEqual(self.cli("prepare-round", "--project", "alpha", "--round-id", "prepared")[0], 0)
        shared = self.base / "original-task.md"
        shared.write_text("Original\n", encoding="utf-8")
        prepared = project / "rounds" / "prepared" / "task.md"
        prepared.unlink()
        os.link(shared, prepared)
        self.assertEqual(self.cli("prepare-round", "--project", "alpha", "--round-id", "prepared", "--task-text", "Edited")[0], 0)
        self.assertEqual(prepared.read_text(encoding="utf-8"), "Edited")
        self.assertEqual(shared.read_text(encoding="utf-8"), "Original\n")
        prepared.unlink()
        os.link(shared, prepared)
        self.assertEqual(self.cli("prepare-round", "--project", "alpha", "--round-id", "prepared", "--task-file", str(shared))[0], 0)
        self.assertFalse(prepared.samefile(shared))
        custom = self.root / "custom-task.md"
        os.link(shared, custom)
        code, _, error = self.cli("dispatch", "--project", "alpha", "--task-text", "Dispatched", "--task-file", str(custom), "--no-wait")
        self.assertEqual(code, 0, error)
        self.assertEqual(custom.read_text(encoding="utf-8"), "Dispatched")
        self.assertEqual(shared.read_text(encoding="utf-8"), "Original\n")
        state = project / "state.json"
        os.link(state, self.base / "state-link.json")
        self.assertEqual(self.json_cli("status", "--all", expected=1)["projects"][0]["status"], "inconsistent")

    def test_dispatch_rechecks_explicit_codex_bin_before_writing_intent(self):
        project = self.bind()
        executable = self.base / "fixture-cli"
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o700)
        options = ("dispatch", "--project", "alpha", "--raw-message", "synthetic", "--no-wait")
        with mock.patch.object(bridge, "find_codex_binary", side_effect=lambda: str(bridge._discover_codex_binary()[0])):
            with mock.patch.dict(os.environ, {"CODEX_BIN": str(self.base / "missing-cli")}):
                code, _, error = self.cli(*options)
            self.assertEqual(code, 1)
            self.assertIn("CODEX_BIN", error)
            self.assertFalse((project / "rounds").exists())
            with mock.patch.dict(os.environ, {"CODEX_BIN": str(executable)}):
                fake = subprocess.CompletedProcess([], 0, stdout="", stderr="")
                with mock.patch.object(bridge.subprocess, "run", return_value=fake) as run:
                    code, _, error = self.cli(*options)
                self.assertEqual(code, 0, error)
                dispatched = [call.args[0] for call in run.call_args_list if call.args[0][1:2] == ["queue"]]
                self.assertEqual([command[0] for command in dispatched], [str(executable)])

    def test_status_native_column_fallback_is_read_only(self):
        project = self.bind()
        thread = str(uuid.uuid4())
        state = project / "state.json"
        bridge._write_json_atomic(state, {**self.read(state), "thread_id": thread})
        self.rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": thread}}) + "\n")
        (self.codex_home / "sessions").mkdir()
        path = _seed_state_db(self.codex_home, [(thread, "Thread", str(self.rollout), str(self.repo))])
        with contextlib.closing(sqlite3.connect(path)) as db, db:
            _seed_subagent_schema(db)
            db.execute("ALTER TABLE threads ADD COLUMN agent_path TEXT")
            child, _ = _add_subagent(db, self.codex_home, thread, None, None, label="")
            db.execute("UPDATE threads SET agent_path='/root/reviewer' WHERE id=?", (child,))
        before = self.footprint(self.codex_home)
        telemetry = self.json_cli("status", "--project", "alpha")["subagent_telemetry"]
        self.assertEqual(telemetry["role_counts"]["reviewer"], 1)
        self.assertEqual(telemetry["latest_reviewer"]["thread_id"], child)
        self.assertEqual(self.footprint(self.codex_home), before)

    def test_status_all_reports_health_busy_corrupt_and_missing_locks_without_writes(self):
        self.bind("healthy")
        busy = self.bind("busy")
        broken = self.bind("broken")
        (broken / "state.json").write_text("{broken", encoding="utf-8")
        unlocked = self.bind("unlocked")
        (unlocked / ".state.lock").unlink()
        shape = self.bind("shape")
        bridge._write_json_atomic(shape / "state.json", {**self.read(shape / "state.json"), "in_flight_rounds": []})
        symlink = self.root / "projects" / "linked"
        symlink.symlink_to(busy, target_is_directory=True)
        before = self.footprint(self.root)
        with bridge.state_lock(self.root, "busy"):
            summary = self.json_cli("status", "--all", expected=1)
        by_name = {row["project"]: row for row in summary["projects"]}
        self.assertEqual({name: row["status"] for name, row in by_name.items()}, {
            "broken": "inconsistent", "busy": "busy", "healthy": "ok", "linked": "inconsistent",
            "shape": "inconsistent", "unlocked": "inconsistent",
        })
        self.assertIsNone(by_name["healthy"]["queue_db_available"])
        self.assertIn("bound, 0 in flight", self.cli("status", "--all")[1])
        self.assertEqual(self.footprint(self.root), before)

    def test_dispatch_custom_writes_are_contained_and_task_file_alone_is_read_only(self):
        project = self.bind()
        external = self.repo / "external.md"
        external.write_text("Original", encoding="utf-8")
        (self.root / "alias.md").symlink_to(external)
        for suspect in (external, self.root / "alias.md", project / "STATE.JSON", self.root / "profiles" / "report.md"):
            with self.subTest(path=suspect):
                code, _, error = self.cli("dispatch", "--project", "alpha", "--raw-message", "test",
                                          "--report-file", str(suspect), "--no-wait")
                self.assertEqual(code, 1, error)
        code, _, error = self.cli("dispatch", "--project", "alpha", "--task-file", str(external),
                                  "--task-text", "No", "--no-wait")
        self.assertEqual(code, 1)
        self.assertIn("inside the runtime root", error)
        self.assertFalse((project / "rounds").exists())
        self.assertEqual(external.read_text(encoding="utf-8"), "Original")
        safe = self.root / "outputs" / "custom.md"
        code, _, error = self.cli("dispatch", "--project", "alpha", "--task-file", str(safe),
                                  "--task-text", "New task", "--no-wait")
        self.assertEqual(code, 0, error)
        self.assertEqual(safe.read_text(encoding="utf-8"), "New task")
        code, _, error = self.cli("dispatch", "--project", "alpha", "--task-file", str(external), "--no-wait")
        self.assertEqual(code, 0, error)
        self.assertEqual(external.read_text(encoding="utf-8"), "Original")

        former_repo = self.root / "former-repo"
        former_repo.mkdir()
        prepared = self.bind("protected", "--repo", str(former_repo))
        code, _, error = self.cli("prepare-round", "--project", "protected", "--round-id", "prepared")
        self.assertEqual(code, 0, error)
        self.bind("protected")
        code, _, error = self.cli("dispatch", "--project", "protected", "--round-id", "prepared", "--no-wait",
                                  "--allow-repo-mismatch", "--report-file", str(former_repo / "report.md"))
        self.assertEqual(code, 1)
        self.assertIn("bound repository", error)
        self.assertFalse((prepared / "rounds" / "prepared" / "dispatch.json").exists())

    def test_unbind_legacy_binding_is_idempotent_and_preserves_history(self):
        project = self.bind("alpha", "--max-auto-loops", "7")
        rdir = self.round(project, "round-009")
        state = self.read(project / "state.json")
        state.pop("bound")
        state.update(round_seq=9, dispatch_seq=16, batch_loops={"batch": 1}, batch_rework_tokens={"batch": ["token"]},
                     last_round={"round_id": rdir.name, "result_path": str(rdir / "result.json"),
                                 "report_updated": True, "delivery_status": "verified"})
        bridge._write_json_atomic(project / "state.json", state)
        self.assertTrue(self.json_cli("status", "--project", "alpha")["bound"])
        self.assertFalse(self.json_cli("unbind", "--project", "alpha")["bound"])
        first = self.footprint(project)
        unbound = self.read(project / "state.json")
        self.assertEqual([unbound[key] for key in ("thread_id", "thread_name", "thread_title", "rollout_path")], [None] * 4)
        for key in ("round_seq", "dispatch_seq", "batch_loops", "batch_rework_tokens", "max_auto_loops", "last_round"):
            self.assertEqual(unbound[key], state[key])
        self.json_cli("unbind", "--project", "alpha")
        self.assertFalse(self.json_cli("status", "--project", "alpha")["bound"])
        for options in (("dispatch", "--raw-message", "x", "--no-wait"), ("watch",), ("watch", "--resume-inflight")):
            code, _, error = self.cli(*options, "--project", "alpha")
            self.assertEqual(code, 1)
            self.assertIn("unbound", error)
        self.assertEqual(self.footprint(project), first)
        self.bind()
        rebound = self.read(project / "state.json")
        self.assertTrue(rebound["bound"])
        for key in ("round_seq", "dispatch_seq", "batch_loops", "batch_rework_tokens", "max_auto_loops", "last_round"):
            self.assertEqual(rebound[key], unbound[key])

    def test_unbind_retry_confirms_visible_state_without_rewriting_it(self):
        project = self.bind()
        state = project / "state.json"
        with mock.patch.object(bridge, "_sync_directory", side_effect=OSError("injected unbind barrier")):
            code, _, error = self.cli("unbind", "--project", project.name, "--json")
            self.assertEqual(code, 1)
            self.assertIn("directory durability is unconfirmed", error)
            self.assertFalse(self.read(state)["bound"])
            published = (state.stat().st_ino, state.read_bytes())
            code, _, error = self.cli("unbind", "--project", project.name, "--json")
            self.assertEqual(code, 1)
            self.assertIn("injected unbind barrier", error)
            self.assertEqual((state.stat().st_ino, state.read_bytes()), published)

        self.assertFalse(self.json_cli("unbind", "--project", project.name)["bound"])
        self.assertEqual((state.stat().st_ino, state.read_bytes()), published)

    def test_unbind_refuses_inflight_and_unresolved_sidecars(self):
        project = self.bind()
        pending = self.round(project, "pending", phase="unknown")
        code, _, error = self.cli("unbind", "--project", "alpha")
        self.assertEqual(code, 1)
        self.assertIn("in-flight", error)
        index = self.read(project / "state.json")
        self.assertTrue(index["bound"])
        self.assertIn(pending.name, index["in_flight_rounds"])
        orphan = self.round(project, "orphan")
        (orphan / "dispatch.json").unlink()
        (pending / "dispatch.json").unlink()
        bridge._write_json_atomic(project / "state.json", {**index, "in_flight_rounds": {}})
        code, _, error = self.cli("unbind", "--project", "alpha")
        self.assertEqual(code, 1)
        self.assertIn("no owning dispatch", error)
        self.assertTrue(self.read(project / "state.json")["bound"])

    def test_reconciliation_rejects_ambiguous_terminal_receipts_before_any_write(self):
        project = self.bind()
        earlier = self.round(project, "earlier", phase="queued")
        rdir = self.round(project, "pending", phase="unknown")
        dpath, rpath = rdir / "dispatch.json", rdir / "result.json"
        indexed = {**self.read(dpath), "run_token": "attempt-a", "dispatch_seq": 5}
        earlier_dispatch = self.read(earlier / "dispatch.json")
        bridge._write_json_atomic(earlier / "result.json", {**earlier_dispatch, "status": "task_complete"})
        state_path = project / "state.json"
        state = self.read(state_path)
        state.update(dispatch_seq=5, in_flight_rounds={earlier.name: earlier_dispatch, rdir.name: indexed})
        bridge._write_json_atomic(state_path, state)
        common_result = {"project": "alpha", "round_id": rdir.name, "status": "task_complete"}
        cases = (
            ("same sequence, foreign token", {"phase": "finalized", "run_token": "attempt-b"},
             {"run_token": "attempt-b", "dispatch_seq": 5}, "Conflicting dispatch ownership"),
            ("same token, older sequence", {"phase": "finalized", "dispatch_seq": 4},
             {"run_token": "attempt-a", "dispatch_seq": 4}, "Conflicting dispatch ownership"),
            ("terminal result omits identity", {}, {}, "Terminal result does not prove dispatch ownership"),
            ("terminal result supplies wrong sequence", {}, {"run_token": "attempt-a", "dispatch_seq": 4},
             "Terminal result does not prove dispatch ownership"),
            ("terminal result supplies a malformed sequence", {}, {"run_token": "attempt-a", "dispatch_seq": 5.0},
             "Terminal result does not prove dispatch ownership"),
        )
        for description, sidecar, receipt, diagnostic in cases:
            with self.subTest(description=description):
                bridge._write_json_atomic(dpath, {**indexed, **sidecar})
                bridge._write_json_atomic(rpath, {**common_result, **receipt})
                before = self.footprint(project)
                code, _, error = self.cli("unbind", "--project", "alpha")
                self.assertEqual(code, 1)
                self.assertIn(diagnostic, error)
                self.assertEqual(self.footprint(project), before)

    def test_finalized_sidecar_without_terminal_result_keeps_index_and_blocks_redispatch(self):
        project = self.bind()
        rdir = self.round(project, "unproven", phase="queued")
        dpath = rdir / "dispatch.json"
        indexed = self.read(dpath)
        bridge._write_json_atomic(dpath, {**indexed, "phase": "finalized"})
        state_path = project / "state.json"
        bridge._write_json_atomic(state_path, {**self.read(state_path), "in_flight_rounds": {rdir.name: indexed}})
        before = self.footprint(project)
        for options in (("unbind",), ("dispatch", "--round-id", rdir.name, "--raw-message", "no", "--no-wait")):
            with mock.patch.object(bridge.subprocess, "run") as run:
                code, _, error = self.cli(*options, "--project", "alpha")
            run.assert_not_called()
            self.assertEqual(code, 1)
            self.assertIn("in-flight", error)
            self.assertEqual(self.footprint(project), before)

    def test_reconciliation_recovers_proven_legacy_and_newer_terminal_attempts(self):
        for name, newer in (("legacy", False), ("newer", True)):
            with self.subTest(project=name):
                project = self.bind(name)
                rdir = self.round(project, "pending", phase="queued")
                dpath = rdir / "dispatch.json"
                indexed = self.read(dpath)
                sidecar = {**indexed, "run_token": "retry", "dispatch_seq": 4} if newer else indexed
                bridge._write_json_atomic(dpath, sidecar)
                result = {**sidecar, "status": "task_complete"}
                if not newer:
                    result.pop("dispatch_seq")
                bridge._write_json_atomic(rdir / "result.json", result)
                state_path = project / "state.json"
                bridge._write_json_atomic(state_path, {**self.read(state_path), "dispatch_seq": sidecar["dispatch_seq"],
                                                      "in_flight_rounds": {rdir.name: indexed}})
                self.assertFalse(self.json_cli("unbind", "--project", name)["bound"])
                state = self.read(state_path)
                self.assertEqual(state["in_flight_rounds"], {})
                self.assertEqual(state["last_round"]["round_id"], rdir.name)
                self.assertEqual(self.read(dpath), {**sidecar, "phase": "finalized"})

    def test_atomic_output_syncs_file_before_replace_and_directories_after(self):
        for parents in (self.base, self.base / "new" / "nested"):
            with self.subTest(parents=parents):
                target = parents / "state.json"
                events = []
                fsync, replace, sync_directory = os.fsync, os.replace, bridge._sync_directory

                def trace_fsync(fd):
                    if stat.S_ISREG(os.fstat(fd).st_mode):
                        events.append(("fsync", "temporary file"))
                    fsync(fd)

                def trace_replace(source, destination):
                    self.assertEqual(source.parent, target.parent)
                    events.append(("replace", destination))
                    replace(source, destination)

                def trace_directory(directory):
                    events.append(("sync", directory))
                    sync_directory(directory)

                with (mock.patch.object(os, "fsync", side_effect=trace_fsync),
                      mock.patch.object(os, "replace", side_effect=trace_replace),
                      mock.patch.object(bridge, "_sync_directory", side_effect=trace_directory)):
                    bridge._write_json_atomic(target, {"published": True})

                directories = self.directory_chain(parents)
                self.assertEqual(events, [("fsync", "temporary file"), ("replace", target),
                                          *(("sync", directory) for directory in directories)])
                self.assertEqual(self.read(target), {"published": True})

    def test_first_binding_and_round_sync_new_output_ancestors(self):
        with mock.patch.object(bridge, "_sync_directory", wraps=bridge._sync_directory) as sync:
            project = self.bind()
            binding_barriers = [mock.call(path) for path in self.directory_chain(project)]
            self.assertEqual(sync.call_args_list, binding_barriers)
            sync.reset_mock()
            code, output, error = self.cli("prepare-round", "--project", project.name, "--round-id", "first",
                                           "--task-text", "fixture task")
            self.assertEqual(code, 0, error)
            task = Path(json.loads(output)["task_path"])
            self.assertEqual(task.read_text(encoding="utf-8"), "fixture task")
            round_barriers = [mock.call(path) for path in self.directory_chain(task.parent)]
            self.assertEqual(sync.call_args_list, round_barriers + round_barriers + binding_barriers)

    def test_competing_first_bind_confirms_visible_root_and_ancestor_links(self):
        _seed_state_db(self.codex_home, [("thread-a", "Thread", str(self.rollout), str(self.repo))])
        worker = textwrap.dedent('''\
            import json
            from pathlib import Path
            import sys
            from _loader import bridge

            home, root, anchor = map(Path, sys.argv[1:4])
            role, fault = sys.argv[4:]
            mkdir = Path.mkdir
            sync_directory = bridge._sync_directory
            confirmed = []

            def pause_creator(path, *args, **kwargs):
                mkdir(path, *args, **kwargs)
                if role == "creator" and path == root:
                    print("runtime root visible", flush=True)
                    if sys.stdin.readline().strip() != "stop before sync":
                        raise RuntimeError("Unexpected test signal")
                    raise OSError("creator interrupted after mkdir")

            def trace_sync(directory):
                if fault == "fail" and directory == anchor:
                    raise OSError("entrant ancestor fsync failed")
                sync_directory(directory)
                confirmed.append(str(directory))

            Path.mkdir = pause_creator
            bridge._sync_directory = trace_sync
            code = bridge.main(["--codex-home", str(home), "--bridges-dir", str(root),
                                "bind", "--project", role, "--thread", "thread-a"])
            print(json.dumps(confirmed), file=sys.stderr)
            sys.exit(code)
        ''')
        for fault in ("ok", "fail"):
            with self.subTest(entrant=fault):
                runtime = self.base / fault / "parent" / "root"
                command = [sys.executable, "-B", "-c", worker, str(self.codex_home), str(runtime), str(self.base)]
                options = {
                    "cwd": Path(__file__).parent, "text": True,
                    "env": {**os.environ, "CODEX_BIN": "/usr/bin/true"},
                }
                creator = subprocess.Popen([*command, "creator", "ok"], stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
                try:
                    self.assertTrue(select.select([creator.stdout], [], [], 6)[0], "creator did not reach mkdir")
                    self.assertEqual(creator.stdout.readline().strip(), "runtime root visible")
                    self.assertTrue(runtime.is_dir())
                    self.assertFalse((runtime / ".migrate.lock").exists())

                    entrant = subprocess.run([*command, "entrant", fault], capture_output=True, timeout=8, **options)
                    synced = json.loads(entrant.stderr.splitlines()[-1])
                    project = runtime / "projects" / "entrant"
                    self.assertTrue(self.read(project / "state.json")["bound"])
                    self.assertIsNone(creator.poll())
                    if fault == "ok":
                        self.assertEqual(entrant.returncode, 0, entrant.stderr)
                        self.assertTrue(json.loads(entrant.stdout)["bound"])
                        self.assertEqual(synced, [str(path) for path in self.directory_chain(project)])
                    else:
                        self.assertEqual(entrant.returncode, 1, entrant.stderr)
                        self.assertIn("entrant ancestor fsync failed", entrant.stderr)
                        self.assertIn("directory durability is unconfirmed", entrant.stderr)
                        self.assertNotIn(str(self.base), synced)

                    _, creator_error = creator.communicate("stop before sync\n", timeout=6)
                    self.assertEqual(creator.returncode, 1, creator_error)
                    self.assertIn("creator interrupted after mkdir", creator_error)
                    self.assertEqual(json.loads(creator_error.splitlines()[-1]), [])
                finally:
                    if creator.poll() is None:
                        creator.kill()
                        creator.communicate(timeout=6)

    def test_atomic_output_sync_failure_surfaces_after_visible_replace(self):
        project = self.bind()
        rdir = project / "rounds" / "first"
        before = self.read(project / "state.json")
        with mock.patch.object(bridge, "_sync_directory", side_effect=OSError("injected directory fsync")):
            code, _, error = self.cli("prepare-round", "--project", project.name, "--round-id", rdir.name,
                                      "--task-text", "visible task")
        self.assertEqual(code, 1)
        self.assertIn("directory durability is unconfirmed", error)
        self.assertIn("may already be visible", error)
        self.assertIn("injected directory fsync", error)
        self.assertEqual(sorted(path.name for path in rdir.iterdir()), ["task.md"])
        self.assertEqual((rdir / "task.md").read_text(encoding="utf-8"), "visible task")
        self.assertEqual(self.read(project / "state.json"), before)

    def test_atomic_output_syncs_existing_ancestors_after_failed_creator(self):
        destination = self.base / "first" / "second"
        first, later = destination / "first.json", destination / "later.json"
        sync_directory = bridge._sync_directory

        def fail_ancestor(directory):
            if directory == self.base:
                raise OSError("injected ancestor barrier")
            sync_directory(directory)

        with mock.patch.object(bridge, "_sync_directory", side_effect=fail_ancestor):
            for target in (first, later):
                with self.assertRaisesRegex(RuntimeError, "directory durability is unconfirmed"):
                    bridge._write_json_atomic(target, {"name": target.name})
                self.assertEqual(self.read(target), {"name": target.name})

        with mock.patch.object(bridge, "_sync_directory", wraps=sync_directory) as sync:
            bridge._write_json_atomic(later, {"confirmed": True})
            self.assertEqual(sync.call_args_list, [mock.call(path) for path in self.directory_chain(destination)])
        self.assertEqual(self.read(first), {"name": first.name})
        self.assertEqual(self.read(later), {"confirmed": True})

    def prune_fixture(self, name="alpha", **fields):
        project = self.root / "projects" / name
        project.mkdir(parents=True)
        (project / ".state.lock").touch()
        (project / "state.json").write_text(json.dumps({
            "project": name, "bound": False, "thread_id": None, "in_flight_rounds": {}, **fields,
        }))
        return project

    def test_prune_rejects_abbreviated_deletion_options(self):
        project = self.prune_fixture()
        for options in (("--app", "--all"), ("--apply", "--al")):
            with self.assertRaises(SystemExit) as raised:
                self.cli("prune", "--older-than-days", "0", *options)
            self.assertEqual(raised.exception.code, 2)
            self.assertTrue(project.exists())

    def test_prune_preview_scope_and_zero_mutation(self):
        for options, message in (
            (("--apply",), "--project NAME or --all"),
            (("--older-than-days", "-1"), "nonnegative"),
            (("--project", "alpha", "--include-hook-state"), "global"),
        ):
            code, _, error = self.cli("prune", *options)
            self.assertEqual(code, 1)
            self.assertIn(message, error)
        self.assertEqual(self.json_cli("prune", "--include-hook-state")["hook_state"], [])
        self.assertFalse(self.root.exists())
        project = self.prune_fixture()
        self.round(project, "round-001")
        before = self.footprint(self.root)
        self.assertEqual(self.json_cli("prune")["projects"][0]["status"], "skipped")
        args = ("prune", "--older-than-days", "0", "--project", "alpha")
        preview = self.json_cli(*args)
        self.assertTrue(preview["dry_run"])
        self.assertEqual(self.footprint(self.root), before)
        self.assertEqual(preview["projects"][0]["status"], "candidate")
        size = sum(len(data) for data in before.values() if data)
        self.assertEqual(preview["reclaimed_bytes"], size)
        applied = self.json_cli(*args, "--apply")
        self.assertEqual(applied["projects"][0]["status"], "pruned")
        self.assertEqual(applied["reclaimed_bytes"], size)
        self.assertFalse(project.exists())
        self.assertEqual(bridge._project_paths(self.root, None), [])

    def test_prune_read_only_directories_block_before_deletion_and_allow_retry(self):
        recent = self.prune_fixture("recent")
        (recent / "read-only").mkdir(mode=0o500)
        for location in ("rounds", "archive", "project", "projects"):
            with self.subTest(location=location):
                project = self.prune_fixture("check-" + location)
                project.chmod(0o700)
                rdir = self.round(project, "round-001", date="1970-01-01T00:01:40Z")
                if location == "archive":
                    rdir = rdir.parent.rename(project / "archive") / rdir.name
                for entry in project.rglob("*"):
                    os.utime(entry, (100, 100))
                target = {"project": project, "projects": project.parent}.get(location, rdir)
                args = ("prune", "--project", project.name)
                before = self.footprint(project.parent)
                target.chmod(0o500)
                try:
                    self.assertTrue(all(row["status"] == "ok" for row in self.json_cli("status", "--all")["projects"]))
                    for options in ((), ("--apply",)):
                        data = self.json_cli(*args, *options, expected=1)
                        self.assertEqual(data["projects"][0]["status"], "blocked")
                        self.assertIn("not writable", data["projects"][0]["reason"])
                        self.assertEqual(data["reclaimed_bytes"], 0)
                        if location == "projects":
                            row = self.json_cli("prune", "--project", recent.name, *options)["projects"][0]
                            self.assertEqual((row["status"], row["reason"]), ("skipped", "activity is newer than cutoff"))
                        self.assertEqual(self.footprint(project.parent), before)
                        rows = self.json_cli("status", "--all")["projects"]
                        self.assertEqual({row["project"]: row["status"] for row in rows},
                                         {recent.name: "ok", project.name: "ok"})
                finally:
                    target.chmod(0o700)
                self.assertEqual(self.json_cli(*args)["projects"][0]["status"], "candidate")
                self.assertEqual(self.json_cli(*args, "--apply")["projects"][0]["status"], "pruned")
                self.assertFalse(project.exists())

    def test_prune_delete_acl_preflight(self):
        @contextlib.contextmanager
        def deny(target, right):
            subprocess.run(["/bin/chmod", "+a", f"everyone deny {right}", target], check=True)
            try:
                yield
            finally:
                subprocess.run(["/bin/chmod", "-N", target], check=True)

        def check_denials(args, group, directory, targets):
            before = self.footprint(directory)
            for target, right in targets:
                with self.subTest(target=target.name, right=right), deny(target, right):
                    self.assertTrue(os.access(target if right == "delete_child" else target.parent, os.W_OK | os.X_OK))
                    for options in ((), ("--apply",)):
                        recent = self.json_cli(*args, *options)[group][0]
                        self.assertEqual(recent["status"], "skipped")
                        data = self.json_cli(*args, "--older-than-days", "0", *options, expected=1)
                        self.assertEqual(data[group][0]["status"], "blocked")
                        self.assertEqual(data["reclaimed_bytes"], 0)
                        self.assertEqual(self.footprint(directory), before)
                        if group == "projects":
                            self.assertEqual(self.json_cli("status", "--all")["projects"][0]["status"], "ok")

        project = self.prune_fixture()
        rdir = self.round(project, "round-001")
        args = ("prune", "--project", project.name)
        if sys.platform == "darwin":
            check_denials(args, "projects", project, (
                (project.parent, "delete_child"), (project, "delete"), (project / ".state.lock", "delete"),
                (project / "state.json", "delete"), (rdir, "delete"), (rdir / "result.json", "delete"),
            ))
        args += ("--older-than-days", "0")
        self.assertEqual(self.json_cli(*args)["projects"][0]["status"], "candidate")
        self.assertEqual(self.json_cli(*args, "--apply")["projects"][0]["status"], "pruned")

        directory = self.root / "hooks" / ".reviewer_loop_state"
        directory.mkdir(parents=True, mode=0o700)
        state = directory / ("a" * 32 + ".json")
        lock = state.with_suffix(".lock")
        state.touch(mode=0o600)
        lock.touch(mode=0o600)
        inode = lock.stat().st_ino
        args = ("prune", "--all", "--include-hook-state")
        if sys.platform == "darwin":
            check_denials(args, "hook_state", directory, ((directory, "delete_child"), (state, "delete")))
        args += ("--older-than-days", "0")
        with deny(lock, "delete") if sys.platform == "darwin" else contextlib.nullcontext():
            self.assertEqual(self.json_cli(*args)["hook_state"][0]["status"], "candidate")
            self.assertEqual(self.json_cli(*args, "--apply")["hook_state"][0]["status"], "pruned")
            self.assertEqual(lock.stat().st_ino, inode)

    def test_prune_mid_delete_fault_preserves_state_and_lock(self):
        project = self.prune_fixture()
        self.round(project, "round-001")
        (project / "rounds").rename(project / "archive")
        rdir = self.round(project, "round-002")
        (project / "aux").touch()
        protected = [project / name for name in ("aux", "state.json", ".state.lock")]
        before = [(path.stat().st_ino, path.read_bytes()) for path in protected]
        listdir, unlink = os.listdir, os.unlink

        def fail_in_round(name, *, dir_fd):
            if os.path.samestat(os.fstat(dir_fd), rdir.stat()):
                raise OSError(errno.EIO, "injected round failure")
            unlink(name, dir_fd=dir_fd)

        args = ("prune", "--project", project.name, "--older-than-days", "0", "--apply")
        # Force a hostile enumeration order even on hosts that list directories alphabetically.
        with (mock.patch.object(os, "listdir", side_effect=lambda fd: sorted(listdir(fd), reverse=True)),
              mock.patch.object(os, "unlink", side_effect=fail_in_round)):
            row = self.json_cli(*args, expected=1)["projects"][0]
        self.assertEqual(row["status"], "blocked")
        self.assertIn("injected round failure", row["reason"])
        self.assertEqual([(path.stat().st_ino, path.read_bytes()) for path in protected], before)
        self.assertFalse((project / "archive").exists())
        with mock.patch.object(os, "unlink", wraps=unlink) as removed:
            self.assertEqual(self.json_cli(*args)["projects"][0]["status"], "pruned")
        self.assertEqual([call.args[0] for call in removed.call_args_list[-3:]], [path.name for path in protected])

    def test_prune_read_only_file_in_writable_directory(self):
        project = self.prune_fixture()
        rdir = self.round(project, "round-001")
        rdir.chmod(0o700)
        (rdir / "result.json").chmod(0o400)
        args = ("prune", "--project", project.name, "--older-than-days", "0")
        self.assertEqual(self.json_cli(*args)["projects"][0]["status"], "candidate")
        self.assertEqual(self.json_cli(*args, "--apply")["projects"][0]["status"], "pruned")
        self.assertFalse(project.exists())

    def test_prune_sticky_directory_requires_parent_or_child_ownership(self):
        project = self.prune_fixture()
        rdir = self.round(project, "round-001")
        before = self.footprint(project)
        args = ("prune", "--project", project.name, "--older-than-days", "0")
        for directory in (rdir, project.parent):
            with self.subTest(directory=directory.name):
                directory.chmod(0o1700)
                with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
                    for options in ((), ("--apply",)):
                        row = self.json_cli(*args, *options, expected=1)["projects"][0]
                        self.assertEqual(row["status"], "blocked")
                        self.assertIn("Sticky directory", row["reason"])
                        self.assertEqual(self.footprint(project), before)
                self.assertEqual(self.json_cli(*args)["projects"][0]["status"], "candidate")
                directory.chmod(0o700)

    def test_prune_immutable_and_append_flags(self):
        for name, fallback in (("UF_IMMUTABLE", 2), ("UF_APPEND", 4)):
            flag = getattr(stat, name, fallback)
            with self.subTest(name=name), mock.patch.object(
                bridge, "_PRUNE_IMMUTABLE_FLAGS", bridge._PRUNE_IMMUTABLE_FLAGS or flag,
            ):
                with self.assertRaisesRegex(PermissionError, "Immutable or append-only entry cannot be pruned: item"):
                    bridge._check_prune_flags(mock.Mock(st_flags=flag), "item")

    def test_prune_requires_settled_receipts_even_with_empty_inflight_index(self):
        for case in ("queued", "intent", "orphan", "mismatch", "settled"):
            with self.subTest(case=case):
                project = self.prune_fixture(case)
                phase = case if case in ("queued", "intent") else "finalized"
                rdir = self.round(project, "round-001", phase=phase, date="1970-01-01T00:01:40Z")
                if case == "orphan":
                    (rdir / "dispatch.json").unlink()
                elif case == "mismatch":
                    result = rdir / "result.json"
                    result.write_text(json.dumps({**self.read(result), "run_token": "different"}))
                    (project / "rounds").rename(project / "archive")
                for entry in project.rglob("*"):
                    os.utime(entry, (100, 100))
                before = self.footprint(project)
                for options in ((), ("--apply",)):
                    expected = 0 if case == "settled" else 1
                    result = self.json_cli("prune", "--project", case, *options, expected=expected)
                    if case == "settled":
                        self.assertEqual(result["projects"][0]["status"], "pruned" if options else "candidate")
                        if options:
                            self.assertFalse(project.exists())
                            continue
                    else:
                        self.assertEqual(result["projects"][0]["status"], "blocked")
                        self.assertEqual(result["reclaimed_bytes"], 0)
                    self.assertEqual(self.footprint(project), before)

    def test_prune_checks_every_receipt_target_before_deleting_history(self):
        for location in ("unindexed", "older", "archive"):
            for field in ("thread_id", "turn_id"):
                with self.subTest(location=location, field=field):
                    name = f"{location}-{field}"
                    latest = {"round_id": "round-002", "status": "task_complete"}
                    project = self.prune_fixture(name, **({} if location == "unindexed" else {"last_round": latest}))
                    old = self.round(project, "round-001")
                    if location == "archive":
                        (project / "rounds").rename(project / "archive")
                        old = project / "archive" / old.name
                    if location != "unindexed":
                        self.round(project, "round-002")
                    dispatch = old / "dispatch.json"
                    result = old / "result.json"
                    dispatch.write_text(json.dumps({**self.read(dispatch), "thread_id": "ours", "target_turn_id": "turn"}))
                    matching = {**self.read(result), "thread_id": "ours", "turn_id": "turn"}
                    result.write_text(json.dumps({**matching, field: "foreign"}))
                    before = self.footprint(project)
                    args = ("prune", "--project", name, "--older-than-days", "0")
                    for options in ((), ("--apply",)):
                        data = self.json_cli(*args, *options, expected=1)
                        self.assertEqual(data["projects"][0]["status"], "blocked")
                        self.assertEqual(data["reclaimed_bytes"], 0)
                        self.assertEqual(self.footprint(project), before)
                    result.write_text(json.dumps(matching))
                    self.assertEqual(self.json_cli(*args)["projects"][0]["status"], "candidate")
                    self.assertEqual(self.json_cli(*args, "--apply")["projects"][0]["status"], "pruned")
                    self.assertFalse(project.exists())

    def test_prune_state_relay_locks_and_migration(self):
        self.prune_fixture("bound", bound=True, thread_id="thread-a")
        self.prune_fixture("running", in_flight_rounds={"round-001": {"round_id": "round-001"}})
        self.prune_fixture("launcher")
        self.prune_fixture("target", desktop_relay={
            "action": "create", "request_id": "a" * 32, "requested_at_ms": 0, "launcher_project": "launcher",
            "launcher_thread_id": str(uuid.uuid4()), "codex_home": str(self.codex_home),
            "launcher_round_id": "round-001", "project": "target",
            "target": {"root": str(self.repo), "project_id": "fixture"},
        })
        args = ("prune", "--older-than-days", "0", "--apply")
        rows = self.json_cli(*args, "--all")["projects"]
        self.assertEqual([row["status"] for row in rows], ["skipped"] * 4)
        self.assertIn("launcher", next(row["reason"] for row in rows if row["project"] == "launcher"))
        project = self.prune_fixture()
        for lock in (bridge.state_lock(self.root, "alpha"), bridge._namespace_lock(self.root)):
            with lock:
                self.assertEqual(self.json_cli(*args, "--project", "alpha", expected=1)["projects"][0]["status"], "busy")
        (self.root / ".migrate-staging-fixture").mkdir()
        self.assertEqual(self.json_cli(*args, "--project", "alpha", expected=1)["projects"][0]["status"], "blocked")
        self.assertTrue(project.exists())

    def test_prune_all_linear_state_reads_and_exclusive_relay_scan(self):
        names = [f"entry-{n}" for n in range(24)]
        for name in names:
            self.prune_fixture(name)
        args = ("prune", "--all", "--older-than-days", "0")
        before = self.footprint(self.root)
        remove = bridge._prune_rmdir

        def under_namespace(*params):
            with self.assertRaises(BlockingIOError), bridge._namespace_lock(self.root, nonblocking=True):
                self.fail("relay writer entered during prune")
            return remove(*params)

        for options in ((), ("--apply",)):
            with (mock.patch.object(bridge, "_namespace_states", wraps=bridge._namespace_states) as scans,
                  mock.patch.object(bridge, "_read_state_unlocked", wraps=bridge._read_state_unlocked) as reads,
                  mock.patch.object(bridge, "_prune_rmdir", side_effect=under_namespace)):
                rows = self.json_cli(*args, *options)["projects"]
                self.assertEqual([row["status"] for row in rows], ["pruned" if options else "candidate"] * len(names))
                self.assertEqual(scans.call_count, 1)
                self.assertLessEqual(reads.call_count, 3 * len(names))
                if not options:
                    self.assertEqual(self.footprint(self.root), before)

    def test_prune_all_namespace_busy_and_corrupt_sibling_block_the_batch(self):
        args = ("prune", "--all", "--older-than-days", "0", "--include-hook-state")
        with bridge._namespace_lock(self.root), mock.patch.object(bridge, "_prune_hooks") as hooks:
            self.assertEqual(self.json_cli(*args, "--apply", expected=1)["projects"][0]["status"], "busy")
            hooks.assert_not_called()
        first = self.prune_fixture("alpha")
        last = self.prune_fixture("zulu")
        with bridge._namespace_lock(self.root), mock.patch.object(bridge, "_prune_hooks") as hooks:
            rows = self.json_cli(*args, "--apply", expected=1)["projects"]
            self.assertEqual([row["status"] for row in rows], ["busy"] * 2)
            hooks.assert_not_called()
        (last / "state.json").write_text("{")
        for options in ((), ("--apply",)):
            rows = self.json_cli(*args, *options, expected=1)["projects"]
            self.assertEqual([row["status"] for row in rows], ["blocked"] * 2)
            self.assertTrue(first.exists())

    def test_prune_alias_and_linked_project_blocked(self):
        project = self.prune_fixture()
        link = project.parent / "linked"
        link.symlink_to(project)
        for name in ("ALPHA", link.name):
            result = self.json_cli("prune", "--project", name, "--apply", "--older-than-days", "0", expected=1)
            self.assertEqual(result["projects"][0]["status"], "blocked")
            self.assertTrue(project.exists())

    def test_prune_conservative_activity(self):
        future = "2099-02-01T12:00:00.123456789Z"
        for field in ("archived_at", "unbound_at", "bound_at", "updated_at", "last_round", "rounds", "archive",
                      "unknown", "mtime", "old"):
            with self.subTest(field=field):
                data = {}
                if field == "last_round":
                    data["last_round"] = {"round_id": "round-001", "completed_at": future}
                elif field == "unknown":
                    data["updated_at"] = "invalid"
                elif field.endswith("_at"):
                    data[field] = future
                project = self.prune_fixture(field, **data)
                if field in ("rounds", "archive"):
                    result = project / field / "round-001" / "result.json"
                    result.parent.mkdir(parents=True)
                    result.write_text(json.dumps({"completed_at": future}))
                (project / "attachment").touch()
                for entry in project.rglob("*"):
                    if entry.name != "attachment" or field != "mtime":
                        os.utime(entry, (1, 1))
                row = self.json_cli("prune", "--project", field, "--apply")["projects"][0]
                self.assertEqual(row["status"], "pruned" if field == "old" else "skipped")
                self.assertEqual(project.exists(), field != "old")

    def test_prune_rejects_unsafe_project_before_any_deletion(self):
        outside = self.base / "other.md"
        outside.write_text("outside")
        for kind in ("symlink", "hardlink", "fifo", ".git", "plugin.json", "missing-lock", "implicit-bound"):
            project = self.prune_fixture("test-" + kind)
            bad = project / "nested" / "file.md"
            bad.parent.mkdir()
            if kind == "symlink":
                bad.symlink_to(outside)
            elif kind == "hardlink":
                os.link(outside, bad)
            elif kind == "fifo":
                os.mkfifo(bad)
            elif kind == "missing-lock":
                (project / ".state.lock").unlink()
            elif kind == "implicit-bound":
                (project / "state.json").write_text(json.dumps({"project": project.name}))
            else:
                (bad.parent / kind).touch()
            before = list(project.rglob("*"))
            for options in ((), ("--apply",)):
                row = self.json_cli("prune", "--project", project.name, "--older-than-days", "0", *options,
                                    expected=1)["projects"][0]
                self.assertEqual(row["status"], "blocked")
                self.assertCountEqual(list(project.rglob("*")), before)
        self.assertEqual(outside.read_text(), "outside")

    def test_prune_hook_lock_sentinels_and_guard_boundaries(self):
        directory = self.root / "hooks" / ".reviewer_loop_state"
        directory.mkdir(parents=True, mode=0o700)
        args = ("prune", "--include-hook-state", "--all")
        state = directory / ("a" * 32 + ".json")
        lock = state.with_suffix(".lock")
        orphan = directory / ("b" * 32 + ".lock")
        for file in (state, lock, orphan):
            file.touch(mode=0o600)
        state.write_text("{}")
        os.utime(state, (1, 1))
        self.assertEqual(self.json_cli(*args, "--apply")["hook_state"][0]["status"], "skipped")
        os.utime(lock, (1, 1))
        with lock.open() as sentinel:
            fcntl.flock(sentinel, fcntl.LOCK_EX)
            for options in ((), ("--apply",)):
                self.assertEqual(self.json_cli(*args, *options, expected=1)["hook_state"][0]["status"], "busy")
        before = self.footprint(self.root)
        preview = self.json_cli(*args)
        self.assertEqual(self.footprint(self.root), before)
        self.assertEqual(preview["hook_state"][0]["status"], "candidate")
        identity = lock.stat().st_ino
        applied = self.json_cli(*args, "--apply")
        self.assertEqual((applied["reclaimed_bytes"], applied["preserved_locks"]), (2, 2))
        self.assertFalse(state.exists())
        self.assertEqual(lock.stat().st_ino, identity)
        self.assertTrue(orphan.is_file())

    def test_prune_unsafe_hook_state(self):
        directory = self.root / "hooks" / ".reviewer_loop_state"
        directory.mkdir(parents=True, mode=0o700)
        state = directory / ("a" * 32 + ".json")
        lock = state.with_suffix(".lock")
        state.touch(mode=0o600)
        extra = self.base / "external"
        extra.touch(mode=0o600)
        for kind in ("missing", "wrong-mode", "symlink", "hardlink", "fifo", "state-mode", "dir-mode", "dir-link"):
            with self.subTest(kind=kind):
                lock.unlink(missing_ok=True)
                if kind == "symlink":
                    lock.symlink_to(extra)
                elif kind == "hardlink":
                    os.link(extra, lock)
                elif kind == "fifo":
                    os.mkfifo(lock)
                elif kind != "missing":
                    lock.touch(mode=0o600)
                if kind == "wrong-mode":
                    lock.chmod(0o644)
                if kind == "state-mode":
                    state.chmod(0o644)
                if kind == "dir-mode":
                    directory.chmod(0o755)
                if kind == "dir-link":
                    directory.symlink_to(directory.rename(self.base / "counters"))
                result = self.json_cli("prune", "--all", "--include-hook-state", "--older-than-days", "0",
                                       "--apply", expected=1)
                self.assertTrue(any(row["status"] == "blocked" for row in result["hook_state"]))
                self.assertTrue(state.exists())
                self.assertEqual(os.path.lexists(lock), kind != "missing")
                state.chmod(0o600)
                directory.chmod(0o700)

    def test_gc_syncs_both_rename_parents_and_first_archive_link(self):
        project = self.bind()
        archive = project / "archive"
        mkdir, rename, sync_directory = Path.mkdir, Path.rename, bridge._sync_directory
        for first in (True, False):
            with self.subTest(first=first):
                rdir = self.round(project, "first" if first else "second")
                target = archive / rdir.name
                events = []

                def trace_mkdir(path, *args, **kwargs):
                    events.append(("mkdir", path))
                    mkdir(path, *args, **kwargs)

                def trace_rename(source, destination):
                    events.append(("rename", source, destination))
                    return rename(source, destination)

                def trace_directory(directory):
                    events.append(("sync", directory))
                    sync_directory(directory)

                with (mock.patch.object(Path, "mkdir", autospec=True, side_effect=trace_mkdir),
                      mock.patch.object(Path, "rename", autospec=True, side_effect=trace_rename),
                      mock.patch.object(bridge, "_sync_directory", side_effect=trace_directory)):
                    output = self.json_cli("gc", "--project", project.name, "--older-than-days", "0", "--apply")

                expected = [("rename", rdir, target), ("sync", archive), ("sync", rdir.parent)]
                expected.extend(("sync", path) for path in self.directory_chain(project))
                if first:
                    expected.insert(0, ("mkdir", archive))
                self.assertEqual(events, expected)
                self.assertEqual([row["status"] for row in output["rounds"]], ["archived"])
                self.assertFalse(rdir.exists())
                self.assertTrue((target / "result.json").is_file())

    def test_gc_sync_failure_preserves_visible_archive_and_reports_nonzero(self):
        project = self.bind()
        rdir = self.round(project, "first")
        later = self.round(project, "second")
        archive = project / "archive"
        before = self.footprint(rdir)
        sync_directory = bridge._sync_directory

        def fail_archive_link(directory):
            if directory == project:
                raise OSError("injected archive link sync")
            sync_directory(directory)

        with mock.patch.object(bridge, "_sync_directory", side_effect=fail_archive_link):
            output = self.json_cli("gc", "--project", project.name, "--older-than-days", "0", "--apply", expected=1)
        row = output["rounds"][0]
        self.assertEqual((row["round_id"], row["status"]), (rdir.name, "blocked"))
        self.assertIn("directory durability is unconfirmed", row["reason"])
        self.assertIn("may already be visible", row["reason"])
        self.assertIn("injected archive link sync", row["reason"])
        self.assertFalse(rdir.exists())
        self.assertEqual(self.footprint(archive / rdir.name), before)
        self.assertTrue(later.exists())

        with mock.patch.object(bridge, "_sync_directory", side_effect=fail_archive_link):
            retry = self.json_cli("gc", "--project", project.name, "--older-than-days", "0", "--apply", expected=1)
        row = retry["rounds"][0]
        self.assertEqual((row["round_id"], row["status"]), (later.name, "blocked"))
        self.assertIn("injected archive link sync", row["reason"])
        self.assertFalse(later.exists())
        self.assertTrue((archive / later.name / "result.json").is_file())
        self.assertEqual(self.footprint(archive / rdir.name), before)

    def test_gc_only_moves_verified_settled_rounds_and_fences_all_late_writers(self):
        project = self.bind()
        old = self.round(project, "round-001")
        last = self.round(project, "last")
        pending = self.round(project, "pending")
        self.round(project, "stale", delivery="missing_or_stale_report")
        self.round(project, "bad-timestamp", date="unknown")
        future = self.round(project, "future", date="2125-01-01T00:00:00+00:00")
        receipt = future / "result.json"
        bridge._write_json_atomic(receipt, {
            **self.read(receipt), "turn_completed_at": "2025-01-01T00:00:00Z",
        })
        self.round(project, "rejected", phase="rejected")
        self.round(project, "unprepared").joinpath("round_meta.json").unlink()
        state = self.read(project / "state.json")
        bridge._write_json_atomic(project / "state.json", {
            **state, "last_round": {"round_id": last.name},
            "in_flight_rounds": {pending.name: self.read(pending / "dispatch.json")},
        })
        before = self.footprint(project)
        preview = self.json_cli("gc", "--older-than-days", "0")
        statuses = {row["round_id"]: row["status"] for row in preview["rounds"]}
        self.assertEqual([rid for rid, status in statuses.items() if status == "candidate"], [old.name])
        future_row = next(row for row in preview["rounds"] if row["round_id"] == future.name)
        self.assertEqual(future_row["reason"], "completion is newer than cutoff")
        self.assertEqual(self.footprint(project), before)
        code, _, error = self.cli("gc", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("requires --project NAME or --all", error)
        applied = self.json_cli("gc", "--project", "alpha", "--older-than-days", "0", "--apply")
        self.assertIn("archived", [row["status"] for row in applied["rounds"]])
        moved = project / "archive" / old.name
        result = self.read(moved / "result.json")
        token = result["run_token"]
        for opts in (("prepare-round",), ("dispatch", "--raw-message", "late", "--no-wait"),
                     ("watch", "--resume-inflight", "--reverify-report")):
            code, _, error = self.cli(*opts, "--project", "alpha", "--round-id", old.name)
            self.assertEqual(code, 1)
            self.assertIn("archived and read-only", error)
        writers = (
            lambda: bridge.commit_round_result(bridges_dir=self.root, project="alpha", round_id=old.name,
                                               rdir=old, run_token=token, dispatch_seq=3, result=result),
            lambda: bridge._make_checkpoint_callback(self.root, "alpha", old.name, old, token)({}),
            lambda: bridge._observe_round_queue(self.root, "alpha", old.name, old, self.codex_home, "thread-a", token),
            lambda: bridge._reverify_cached_result_if_requested(self.root, "alpha", old.name, {}, result, True),
        )
        for write in writers:
            with self.assertRaisesRegex(bridge.ArchivedRoundError, "archived and read-only"):
                write()
        self.assertFalse(old.exists())
        self.assertEqual(self.read(moved / "result.json"), result)
        code, output, error = self.cli("prepare-round", "--project", "alpha")
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["round_id"], "round-002")

    def test_task_error_reconciles_as_settled_and_gc_preserves_unverified_round(self):
        project = self.bind()
        failed = self.round(project, "failed", phase="queued")
        dispatch_path = failed / "dispatch.json"
        dispatch = self.read(dispatch_path)
        result = {
            **dispatch, "status": "task_error", "delivery_status": "not_applicable",
            "error_code": "rateLimitExceeded", "report_updated": True, "completed_at": "2025-01-01T00:00:00+00:00",
        }
        bridge._write_json_atomic(failed / "result.json", result)
        state_path = project / "state.json"
        bridge._write_json_atomic(state_path, {
            **self.read(state_path), "in_flight_rounds": {failed.name: dispatch},
        })

        state = bridge.load_state(self.root, "alpha")
        self.assertEqual(self.read(dispatch_path)["phase"], "finalized")
        self.assertEqual(state["in_flight_rounds"], {})
        self.assertEqual(state["last_round"]["status"], "task_error")
        self.assertEqual(self.json_cli("status", "--project", "alpha")["last_round"]["status"], "task_error")

        aborted = self.round(project, "interrupted", delivery="not_applicable")
        aborted_result = aborted / "result.json"
        bridge._write_json_atomic(aborted_result, {**self.read(aborted_result), "status": "turn_aborted"})
        last = self.round(project, "last")
        bridge._write_json_atomic(state_path, {**state, "last_round": {"round_id": last.name}})
        applied = self.json_cli("gc", "--project", "alpha", "--apply", "--older-than-days", "0")
        rows = {row["round_id"]: (row["status"], row["reason"]) for row in applied["rounds"]}
        self.assertEqual(rows[failed.name], ("skipped", "unverified report"))
        self.assertEqual(rows[failed.name], rows[aborted.name])
        self.assertEqual(self.read(failed / "result.json"), result)
        self.assertFalse((project / "archive").exists())

    def test_status_redacts_checkpoint_errors_and_projects_only_owned_terminal_receipts(self):
        project = self.bind()
        rdir = self.round(project, "pending", phase="queued")
        sidecar = rdir / "dispatch.json"
        sentinels = ("fixture-terminal-provider-text", "fixture-checkpoint-pending-text", "fixture-prefix-pending-text",
                     "fixture-observation-text", "fixture-telemetry-pending-text")

        def failure(message):
            return {"type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "ours",
                    "error": {"message": message, "additionalDetails": message + "-detail"}}}

        record = {**self.read(sidecar), "thread_id": "thread-a", "target_turn_id": "ours",
                  "pre_pending_null_aborts": [{"candidates": ["ours"], "event": failure(sentinels[2])}],
                  "checkpoint": {"offset": 200, "target_turn_id": "ours", "terminal_event": failure(sentinels[0]),
                                 "pending_null_aborts": [{"candidates": ["ours"], "event": failure(sentinels[1])}],
                                 "telemetry_history_v1": {
                                     "active": ["ours"],
                                     "pending": [{"candidates": ["ours"], "event": failure(sentinels[4])}],
                                     "next_anonymous": 0, "prefix_complete": True,
                                 },
                                 "turn_client_ids": {"ours": {"unexpected": "checkpoint-field"}},
                                 "terminal_client_turn_id": {"unexpected": "terminal-field"},
                                 "terminal_observation_v1": {"abort_error": sentinels[3]}}}
        bridge._write_json_atomic(sidecar, record)
        state_path = project / "state.json"
        bridge._write_json_atomic(state_path, {**self.read(state_path), "in_flight_rounds": {rdir.name: record}})
        before = self.footprint(project)
        single = self.json_cli("status", "--project", "alpha")
        bulk = self.json_cli("status", "--all")["projects"][0]
        for view in (single, bulk):
            for secret in sentinels:
                self.assertNotIn(secret, json.dumps(view))
            dispatch = view["in_flight_rounds"][rdir.name]
            self.assertEqual((dispatch["phase"], dispatch["run_token"], dispatch["dispatch_seq"]),
                             (record["phase"], record["run_token"], record["dispatch_seq"]))
            checkpoint = dispatch["checkpoint"]
            self.assertEqual(checkpoint["offset"], 200)
            self.assertEqual(checkpoint["terminal_event"]["payload"]["turn_id"], "ours")
            self.assertIsNone(checkpoint["terminal_event"]["payload"]["error"])
            self.assertIsNone(checkpoint["pending_null_aborts"][0]["event"]["payload"]["error"])
            self.assertIsNone(dispatch["pre_pending_null_aborts"][0]["event"]["payload"]["error"])
            self.assertNotIn("terminal_observation_v1", checkpoint)
            self.assertNotIn("telemetry_history_v1", checkpoint)
            self.assertNotIn("turn_client_ids", checkpoint)
            self.assertNotIn("terminal_client_turn_id", checkpoint)
        self.assertEqual(self.footprint(project), before)

        result = {"project": "alpha", "round_id": rdir.name, "run_token": record["run_token"], "dispatch_seq": 3,
                  "thread_id": "thread-a", "turn_id": "ours", "status": "turn_aborted", "delivery_status": "not_applicable",
                  "error_code": "rateLimitExceeded", "error_http_status": 429, "error_limit_kind": "rate_limit",
                  "error_message": "fixture-result-text", "error_additional_details": "fixture-result-detail", "token_usage": None}
        bridge._write_json_atomic(rdir / "result.json", {**result, "turn_id": "unrelated"})
        self.assertIsNone(self.json_cli("status", "--project", "alpha")["last_round"])
        bridge._write_json_atomic(rdir / "result.json", result)
        before = self.footprint(project)
        preview = self.json_cli("status", "--project", "alpha")["last_round"]
        self.assertEqual(self.footprint(project), before)
        expected = ("rateLimitExceeded", 429, "rate_limit")
        keys = ("error_code", "error_http_status", "error_limit_kind")
        self.assertEqual(tuple(preview[key] for key in keys), expected)
        self.assertNotIn("error_message", preview)
        self.assertNotIn("error_additional_details", preview)
        self.assertNotIn("token_usage", preview)
        self.assertEqual(bridge.load_state(self.root, "alpha")["last_round"], preview)
        self.assertEqual(self.json_cli("status", "--all")["projects"][0]["last_round"], preview)
        self.assertEqual(self.read(rdir / "result.json"), result)

    def test_status_omits_unbounded_or_sensitive_error_codes_from_owned_receipts(self):
        project = self.bind()
        rdir = self.round(project, "pending", phase="queued")
        record = {**self.read(rdir / "dispatch.json"), "thread_id": "thread-a", "target_turn_id": "ours"}
        bridge._write_json_atomic(rdir / "dispatch.json", record)
        state = project / "state.json"
        bridge._write_json_atomic(state, {**self.read(state), "in_flight_rounds": {rdir.name: record}})
        marker = "fixture" + "@" + "example.invalid"
        legacy = "Provider lookup failed for " + marker + " " + "x" * 480
        watcher = bridge.TurnWatchState(target_turn_id="ours", run_token=record["run_token"])
        error = {"code": legacy, "message": "Fixture error"}
        event = {"type": "event_msg", "payload": {"type": "turn_complete", "turn_id": "ours", "error": error}}
        self.assertTrue(bridge.process_rollout_object(event, watcher))
        result = bridge.build_result_summary(
            project="alpha", round_id=rdir.name, mode="review", dispatch_seq=3, thread_id="thread-a",
            rollout_path=self.rollout, status=watcher.terminal_status, watch_state=watcher, task_path=None,
            report_path=None, report_before_meta=None, git_snapshot={}, watch_elapsed_sec=1,
        )
        bridge.commit_round_result(bridges_dir=self.root, project="alpha", round_id=rdir.name, rdir=rdir,
                                   run_token=record["run_token"], dispatch_seq=3, result=result, watch_state=watcher)
        receipt = rdir / "result.json"
        for code in (legacy, "a" * 65, "sk-" + "a" * 24):
            with self.subTest(length=len(code)):
                bridge._write_json_atomic(receipt, {**result, "error_code": code})
                before = receipt.read_bytes()
                for view in (self.json_cli("status", "--project", "alpha"), self.json_cli("status", "--all")["projects"][0]):
                    self.assertEqual(view["last_round"]["round_id"], rdir.name)
                    self.assertIsNone(view["last_round"]["error_code"])
                    self.assertNotIn(code, json.dumps(view))
                self.assertEqual(receipt.read_bytes(), before)

    def test_checkpoint_cannot_pause_after_a_competing_result_is_visible(self):
        project = self.bind()
        rdir = self.round(project, "pending", phase="queued")
        sidecar, state_path = rdir / "dispatch.json", project / "state.json"
        record = {**self.read(sidecar), "thread_id": "thread-a", "target_turn_id": "ours"}
        bridge._write_json_atomic(sidecar, record)
        bridge._write_json_atomic(state_path, {**self.read(state_path), "in_flight_rounds": {rdir.name: record}})
        checkpoint = {"target_turn_id": "ours", "offset": 12, "fingerprint": {"dev": 1, "ino": 2}}
        callback = bridge._make_checkpoint_callback(self.root, "alpha", rdir.name, rdir, record["run_token"], dispatch_seq=3)
        self.assertTrue(callback(checkpoint))
        # The winning watcher published the receipt before its dispatch/index updates.
        result = rdir / "result.json"
        bridge._write_json_atomic(result, {
            "status": "turn_aborted", "project": "alpha", "round_id": rdir.name, "thread_id": "thread-a",
            "dispatch_seq": 3, "run_token": record["run_token"], "turn_id": "ours",
        })
        before = [path.read_bytes() for path in (sidecar, state_path, result)]
        self.assertFalse(callback({**checkpoint, "offset": 35}))
        self.assertEqual([path.read_bytes() for path in (sidecar, state_path, result)], before)

    def test_checkpoint_callback_and_reconciliation_keep_the_terminal_snapshot_whole(self):
        project = self.bind()
        rdir = self.round(project, "pending", phase="queued")
        dpath, spath = rdir / "dispatch.json", project / "state.json"
        record = {**self.read(dpath), "thread_id": "thread-a", "target_turn_id": "ours"}
        bridge._write_json_atomic(dpath, record)
        bridge._write_json_atomic(spath, {**self.read(spath), "in_flight_rounds": {rdir.name: record}})
        callback = bridge._make_checkpoint_callback(self.root, "alpha", rdir.name, rdir, record["run_token"], dispatch_seq=3)
        active = {"target_turn_id": "ours", "offset": 90, "fingerprint": {"dev": 1, "ino": 2}}
        callback(active)
        callback({**active, "offset": 30})
        self.assertEqual(self.read(dpath)["checkpoint"], active)
        terminal = {**active, "offset": 100, "terminal_status": "turn_aborted", "terminal_event": {
            "type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "ours", "reason": "fixture"},
        }}
        with mock.patch.object(bridge, "_write_state_unlocked", side_effect=OSError("fixture index interruption")):
            with self.assertRaisesRegex(OSError, "index interruption"):
                callback(terminal)
        self.assertEqual(self.read(spath)["in_flight_rounds"][rdir.name]["checkpoint"], active)
        self.assertEqual(self.read(dpath)["checkpoint"], terminal)
        self.assertEqual(bridge._merge_dispatch_records(self.read(spath)["in_flight_rounds"][rdir.name], self.read(dpath))
                         ["checkpoint"], terminal)
        callback({**active, "offset": 990, "fingerprint": {"dev": 1, "ino": 3}})
        callback({**active, "target_turn_id": "other"})
        stale = bridge._make_checkpoint_callback(self.root, "alpha", rdir.name, rdir, record["run_token"], dispatch_seq=2)
        stale(active)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            callback({**terminal, "terminal_status": "task_complete", "terminal_event": {
                "type": "event_msg", "payload": {"type": "task_complete", "turn_id": "ours"},
            }})
        self.assertIn("Conflicting terminal checkpoints", stderr.getvalue())
        self.assertEqual(self.read(dpath)["checkpoint"], terminal)
        self.assertEqual(self.read(spath)["in_flight_rounds"][rdir.name]["checkpoint"], terminal)

    def test_delivery_upgrade_freezes_first_observation_and_keeps_legacy_receipt_shape(self):
        project = self.bind()
        totals = {"input_tokens": 2, "output_tokens": 1, "cached_input_tokens": 0, "reasoning_output_tokens": None,
                  "total_tokens": 3}
        usage = {"coverage": "observed", "source": "token_count", "totals": totals,
                 "by_model": [{"model": None, "totals": totals}]}
        for name, observed in (("observed", usage), ("none", None), ("legacy", None)):
            with self.subTest(name=name):
                rdir = self.round(project, name, phase="queued")
                dispatch = {**self.read(rdir / "dispatch.json"), "thread_id": "thread-a", "report_path": str(rdir / "report.md")}
                bridge._write_json_atomic(rdir / "dispatch.json", dispatch)
                original = {**dispatch, "status": "task_complete", "turn_id": "ours", "report_updated": False,
                            "delivery_status": "missing_or_stale_report", "completed_at": "2025-01-01T00:00:00+00:00"}
                if name != "legacy":
                    original["token_usage"] = observed
                    original["error_http_status"] = None
                options = {"bridges_dir": self.root, "project": "alpha", "round_id": rdir.name, "rdir": rdir,
                           "run_token": dispatch["run_token"], "dispatch_seq": dispatch["dispatch_seq"]}
                bridge.commit_round_result(**options, result=original)
                path = rdir / "result.json"
                before = path.read_bytes()
                late = {**original, "delivery_status": "verified", "report_updated": True,
                        "report_preview": "Unrelated fixture preview"}
                with self.assertRaisesRegex(ValueError, "different dispatch owner or target"):
                    bridge.commit_round_result(**options, result={**late, "thread_id": "late-thread"})
                self.assertEqual(path.read_bytes(), before)
                retained, _ = bridge.commit_round_result(**options, result={**late, "report_path": str(rdir / "late-report.md")})
                self.assertEqual(retained["delivery_status"], "missing_or_stale_report")
                self.assertEqual(path.read_bytes(), before)
                upgraded, _ = bridge.commit_round_result(**options, result={
                    **original, "report_updated": True, "delivery_status": "verified", "token_usage": {"replacement": True},
                    "completed_at": "2025-02-01T00:00:00+00:00", "error_http_status": 429,
                })
                self.assertTrue(upgraded["report_updated"])
                self.assertEqual(upgraded["delivery_status"], "verified")
                self.assertEqual(upgraded["completed_at"], original["completed_at"])
                if name == "legacy":
                    self.assertNotIn("token_usage", upgraded)
                    self.assertNotIn("error_http_status", upgraded)
                else:
                    self.assertEqual(upgraded["token_usage"], observed)
                    self.assertIsNone(upgraded["error_http_status"])
                self.assertIsNone(self.json_cli("status", "--project", "alpha")["last_round"]["error_http_status"])

    def test_gc_duplicate_archive_is_never_overwritten(self):
        project = self.bind()
        rdir = self.round(project, "one")
        destination = project / "archive" / rdir.name
        destination.mkdir(parents=True)
        result = self.json_cli("gc", "--all", "--apply", "--older-than-days", "0", expected=1)
        self.assertIn("already exists", result["rounds"][0]["reason"])
        self.assertTrue(rdir.exists())
        self.assertEqual(list(destination.iterdir()), [])

    def test_gc_protects_last_and_inflight_case_aliases(self):
        project = self.bind()
        last = self.round(project, "Last")
        pending = self.round(project, "Pending")
        state = self.read(project / "state.json")
        bridge._write_json_atomic(project / "state.json", {
            **state, "last_round": {"round_id": last.name.lower()},
            "in_flight_rounds": {"pending": {**self.read(pending / "dispatch.json"), "round_id": "pending"}},
        })
        result = self.json_cli("gc", "--all", "--apply", "--older-than-days", "0")
        self.assertEqual({row["reason"] for row in result["rounds"]}, {"last_round", "in flight"})
        self.assertFalse((project / "archive").exists())

    def test_migrate_dry_run_apply_exact_pointer_scope_and_no_overwrite(self):
        checkout = self.base / "legacy checkout"
        checkout.mkdir()
        (checkout / ".git").mkdir()
        legacy = checkout / "legacy 档案"
        source = self.legacy_project(legacy, "食品 项目")
        rdir = self.round(source, "历史 round")
        task, report = rdir / "task.md", rdir / "report.md"
        task.write_text(f"Historical task references {report}\n", encoding="utf-8")
        report.write_text("交付证明\n", encoding="utf-8")
        override = self.base / "external report.md"
        override.symlink_to(report)
        for filename in ("round_meta.json", "dispatch.json", "result.json"):
            path = rdir / filename
            bridge._write_json_atomic(path, {
                **self.read(path), "task_path": str(task), "report_path": str(override if filename == "result.json" else report),
                "rollout_path": str(task), "repo_path": str(report), "metadata": {"report_path": str(report)},
            })
        state_path = source / "state.json"
        bridge._write_json_atomic(state_path, {
            **self.read(state_path), "last_round": {"round_id": rdir.name, "result_path": str(rdir / "result.json"),
                                                    "report_path": str(report), "rollout_path": str(task)},
        })
        unmanaged = rdir / "appendix.json"
        unmanaged.write_text(f'{{"path": {json.dumps(str(report))}}}', encoding="utf-8")
        baseline = self.footprint(source)
        dry = self.json_cli("migrate", "--from", str(legacy))["projects"][0]
        target = self.root / "projects" / source.name
        self.assertEqual(dry, {"project": source.name, "source": str(source), "target": str(target), "status": "candidate"})
        self.assertFalse(self.root.exists())
        applied = self.json_cli("migrate", "--from", str(legacy), "--apply")["projects"][0]
        self.assertEqual(applied["status"], "migrated")
        self.assertEqual(self.footprint(source), baseline)
        moved = target / "rounds" / rdir.name
        for filename in ("round_meta.json", "dispatch.json", "result.json"):
            migrated = self.read(moved / filename)
            self.assertEqual(migrated["task_path"], str(moved / task.name))
            self.assertEqual(migrated["report_path"], str(override if filename == "result.json" else moved / report.name))
            self.assertEqual(migrated["rollout_path"], str(task))
            self.assertEqual(migrated["repo_path"], str(report))
            self.assertEqual(migrated["metadata"]["report_path"], str(report))
        state = self.read(target / state_path.name)
        self.assertEqual(state["last_round"]["result_path"], str(moved / "result.json"))
        self.assertEqual(state["last_round"]["report_path"], str(moved / "report.md"))
        self.assertEqual(state["last_round"]["rollout_path"], str(task))
        for unchanged in (task, report, unmanaged):
            self.assertEqual((moved / unchanged.name).read_bytes(), unchanged.read_bytes())
        snapshot = self.footprint(self.root)
        refused = self.json_cli("migrate", "--from", str(legacy), "--apply", expected=1)["projects"][0]
        self.assertIn("already exists", refused["reason"])
        self.assertEqual(self.footprint(self.root), snapshot)

    def test_migrate_blocks_inflight_unknown_busy_and_stale_pending_tasks(self):
        legacy = self.base / "legacy"
        active = self.legacy_project(legacy, "active")
        inflight = self.round(active, "inflight", phase="queued")
        state = self.read(active / "state.json")
        bridge._write_json_atomic(active / "state.json", {
            **state, "in_flight_rounds": {inflight.name: self.read(inflight / "dispatch.json")},
        })
        unknown = self.legacy_project(legacy, "unknown")
        self.round(unknown, "unknown-dispatch", phase="unknown")
        locked = self.legacy_project(legacy, "locked")
        stale = self.legacy_project(legacy, "stale")
        task = stale / "rounds" / "prepared" / "task.md"
        task.parent.mkdir(parents=True)
        task.write_text(f"Write to {task.with_name('report.md')}\n", encoding="utf-8")
        with bridge._file_lock(locked / ".state.lock"):
            for options in ((), ("--apply",)):
                rows = self.json_cli("migrate", "--from", str(legacy), *options, expected=1)["projects"]
                reasons = {row["project"]: row["reason"] for row in rows}
                self.assertIn("in-flight", reasons["active"])
                self.assertIn("phase 'unknown'", reasons["unknown"])
                self.assertIn("lock is held", reasons["locked"])
                self.assertIn("legacy handoff path", reasons["stale"])
        self.assertFalse(self.root.exists())

    def test_migrate_uses_v01_label_and_rechecks_namespace_before_publication(self):
        legacy = self.base / "flat"
        source = self.legacy_project(legacy, "demo_space")
        sfile = source / "state.json"
        bridge._write_json_atomic(sfile, {**self.read(sfile), "project": "demo space"})
        target = self.root / "projects" / "demo space"
        row = self.json_cli("migrate", "--from", str(legacy))["projects"][0]
        self.assertEqual((row["project"], row["target"]), ("demo space", str(target)))
        stage_project = bridge._stage_migration_project

        def stage_and_create_conflict(src, staged, dest):
            stage_project(src, staged, dest)
            dest.mkdir(parents=True)

        with mock.patch.object(bridge, "_stage_migration_project", side_effect=stage_and_create_conflict):
            code, _, error = self.cli("migrate", "--from", str(legacy), "--apply")
        self.assertEqual(code, 1)
        self.assertIn("already exists", error)
        self.assertEqual(list(target.iterdir()), [])
        self.assertEqual(list(self.root.glob(".migrate-staging-*")), [])
        target.rmdir()
        self.json_cli("migrate", "--from", str(legacy), "--apply")
        self.assertEqual(self.read(target / sfile.name)["project"], "demo space")
        self.assertTrue(self.json_cli("status", "--project", "demo space")["bound"])

    def test_partial_migration_fences_later_mutations_and_preserves_source(self):
        legacy = self.base / "legacy"
        self.legacy_project(legacy, "alpha")
        self.legacy_project(legacy, "beta")
        before = self.footprint(legacy)
        rename = Path.rename

        def fail_second(entry, target):
            if entry.name == "beta":
                raise OSError("synthetic publication failure")
            return rename(entry, target)

        with mock.patch.object(Path, "rename", fail_second):
            code, _, error = self.cli("migrate", "--from", str(legacy), "--apply")
        self.assertEqual(code, 1)
        self.assertIn("stopped after publishing alpha", error)
        stage, = self.root.glob(".migrate-staging-*")
        self.assertTrue((stage / "beta" / "state.json").is_file())
        self.assertEqual(self.footprint(legacy), before)
        for options in (("bind", "--project", "beta"), ("unbind", "--project", "alpha"),
                        ("prepare-round", "--project", "alpha"), ("gc", "--all", "--apply")):
            code, output, error = self.cli(*options)
            self.assertEqual(code, 1)
            self.assertIn("Incomplete migration", error or output)
        self.assertEqual(self.json_cli("status", "--all")["projects"][0]["project"], "alpha")

    def test_conflicting_legacy_index_ownership_is_rejected_before_normalization(self):
        project = self.bind()
        rdir = self.round(project, "pending", phase="queued")
        receipt = self.read(rdir / "dispatch.json")
        state_path = project / "state.json"
        state = self.read(state_path)
        current = {**state, "in_flight_rounds": {rdir.name: receipt}}
        for conflict in ({"run_token": "other-attempt"}, {"dispatch_seq": receipt["dispatch_seq"] + 1}):
            with self.subTest(conflict=conflict):
                bridge._write_json_atomic(state_path, {**current, "in_flight": {**receipt, **conflict}})
                before = self.footprint(project)
                status = self.json_cli("status", "--all", expected=1)["projects"][0]
                self.assertIn("Conflicting in-flight ownership", status["reason"])
                code, _, error = self.cli("unbind", "--project", "alpha")
                self.assertEqual(code, 1)
                self.assertIn("Conflicting in-flight ownership", error)
                self.assertEqual(self.footprint(project), before)
        bridge._write_json_atomic(state_path, {**state, "in_flight": receipt})
        status = self.json_cli("status", "--all")["projects"][0]
        self.assertEqual(status["in_flight_rounds"], {rdir.name: receipt})
        bridge._write_json_atomic(state_path, {**current, "in_flight": {**receipt, "phase": "intent"}})
        self.assertEqual(self.json_cli("status", "--all")["projects"][0]["in_flight_rounds"], {rdir.name: receipt})

    def test_foreign_project_in_any_round_receipt_blocks_lifecycle(self):
        project = self.bind()
        legacy = self.base / "legacy"
        source = self.legacy_project(legacy)
        active = self.round(project, "settled")
        historical = self.round(source, "settled")
        for name in ("round_meta.json", "dispatch.json", "result.json"):
            with self.subTest(receipt=name):
                paths = (active / name, historical / name)
                original = self.read(paths[0])
                for path in paths:
                    bridge._write_json_atomic(path, {**original, "project": "foreign"})
                status = self.json_cli("status", "--all", expected=1)["projects"][0]
                gc = self.json_cli("gc", "--all", "--apply", "--older-than-days", "0", expected=1)["rounds"][0]
                migration = self.json_cli("migrate", "--from", str(legacy), root=self.base / "destination",
                                          expected=1)["projects"][0]
                for row in (status, gc, migration):
                    self.assertIn("Round project or ID mismatch", row["reason"])
                code, _, error = self.cli("unbind", "--project", "alpha")
                self.assertEqual(code, 1)
                self.assertIn("Round project or ID mismatch", error)
                self.assertTrue(active.is_dir())
                for path in paths:
                    bridge._write_json_atomic(path, original)
        self.assertFalse((project / "archive").exists())
        self.assertTrue(self.read(project / "state.json")["bound"])

    def test_last_round_needs_matched_receipts_and_gc_needs_positive_ownership(self):
        project = self.bind()
        available = self.round(project, "available")
        last = project / "rounds" / "last"
        last.mkdir()
        state_path = project / "state.json"
        state = self.read(state_path)
        bridge._write_json_atomic(state_path, {**state, "last_round": {"round_id": last.name}})
        for command in (("status", "--all"), ("gc", "--all", "--apply", "--older-than-days", "0")):
            code, output, error = self.cli(*command)
            self.assertEqual(code, 1)
            self.assertIn("last_round has no matching terminal", output or error)
        code, _, error = self.cli("unbind", "--project", "alpha")
        self.assertEqual(code, 1)
        self.assertIn("last_round has no matching terminal", error)
        self.assertTrue(available.is_dir())
        last.rmdir()
        self.round(project, "last")
        last_result = last / "result.json"
        result = self.read(last_result)
        bridge._write_json_atomic(last_result, {**result, "dispatch_seq": result["dispatch_seq"] + 1})
        self.assertIn("last_round", self.json_cli("status", "--all", expected=1)["projects"][0]["reason"])
        bridge._write_json_atomic(last_result, result)
        bridge._write_json_atomic(state_path, {**state, "last_round": {"round_id": last.name, "status": "turn_aborted"}})
        self.assertIn("last_round status", self.json_cli("status", "--all", expected=1)["projects"][0]["reason"])
        snapshot = self.footprint(project)
        code, _, error = self.cli("unbind", "--project", "alpha")
        self.assertEqual(code, 1)
        self.assertIn("last_round status", error)
        self.assertEqual(self.footprint(project), snapshot)
        bridge._write_json_atomic(state_path, {**state, "last_round": {"round_id": last.name}})
        # Old matched receipts still establish history. They cannot be archived without proven ownership.
        for rdir in (last, available):
            for filename in ("dispatch.json", "result.json"):
                path = rdir / filename
                receipt = result.copy() if path == last_result else self.read(path)
                receipt.pop("dispatch_seq")
                receipt.pop("project")
                bridge._write_json_atomic(path, receipt)
        self.assertEqual(self.json_cli("status", "--all")["projects"][0]["status"], "ok")
        # Isolate the missing-project guard from the independent sequence verification.
        for filename in ("dispatch.json", "result.json"):
            path = available / filename
            bridge._write_json_atomic(path, {**self.read(path), "dispatch_seq": 3})
        rows = self.json_cli("gc", "--all", "--apply", "--older-than-days", "0")["rounds"]
        self.assertEqual({row["round_id"]: row["reason"] for row in rows}, {
            "available": "missing project ownership in round receipts", "last": "last_round",
        })
        self.assertTrue(available.is_dir())

    def test_preparation_and_archival_reject_unsafe_effective_round_paths(self):
        project = self.bind()
        code, _, error = self.cli("prepare-round", "--project", "alpha", "--round-id", "prepared", "--task-text", "Keep")
        self.assertEqual(code, 0, error)
        prepared = project / "rounds" / "prepared"
        marker = prepared / ".git"
        marker.write_text("gitdir: synthetic", encoding="utf-8")
        code, _, error = self.cli("prepare-round", "--project", "alpha", "--round-id", "prepared", "--task-text", "Replace")
        self.assertEqual(code, 1)
        self.assertIn("Git checkout or plugin", error)
        self.assertEqual((prepared / "task.md").read_text(encoding="utf-8"), "Keep")
        marker.unlink()
        rdir = self.round(project, "settled")
        archive = project / "archive"
        archive.mkdir()
        plugin = archive / "plugin.json"
        plugin.write_text("{}", encoding="utf-8")
        rows = self.json_cli("gc", "--all", "--apply", "--older-than-days", "0", expected=1)["rounds"]
        self.assertIn("Git checkout or plugin", next(row for row in rows if row["round_id"] == rdir.name)["reason"])
        self.assertTrue(rdir.is_dir())
        plugin.unlink()
        dispatch = rdir / "dispatch.json"
        bridge._write_json_atomic(dispatch, {**self.read(dispatch), "repo_path": str(archive / rdir.name)})
        rows = self.json_cli("gc", "--all", "--apply", "--older-than-days", "0", expected=1)["rounds"]
        self.assertIn("outside the bound repository", next(row for row in rows if row["round_id"] == rdir.name)["reason"])
        self.assertTrue(rdir.is_dir())
        self.assertFalse((archive / rdir.name).exists())

    def test_status_all_probes_only_bound_writer_locks(self):
        for name in ("idle", "active", "probe_failed", "unbound"):
            project = self.bind(name)
            state_path = project / "state.json"
            state = self.read(state_path)
            if name == "unbound":
                state.update(bound=False, thread_id=None, rollout_path=None)
            else:
                state["thread_id"] = name
            bridge._write_json_atomic(state_path, state)
        before = self.footprint(self.root)
        with mock.patch.object(bridge, "writer_lock_state", side_effect=lambda home, thread: thread) as probe:
            with mock.patch.object(bridge, "get_queued_items_for_thread") as queue:
                rows = self.json_cli("status", "--all")["projects"]
            queue.assert_not_called()
        self.assertEqual(probe.call_args_list, [mock.call(self.codex_home, result) for result in ("active", "idle", "probe_failed")])
        self.assertEqual({row["project"]: (row["desktop_lock_state"], row["desktop_lock_active"]) for row in rows}, {
            "active": ("active", True), "idle": ("idle", False), "probe_failed": ("probe_failed", None),
            "unbound": (None, None),
        })
        self.assertTrue(all(row["rollout_exists"] is None and row["queue_db_available"] is None for row in rows))
        self.assertEqual(self.footprint(self.root), before)

    def test_rework_quota_validation_preserves_count_only_legacy_bindings(self):
        project = self.bind()
        state_path = project / "state.json"
        state = self.read(state_path)
        legacy = self.base / "legacy"
        source = self.legacy_project(legacy)
        source_state = self.read(source / "state.json")
        for count, tokens in ((3, []), (-1, []), (True, ["token"]), (2, ["dup", "dup"]), (1, [7])):
            with self.subTest(count=count, tokens=tokens):
                invalid = {"batch_loops": {"batch": count}, "batch_rework_tokens": {"batch": tokens}}
                bridge._write_json_atomic(state_path, {**state, **invalid})
                bridge._write_json_atomic(source / "state.json", {**source_state, **invalid})
                before = self.footprint(self.root)
                for options in (("unbind", "--project", "alpha"), ("gc", "--all", "--apply"),
                                ("dispatch", "--project", "alpha", "--raw-message", "no", "--batch-id", "batch",
                                 "--rework", "--no-wait")):
                    with mock.patch.object(bridge.subprocess, "run") as subprocess_run:
                        code, output, error = self.cli(*options)
                    subprocess_run.assert_not_called()
                    self.assertEqual(code, 1)
                    self.assertIn("rework", output or error)
                rows = self.json_cli("migrate", "--from", str(legacy), "--apply", root=self.base / "destination",
                                     expected=1)["projects"]
                self.assertIn("rework", rows[0]["reason"])
                self.assertEqual(self.footprint(self.root), before)
        bridge._write_json_atomic(state_path, {**state, "batch_rework_tokens": None})
        missing = self.json_cli("status", "--all", expected=1)["projects"][0]
        self.assertEqual(missing["status"], "inconsistent")
        self.assertIn("Invalid batch_rework_tokens", missing["reason"])
        state.pop("batch_rework_tokens")
        bridge._write_json_atomic(state_path, {**state, "batch_loops": {"batch": 3}})
        with mock.patch.object(bridge.subprocess, "run") as subprocess_run:
            code, _, error = self.cli("dispatch", "--project", "alpha", "--raw-message", "no", "--batch-id", "batch",
                                      "--rework", "--no-wait")
        subprocess_run.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("3/3", error)
        self.json_cli("unbind", "--project", "alpha")
        persisted = self.read(state_path)
        self.assertEqual(persisted["batch_loops"], {"batch": 3})
        self.assertEqual(persisted["batch_rework_tokens"], {"batch": ["legacy-0", "legacy-1", "legacy-2"]})


if __name__ == "__main__":
    unittest.main()

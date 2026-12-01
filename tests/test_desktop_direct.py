"""Direct Desktop CLI contracts over real pipes with isolated Codex state."""

import contextlib
import fcntl
import io
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from _loader import bridge
from test_bridge import _seed_queue_db


FAKE_CLI = r'''
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

options = json.loads((BASE / "options.json").read_text())

def log(**event):
    with (BASE / "rpc.jsonl").open("a") as file:
        file.write(json.dumps(event) + "\n")

def start_helper():
    helper_code = (
        "import os, signal, sys, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "ready = int(sys.argv[1])\n"
        "os.write(ready, b'x')\n"
        "os.close(ready)\n"
        "time.sleep(20)\n"
    )
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as ready:
        try:
            helper = subprocess.Popen([sys.executable, "-c", helper_code, str(write_fd)], pass_fds=(write_fd,),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log(helper_pid=helper.pid, helper_group=os.getpgid(helper.pid))
        finally:
            os.close(write_fd)
        assert ready.read(1) == b"x"

if sys.argv[1:] == ["--fixture-help"]:
    start_helper()
    print((BASE / "help.txt").read_text(), end="", flush=True)
    if options.get("help_helper", "timeout") == "timeout":
        time.sleep(20)
    sys.exit(0)

assert sys.argv[1:] == ["app-server", "--stdio"]
home = BASE / "home" / ".codex"
assert Path(os.environ["CODEX_HOME"]) == home
log(pid=os.getpid(), home=str(home), executable=os.environ["FIXTURE_EXECUTABLE"])
if options.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
db = home / "state_5.sqlite"
open_dbs = [Path(path) for path in options.get("open_dbs", [str(db)])]
db_handles = [sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) for path in open_dbs]
thread_id = options["id"]

def reply(value):
    print(json.dumps(value), flush=True)

def store_chat(rollout, cwd, *, save_rollout=True):
    recorded = rollout
    if save_rollout:
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": options.get("session_id", thread_id), "cwd": cwd, "source": "vscode",
            "originator": "codex-desktop-bridge",
        }}) + "\n")
        if options.get("link_rollout"):
            saved = rollout.with_suffix(".target")
            rollout.rename(saved)
            rollout.symlink_to(saved)
        if options.get("other_row_path"):
            recorded = rollout.with_name("other.jsonl")
    with sqlite3.connect(db) as connection:
        if options.get("drop_owner_after_start"):
            connection.execute("DELETE FROM project_roots WHERE path = ?", (cwd,))
        connection.execute(
            "INSERT INTO threads (id,name,title,rollout_path,updated_at,originator,source,cwd,first_user_message,"
            "archived,project_id,attached_thread_parent_id) VALUES (?,?,NULL,?,1,?,?,?,'',?,?,?)",
            (thread_id, options.get("sqlite_name", options.get("native_name")), str(recorded),
             options.get("originator", "codex-desktop-bridge"), options.get("source", "vscode"), options.get("cwd", cwd),
             options.get("archived", 0), options.get("project_id"), options.get("parent_id")),
        )
        if options.get("spawn_from_new_chat"):
            connection.execute("UPDATE thread_spawn_edges SET parent_thread_id=? WHERE child_thread_id=?",
                               (thread_id, options["spawn_from_new_chat"]))

for line in sys.stdin:
    request = json.loads(line)
    log(request=request)
    method = request["method"]
    params = request["params"]
    if method == options.get("helper_for"):
        start_helper()
    if method == "initialize":
        if options.get("stderr_flood"):
            sys.stderr.buffer.write(b"x" * (512 * 1024))
            sys.stderr.flush()
        if options.get("drop_root_before_start"):
            Path(options["drop_root_before_start"]).rmdir()
        reply({"id": request["id"], "result": {"codexHome": options.get("rpc_home", str(home))}})
    elif method == "initialized":
        assert request == {"method": "initialized", "params": {}}
        for notification in options.get("startup_notifications", ()):
            reply(notification)
    elif method == "thread/start":
        rollout = home / "sessions" / "2025" / "01" / "01" / f"rollout-2025-01-01T00-00-00-{thread_id}.jsonl"
        start_cwd = params["cwd"]
        if not options.get("existing_response"):
            if not options.get("lazy_rollout"):
                store_chat(rollout, start_cwd)
            elif options.get("unsafe_rollout"):
                rollout.parent.mkdir(parents=True, exist_ok=True)
                os.mkfifo(rollout)
            elif "sqlite_name" in options:
                store_chat(rollout, start_cwd, save_rollout=False)
        transport = options.get("transport")
        if transport == "stall":
            time.sleep(10)
        if transport == "eof":
            sys.exit(12)
        if transport == "line_limit":
            print("x" * (1024 * 1024), flush=True)
            continue
        if transport == "output_limit":
            message = json.dumps({"method": "notice", "params": {"long": "x" * (128 * 1024)}})
            for _ in range(34):
                print(message, flush=True)
            continue
        if transport == "bad_json":
            print('{"id": 2,"id": 2,"result":{}}', flush=True)
            continue
        if transport == "error":
            reply({"id": request["id"], "error": {"code": -32603, "message": "fixture error"}})
            continue
        if transport == "untyped_error":
            reply({"id": request["id"], "error": {"code": True, "message": 4}})
            continue
        reply({"method": "thread/started", "params": {"thread": {"id": thread_id}}})
        effective_cwd = options.get("rpc_cwd", start_cwd)
        result = {"thread": {"id": options.get("rpc_id", thread_id), "path": options.get("rpc_path", str(rollout))},
                  "model": options.get("model", params.get("model", "example-model")),
                  "cwd": options.get("rpc_result_cwd", effective_cwd)}
        if not options.get("omit_thread_cwd"):
            result["thread"]["cwd"] = effective_cwd
        if not options.get("omit_name"):
            result["thread"]["name"] = options.get("native_name")
        if not options.get("omit_effort"):
            result["reasoningEffort"] = options.get("effort", params.get("config", {}).get("model_reasoning_effort"))
        if options.get("open_extra_after_start"):
            extra = Path(options["open_extra_after_start"])
            db_handles.append(sqlite3.connect(extra.as_uri() + "?mode=ro", uri=True))
        reply({"id": options.get("response_id", request["id"]), "result": result})
    elif method == "thread/name/set":
        if not options.get("ignore_title"):
            if options.get("lazy_rollout"):
                store_chat(rollout, start_cwd)
            with sqlite3.connect(db) as connection:
                connection.execute("UPDATE threads SET name = ? WHERE id = ?", (params["name"], params["threadId"]))
        if options.get("name_lost_ack"):
            sys.exit(10)
        reply({"id": request["id"], "result": {}})
    elif method == "thread/archive":
        with sqlite3.connect(db) as connection:
            victim = params["threadId"]
            if not options.get("no_archive_write"):
                victims = [victim]
                if options.get("cascade_archive"):
                    victims.extend(row[0] for row in connection.execute(
                        "WITH RECURSIVE subtree(id) AS (SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id=? "
                        "UNION SELECT edge.child_thread_id FROM thread_spawn_edges edge JOIN subtree ON edge.parent_thread_id=subtree.id) "
                        "SELECT id FROM subtree WHERE id<>?", (victim, victim),
                    ))
                for current in victims:
                    old = Path(connection.execute("SELECT rollout_path FROM threads WHERE id = ?", (current,)).fetchone()[0])
                    path = home / "archived_sessions" / "nested" / old.name
                    if options.get("archive_catalog") == "original":
                        path = home / "archived_sessions" / old.name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    old.rename(path)
                    database_path = old if options.get("archive_catalog") == "original" else path
                    connection.execute("UPDATE threads SET archived=1, rollout_path=? WHERE id=?", (str(database_path), current))
        if options.get("archive_lost_ack"):
            sys.exit(11)
        reply({"id": request["id"], "result": {}})
    else:
        raise AssertionError(request)
if options.get("shutdown_stall"):
    time.sleep(10)
log(server_exit=os.getpid())
'''


FAKE_CLI_FRONTEND = r'''
case "$*" in
    '--version') printf '%s\n' 'codex-cli 0.171.0' ;;
    'queue --help') printf '%s\n' 'Usage: codex queue --thread ID --message TEXT' ;;
    'app --help') printf '%s\n' 'Usage: codex app [PATH]' ;;
    'app-server --help')
        [ "$HOME" = "$CODEX_HOME" ] && [ "$HOME" = "$TMPDIR" ] || exit 91
        scratch="$HOME"
        case "$scratch" in /var/*) scratch="/private$scratch" ;; esac
        [ "$PWD" = "$scratch" ] || exit 92
        [ "$PWD" != "$fixture_codex_home" ] || exit 93
        printf '{"probe_pid": %s}\n' "$$" >> "$fixture_root/rpc.jsonl"
        if [ -f "$fixture_root/help-helper" ]; then
            exec "$fixture_python" "$fixture_root/native_worker.py" --fixture-help
        fi
        IFS= read -r help < "$fixture_root/help.txt" || exit 94
        printf '%s\n' "$help"
        ;;
    *) export FIXTURE_EXECUTABLE="$0"
        exec "$fixture_python" "$fixture_root/native_worker.py" "$@" ;;
esac
'''


class DesktopDirectTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.home = self.base / "home"
        self.codex = self.home / ".codex"
        self.codex.mkdir(parents=True)
        self.runtime = self.base / "runtime"
        self.workspace = self.base / "fixture workspace 零"
        self.workspace.mkdir()
        self.db = self.codex / "state_5.sqlite"
        self.slot = self.runtime / "projects" / "target" / "state.json"
        self.options = {"id": str(uuid.uuid4())}
        self.bundle = self.base / "Desktop.app"
        self.bundle_cli = self.bundle / bridge.DESKTOP_CLI_LOCATIONS[0]
        self.selected_cli = self.base / "selected-cli"
        self.bundle_cli.parent.mkdir(parents=True)
        (self.base / "native_worker.py").write_text(f"from pathlib import Path\nBASE = Path({str(self.base)!r})\n" + FAKE_CLI)
        for cli in (self.bundle_cli, self.selected_cli):
            cli.write_text(f"#!/bin/sh\nfixture_root={shlex.quote(str(self.base))}\n"
                           f"fixture_codex_home={shlex.quote(str(self.codex))}\n"
                           f"fixture_python={shlex.quote(sys.executable)}\n" + FAKE_CLI_FRONTEND)
            cli.chmod(0o700)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, position INTEGER);
                CREATE TABLE project_roots(project_id TEXT, path TEXT, position INTEGER);
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY, name TEXT, title TEXT, rollout_path TEXT, updated_at INTEGER,
                    originator TEXT, source TEXT, cwd TEXT, first_user_message TEXT, archived,
                    project_id TEXT, attached_thread_parent_id TEXT, model TEXT, reasoning_effort TEXT
                );
                CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT);
                INSERT INTO projects VALUES ('selected', 'Fixture', 1);
            """)
            db.execute("INSERT INTO project_roots VALUES ('selected', ?, 1)", (str(self.workspace),))
        _seed_queue_db(self.codex, [])
        self.calls = []
        self.writer_probes = []
        self.writer = "idle"
        self.activate = True
        self.open_rc = 0
        self.open_hook = None

    @contextlib.contextmanager
    def connection(self):
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            yield db

    def change(self, statement, values=()):
        with self.connection() as db:
            db.execute(statement, values)

    def get_field(self, column, thread=None):
        with self.connection() as db:
            return db.execute(f"SELECT {column} FROM threads WHERE id=?", (thread or self.options["id"],)).fetchone()[0]

    def events(self):
        path = self.base / "rpc.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def requests(self):
        return [event["request"] for event in self.events() if "request" in event]

    def methods(self):
        return [request["method"] for request in self.requests()]

    def check_reaped(self):
        for event in self.events():
            pid = event.get("pid", event.get("probe_pid"))
            if pid is not None:
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    @contextlib.contextmanager
    def clean_test_helpers(self):
        count = len(self.events())
        try:
            yield
        finally:
            for event in self.events()[count:]:
                if "helper_pid" in event:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(event["helper_pid"], signal.SIGKILL)

    @contextlib.contextmanager
    def interrupt_diagnostic(self, *, lsof_call=None, helper=False, interrupt=KeyboardInterrupt):
        launch, select_ready, signal_group = subprocess.Popen, bridge.select.select, os.killpg
        probes = []
        lsof_calls = 0

        def spawn(argv, **kwargs):
            nonlocal lsof_calls
            if Path(argv[0]).name == "lsof":
                lsof_calls += 1
            if lsof_call is None:
                selected = argv[1:] == ["app-server", "--help"]
            else:
                selected = Path(argv[0]).name == "lsof" and lsof_calls == lsof_call
                if selected and helper:
                    argv = [sys.executable, str(self.base / "native_worker.py"), "--fixture-help"]
            process = launch(argv, **kwargs)
            if selected:
                probes.append(process)
            return process

        def interrupted_select(*args):
            ready = select_ready(*args)
            if probes and not probes[0].stdout.closed and probes[0].stdout.fileno() in ready[0]:
                raise interrupt
            return ready

        def deny_group_mutation(group, signum):
            if helper and probes and group == probes[0].pid and signum != 0:
                raise PermissionError(1, "fixture denies group signaling")
            return signal_group(group, signum)

        with (self.clean_test_helpers(), mock.patch.object(bridge.subprocess, "Popen", side_effect=spawn),
              mock.patch.object(bridge.select, "select", side_effect=interrupted_select),
              mock.patch.object(bridge.os, "killpg", side_effect=deny_group_mutation)):
            yield
            self.assertEqual(len(probes), 1)
            self.assertIsNotNone(probes[0].poll())
            if helper:
                self.assertTrue(any(event.get("helper_group") == probes[0].pid for event in self.events()))

    def state(self):
        return json.loads(self.slot.read_text())

    def invoke(self, command, *args, home=None):
        (self.base / "options.json").write_text(json.dumps(self.options))
        (self.base / "help.txt").write_text("Usage: codex app-server " + self.options.get("help", "--stdio") + "\n")
        helper_flag = self.base / "help-helper"
        if "help_helper" in self.options:
            helper_flag.touch()
        else:
            helper_flag.unlink(missing_ok=True)
        out, err = io.StringIO(), io.StringIO()
        real_run = subprocess.run

        def writer_lock(_home, thread):
            self.writer_probes.append(thread)
            return self.writer

        def run(argv, **kwargs):
            if argv[0] != "/usr/bin/open":
                return real_run(argv, **kwargs)
            self.check_reaped()
            self.assertTrue(self.state()["bound"], "Desktop opened before the binding was published")
            self.calls.append(argv)
            if self.open_hook is not None:
                self.open_hook()
            if self.activate:
                self.writer = "active"
            return subprocess.CompletedProcess(argv, self.open_rc)

        environment = {"HOME": str(self.home), "CODEX_HOME": str(self.codex), "CODEX_BIN": str(self.selected_cli),
                       "PATH": "/usr/sbin:/usr/bin:/bin"}
        # Capability witnesses run the actual isolated help subprocess. Other cases
        # exercise native stdio/SQLite rather than depending on repeated help startup.
        def supports_stdio(binary, scratch, *, timeout):
            self.assertEqual(binary, self.selected_cli)
            self.assertTrue(Path(scratch).is_dir())
            self.assertFalse(Path(scratch).is_relative_to(self.codex))
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 2)
            return True

        probe = (contextlib.nullcontext() if command == "doctor" or {"help", "help_helper"} & self.options.keys()
                 else mock.patch.object(bridge, "_probe_app_server", side_effect=supports_stdio))
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.object(bridge, "DEFAULT_CODEX_HOME", self.codex),
              mock.patch.object(bridge, "DESKTOP_APP_BUNDLES", (self.bundle,)),
              mock.patch.object(bridge, "writer_lock_state", side_effect=writer_lock),
              mock.patch.object(bridge.subprocess, "run", side_effect=run),
              probe,
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                rc = bridge.main(["--bridges-dir", str(self.runtime), "--codex-home", str(home or self.codex), command, *args])
            except SystemExit as exc:
                rc = exc.code
        output = out.getvalue()
        return SimpleNamespace(rc=rc, json=json.loads(output) if output.startswith(("{", "[")) else None,
                               output=output, error=err.getvalue())

    def new(self, *args, selector=("--codex-project-id", "selected"), **kwargs):
        return self.invoke("new-task", "--project", "target", *selector, "--direct", *args, "--json", **kwargs)

    def archive(self, *args):
        return self.invoke("archive", "--project", "target", "--direct", *args, "--json")

    def receipt(self, result, code, status, reason=None):
        self.assertEqual(result.rc, code, (result.json, result.error))
        self.assertEqual(result.json["status"], status, result.json)
        if reason is not None:
            self.assertEqual(result.json["reason"], reason, result.json)
        return result.json

    def create_for_archive(self):
        self.receipt(self.new(), 0, "bound")
        self.writer = "idle"
        return self.options["id"]

    def add_spawned_thread(self, parent, *, status="closed", project=None):
        child = str(uuid.uuid4())
        rollout = self.codex / "sessions" / "2025" / "01" / "01" / f"rollout-2025-01-01T00-01-00-{child}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": child}}) + "\n")
        self.change("INSERT INTO threads (id,rollout_path,updated_at,cwd,originator,source,archived) VALUES (?,?,1,?,?,?,0)",
                    (child, str(rollout), str(self.workspace), "Codex Desktop", "subagent"))
        self.change("INSERT INTO thread_spawn_edges VALUES (?,?,?)", (parent, child, status))
        if project is not None:
            result = self.invoke("bind", "--project", project, "--thread", child, "--repo", str(self.workspace))
            self.assertEqual(result.rc, 0, (result.json, result.error))
        return child

    def test_create_exact_jsonl_readback_then_open(self):
        self.options.update(stderr_flood=True)
        result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high", "--title", "A chat 测试"), 0, "bound")
        thread = self.options["id"]
        url = f"codex://threads/{thread}"
        self.assertEqual(self.requests(), [
            {"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "codex-desktop-bridge",
                "title": "Codex Desktop Bridge", "version": "2.1.0"}, "capabilities": {}}},
            {"method": "initialized", "params": {}},
            {"method": "thread/start", "id": 2, "params": {"cwd": str(self.workspace), "ephemeral": False,
                "model": "fixture-model", "config": {"model_reasoning_effort": "high"}}},
            {"method": "thread/name/set", "id": 3, "params": {"threadId": thread, "name": "A chat 测试"}},
        ])
        self.assertEqual(self.calls, [["/usr/bin/open", "-g", "-a", str(self.bundle), url]])
        self.assertEqual({field: result[field] for field in ("creation_mode", "thread_id", "thread_url", "state_file", "model",
                         "reasoning_effort", "requested_title", "effective_title", "activation", "desktop_lock_active")},
                         {"creation_mode": "direct", "thread_id": thread, "thread_url": url, "state_file": str(self.slot),
                          "model": "fixture-model", "reasoning_effort": "high", "requested_title": "A chat 测试",
                          "effective_title": "A chat 测试", "activation": "active", "desktop_lock_active": True})
        self.assertEqual(result["target"]["root"], str(self.workspace))
        self.assertEqual(self.state()["codex_bin"], str(self.selected_cli))
        self.assertEqual(self.state()["thread_name"], "A chat 测试")
        self.assertIsNone(self.get_field("model"))
        self.assertFalse(self.db.with_name(self.db.name + "-shm").exists())
        self.assertEqual(sum("server_exit" in event for event in self.events()), 1)
        self.assertEqual([event["executable"] for event in self.events() if "pid" in event], [str(self.selected_cli)])

    def test_untitled_lazy_chat_materializes_once_with_default_name(self):
        self.options["lazy_rollout"] = True
        result = self.receipt(self.new(), 0, "bound")
        self.assertNotIn("requested_title", result)
        self.assertEqual(result["effective_title"], "New chat")
        self.assertEqual(self.state()["thread_name"], "New chat")
        self.assertEqual(self.get_field("name"), "New chat")
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start", "thread/name/set"])
        self.assertEqual(self.requests()[-1]["params"], {"threadId": self.options["id"], "name": "New chat"})

    def test_app_server_accepts_native_notification_with_timestamp(self):
        self.options["startup_notifications"] = [
            {"emittedAtMs": 1, "method": "remoteControl/status/changed", "params": {"state": "disabled"}},
            {"method": "fixture/notice", "params": None},
        ]
        result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(result["thread_id"], self.options["id"])
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start"])

    def test_app_server_does_not_treat_response_fields_as_notification_metadata(self):
        fields = ({"id": 2, "result": {}}, {"id": None}, {"result": {}}, {"error": {}},
                  {"jsonrpc": "1.0"}, {"method": ""})
        for extra in fields:
            with self.subTest(extra=extra):
                self.options = {"id": str(uuid.uuid4()), "startup_notifications": [
                    {"emittedAtMs": 1, "method": "remoteControl/status/changed", "params": {}, **extra},
                ]}
                self.receipt(self.new(), 6, "recovery_required", "app_server_protocol")
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)
                self.check_reaped()

    def test_untitled_already_durable_chat_keeps_native_name(self):
        self.options["native_name"] = "Native title"
        result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(self.state()["thread_name"], "Native title")
        self.assertNotIn("requested_title", result)
        self.assertNotIn("thread/name/set", self.methods())

    def test_untitled_lazy_defaults_only_with_known_null_name_safe_path_and_no_existing_row(self):
        variants = ({"omit_name": True}, {"native_name": "Native title"}, {"unsafe_rollout": True},
                    {"sqlite_name": "Persisted name"}, {"sqlite_name": None})
        for variation in variants:
            with self.subTest(variation=variation):
                self.options = {"id": str(uuid.uuid4()), "lazy_rollout": True, **variation}
                self.receipt(self.new(), 6, "recovery_required", "rollout_unverified")
                self.assertNotIn("thread/name/set", self.methods())
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)
                self.check_reaped()

    def test_untitled_lazy_name_ack_loss_does_not_bind_open_or_replay(self):
        self.options.update(lazy_rollout=True, name_lost_ack=True)
        result = self.receipt(self.new(), 6, "recovery_required", "app_server_eof")
        self.assertEqual(result["thread_id"], self.options["id"])
        self.assertEqual(self.get_field("name"), "New chat")
        self.assertIn("Do not rerun new-task --direct", result["recovery"]["instruction"])
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start", "thread/name/set"])
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)

    def test_lazy_model_mismatch_never_creates_a_title_or_materializes_for_archive(self):
        self.options.update(lazy_rollout=True, model="different")
        result = self.receipt(self.new("--model", "expected"), 6, "recovery_required", "settings_mismatch")
        self.assertEqual(result["cleanup_reason"], "thread_unverified")
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start"])
        self.assertFalse(Path(result["rollout_path"]).exists())
        self.assertFalse(self.slot.exists())

    def test_direct_project_root_and_cwd_resolvers(self):
        other_root = self.base / "second"
        other_root.mkdir()
        self.change("INSERT INTO project_roots VALUES ('selected', ?, 2)", (str(other_root),))
        self.receipt(self.new(), 1, "rejected", "root_required")
        self.assertFalse(self.requests())
        result = self.receipt(self.new("--root", str(other_root), selector=("--codex-project", "Fixture")), 0, "bound")
        self.assertEqual(result["target"]["root"], str(other_root))
        self.assertEqual(result["target"]["codex_project_id"], "selected")

    def test_explicit_cwd_without_catalog(self):
        self.change("DROP TABLE project_roots")
        self.change("DROP TABLE projects")
        result = self.receipt(self.new(selector=("--cwd", str(self.workspace))), 0, "bound")
        self.assertIsNone(result["target"]["codex_project_id"])
        self.assertEqual(self.state()["repo_path"], str(self.workspace))

    def test_direct_accepts_canonically_equivalent_app_server_workspace(self):
        alias = self.base / "workspace-alias"
        alias.symlink_to(self.workspace, target_is_directory=True)
        self.options.update(rpc_cwd=str(alias), rpc_result_cwd=str(self.workspace), lazy_rollout=True)
        result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(result["effective_title"], "New chat")
        self.assertEqual(self.state()["repo_path"], str(self.workspace))

    def test_direct_wrong_or_unverified_rpc_workspace_never_names_or_opens(self):
        other = self.base / "other-workspace"
        other.mkdir()
        for variation, arguments in (({"rpc_cwd": str(other), "cwd": str(other)}, ()),
                                     ({"rpc_cwd": str(other), "cwd": str(other)}, ("--title", "Requested title")),
                                     ({"rpc_result_cwd": str(other)}, ()), ({"omit_thread_cwd": True}, ())):
            with self.subTest(variation=variation, arguments=arguments):
                self.slot.unlink(missing_ok=True)
                self.calls.clear()
                first_rpc = len(self.methods())
                self.options = {"id": str(uuid.uuid4()), "lazy_rollout": True, **variation}
                result = self.receipt(self.new(*arguments), 6, "recovery_required", "thread_unverified")
                self.assertEqual(result["thread_id"], self.options["id"])
                self.assertEqual(self.methods()[first_rpc:], ["initialize", "initialized", "thread/start"])
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)

    def test_direct_wrong_rpc_workspace_never_triggers_settings_cleanup(self):
        other = self.base / "other-workspace"
        other.mkdir()
        self.options.update(rpc_cwd=str(other), model="unexpected")
        self.receipt(self.new("--model", "requested"), 6, "recovery_required", "thread_unverified")
        self.assertEqual(self.get_field("archived"), 0)
        self.assertNotIn("thread/archive", self.methods())
        self.assertNotIn("thread/name/set", self.methods())
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)

    def test_cwd_removed_before_effect(self):
        self.options["drop_root_before_start"] = str(self.workspace)
        self.receipt(self.new(selector=("--cwd", str(self.workspace))), 1, "rejected", "root_unavailable")
        self.assertNotIn("thread/start", self.methods())
        self.check_reaped()

    def test_named_target_owner_rechecked_after_start(self):
        self.options["drop_owner_after_start"] = True
        receipt = self.receipt(self.new(), 6, "recovery_required", "root_mismatch")
        self.assertEqual(receipt["thread_id"], self.options["id"])
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)

    def test_shared_root_without_membership_recovers(self):
        self.change("INSERT INTO projects VALUES ('another', 'Other', 2)")
        self.change("INSERT INTO project_roots VALUES ('another', ?, 1)", (str(self.workspace),))
        receipt = self.receipt(self.new(), 6, "recovery_required", "root_mismatch")
        self.assertTrue(receipt["target"]["shared_root"])
        self.assertFalse(self.slot.exists())

    def test_shared_root_with_exact_membership_binds(self):
        self.change("INSERT INTO projects VALUES ('another', 'Other', 2)")
        self.change("INSERT INTO project_roots VALUES ('another', ?, 1)", (str(self.workspace),))
        self.options["project_id"] = "selected"
        self.receipt(self.new(), 0, "bound")

    def test_model_mismatch_archives_exact_created_chat(self):
        self.options["model"] = "unexpected-model"
        result = self.receipt(self.new("--model", "fixture-model", "--title", "Expected"), 1, "rejected", "settings_mismatch")
        self.assertEqual(result["cleanup"], "archived")
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start", "initialize", "initialized", "thread/archive"])
        self.assertEqual(self.requests()[-1]["params"], {"threadId": self.options["id"]})
        self.assertEqual(self.get_field("archived"), 1)
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)
        self.check_reaped()

    def test_missing_requested_effort_with_unverified_identity_avoids_cleanup(self):
        self.options.update(omit_effort=True, session_id=str(uuid.uuid4()))
        receipt = self.receipt(self.new("--thinking", "high"), 6, "recovery_required", "settings_mismatch")
        self.assertEqual(receipt["cleanup"], "unconfirmed")
        self.assertNotIn("thread/archive", self.methods())
        self.assertEqual(self.get_field("archived"), 0)

    def test_missing_requested_effort_archives_proven_misconfigured_chat(self):
        self.options["omit_effort"] = True
        result = self.receipt(self.new("--thinking", "high"), 1, "rejected", "settings_mismatch")
        self.assertEqual(result["cleanup"], "archived")
        self.assertEqual(self.get_field("archived"), 1)

    def test_existing_uuid_cannot_be_reused_or_archived_after_failed_start(self):
        self.create_for_archive()
        self.options.update(existing_response=True, model="unexpected-model")
        self.slot.rename(self.slot.with_suffix(".previous"))
        receipt = self.receipt(self.new("--model", "fixture-model"), 6, "recovery_required", "thread_unverified")
        self.assertNotIn("thread_id", receipt)
        self.assertNotIn("thread/archive", self.methods())
        self.assertEqual(self.get_field("archived"), 0)

    def test_activation_timeout_recovers_existing_durable_chat_and_refuses_repeat(self):
        self.activate = False
        monotonic = time.monotonic
        with mock.patch.object(bridge.time, "monotonic", side_effect=lambda: monotonic() + (30 if self.writer_probes else 0)):
            result = self.receipt(self.new("--timeout", "10"), 3, "bound_pending_activation", "timeout")
        self.assertEqual(self.writer_probes, [self.options["id"]])
        self.assertTrue(result["bound"])
        self.assertFalse(result["desktop_lock_active"])
        self.assertEqual(result["activation"], "pending")
        self.assertEqual(shlex.split(result["recovery"]["open_chat"]), ["/usr/bin/open", result["thread_url"]])
        self.assertIn("Do not rerun new-task --direct", result["recovery"]["instruction"])
        self.assertEqual(self.state()["thread_id"], self.options["id"])
        self.receipt(self.new(), 1, "rejected", "binding_conflict")
        self.assertEqual(self.methods().count("thread/start"), 1)

    def test_activation_failure_preserves_binding(self):
        self.open_rc = 1
        result = self.receipt(self.new(), 3, "bound_pending_activation", "launch_failed")
        self.assertEqual(result["state_file"], str(self.slot))
        self.assertTrue(self.state()["bound"])

    def test_activation_allows_unrelated_create_while_protecting_its_own_binding(self):
        first = self.options["id"]
        second = str(uuid.uuid4())

        def compete():
            self.open_hook = None
            self.receipt(self.archive(), 1, "rejected", "binding_busy")
            self.options["id"] = second
            other = self.invoke("new-task", "--project", "other", "--cwd", str(self.workspace), "--direct", "--json")
            self.assertEqual(self.receipt(other, 0, "bound")["thread_id"], second)

        self.open_hook = compete
        self.assertEqual(self.receipt(self.new(), 0, "bound")["thread_id"], first)
        self.assertEqual(self.state()["thread_id"], first)
        self.assertEqual(self.methods().count("thread/start"), 2)
        self.assertNotIn("thread/archive", self.methods())

    def test_activation_interrupt_retains_durable_binding_and_recovery(self):
        def interrupt():
            raise KeyboardInterrupt

        self.open_hook = interrupt
        result = self.receipt(self.new(), 3, "bound_pending_activation", "interrupted")
        self.assertEqual(result["thread_id"], self.state()["thread_id"])
        self.assertIn("open_chat", result["recovery"])
        self.receipt(self.new(), 1, "rejected", "binding_conflict")
        self.assertEqual(self.methods().count("thread/start"), 1)

    def test_create_refuses_incompatible_options_before_any_effect(self):
        for options in (("--via", "launcher"), ("--resume-relay",), ("--open",), ("--wait",),
                        ("--attach-thread", str(uuid.uuid4())), ("--request-id", uuid.uuid4().hex), ("--created-after", "2"),
                        ("--model", "bad model"), ("--thinking", "unknown"), ("--title", "bad\ntitle"), ("--title", " Padded "),
                        ("--timeout", "nan"), ("--timeout", "inf"), ("--timeout", "0"), ("--timeout", "-1")):
            with self.subTest(options=options):
                self.receipt(self.new(*options), 1, "rejected", "invalid_options")
        self.receipt(self.new(home=self.base / "not-desktop"), 1, "rejected", "codex_home_mismatch")
        self.assertFalse(self.runtime.exists())
        self.assertFalse(self.events())

    def test_missing_verified_bundle_refuses_create_before_probe(self):
        self.bundle_cli.unlink()
        self.receipt(self.new(), 1, "rejected", "desktop_unavailable")
        self.assertFalse(self.events())

    def test_missing_stdio_is_detected_on_selected_binary(self):
        self.options["help"] = "--stdio-disabled --not-stdio"
        self.receipt(self.new(), 1, "rejected", "app_server_unavailable")
        self.assertFalse(self.requests())
        self.assertTrue(any("probe_pid" in event for event in self.events()))
        self.assertFalse(self.slot.exists())

    def test_bounded_help_probe_transport_reaps_stalled_child(self):
        create_process = subprocess.Popen
        children = []

        def launch(*args, **kwargs):
            child = create_process(*args, **kwargs)
            children.append(child)
            return child

        start = time.monotonic()
        with mock.patch.object(bridge.subprocess, "Popen", side_effect=launch):
            result = bridge._bounded_probe_stdout(["/bin/sleep", "10"], 0.2, 1024, cwd=str(self.base))
        self.assertIsNone(result)
        self.assertLess(time.monotonic() - start, 3)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)
        with self.assertRaises(ProcessLookupError):
            os.kill(children[0].pid, 0)

    def test_bounded_probe_requires_complete_successful_output_within_limit(self):
        cases = (("print('ok')", b"ok\n"), ("print('ok'); raise SystemExit(2)", None),
                 ("print('x' * 20)", None))
        for code, expected in cases:
            with self.subTest(code=code):
                self.assertEqual(bridge._bounded_probe_stdout([sys.executable, "-c", code], 3, 8), expected)

    def test_surviving_helper_after_successful_help_disables_direct_and_warns_doctor(self):
        self.options["help_helper"] = "eof"
        with self.clean_test_helpers():
            result = self.receipt(self.new(), 1, "rejected", "app_server_unavailable")
            self.assertEqual(result["process_cleanup"], "unverified")
            self.assertIn("process group", result["process_cleanup_detail"])
            helper = next(event for event in self.events() if "helper_pid" in event)
            self.assertEqual(os.getpgid(helper["helper_pid"]), helper["helper_group"])
        with self.clean_test_helpers():
            doctor = self.invoke("doctor", "--json")
            checks = {check["id"]: check["status"] for check in doctor.json["checks"]}
            for check in ("codex_version", "queue_capability", "app_capability"):
                self.assertEqual(checks[check], "ok")
            self.assertEqual(checks["process_cleanup"], "warning")
            self.assertEqual(checks["app_server_capability"], "warning")
            self.assertFalse(doctor.json["ready_for"]["direct_new_task"])
        self.assertFalse(self.requests())
        self.assertFalse(self.slot.exists())
        self.check_reaped()

    def test_timeout_help_with_denied_group_kill_reports_survivor_and_keeps_deadline_precedence(self):
        signal_group = os.killpg

        def deny_mutation(group, signum):
            if signum != 0:
                raise PermissionError(1, "fixture denies group signaling")
            return signal_group(group, signum)

        self.options["help_helper"] = "timeout"
        with self.clean_test_helpers(), mock.patch.object(bridge.os, "killpg", side_effect=deny_mutation):
            plain = self.invoke("new-task", "--project", "target", "--cwd", str(self.workspace), "--direct")
            self.assertEqual(plain.rc, 1)
            self.assertIn("does not advertise app-server --stdio", plain.output)
            self.assertIn("process group is still present", plain.output)
        with self.clean_test_helpers(), mock.patch.object(bridge.os, "killpg", side_effect=deny_mutation):
            receipt = self.receipt(self.new("--timeout", "1.85"), 3, "timeout", "timeout")
            self.assertEqual(receipt["process_cleanup"], "unverified")
            self.assertIn("process group is still present", receipt["process_cleanup_detail"])
        self.assertFalse(self.requests())
        self.assertFalse(self.slot.exists())
        self.check_reaped()

    def test_unreapable_probe_or_server_returns_without_an_unbounded_wait(self):
        launch_process, signal_group, signal_pid = subprocess.Popen, os.killpg, os.kill
        for mode in ("probe_denied", "probe_wait", "server_denied"):
            with self.subTest(mode=mode):
                children = []

                def launch(argv, **kwargs):
                    child = launch_process(argv, **kwargs)
                    if argv == ["/bin/sleep", "20"] or argv[1:] == ["app-server", "--stdio"]:
                        children.append(child)
                    return child

                def group(target, signum):
                    if any(child.pid == target for child in children):
                        self.assertNotEqual(signum, 0, "A group probe requires a reaped process")
                        if mode == "probe_wait":
                            return  # Delay actual termination past the bounded wait.
                        raise PermissionError(1, "fixture denies group signaling")
                    signal_group(target, signum)

                def pid(target, signum):
                    if any(child.pid == target for child in children):
                        raise PermissionError(1, "fixture denies owned PID signaling")
                    signal_pid(target, signum)

                try:
                    with (mock.patch.object(bridge.subprocess, "Popen", side_effect=launch),
                          mock.patch.object(bridge.os, "killpg", side_effect=group),
                          mock.patch.object(bridge.os, "kill", side_effect=pid)):
                        start = time.monotonic()
                        if mode == "server_denied":
                            self.options["shutdown_stall"] = True
                            result = self.receipt(self.new(), 6, "recovery_required", "app_server_shutdown")
                            self.assertEqual(result["process_cleanup"], "unverified")
                            self.assertIn("could not be reaped", result["process_cleanup_detail"])
                        else:
                            with self.assertRaisesRegex(bridge._UnverifiedProbeCleanup, "could not be reaped"):
                                bridge._bounded_probe_stdout(["/bin/sleep", "20"], 0.2, 32)
                        self.assertLess(time.monotonic() - start, 3)
                        self.assertEqual(len(children), 1)
                        self.assertIsNone(children[0].poll())
                        self.assertTrue(children[0].stdout.closed)
                finally:
                    for child in children:
                        if child.poll() is None:
                            signal_pid(child.pid, signal.SIGKILL)
                            child.wait(timeout=2)
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)

    def test_unverified_lsof_probe_never_authorizes_start_or_mismatch_archive(self):
        probe = bridge._bounded_probe_stdout
        for failed_call in (1, 2):
            with self.subTest(failed_call=failed_call):
                calls = []

                def fail_lsof(argv, *args, **kwargs):
                    if Path(argv[0]).name == "lsof":
                        calls.append(argv)
                        if len(calls) == failed_call:
                            raise bridge._UnverifiedProbeCleanup("Fixture diagnostic process group is still present.")
                    return probe(argv, *args, **kwargs)

                self.options = {"id": str(uuid.uuid4()), "model": "unexpected"}
                with mock.patch.object(bridge, "_bounded_probe_stdout", side_effect=fail_lsof):
                    if failed_call == 1:
                        result = self.receipt(self.new(), 1, "rejected", "state_store_unverified")
                        self.assertNotIn("thread/start", self.methods())
                    else:
                        result = self.receipt(self.new("--model", "expected"), 6, "recovery_required", "settings_mismatch")
                        self.assertEqual(result["cleanup_reason"], "state_store_unverified")
                self.assertEqual(result["process_cleanup"], "unverified")
                self.assertIn("diagnostic process group", result["process_cleanup_detail"])
                self.assertNotIn("thread/archive", self.methods())
                self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)

    def test_presubmission_interrupt_reports_only_unverified_cleanup(self):
        with self.interrupt_diagnostic(lsof_call=1):
            verified = self.new()
        self.assertEqual((verified.rc, verified.output, verified.error), (130, "", ""))
        self.options["help_helper"] = "timeout"
        with self.interrupt_diagnostic(helper=True):
            marked = self.receipt(self.new(), 130, "rejected", "interrupted")
        self.assertEqual(marked["process_cleanup"], "unverified")
        self.assertIn("process group", marked["process_cleanup_detail"])
        self.assertNotIn("thread/start", self.methods())
        self.assertFalse(self.slot.exists())

    def test_presubmission_interrupt_keeps_plain_cleanup_note_from_app_server(self):
        self.options["helper_for"] = "initialize"
        with self.clean_test_helpers(), mock.patch.object(bridge, "_bounded_probe_stdout", side_effect=KeyboardInterrupt):
            result = self.invoke("new-task", "--project", "target", "--cwd", str(self.workspace), "--direct")
        self.assertEqual(result.rc, 130)
        self.assertIn("interrupted", result.output)
        self.assertIn("process group", result.output)
        self.assertNotIn("thread/start", self.methods())
        self.assertFalse(self.slot.exists())
        self.check_reaped()

    def test_second_lsof_interrupt_keeps_recovery_and_unverified_probe_cleanup(self):
        interrupted = KeyboardInterrupt()
        interrupted.fields = {"probe_evidence": "retained"}
        with self.interrupt_diagnostic(lsof_call=2, helper=True, interrupt=interrupted):
            result = self.receipt(self.new("--title", "Fixture"), 6, "recovery_required", "interrupted")
        self.assertEqual(result["process_cleanup"], "unverified")
        self.assertEqual(result["probe_evidence"], "retained")
        self.assertEqual(interrupted.fields["process_cleanup"], "unverified")
        self.assertIn("process group", result["process_cleanup_detail"])
        self.assertIn("Do not rerun", result["recovery"]["instruction"])
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start"])
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)

    def test_doctor_interrupt_prints_cleanup_warning_only_when_unverified(self):
        with self.interrupt_diagnostic():
            verified = self.invoke("doctor", "--json")
        self.assertEqual((verified.rc, verified.output, verified.error), (130, "", ""))
        self.options["help_helper"] = "timeout"
        with self.interrupt_diagnostic(helper=True):
            unverified = self.invoke("doctor", "--json")
        self.assertEqual(unverified.rc, 130)
        self.assertEqual(unverified.output, "")
        self.assertIn("process group", unverified.error)

    def test_timeout_bounded_for_stalled_native_process(self):
        self.options.update(transport="stall", ignore_term=True)
        start = time.monotonic()
        receipt = self.receipt(self.new("--timeout", "4"), 6, "recovery_required", "timeout")
        self.assertLess(time.monotonic() - start, 7)
        self.assertNotIn("thread_id", receipt)
        self.assertEqual(self.methods().count("thread/start"), 1)
        self.assertFalse(self.slot.exists())
        self.check_reaped()

    def test_malformed_or_dead_transport_after_request_never_binds(self):
        for variation, reason in (({"transport": "eof"}, "app_server_eof"), ({"transport": "bad_json"}, "app_server_protocol"),
                                  ({"transport": "untyped_error"}, "app_server_protocol"), ({"transport": "error"}, "app_server_rejected"),
                                  ({"transport": "line_limit"}, "app_server_protocol"), ({"transport": "output_limit"}, "app_server_protocol"),
                                  ({"response_id": "2"}, "app_server_protocol"), ({"response_id": True}, "app_server_protocol")):
            with self.subTest(variation=variation):
                self.options = {"id": str(uuid.uuid4()), **variation}
                receipt = self.receipt(self.new("--timeout", "10"), 6, "recovery_required", reason)
                self.assertIn("Do not rerun new-task --direct", receipt["recovery"]["instruction"])
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)
                self.check_reaped()

    def test_forced_shutdown_reaps_child_even_if_process_group_signals_denied(self):
        self.options.update(shutdown_stall=True, ignore_term=True)
        signal_group = os.killpg

        def deny_mutation(group, signum):
            if signum == 0:
                return signal_group(group, signum)
            raise PermissionError(1, "fixture denies group signaling")

        with mock.patch.object(bridge.os, "killpg", side_effect=deny_mutation) as signals:
            result = self.receipt(self.new("--timeout", "10"), 6, "recovery_required", "app_server_shutdown")
        self.assertGreaterEqual(signals.call_count, 2)
        self.assertEqual(result["thread_id"], self.options["id"])
        self.assertNotIn("process_cleanup", result)
        self.assertFalse(self.slot.exists())
        self.check_reaped()

    def test_app_server_reap_refuses_surviving_helper_for_each_leader_exit_path(self):
        signal_group = os.killpg
        for how in ("owned_pid", "group_term", "eof"):
            with self.subTest(how=how), self.clean_test_helpers():
                event_start = len(self.events())
                self.options = {"id": str(uuid.uuid4()), "helper_for": "thread/start",
                                "shutdown_stall": how != "eof", "ignore_term": how == "owned_pid"}

                def record_signal(group, signum):
                    if signum != 0 and how == "owned_pid":
                        raise PermissionError(1, "fixture denies group signaling")
                    return signal_group(group, signum)

                with mock.patch.object(bridge.os, "killpg", side_effect=record_signal) as signals:
                    result = self.receipt(self.new(), 6, "recovery_required", "app_server_shutdown")
                self.assertEqual(result["process_cleanup"], "unverified")
                self.assertIn("process group", result["process_cleanup_detail"])
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)
                events = self.events()[event_start:]
                leader = next(event["pid"] for event in events if "pid" in event)
                helper = next(event for event in events if "helper_pid" in event)
                self.assertEqual(helper["helper_group"], leader)
                self.assertEqual(os.getpgid(helper["helper_pid"]), leader)
                attempted = [call.args[1] for call in signals.call_args_list if call.args[0] == leader]
                if how == "owned_pid":
                    self.assertEqual(attempted[0], signal.SIGTERM)
                    self.assertIn(signal.SIGKILL, attempted[:-1])
                    self.assertEqual(attempted[-1], 0)
                else:
                    self.assertEqual(attempted, [0] if how == "eof" else [signal.SIGTERM, 0])
                self.check_reaped()

    def test_group_probe_error_cannot_establish_clean_shutdown(self):
        signal_group = os.killpg

        def deny_probe(group, signum):
            if signum == 0 and any(event.get("pid") == group for event in self.events()):
                raise PermissionError(1, "fixture denies group visibility")
            return signal_group(group, signum)

        with mock.patch.object(bridge.os, "killpg", side_effect=deny_probe):
            result = self.receipt(self.new(), 6, "recovery_required", "app_server_shutdown")
        self.assertEqual(result["process_cleanup"], "unverified")
        self.assertIn("process group", result["process_cleanup_detail"])
        self.assertFalse(self.slot.exists())
        self.check_reaped()

    def test_surviving_helper_preserves_rpc_error_in_json_and_plain_text(self):
        self.options.update(helper_for="thread/start", transport="error")
        with self.clean_test_helpers():
            result = self.receipt(self.new(), 6, "recovery_required", "app_server_rejected")
            self.assertEqual(result["process_cleanup"], "unverified")
            self.assertIn("process group", result["process_cleanup_detail"])
        self.options["id"] = str(uuid.uuid4())
        with self.clean_test_helpers():
            plain = self.invoke("new-task", "--project", "target", "--cwd", str(self.workspace), "--direct")
            self.assertEqual(plain.rc, 6)
            self.assertIn("rejected thread/start", plain.output)
            self.assertIn(result["process_cleanup_detail"], plain.output)
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)
        self.check_reaped()

    def test_surviving_helper_in_settings_cleanup_preserves_primary_mismatch(self):
        self.options.update(helper_for="thread/archive", model="unexpected")
        with self.clean_test_helpers():
            result = self.receipt(self.new("--model", "expected"), 6, "recovery_required", "settings_mismatch")
            self.assertEqual(result["cleanup"], "unconfirmed")
            self.assertEqual(result["cleanup_reason"], "app_server_shutdown")
            self.assertEqual(result["process_cleanup"], "unverified")
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)
        self.check_reaped()

    def test_surviving_helper_after_start_preserves_known_model_and_effort_mismatch(self):
        for option, requested, settings in (("--model", "expected", {"model": "unexpected"}),
                                            ("--thinking", "high", {"effort": "low"})):
            for as_json in (True, False):
                with self.subTest(option=option, as_json=as_json), self.clean_test_helpers():
                    first = len(self.methods())
                    self.options = {"id": str(uuid.uuid4()), "helper_for": "thread/start", **settings}
                    arguments = [option, requested, "--title", "Fixture title"]
                    if as_json:
                        arguments.append("--json")
                    result = self.invoke("new-task", "--project", "target", "--cwd", str(self.workspace), "--direct", *arguments)
                    if as_json:
                        receipt = self.receipt(result, 6, "recovery_required", "settings_mismatch")
                        self.assertIn(option, receipt["detail"])
                        self.assertEqual(receipt["process_cleanup"], "unverified")
                        self.assertEqual(receipt["cleanup"], "unconfirmed")
                        self.assertEqual(receipt["cleanup_reason"], "app_server_shutdown")
                    else:
                        self.assertEqual(result.rc, 6)
                        self.assertIn(f"did not confirm the requested {option} setting", result.output)
                        self.assertIn("process group", result.output)
                        self.assertIn("app_server_shutdown", result.output)
                    self.assertEqual(self.methods()[first:], ["initialize", "initialized", "thread/start"])
                    self.assertEqual(self.get_field("archived"), 0)
                    self.assertFalse(self.slot.exists())
                    self.assertFalse(self.calls)
                    self.check_reaped()

    def test_server_home_must_match_before_mutation(self):
        for reported in (None, str(self.base / "other"), "relative"):
            with self.subTest(home=reported):
                self.options["rpc_home"] = reported
                self.receipt(self.new(), 1, "rejected", "codex_home_mismatch")
                self.assertNotIn("thread/start", self.methods())
                self.assertNotIn("initialized", self.methods())
                self.check_reaped()

    def test_state_db_proof_rejects_alternate_and_dual_native_stores_before_create(self):
        alternate = self.base / "other-store" / self.db.name
        alternate.parent.mkdir()
        alternate.write_bytes(self.db.read_bytes())
        for databases in ([str(alternate)], [str(self.db), str(alternate)]):
            with self.subTest(databases=databases):
                self.options["open_dbs"] = databases
                self.receipt(self.new(), 1, "rejected", "state_store_unverified")
                self.assertNotIn("thread/start", self.methods())
                self.assertFalse(self.slot.exists())
                self.check_reaped()

    def test_state_db_replacement_between_catalog_snapshot_and_mutation_refuses_create(self):
        catalog = bridge._direct_catalog
        checked = []

        def changed(connection, target):
            projection = catalog(connection, target)
            checked.append(target.root)
            if len(checked) == 2:
                before = self.db.with_suffix(".before.backup")
                self.db.rename(before)
                self.db.write_bytes(before.read_bytes())
            return projection

        with mock.patch.object(bridge, "_direct_catalog", side_effect=changed):
            self.receipt(self.new(), 1, "rejected", "state_store_changed")
        self.assertEqual(self.methods(), ["initialize", "initialized"])
        self.assertFalse(self.slot.exists())
        self.check_reaped()

    def test_state_db_rechecked_before_thread_name_mutation(self):
        alternate = self.base / "other-store" / self.db.name
        alternate.parent.mkdir()
        alternate.write_bytes(self.db.read_bytes())
        self.options["open_extra_after_start"] = str(alternate)
        result = self.receipt(self.new("--title", "Fixture"), 6, "recovery_required", "state_store_unverified")
        self.assertEqual(result["thread_id"], self.options["id"])
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start"])
        self.assertIsNone(self.get_field("name"))
        self.assertFalse(self.slot.exists())

    def test_storage_path_and_catalog_proof_required(self):
        for variation, reason in (({"rpc_id": "not-uuid"}, "thread_unverified"),
                                  ({"rpc_path": str(self.base / "outside.jsonl")}, "rollout_unverified"),
                                  ({"link_rollout": True}, "rollout_unverified"),
                                  ({"other_row_path": True}, "rollout_unverified"),
                                  ({"session_id": str(uuid.uuid4())}, "rollout_unverified"),
                                  ({"originator": "Codex Desktop lookalike"}, "thread_unverified"),
                                  ({"source": "cli"}, "thread_unverified"),
                                  ({"archived": "0"}, "thread_unverified"),
                                  ({"parent_id": str(uuid.uuid4())}, "thread_unverified"),
                                  ({"ignore_title": True}, "title_unverified")):
            with self.subTest(variation=variation):
                self.options = {"id": str(uuid.uuid4()), **variation}
                self.receipt(self.new("--title", "Fixture title"), 6, "recovery_required", reason)
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)

    def test_runtime_children_and_orphan_history_are_refused(self):
        orphan = self.slot.parent / "rounds"
        orphan.mkdir(parents=True)
        self.receipt(self.new(), 1, "rejected", "binding_conflict")
        self.receipt(self.new(selector=("--cwd", str(orphan))), 1, "rejected", "root_mismatch")
        self.assertFalse(self.events())

    def test_target_lock_contention_refuses_without_native_effect(self):
        self.slot.parent.mkdir(parents=True)
        with (self.slot.parent / ".state.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.receipt(self.new(), 1, "rejected", "binding_busy")
        self.assertFalse(self.events())

    def test_create_visible_binding_recovers_with_only_a_durability_retry(self):
        sync = bridge._sync_directory_chain
        calls = []

        def sync_once(path):
            calls.append(path)
            if len(calls) == 1:
                raise OSError("fixture lost initial directory sync")
            sync(path)

        with mock.patch.object(bridge, "_sync_directory_chain", side_effect=sync_once):
            self.receipt(self.new(), 0, "bound")
        self.assertEqual(calls, [self.slot.parent, self.slot.parent])
        self.assertEqual(self.methods().count("thread/start"), 1)

    def test_persistent_durability_failure_leaves_visible_binding_and_no_activation(self):
        with mock.patch.object(bridge, "_sync_directory_chain", side_effect=OSError("fixture sync failed")) as sync:
            receipt = self.receipt(self.new(), 6, "recovery_required", "durability_unconfirmed")
        self.assertEqual(sync.call_count, 2)
        self.assertTrue(receipt["bound"])
        self.assertFalse(receipt["binding_durable"])
        self.assertEqual(receipt["state_file"], str(self.slot))
        self.assertTrue(self.state()["bound"])
        self.assertFalse(self.calls)
        self.receipt(self.new(), 1, "rejected", "binding_conflict")
        self.assertEqual(self.methods().count("thread/start"), 1)

    def test_archive_direct_confirms_nested_archived_rollout_and_unbinds(self):
        self.options["originator"] = "Codex Desktop"
        thread = self.create_for_archive()
        self.workspace.rmdir()
        result = self.receipt(self.archive(), 0, "archived")
        self.assertEqual(result["archive_mode"], "direct")
        self.assertEqual(result["thread_id"], thread)
        self.assertEqual(result["state_file"], str(self.slot))
        self.assertEqual(self.requests()[-1], {"id": 2, "method": "thread/archive", "params": {"threadId": thread}})
        self.assertTrue(Path(self.get_field("rollout_path")).is_file())
        self.assertEqual(self.get_field("archived"), 1)
        self.assertFalse(self.state()["bound"])
        self.assertIsNone(self.state()["thread_id"])
        self.check_reaped()

    def test_archive_already_archived_uses_no_cli_and_unbound_refusal_has_no_victim(self):
        thread = self.create_for_archive()
        self.change("UPDATE threads SET archived=1 WHERE id=?", (thread,))
        before = len(self.events())
        self.selected_cli.unlink()
        self.bundle_cli.unlink()
        self.receipt(self.archive(), 0, "archived")
        result = self.receipt(self.archive(), 1, "rejected", "unbound")
        self.assertNotIn("thread_id", result)
        self.assertEqual(len(self.events()), before)
        self.assertFalse(self.state()["bound"])

    def test_unbound_archive_and_invalid_parser_modes_do_not_create_runtime(self):
        result = self.receipt(self.archive(), 1, "rejected", "unbound")
        self.assertNotIn("thread_id", result)
        self.receipt(self.archive("--resume-relay"), 1, "rejected", "invalid_options")
        self.assertEqual(self.archive("--via", "launcher").rc, 2)
        self.assertEqual(self.invoke("archive", "--project", "target").rc, 2)
        self.assertFalse(self.runtime.exists())
        self.assertFalse(self.events())

    def test_archive_lost_ack_retains_binding_and_recovers_archived_victim_without_replay(self):
        thread = self.create_for_archive()
        self.options.update(archive_lost_ack=True, archive_catalog="original")
        first = self.receipt(self.archive(), 6, "recovery_required", "app_server_eof")
        self.assertEqual(first["thread_id"], thread)
        self.assertTrue(first["bound"])
        self.assertIn("Do not retry while the archive outcome is unknown", first["recovery"]["instruction"])
        self.assertTrue(self.state()["bound"])
        self.assertEqual(self.get_field("archived"), 1)
        self.receipt(self.archive(), 0, "archived")
        self.assertEqual(self.methods().count("thread/archive"), 1)
        self.assertFalse(self.state()["bound"])
        self.check_reaped()

    def test_archive_ack_without_readback_preserves_binding(self):
        self.create_for_archive()
        self.options["no_archive_write"] = True
        self.receipt(self.archive(), 6, "recovery_required", "archive_unconfirmed")
        self.assertTrue(self.state()["bound"])
        self.assertEqual(self.get_field("archived"), 0)

    def test_archive_refuses_native_database_outside_default_home(self):
        self.create_for_archive()
        alternate = self.base / "unrelated-store" / self.db.name
        alternate.parent.mkdir()
        alternate.write_bytes(self.db.read_bytes())
        self.options["open_dbs"] = [str(alternate)]
        self.receipt(self.archive(), 1, "rejected", "state_store_unverified")
        self.assertNotIn("thread/archive", self.methods())
        self.assertTrue(self.state()["bound"])

    def test_archive_native_subtree_follows_transitive_edges_with_any_status_and_cycles(self):
        target = self.create_for_archive()
        intermediate = self.add_spawned_thread(target, status="closed")
        grandchild = self.add_spawned_thread(intermediate, status="open", project="protected")
        self.change("INSERT INTO thread_spawn_edges VALUES (?,?,?)", (grandchild, target, "closed"))
        receipt = self.receipt(self.archive(), 1, "rejected", "archive_descendant_bound")
        self.assertEqual(receipt["descendant_project"], "protected")
        self.assertNotIn("thread/archive", self.methods())
        self.assertEqual(self.get_field("archived", grandchild), 0)
        self.assertTrue(self.state()["bound"])

    def test_archive_native_subtree_allows_unbound_descendants(self):
        target = self.create_for_archive()
        descendant = self.add_spawned_thread(target)
        friend = self.add_spawned_thread(str(uuid.uuid4()), project="unrelated")
        self.options["cascade_archive"] = True
        self.receipt(self.archive(), 0, "archived")
        self.assertEqual(self.get_field("archived", descendant), 1)
        self.assertEqual(self.get_field("archived", friend), 0)
        self.assertFalse(self.state()["bound"])

    def test_archive_unknown_lineage_with_other_binding_blocks_native_request_only(self):
        target = self.create_for_archive()
        self.add_spawned_thread(target, project="protected")
        self.change("DROP TABLE thread_spawn_edges")
        self.receipt(self.archive(), 1, "rejected", "archive_scope_unverified")
        self.assertTrue(self.state()["bound"])
        self.change("UPDATE threads SET archived=1 WHERE id=?", (target,))
        self.receipt(self.archive(), 0, "archived")
        self.assertNotIn("thread/archive", self.methods())

    def test_already_archived_target_unbind_does_not_touch_bound_descendant(self):
        target = self.create_for_archive()
        child = self.add_spawned_thread(target, project="protected")
        child_slot = self.slot.parent.parent / "protected" / self.slot.name
        child_binding = child_slot.read_bytes()
        self.change("UPDATE threads SET archived=1 WHERE id=?", (target,))
        self.options["cascade_archive"] = True
        events = self.events()
        self.receipt(self.archive(), 0, "archived")
        self.assertEqual(self.events(), events)
        self.assertFalse(self.state()["bound"])
        self.assertEqual(child_slot.read_bytes(), child_binding)
        self.assertEqual(self.get_field("archived", child), 0)

    def test_archive_keeps_binding_when_app_server_helper_survives_successful_rpc(self):
        self.create_for_archive()
        binding = self.slot.read_bytes()
        self.options["helper_for"] = "thread/archive"
        with self.clean_test_helpers():
            result = self.receipt(self.archive(), 6, "recovery_required", "app_server_shutdown")
            self.assertTrue(result["bound"])
            self.assertEqual(result["process_cleanup"], "unverified")
        self.assertEqual(self.get_field("archived"), 1)
        self.assertEqual(self.slot.read_bytes(), binding)
        self.check_reaped()

    def test_mismatch_cleanup_cannot_archive_separately_bound_descendant(self):
        protected = self.add_spawned_thread(str(uuid.uuid4()), project="protected")
        self.options.update(model="unexpected", spawn_from_new_chat=protected)
        receipt = self.receipt(self.new("--model", "expected"), 6, "recovery_required", "settings_mismatch")
        self.assertEqual(receipt["cleanup_reason"], "archive_descendant_bound")
        self.assertNotIn("thread/archive", self.methods())
        self.assertEqual(self.get_field("archived", protected), 0)

    def test_archive_refuses_state_db_replaced_after_native_scope_check(self):
        self.create_for_archive()
        check = bridge._assert_direct_archive_subtree

        def changed(*args):
            check(*args)
            before = self.db.with_suffix(".before.backup")
            self.db.rename(before)
            self.db.write_bytes(before.read_bytes())

        with mock.patch.object(bridge, "_assert_direct_archive_subtree", side_effect=changed):
            self.receipt(self.archive(), 1, "rejected", "state_store_changed")
        self.assertNotIn("thread/archive", self.methods())
        self.assertTrue(self.state()["bound"])

    def test_create_state_db_replaced_after_readback_preserves_unknown_outcome(self):
        readback = bridge._direct_created_row

        def changed(*args):
            info = readback(*args)
            before = self.db.with_suffix(".before.backup")
            self.db.rename(before)
            self.db.write_bytes(before.read_bytes())
            return info

        with mock.patch.object(bridge, "_direct_created_row", side_effect=changed):
            result = self.receipt(self.new(), 6, "recovery_required", "state_store_changed")
        self.assertEqual(result["thread_id"], self.options["id"])
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)

    def test_archive_unbind_durability_uncertainty_preserves_exact_receipt(self):
        thread = self.create_for_archive()
        with mock.patch.object(bridge, "_sync_directory_chain", side_effect=OSError("fixture sync failed")) as sync:
            result = self.receipt(self.archive(), 6, "recovery_required", "durability_unconfirmed")
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(result["thread_id"], thread)
        self.assertTrue(result["desktop_archived"])
        self.assertFalse(result["bound"])
        self.assertFalse(result["binding_durable"])
        self.receipt(self.archive(), 1, "rejected", "unbound")
        self.assertEqual(self.methods().count("thread/archive"), 1)

    def test_archive_refuses_active_unknown_queue_and_inflight(self):
        thread = self.create_for_archive()
        before = len(self.events())
        for writer in ("active", "probe_failed"):
            self.writer = writer
            receipt = self.receipt(self.archive(), 1, "rejected", "target_busy")
            self.assertIn("Switch away", receipt["detail"])
            self.assertNotIn("--via", receipt["detail"])
        self.writer = "idle"
        queue = self.codex / "queue_1.sqlite"
        queue.unlink()
        self.receipt(self.archive(), 1, "rejected", "queue_unavailable")
        _seed_queue_db(self.codex, [("queued-fixture", thread, "{}", 1)])
        self.receipt(self.archive(), 1, "rejected", "queue_busy")
        _seed_queue_db(self.codex, [])
        self.slot.write_text(json.dumps({**self.state(), "in_flight_rounds": {"round-001": {"round_id": "round-001"}}}))
        self.receipt(self.archive(), 1, "rejected", "in_flight")
        self.assertTrue(self.state()["bound"])
        self.assertEqual(len(self.events()), before)

    def test_direct_modes_refuse_pending_relay_and_unsettled_round_history(self):
        thread = self.create_for_archive()
        before = len(self.events())
        state = self.state()
        claim = {"action": "archive", "project": "target", "launcher_project": "launcher", "launcher_round_id": "round-001",
                 "launcher_thread_id": str(uuid.uuid4()), "codex_home": str(self.codex), "request_id": uuid.uuid4().hex,
                 "requested_at_ms": 1, "target": {"thread_id": thread}}
        self.slot.write_text(json.dumps({**state, "desktop_relay": claim}))
        self.receipt(self.archive(), 1, "rejected", "relay_pending")
        self.receipt(self.new(), 1, "rejected", "relay_pending")
        dispatch = self.slot.parent / "rounds" / "round-001" / "dispatch.json"
        dispatch.parent.mkdir(parents=True)
        dispatch.write_text(json.dumps({"project": "target", "round_id": "round-001", "dispatch_seq": 1,
                                        "run_token": "fixture-token", "phase": "unknown"}))
        self.slot.write_text(json.dumps(state))
        self.receipt(self.archive(), 1, "rejected", "binding_conflict")
        state.update(bound=False, thread_id=None)
        self.slot.write_text(json.dumps(state))
        self.receipt(self.new(), 1, "rejected", "binding_conflict")
        self.assertEqual(len(self.events()), before)

    def test_archive_rechecks_idle_before_mutation(self):
        self.create_for_archive()
        real_gate = bridge._direct_idle

        def become_active(home, thread):
            result = real_gate(home, thread)
            self.writer = "active"
            return result

        with mock.patch.object(bridge, "_direct_idle", side_effect=become_active):
            self.receipt(self.archive(), 1, "rejected", "target_busy")
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start", "initialize", "initialized"])
        self.assertTrue(self.state()["bound"])
        self.check_reaped()

    def test_archive_refuses_replaced_rollout_and_ambiguous_archived_evidence(self):
        thread = self.create_for_archive()
        active = Path(self.get_field("rollout_path"))
        original = active.read_bytes()
        active.write_text(json.dumps({"type": "session_meta", "payload": {"id": str(uuid.uuid4())}}) + "\n")
        self.receipt(self.archive(), 1, "rejected", "rollout_unverified")
        active.write_bytes(original)
        destination = self.codex / "archived_sessions" / active.name
        destination.parent.mkdir()
        destination.write_bytes(original)
        self.change("UPDATE threads SET archived=1 WHERE id=?", (thread,))
        self.receipt(self.archive(), 1, "rejected", "rollout_unverified")
        self.assertNotIn("thread/archive", self.methods())
        self.assertTrue(self.state()["bound"])

    def test_direct_originator_projects_list_status_dispatch_watch_bind_and_via(self):
        target = self.create_for_archive()
        projects = self.invoke("projects", "--json")
        self.assertEqual(projects.rc, 0, (projects.json, projects.error))
        self.assertEqual(projects.json[0]["active_thread_count"], 1)
        listing = self.invoke("list", "--json")
        self.assertEqual(listing.rc, 0, (listing.json, listing.error))
        self.assertEqual(listing.json[0]["originator"], "codex-desktop-bridge")
        status = self.invoke("status", "--project", "target", "--json")
        self.assertEqual(status.rc, 0, (status.json, status.error))
        self.assertEqual(status.json["thread_id"], target)
        dispatch = self.invoke("dispatch", "--project", "target", "--dry-run", "--task-text", "Fixture", "--json")
        self.assertEqual(dispatch.rc, 0, (dispatch.json, dispatch.error))
        self.assertEqual(dispatch.json["thread_id"], target)
        turn = str(uuid.uuid4())
        with Path(self.get_field("rollout_path")).open("a") as stream:
            for kind in ("task_started", "task_complete"):
                stream.write(json.dumps({"type": "event_msg", "payload": {"type": kind, "turn_id": turn}}) + "\n")
        watch = self.invoke("watch", "--project", "target", "--from-offset", "0", "--timeout", "2", "--json")
        self.assertEqual(watch.rc, 0, (watch.json, watch.error))
        self.assertEqual(watch.json["thread_id"], target)
        self.assertEqual(watch.json["status"], "task_complete")
        self.assertEqual(self.invoke("unbind", "--project", "target", "--json").rc, 0)
        binding = self.invoke("bind", "--project", "target", "--thread", target, "--repo", str(self.workspace))
        self.assertEqual(binding.rc, 0, (binding.json, binding.error))
        self.options["id"] = str(uuid.uuid4())
        self.receipt(self.invoke("new-task", "--project", "launcher", "--cwd", str(self.workspace), "--direct", "--json"), 0, "bound")
        self.writer = "idle"
        self.change("UPDATE threads SET archived=1 WHERE id=?", (target,))
        result = self.receipt(self.invoke("archive", "--project", "target", "--via", "launcher", "--json"), 0, "archived")
        self.assertEqual(result["thread_id"], target)
        self.assertFalse(self.state()["bound"])
        self.assertNotIn("thread/archive", self.methods())

    def test_doctor_reports_direct_readiness_without_changing_legacy_checks(self):
        self.options["help"] = "--stdio-proxy"
        legacy = self.invoke("doctor", "--json")
        self.assertEqual(legacy.rc, 0)
        flags = {check["id"]: check["status"] for check in legacy.json["checks"]}
        self.assertEqual(flags["app_server_capability"], "warning")
        self.assertFalse(legacy.json["ready_for"]["direct_new_task"])
        self.options["help"] = "--stdio"
        ready = self.invoke("doctor", "--json")
        self.assertEqual(ready.rc, 0)
        flags = {check["id"]: check["status"] for check in ready.json["checks"]}
        self.assertEqual(flags["app_server_capability"], "ok")
        self.assertTrue(ready.json["ready_for"]["direct_new_task"])
        self.assertEqual({k: v for k, v in ready.json["ready_for"].items() if k != "direct_new_task"},
                         {k: v for k, v in legacy.json["ready_for"].items() if k != "direct_new_task"})
        self.assertFalse(self.runtime.exists())
        self.assertFalse(self.requests())

    def test_doctor_requires_verified_cleanup_for_path_and_desktop_comparisons(self):
        path_cli = self.base / "codex"
        helper_cli = self.selected_cli.read_text()
        healthy_cli = helper_cli.replace('"$fixture_root/help-helper"', '"$fixture_root/unused-helper"')
        self.selected_cli.write_text(healthy_cli)
        path_cli.write_text(healthy_cli)
        path_cli.chmod(0o700)
        with mock.patch.object(bridge, "_path_codex_binary", return_value=path_cli):
            healthy = self.invoke("doctor", "--json")
            self.assertEqual(healthy.rc, 0)
            self.assertTrue(healthy.json["ready_for"]["direct_new_task"])
            self.assertNotIn("process_cleanup", {check["id"] for check in healthy.json["checks"]})
            self.options["help_helper"] = "eof"
            for comparison, secondary in (("PATH", path_cli), ("Desktop", self.bundle_cli)):
                with self.subTest(comparison=comparison), self.clean_test_helpers():
                    path_cli.write_text(helper_cli if secondary == path_cli else healthy_cli)
                    self.bundle_cli.write_text(helper_cli if secondary == self.bundle_cli else healthy_cli)
                    start = len(self.events())
                    result = self.invoke("doctor", "--json")
                    helpers = [event for event in self.events()[start:] if "helper_pid" in event]
                    self.assertEqual(len(helpers), 1)
                    checks = {check["id"]: check["status"] for check in result.json["checks"]}
                    self.assertEqual(checks["app_server_capability"], "ok")
                    self.assertEqual(checks["process_cleanup"], "warning")
                    self.assertEqual(result.rc, healthy.rc)
                    self.assertTrue(result.json["ready_for"]["dispatch"])
                    self.assertEqual(result.json["ready_for"], {**healthy.json["ready_for"], "direct_new_task": False})

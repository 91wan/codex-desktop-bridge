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
from xml.sax.saxutils import escape

from _loader import bridge
from test_bridge import _RAW_DECODER, _seed_queue_db, _zstd_frame


DIRECT_SERVER_ARGS = ["--disable", "plugins", "app-server", "--stdio"]


@contextlib.contextmanager
def virtual_clock(on_advance=None):
    elapsed = 0.0

    def advance(delay):
        nonlocal elapsed
        elapsed += delay
        if on_advance is not None:
            on_advance(elapsed)

    with mock.patch.object(bridge, "time", wraps=time) as clock:
        clock.monotonic.side_effect = lambda: elapsed
        clock.sleep.side_effect = advance
        yield advance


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

home = BASE / "home" / ".codex"
assert Path(os.environ["CODEX_HOME"]) == home
if sys.argv[1:2] == ["queue"]:
    _, thread_flag, thread, message_flag, message = sys.argv[1:]
    assert thread_flag == "--thread" and message_flag == "--message" and thread == options["id"]
    log(queue=sys.argv[1:], home=str(home), pid=os.getpid(), executable=os.environ["FIXTURE_EXECUTABLE"])
    assert options.get("self_archive_queue"), "Unexpected queue invocation"
    with sqlite3.connect(home / "state_5.sqlite") as connection:
        original = Path(connection.execute("SELECT rollout_path FROM threads WHERE id=?", (thread,)).fetchone()[0])
        with original.open("a", encoding="utf-8") as stream:
            for event in ("task_started", "turn_aborted"):
                stream.write(json.dumps({"type": "event_msg", "payload": {"type": event, "turn_id": "queue-turn"}}) + "\n")
        archived = home / "archived_sessions" / original.name
        archived.parent.mkdir()
        original.rename(archived)
        connection.execute("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
    sys.exit(0)

assert sys.argv[1:] == ["--disable", "plugins", "app-server", "--stdio"]
log(pid=os.getpid(), home=str(home), executable=os.environ["FIXTURE_EXECUTABLE"])
if options.get("startup_exit"):
    sys.exit(42)
if options.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
db = home / "state_5.sqlite"
open_dbs = [Path(path) for path in options.get("open_dbs", [str(db)])]
db_handles = [sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) for path in open_dbs]
thread_id = options["id"]

def reply(value):
    print(json.dumps(value), flush=True)

def store_settings(connection, model, effort):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
    for name, value in (("model", model), ("reasoning_effort", effort)):
        if name in columns:
            connection.execute(f"UPDATE threads SET {name} = ? WHERE id = ?", (value, thread_id))

def store_chat(rollout, cwd, *, save_rollout=True):
    recorded = rollout
    if save_rollout:
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": options.get("session_id", thread_id), "cwd": cwd, "source": "vscode",
            "originator": "codex-desktop-bridge",
            **({"history_mode": options["history_mode"]} if "history_mode" in options else {}),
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
        if options.get("persist_at_start"):
            store_settings(connection, start_model, start_effort)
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
        if options.get("initialize_rpc_error"):
            reply({"id": request["id"], "error": {"code": -32602, "message": "Fixture initialize rejection"}})
            continue
        if options.get("stderr_flood"):
            sys.stderr.buffer.write(b"x" * (512 * 1024))
            sys.stderr.flush()
        if options.get("drop_root_before_start"):
            Path(options["drop_root_before_start"]).rmdir()
        reply({"id": request["id"], "result": {"codexHome": options.get("rpc_home", str(home))}})
    elif method == "initialized":
        assert request == {"method": "initialized", "params": {}}
        if options.get("close_stdout_before_business"):
            while not (BASE / "business-write-attempted").exists():
                time.sleep(0.002)
            os.close(1)
            (BASE / "stdout-closed").touch()
        for notification in options.get("startup_notifications", ()):
            reply(notification)
    elif method == "thread/start":
        rollout = home / "sessions" / "2025" / "01" / "01" / f"rollout-2025-01-01T00-00-00-{thread_id}.jsonl"
        start_cwd = params["cwd"]
        start_model = options.get("model", params.get("model", "example-model"))
        start_effort = options.get("effort", params.get("config", {}).get("model_reasoning_effort"))
        subscribed = True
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
                  "model": start_model, "cwd": options.get("rpc_result_cwd", effective_cwd)}
        if not options.get("omit_thread_cwd"):
            result["thread"]["cwd"] = effective_cwd
        if not options.get("omit_name"):
            result["thread"]["name"] = options.get("native_name")
        if not options.get("omit_effort"):
            result["reasoningEffort"] = start_effort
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
    elif method in ("thread/unsubscribe", "thread/resume"):
        assert params["threadId"] == thread_id
        failure = options.get("settings_rpc_failure", {}).get(method)
        if isinstance(failure, int):
            reply({"id": request["id"], "error": {"code": failure, "message": "fixture error"}})
            continue
        result = {}
        if method == "thread/unsubscribe":
            assert subscribed
            subscribed = False
        else:
            assert not subscribed
            model = options.get("resume_model", params["model"])
            effort = options.get("resume_effort", params.get("config", {}).get("model_reasoning_effort"))
            with sqlite3.connect(db) as connection:
                store_settings(connection, model, effort)
            with rollout.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"type": "event_msg", "payload": {"type": "thread_settings_applied",
                    "thread_settings": {"model": model, "reasoning_effort": effort}}}) + "\n")
            subscribed = True
            result = {"model": model, "reasoningEffort": effort}
        if failure == "eof":
            sys.exit(13)
        if failure == "stall":
            time.sleep(10)
        if failure == "bad_json":
            print("not JSON", flush=True)
            continue
        reply({"id": request["id"], "result": result})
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
                    if options.get("archive_catalog") == "unmoved":
                        connection.execute("UPDATE threads SET archived=1 WHERE id=?", (current,))
                        continue
                    path = home / "archived_sessions" / "nested" / old.name
                    if options.get("archive_catalog") == "original":
                        path = home / "archived_sessions" / old.name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    if options.get("compressed_archive"):
                        old.with_suffix(".jsonl.zst").rename(path.with_suffix(".jsonl.zst"))
                    else:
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
        self.make_fixture()

    def make_fixture(self, *, scratch_dir=None):
        scratch = tempfile.TemporaryDirectory(dir=scratch_dir)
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
                    originator TEXT, source TEXT, cwd TEXT, first_user_message TEXT, archived, archived_at,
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

        real_probe_cli = bridge._probe_cli_output

        def probe_cli_with_headroom(binary, probe_args, scratch, *, timeout=2.0):
            return real_probe_cli(binary, probe_args, scratch, timeout=max(timeout, 8.0))

        if self.options.get("help_helper") == "timeout":
            probe = contextlib.nullcontext()
        elif command == "doctor" or {"help", "help_helper"} & self.options.keys():
            probe = mock.patch.object(bridge, "_probe_cli_output", side_effect=probe_cli_with_headroom)
        else:
            probe = mock.patch.object(bridge, "_probe_app_server", side_effect=supports_stdio)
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

    def seed_bound_chat(self):
        """Seed the durable result of new-task for archive-only contracts."""
        thread = self.options["id"]
        rollout = self.codex / "sessions" / "2025" / "01" / "01" / f"rollout-2025-01-01T00-01-00-{thread}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        self.append_archive_events(rollout, {"type": "session_meta", "payload": {
            "id": thread, "cwd": str(self.workspace), "source": "vscode", "originator": "codex-desktop-bridge",
            **({"history_mode": self.options["history_mode"]} if "history_mode" in self.options else {}),
        }})
        self.change(
            "INSERT INTO threads (id, rollout_path, updated_at, originator, source, cwd, first_user_message, "
            "archived, archived_at, attached_thread_parent_id) VALUES (?, ?, 1, ?, 'vscode', ?, '', 0, NULL, NULL)",
            (thread, str(rollout), "codex-desktop-bridge", str(self.workspace)),
        )
        self.slot.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.slot.with_name(".state.lock").touch(mode=0o600)
        self.slot.write_text(json.dumps({
            "project": "target", "bound": True, "thread_id": thread, "codex_home": str(self.codex),
            "repo_path": str(self.workspace), "rollout_path": str(rollout), "codex_bin": str(self.selected_cli),
        }), encoding="utf-8")
        self.writer = "idle"
        return thread

    def use_paginated_history(self):
        self.options["history_mode"] = "paginated"
        self.change("ALTER TABLE threads ADD COLUMN history_mode TEXT DEFAULT 'paginated'")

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

    def add_workspace_sibling(self, project, *events, **overrides):
        thread = overrides.get("thread_id", str(uuid.uuid4()))
        rollout = self.codex / "sessions" / f"rollout-sibling-{project}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": thread}}) + "\n")
        self.append_archive_events(rollout, *events)
        slot = self.runtime / "projects" / project / "state.json"
        slot.parent.mkdir(parents=True, exist_ok=True)
        state = {"project": project, "bound": True, "thread_id": thread, "codex_home": str(self.codex),
                 "repo_path": str(self.workspace), "rollout_path": str(rollout)}
        slot.write_text(json.dumps({**state, **overrides}))
        return slot, rollout, thread

    def test_create_exact_jsonl_readback_then_open(self):
        self.options.update(stderr_flood=True)

        def confirm_persisted_before_open():
            self.assertEqual(self.get_field("model"), "fixture-model")
            self.assertEqual(self.get_field("reasoning_effort"), "high")
            self.assertEqual(self.get_field("name"), "A chat 测试")

        self.open_hook = confirm_persisted_before_open
        result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high", "--title", "A chat 测试"), 0, "bound")
        thread = self.options["id"]
        url = f"codex://threads/{thread}"
        self.assertEqual(self.requests(), [
            {"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "codex-desktop-bridge",
                "title": "Codex Desktop Bridge", "version": "2.2.0"}, "capabilities": {}}},
            {"method": "initialized", "params": {}},
            {"method": "thread/start", "id": 2, "params": {"cwd": str(self.workspace), "ephemeral": False,
                "model": "fixture-model", "config": {"model_reasoning_effort": "high"}}},
            {"method": "thread/name/set", "id": 3, "params": {"threadId": thread, "name": "A chat 测试"}},
            {"method": "thread/unsubscribe", "id": 4, "params": {"threadId": thread}},
            {"method": "thread/resume", "id": 5, "params": {"threadId": thread, "model": "fixture-model",
                "config": {"model_reasoning_effort": "high"}}},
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
        self.assertEqual(result["warnings"], [])
        self.assertFalse(self.db.with_name(self.db.name + "-shm").exists())
        self.assertEqual(sum("server_exit" in event for event in self.events()), 1)
        self.assertEqual([event["executable"] for event in self.events() if "pid" in event], [str(self.selected_cli)])

    def check_persistent(self, source, *flags):
        result = self.receipt(self.new(*flags), 0, "bound")
        self.assertEqual(result["settings"]["source"]["thinking"], source)
        self.assertEqual(result["settings"]["effective"]["thinking"], "persistent")
        self.assertEqual(result["warnings"].count("persistent_reasoning_effort"), 1)
        self.assertTrue(all(isinstance(item, str) for item in result["warnings"]))

    def test_persistent_cli(self):
        self.check_persistent("cli", "--thinking=persistent")

    def test_persistent_bridge(self):
        self.runtime.mkdir()
        path = self.runtime / "config.json"
        path.write_text('{"thinking":"persistent"}')
        path.chmod(0o600)
        self.check_persistent("bridge_config")

    def test_persistent_codex(self):
        self.options["effort"] = "persistent"
        self.check_persistent("codex_config")

    def test_persistent_effective_effort_warns_during_direct_recovery(self):
        for reason in ("durability_unconfirmed", "app_server_eof"):
            for as_json in (True, False):
                with self.subTest(reason=reason, as_json=as_json):
                    self.make_fixture()
                    if reason == "durability_unconfirmed":
                        failure = mock.patch.object(bridge, "_sync_directory_chain",
                                                    side_effect=OSError("fixture sync failed"))
                    else:
                        self.options["settings_rpc_failure"] = {"thread/resume": "eof"}
                        failure = contextlib.nullcontext()
                    with failure:
                        result = self.invoke("new-task", "--project", "target", "--codex-project-id", "selected",
                                             "--direct", "--thinking=persistent", *(("--json",) if as_json else ()))
                    self.assertEqual(result.rc, 6)
                    self.assertFalse(self.calls)
                    self.assertEqual(self.slot.exists(), reason == "durability_unconfirmed")
                    if as_json:
                        receipt = self.receipt(result, 6, "recovery_required", reason)
                        self.assertEqual(receipt["settings"]["effective"]["thinking"], "persistent")
                        self.assertNotIn("reasoning_effort", receipt)
                        self.assertIn("Do not rerun new-task --direct", receipt["recovery"]["instruction"])
                        self.assertEqual(receipt["warnings"], ["persistent_reasoning_effort"])
                    else:
                        self.assertIn("Do not rerun new-task --direct", result.output)
                        self.assertEqual(result.output.count("Warning: persistent_reasoning_effort"), 1)
                        self.assertIn("watch_timeout_sec", result.output + result.error)

    def test_persistent_request_without_effective_effort_does_not_warn(self):
        self.options["transport"] = "eof"
        receipt = self.receipt(self.new("--thinking=persistent"), 6, "recovery_required", "app_server_eof")
        self.assertEqual(receipt["settings"]["requested"]["thinking"], "persistent")
        self.assertIsNone(receipt["settings"]["effective"]["thinking"])
        self.assertEqual(receipt["warnings"], [])

    def test_persistent_preflight_rejection_does_not_warn(self):
        self.options["initialize_rpc_error"] = True
        receipt = self.receipt(self.new("--thinking=persistent"), 1, "rejected", "app_server_rejected")
        self.assertNotIn("thread/start", self.methods())
        self.assertIsNone(receipt["settings"]["effective"]["thinking"])
        self.assertEqual(receipt["warnings"], [])

    def test_persistent_observed_at_activation(self):
        self.open_hook = lambda: self.change("UPDATE threads SET reasoning_effort=? WHERE id=?",
                                             ("persistent", self.options["id"]))
        self.check_persistent("cli", "--thinking=high")

    def test_persistent_replaced_at_activation(self):
        self.open_hook = lambda: self.change("UPDATE threads SET reasoning_effort=? WHERE id=?",
                                             ("high", self.options["id"]))
        result = self.receipt(self.new("--thinking=persistent"), 0, "bound")
        self.assertEqual(result["warnings"], ["desktop_reasoning_effort_mismatch"])

    def test_direct_persists_inherited_effort_without_thinking_flag(self):
        self.options["effort"] = "max"
        result = self.receipt(self.new(), 0, "bound")
        self.assertNotIn("config", self.requests()[2]["params"])
        self.assertEqual(self.methods()[-2:], ["thread/unsubscribe", "thread/resume"])
        self.assertEqual(self.requests()[-1]["params"], {
            "threadId": self.options["id"], "model": "example-model", "config": {"model_reasoning_effort": "max"},
        })
        self.assertEqual(self.get_field("reasoning_effort"), "max")
        self.assertEqual(result["reasoning_effort"], "max")
        self.assertEqual(result["warnings"], [])
        self.assertEqual(result["settings"], {
            "requested": {"model": None, "thinking": None},
            "effective": {"model": "example-model", "thinking": "max"},
            "source": {"model": "codex_config", "thinking": "codex_config"},
        })

    def test_bridge_defaults_and_cli_override_are_persisted_per_field(self):
        configured = self.runtime / "config.json"
        self.runtime.mkdir()
        configured.write_text(json.dumps({"model": "demo-model", "thinking": "bridge-effort"}))
        configured.chmod(0o600)
        result = self.receipt(self.new("--thinking", "future-effort"), 0, "bound")
        requested = {"model": "demo-model", "thinking": "future-effort"}
        self.assertEqual(result["settings"], {
            "requested": requested, "effective": requested,
            "source": {"model": "bridge_config", "thinking": "cli"},
        })
        self.assertEqual(self.requests()[2]["params"], {
            "cwd": str(self.workspace), "ephemeral": False,
            "model": "demo-model", "config": {"model_reasoning_effort": "future-effort"},
        })
        self.assertEqual(self.methods()[-2:], ["thread/unsubscribe", "thread/resume"])
        self.assertNotIn("config/read", self.methods())
        self.assertNotIn("requested_model", result)
        self.assertNotIn("requested_reasoning_effort", result)
        self.assertEqual(self.get_field("model"), "demo-model")
        self.assertEqual(self.get_field("reasoning_effort"), "future-effort")

    def test_bridge_effort_source_survives_desktop_readback_mismatch(self):
        configured = self.runtime / "config.json"
        self.runtime.mkdir()
        configured.write_text(json.dumps({"model": "bridge-model", "thinking": "demo-effort"}))
        configured.chmod(0o600)

        def changed_on_open():
            self.change("UPDATE threads SET reasoning_effort=? WHERE id=?", ("desktop-effort", self.options["id"]))

        self.open_hook = changed_on_open
        result = self.receipt(self.new("--model", "demo-model"), 0, "bound")
        self.assertEqual(result["settings"], {
            "requested": {"model": "demo-model", "thinking": "demo-effort"},
            "effective": {"model": "demo-model", "thinking": "desktop-effort"},
            "source": {"model": "cli", "thinking": "bridge_config"},
        })
        self.assertEqual(result["requested_reasoning_effort"], "demo-effort")
        self.assertIn("desktop_reasoning_effort_mismatch", result["warnings"])

    def test_direct_persists_explicit_model_without_injecting_effort(self):
        result = self.receipt(self.new("--model", "fixture-model"), 0, "bound")
        self.assertEqual(self.methods()[-2:], ["thread/unsubscribe", "thread/resume"])
        self.assertEqual(self.requests()[-1]["params"], {"threadId": self.options["id"], "model": "fixture-model"})
        self.assertEqual(self.get_field("model"), "fixture-model")
        self.assertIsNone(self.get_field("reasoning_effort"))
        self.assertEqual(result["model"], "fixture-model")
        self.assertIsNone(result["reasoning_effort"])
        self.assertEqual(result["warnings"], [])

    def test_direct_skips_settings_rpc_when_start_already_persists_exact_values(self):
        self.options["persist_at_start"] = True
        result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 0, "bound")
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start"])
        self.assertEqual(result["model"], "fixture-model")
        self.assertEqual(result["reasoning_effort"], "high")
        self.assertEqual(result["warnings"], [])

    def test_direct_settings_rpc_archives_explicit_resume_mismatches(self):
        for key, value, flag in (("resume_model", "different-model", "--model"), ("resume_effort", "low", "--thinking")):
            with self.subTest(key=key):
                self.make_fixture()
                self.options[key] = value
                result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 1, "rejected", "settings_mismatch")
                self.assertIn(flag, result["detail"])
                self.assertEqual(result["cleanup"], "archived")
                self.assertFalse(result["bound"])
                self.assertEqual(self.get_field("archived"), 1)
                self.assertEqual(self.methods()[-3:], ["initialize", "initialized", "thread/archive"])
                self.assertEqual(self.requests()[-1]["params"], {"threadId": self.options["id"]})
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)

    def test_direct_unsupported_settings_rpc_uses_catalog_readback_with_warnings(self):
        settings_methods = ["thread/unsubscribe", "thread/resume"]
        for count, method in enumerate(settings_methods, 1):
            with self.subTest(method=method):
                self.make_fixture()
                self.options["settings_rpc_failure"] = {method: -32601}
                result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 0, "bound")
                self.assertTrue(self.state()["bound"])
                self.assertTrue(result["desktop_lock_active"])
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start", *settings_methods[:count]])
                self.assertIsNone(result["reasoning_effort"])
                self.assertEqual(result["requested_reasoning_effort"], "high")
                self.assertEqual(result["model"], "fixture-model")
                self.assertNotIn("requested_model", result)
                self.assertEqual(result["warnings"], ["direct_settings_persistence_unsupported",
                    "desktop_reasoning_effort_mismatch", "desktop_model_unconfirmed"])

    def test_direct_reports_settings_downgraded_in_post_activation_catalog(self):
        self.open_hook = lambda: self.change("UPDATE threads SET model=?, reasoning_effort=NULL WHERE id=?",
                                             ("desktop-model", self.options["id"]))
        result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 0, "bound")
        self.assertEqual(self.methods()[-2:], ["thread/unsubscribe", "thread/resume"])
        self.assertEqual(result["model"], "desktop-model")
        self.assertEqual(result["requested_model"], "fixture-model")
        self.assertIsNone(result["reasoning_effort"])
        self.assertEqual(result["requested_reasoning_effort"], "high")
        self.assertEqual(result["warnings"], ["desktop_reasoning_effort_mismatch", "desktop_model_mismatch"])
        self.assertTrue(self.state()["bound"])

    def test_direct_prefers_latest_rollout_settings_over_start_and_catalog(self):
        def desktop_resume():
            rollout = Path(self.state()["rollout_path"])
            event = self.archive_event("thread_settings_applied", thread_settings={
                "model": "desktop-model", "reasoning_effort": None,
            })
            self.append_archive_events(rollout, event, self.archive_event("unrelated"))

        self.open_hook = desktop_resume
        result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 0, "bound")
        self.assertEqual(self.get_field("model"), "fixture-model")
        self.assertEqual(self.get_field("reasoning_effort"), "high")
        self.assertEqual(result["model"], "desktop-model")
        self.assertEqual(result["requested_model"], "fixture-model")
        self.assertIsNone(result["reasoning_effort"])
        self.assertEqual(result["requested_reasoning_effort"], "high")
        self.assertEqual(result["warnings"], ["desktop_reasoning_effort_mismatch", "desktop_model_mismatch"])

    def test_direct_rejects_rewritten_prefix_as_post_activation_evidence(self):
        def desktop_resume():
            self.change("UPDATE threads SET model=?, reasoning_effort=NULL WHERE id=?",
                        ("desktop-model", self.options["id"]))
            rollout = Path(self.state()["rollout_path"])
            inode = rollout.stat().st_ino
            rollout.write_bytes(b" " + rollout.read_bytes())
            self.assertEqual(rollout.stat().st_ino, inode)

        self.open_hook = desktop_resume
        result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 0, "bound")
        self.assertEqual(result["model"], "desktop-model")
        self.assertIsNone(result["reasoning_effort"])
        self.assertEqual(result["warnings"], [
            "desktop_settings_unverified", "desktop_reasoning_effort_mismatch", "desktop_model_mismatch",
        ])

    def test_direct_settings_record_started_before_activation_stays_pre_activation(self):
        capture = bridge._direct_settings_boundary

        def capture_incomplete(home, path, deadline, **options):
            prefix = path.read_bytes()
            self.assertTrue(prefix.endswith(b"\n"))
            path.write_bytes(prefix[:-1])
            return capture(home, path, deadline, **options)

        def desktop_resume():
            self.change("UPDATE threads SET model=?, reasoning_effort=NULL WHERE id=?",
                        ("desktop-model", self.options["id"]))
            with Path(self.state()["rollout_path"]).open("ab") as stream:
                stream.write(b"\n")

        self.open_hook = desktop_resume
        with mock.patch.object(bridge, "_direct_settings_boundary", side_effect=capture_incomplete):
            result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 0, "bound")
        self.assertEqual(result["model"], "desktop-model")
        self.assertIsNone(result["reasoning_effort"])
        self.assertEqual(result["warnings"], ["desktop_reasoning_effort_mismatch", "desktop_model_mismatch"])

    def test_direct_partial_rollout_settings_use_catalog_for_missing_effort(self):
        def desktop_resume():
            rollout = Path(self.state()["rollout_path"])
            event = self.archive_event("thread_settings_applied", thread_settings={"model": "desktop-model"})
            self.append_archive_events(rollout, event)

        self.open_hook = desktop_resume
        result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 0, "bound")
        self.assertEqual(result["model"], "desktop-model")
        self.assertEqual(result["reasoning_effort"], "high")
        self.assertNotIn("requested_reasoning_effort", result)
        self.assertEqual(result["warnings"], ["desktop_model_mismatch"])

    def test_direct_ignores_invalid_unicode_in_rollout_settings_and_delivers_receipt(self):
        def desktop_resume():
            rollout = Path(self.state()["rollout_path"])
            event = self.archive_event("thread_settings_applied", thread_settings={
                "model": "\ud800", "reasoning_effort": "\udfff",
            })
            self.append_archive_events(rollout, event)

        self.open_hook = desktop_resume
        command = self.new("--model", "fixture-model", "--thinking", "high")
        result = self.receipt(command, 0, "bound")
        self.assertTrue(command.output.encode("utf-8"))
        self.assertEqual(result["model"], "fixture-model")
        self.assertEqual(result["reasoning_effort"], "high")
        self.assertEqual(result["warnings"], ["desktop_settings_unverified"])

    def test_direct_settings_readback_adapts_to_optional_catalog_columns(self):
        for missing in (("model",), ("reasoning_effort",), ("model", "reasoning_effort")):
            with self.subTest(missing=missing):
                self.make_fixture()
                self.options["persist_at_start"] = True
                for name in missing:
                    self.change(f"ALTER TABLE threads DROP COLUMN {name}")
                result = self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 0, "bound")
                self.assertEqual(self.methods()[-2:], ["thread/unsubscribe", "thread/resume"])
                self.assertEqual(result["model"], "fixture-model")
                self.assertEqual(result["reasoning_effort"], "high")
                self.assertEqual(result["warnings"], [])

    def test_direct_readback_uses_catalog_and_warns_when_rollout_cannot_be_trusted(self):
        for replacement in ("symlink", "regular replacement", "oversized line", "oversized file", "incomplete record"):
            with self.subTest(replacement=replacement):
                self.make_fixture()

                def replace_rollout():
                    self.change("UPDATE threads SET reasoning_effort=NULL WHERE id=?", (self.options["id"],))
                    rollout = Path(self.state()["rollout_path"])
                    if replacement == "symlink":
                        sibling = rollout.with_suffix(".sibling")
                        rollout.rename(sibling)
                        rollout.symlink_to(sibling)
                    elif replacement == "regular replacement":
                        sibling = rollout.with_suffix(".sibling")
                        sibling.write_bytes(rollout.read_bytes())
                        os.replace(sibling, rollout)
                    else:
                        with rollout.open("ab") as stream:
                            if replacement == "oversized file":
                                stream.truncate(bridge.DIRECT_SETTINGS_ROLLOUT_LIMIT + 1)
                            elif replacement == "oversized line":
                                stream.write(b" " * bridge.APP_SERVER_LINE_LIMIT + b"\n")
                            else:
                                stream.write(b'{"type": "event_msg"')

                self.open_hook = replace_rollout
                result = self.receipt(self.new("--thinking", "high"), 0, "bound")
                self.assertIsNone(result["reasoning_effort"])
                self.assertEqual(result["requested_reasoning_effort"], "high")
                self.assertEqual(result["warnings"], ["desktop_settings_unverified", "desktop_reasoning_effort_mismatch"])
                self.assertTrue(self.state()["bound"])

    def test_direct_settings_warnings_are_visible_in_plain_output(self):
        self.options["settings_rpc_failure"] = {"thread/unsubscribe": -32601}
        result = self.invoke("new-task", "--project", "target", "--codex-project-id", "selected", "--direct", "--thinking", "high")
        self.assertEqual(result.rc, 0)
        self.assertIn("Warning: direct_settings_persistence_unsupported\n", result.output)
        self.assertIn("Warning: desktop_reasoning_effort_mismatch\n", result.output)

    def test_direct_settings_rpc_failure_keeps_recovery_without_binding_or_open(self):
        failures = (("eof", "app_server_eof"), ("bad_json", "app_server_protocol"), (-32603, "app_server_rejected"))
        for method in ("thread/unsubscribe", "thread/resume"):
            for failure, reason in failures:
                with self.subTest(method=method, failure=failure):
                    self.make_fixture()
                    self.options["settings_rpc_failure"] = {method: failure}
                    result = self.receipt(self.new("--thinking", "high"), 6, "recovery_required", reason)
                    self.assertIn("Do not rerun new-task --direct", result["recovery"]["instruction"])
                    self.assertEqual(self.methods()[-1], method)
                    self.assertEqual(result["warnings"], [])
                    self.assertFalse(self.slot.exists())
                    self.assertFalse(self.calls)
                    self.check_reaped()

    def test_direct_settings_resume_timeout_keeps_recovery_without_replay(self):
        self.options["settings_rpc_failure"] = {"thread/resume": "stall"}
        result = self.receipt(self.new("--thinking", "high", "--timeout", "2.75"), 6, "recovery_required", "timeout")
        self.assertIn("Do not rerun new-task --direct", result["recovery"]["instruction"])
        self.assertEqual(self.methods().count("thread/resume"), 1)
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)
        self.check_reaped()

    def test_direct_reproves_state_database_before_each_settings_rpc(self):
        prove_state = bridge._prove_app_server_state_db
        for previous in ("thread/start", "thread/unsubscribe"):
            with self.subTest(previous=previous):
                self.make_fixture()

                def replace_store_then_prove(*args):
                    if self.methods()[-1] == previous:
                        original = self.db.with_suffix(".previous")
                        self.db.rename(original)
                        self.db.write_bytes(original.read_bytes())
                    return prove_state(*args)

                with mock.patch.object(bridge, "_prove_app_server_state_db", side_effect=replace_store_then_prove):
                    self.receipt(self.new("--thinking", "high"), 6, "recovery_required", "state_store_changed")
                self.assertEqual(self.methods()[-1], previous)
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)
                self.check_reaped()

    def test_direct_verifies_created_thread_ownership_before_settings_rpc(self):
        self.options["project_id"] = "different-project"
        self.receipt(self.new("--thinking", "high"), 6, "recovery_required", "root_mismatch")
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start"])
        self.assertIsNone(self.get_field("reasoning_effort"))
        self.assertFalse(self.slot.exists())
        self.assertFalse(self.calls)

    def test_direct_resume_with_invalid_settings_types_keeps_recovery(self):
        for key, value in (("resume_model", ""), ("resume_effort", 3)):
            with self.subTest(key=key):
                self.make_fixture()
                self.options[key] = value
                self.receipt(self.new("--model", "fixture-model", "--thinking", "high"), 6, "recovery_required", "app_server_protocol")
                self.assertEqual(self.methods()[-1], "thread/resume")
                self.assertFalse(self.slot.exists())
                self.assertFalse(self.calls)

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
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start"])
        self.assertEqual(result["warnings"], [])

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

    def test_startup_transport_failure_and_native_initialize_rejection_are_distinct(self):
        launch = subprocess.Popen
        for failure in ("spawn", "startup_exit", "initialize_rpc_error"):
            with self.subTest(failure=failure):
                args = []
                before = len(self.events())
                self.options = {"id": str(uuid.uuid4()), "help": "--stdio", failure: True}

                def spawn(argv, **kwargs):
                    args.append(argv[1:])
                    if argv[1:] == DIRECT_SERVER_ARGS and failure == "spawn":
                        raise OSError("fixture could not start")
                    return launch(argv, **kwargs)

                with mock.patch.object(bridge.subprocess, "Popen", side_effect=spawn):
                    result = self.new()
                self.assertEqual(args.count(DIRECT_SERVER_ARGS), 1)
                self.assertIn(["app-server", "--help"], args)
                self.assertNotIn("thread/start", self.methods())
                self.assertFalse(self.slot.exists())
                startup_methods = [entry["request"]["method"] for entry in self.events()[before:] if "request" in entry]
                if failure == "initialize_rpc_error":
                    self.receipt(result, 1, "rejected", "app_server_rejected")
                    self.assertEqual(startup_methods, ["initialize"])
                else:
                    self.assertEqual(startup_methods, [])
                    receipt = self.receipt(result, 1, "rejected", "app_server_startup_failed")
                    self.assertEqual(receipt["detail"],
                                     "The direct app server could not start or initialize with the plugin suppression override.")
                    self.assertEqual(receipt["hint"],
                                     "Check the selected Codex CLI, configuration compatibility, and process cleanup before retrying.")
                self.assertLessEqual(len([entry for entry in self.events()[before:] if "pid" in entry]), 1)
                self.check_reaped()

    def test_created_paginated_plaintext_rollout_is_verified_and_bound(self):
        self.use_paginated_history()
        result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(result["thread_id"], self.options["id"])
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start"])
        self.assertTrue(self.state()["bound"])
        self.assertEqual(self.get_field("history_mode"), "paginated")
        self.assertEqual(len(self.calls), 1)

    def test_business_receipt_changes_only_after_a_possible_send(self):
        write = os.write
        for failure, code, status in (("epipe", 1, "rejected"), ("backpressure", 1, "rejected"),
                                      ("partial", 6, "recovery_required")):
            with self.subTest(failure=failure):
                writes = 0
                self.options = {"id": str(uuid.uuid4()), "close_stdout_before_business": failure == "backpressure"}

                def inject_write(fd, data):
                    nonlocal writes
                    if b'"method":"thread/start"' not in bytes(data):
                        return write(fd, data)
                    writes += 1
                    if failure == "partial" and writes == 1:
                        return write(fd, data[:1])
                    if failure == "backpressure":
                        (self.base / "business-write-attempted").touch()
                        deadline = time.monotonic() + 1
                        while not (self.base / "stdout-closed").exists() and time.monotonic() < deadline:
                            time.sleep(0.002)
                        self.assertTrue((self.base / "stdout-closed").exists())
                        raise BlockingIOError()
                    raise BrokenPipeError()

                with mock.patch.object(bridge.os, "write", side_effect=inject_write):
                    command = self.new()
                self.receipt(command, code, status, "app_server_startup_failed" if code == 1 else None)
                self.assertGreater(writes, 0)
                self.assertNotIn("thread/start", self.methods())
                self.assertFalse(self.slot.exists())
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

    def test_direct_warns_for_active_workspace_siblings_after_releasing_locks(self):
        start = self.archive_event
        timestamp = "2026-01-01T02:03:04Z"
        resume = {**start("turn_started", "open", turn_attribution={"turn_trigger": "remote_ios"}),
                  "timestamp": timestamp}
        zslot, _, zthread = self.add_workspace_sibling(
            "z-sibling", start("task_started", "one"), start("task_started", "two"), start("turn_aborted"),
        )
        project = "a team's task"
        aslot, arollout, athread = self.add_workspace_sibling(project, resume)
        self.change("ALTER TABLE threads ADD COLUMN history_mode TEXT")
        self.change("INSERT INTO threads (id, rollout_path, archived, history_mode) VALUES (?, ?, 0, 'paginated')",
                    (athread, str(arollout)))
        before = {slot: slot.read_bytes() for slot in (aslot, zslot)}

        def corrupt_state_after_binding():
            slot, _, _ = self.add_workspace_sibling("00-corrupt", resume)
            slot.write_text("not JSON")

        self.open_hook = corrupt_state_after_binding
        scan = bridge._active_workspace_siblings
        snapshot = bridge.open_ro_sqlite_snapshot
        opens = []

        def advisory(root, name, home, *args):
            self.assertIsNone(bridge._RELAY_LOCK_DEADLINE.get())
            with bridge._namespace_lock(root, nonblocking=True), bridge.state_lock(root, name, nonblocking=True):
                pass
            with mock.patch.object(bridge, "open_ro_sqlite_snapshot", wraps=snapshot) as opened:
                siblings = scan(root, name, home, *args)
            opens.extend(call.args[0] for call in opened.call_args_list)
            return siblings

        with mock.patch.object(bridge, "_active_workspace_siblings", side_effect=advisory):
            result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(result["warnings"], ["workspace_has_active_sibling_turn"])
        self.assertEqual(opens, [self.db])
        self.assertEqual(result["active_sibling_projects"], [
            {"project": project, "thread_id": athread, "active_turn_count": 1, "active_turn_id": "open",
             "active_turn_started_at": timestamp, "active_turn_trigger": "remote_ios",
             "attach_command": f"bridge.py watch --project {shlex.quote(project)} --attach-active --json"},
            {"project": "z-sibling", "thread_id": zthread, "active_turn_count": 2, "active_turn_id": None,
             "active_turn_started_at": None, "active_turn_trigger": None,
             "attach_command": "bridge.py watch --project z-sibling --attach-active --json"},
        ])
        self.assertEqual(self.state()["thread_id"], result["thread_id"])
        self.assertEqual({slot: slot.read_bytes() for slot in before}, before)

    def test_pending_activation_also_warns_and_keeps_its_exit_status(self):
        for json_output in (True, False):
            with self.subTest(json_output=json_output):
                self.make_fixture()
                self.open_rc = 1
                self.add_workspace_sibling(
                    "other", self.archive_event("task_started", turn_attribution={"turn_trigger": "queue"}),
                )
                if json_output:
                    result = self.receipt(self.new(), 3, "bound_pending_activation", "launch_failed")
                    self.assertEqual(result["warnings"], ["workspace_has_active_sibling_turn"])
                    sibling, = result["active_sibling_projects"]
                    self.assertEqual(sibling["active_turn_count"], 1)
                    self.assertIsNone(sibling["active_turn_id"])
                    self.assertEqual(sibling["active_turn_trigger"], "queue")
                    self.assertIn("open_chat", result["recovery"])
                else:
                    command = self.invoke("new-task", "--project", "target", "--cwd", str(self.workspace), "--direct")
                    self.assertEqual(command.rc, 3)
                    self.assertIn("Warning: workspace_has_active_sibling_turn", command.output)
                self.assertTrue(self.state()["bound"])

    def test_direct_workspace_advisory_is_sorted_and_capped(self):
        for index in reversed(range(20)):
            self.add_workspace_sibling(f"sibling-{index:02}", self.archive_event("task_started", "open"))
        result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(result["warnings"], ["workspace_has_active_sibling_turn"])
        self.assertEqual([sibling["project"] for sibling in result["active_sibling_projects"]],
                         [f"sibling-{index:02}" for index in range(16)])

    def test_direct_workspace_advisory_skips_unrelated_or_unverifiable_siblings(self):
        start = self.archive_event("task_started", "open")
        self.add_workspace_sibling("idle", start, self.archive_event("turn_complete", "open"))
        _, original, archived = self.add_workspace_sibling("archived", start)
        self.change("INSERT INTO threads (id, rollout_path, archived) VALUES (?, ?, 1)", (archived, str(original)))
        self.add_workspace_sibling("other-root", start, repo_path=str(self.base / "different"))
        self.add_workspace_sibling("other-home", start, codex_home=str(self.base / "other-home"))
        self.add_workspace_sibling("invalid-id", start, thread_id="not-a-uuid")
        _, compressed, _ = self.add_workspace_sibling("compressed", start)
        compressed.rename(compressed.with_suffix(".jsonl.zst"))
        _, missing, _ = self.add_workspace_sibling("missing-rollout", start)
        missing.unlink()
        _, symlink, _ = self.add_workspace_sibling("linked-rollout", start)
        actual = symlink.rename(symlink.with_suffix(".fixture"))
        symlink.symlink_to(actual)
        _, truncated, _ = self.add_workspace_sibling("corrupt-rollout", start)
        with truncated.open("a") as stream:
            stream.write("{truncated}")
        _, wrong_owner, _ = self.add_workspace_sibling("wrong-owner", start)
        wrong_owner.write_text(original.read_text())
        _, oversized, _ = self.add_workspace_sibling("oversized", start)
        with oversized.open("ab") as stream:
            stream.truncate(bridge._WORKSPACE_SIBLING_ROLLOUT_LIMIT + 1)
        self.change("ALTER TABLE threads ADD COLUMN history_mode TEXT")
        _, paginated, paginated_thread = self.add_workspace_sibling("paginated-only", start)
        # An old plaintext descriptor is available, but the catalog points at a newer paginated store.
        self.change("INSERT INTO threads (id, rollout_path, archived, history_mode) VALUES (?, ?, 0, 'paginated')",
                    (paginated_thread, str(paginated.with_name("rollout-paginated-current.jsonl"))))
        with self.connection() as db:
            # Older or imported catalogs can lack a point index on the UUID.
            db.executescript("""
                CREATE TABLE unindexed_threads AS SELECT * FROM threads;
                DROP TABLE threads;
                ALTER TABLE unindexed_threads RENAME TO threads;
            """)

        def malformed_after_bind():
            # Introduce bad state after the independent binding-uniqueness check.
            corrupt, _, _ = self.add_workspace_sibling("corrupt-state", start)
            corrupt.write_text('{"bound":true,')
            linked, _, _ = self.add_workspace_sibling("linked-state", start)
            actual = linked.rename(linked.with_suffix(".fixture"))
            linked.symlink_to(actual)
            missing_state, _, _ = self.add_workspace_sibling("missing-state", start)
            missing_state.unlink()
            self.add_workspace_sibling("same-thread", start, thread_id=self.options["id"].upper())

        self.open_hook = malformed_after_bind
        result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(result["warnings"], [])
        self.assertNotIn("active_sibling_projects", result)

    def test_direct_workspace_advisory_skips_incomplete_archive_lookup(self):
        _, rollout, thread = self.add_workspace_sibling("archived", self.archive_event("task_started", "open"))
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE unindexed_threads AS SELECT * FROM threads;
                DROP TABLE threads;
                ALTER TABLE unindexed_threads RENAME TO threads;
            """)
            db.executemany("INSERT INTO threads (id, archived) VALUES (?, 0)", ((f"fixture-{i}",) for i in range(3000)))
            db.execute("INSERT INTO threads (id, rollout_path, archived) VALUES (?, ?, 1)", (thread, str(rollout)))
        result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(result["warnings"], [])
        self.assertNotIn("active_sibling_projects", result)

    def test_direct_workspace_advisory_skips_case_folded_archives_and_ambiguous_uuids(self):
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                self.make_fixture()
                thread = "a" + str(uuid.uuid4())[1:]
                _, rollout, _ = self.add_workspace_sibling(
                    "sibling", self.archive_event("task_started", "open"), thread_id=thread,
                )
                self.change("INSERT INTO threads (id, rollout_path, archived) VALUES (?, ?, 1)",
                            (thread.upper(), str(rollout)))
                if duplicate:
                    self.change("INSERT INTO threads (id, rollout_path, archived) VALUES (?, ?, 0)",
                                (thread, str(rollout)))
                result = self.receipt(self.new(), 0, "bound")
                self.assertEqual(result["warnings"], [])
                self.assertNotIn("active_sibling_projects", result)

    def test_direct_workspace_advisory_skips_conflicting_and_rewritten_rollout_owners(self):
        start = self.archive_event("task_started", "open")
        _, mixed, _ = self.add_workspace_sibling("mixed", start)
        self.append_archive_events(mixed, {"type": "session_meta", "payload": {"id": str(uuid.uuid4())}},
                                   self.archive_event("task_started", "different-chat"))
        _, rewritten, thread = self.add_workspace_sibling("rewritten", start)
        actual_open = bridge._open_plaintext_rollout

        @contextlib.contextmanager
        def change_after_header_check(path, *args, **kwargs):
            with actual_open(path, *args, **kwargs) as opened:
                if path == rewritten:
                    rewritten.write_bytes(rewritten.read_bytes().replace(thread.encode(), str(uuid.uuid4()).encode()))
                yield opened

        with mock.patch.object(bridge, "_open_plaintext_rollout", change_after_header_check):
            result = self.receipt(self.new(), 0, "bound")
        self.assertEqual(result["warnings"], [], result.get("active_sibling_projects"))
        self.assertNotIn("active_sibling_projects", result)

    def test_direct_workspace_advisory_rechecks_binding_after_rollout_scan(self):
        slot, _, _ = self.add_workspace_sibling("sibling", self.archive_event("task_started", "open"))
        scan = bridge._check_rollout_turns

        def unbind_during_scan(*args, **kwargs):
            history = scan(*args, **kwargs)
            if kwargs.get("deadline") is not None:
                state = json.loads(slot.read_text())
                replacement = slot.with_suffix(".fixture")
                replacement.write_text(json.dumps({**state, "bound": False, "thread_id": None, "rollout_path": None}))
                os.replace(replacement, slot)
            return history

        with mock.patch.object(bridge, "_check_rollout_turns", side_effect=unbind_during_scan):
            result = self.receipt(self.new(), 0, "bound")
        self.assertIs(json.loads(slot.read_text())["bound"], False)
        self.assertEqual(result["warnings"], [])
        self.assertNotIn("active_sibling_projects", result)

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
                        ("--model", "bad model"), ("--thinking", "bad effort"), ("--title", "bad\ntitle"), ("--title", " Padded "),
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
        launch_process, signal_group = subprocess.Popen, os.killpg

        def launch(argv, **kwargs):
            child = launch_process(argv, **kwargs)
            if argv != [str(self.selected_cli), "app-server", "--help"]:
                return child
            # The fixture flushes help only after its helper signals readiness.
            # Leave those bytes in the pipe for the real probe to read.
            try:
                ready, _, _ = bridge.select.select([child.stdout], [], [], 5)
                self.assertTrue(ready, "Fixture help did not become ready")
                self.assertTrue(any(event.get("helper_group") == child.pid for event in self.events()))
                self.assertIsNone(child.poll(), "Fixture help exited before the probe could time out")
            except BaseException:
                try:
                    with contextlib.suppress(ProcessLookupError):
                        signal_group(child.pid, signal.SIGKILL)
                    child.wait(timeout=2)
                finally:
                    child.stdout.close()
                raise
            return child

        def deny_mutation(group, signum):
            if signum != 0:
                raise PermissionError(1, "fixture denies group signaling")
            return signal_group(group, signum)

        self.options["help_helper"] = "timeout"
        with (mock.patch.object(bridge.subprocess, "Popen", side_effect=launch),
              mock.patch.object(bridge.os, "killpg", side_effect=deny_mutation)):
            with self.clean_test_helpers():
                plain = self.invoke("new-task", "--project", "target", "--cwd", str(self.workspace), "--direct")
                self.assertEqual(plain.rc, 1)
                self.assertIn("does not advertise app-server --stdio", plain.output)
                self.assertIn("process group is still present", plain.output)
            with self.clean_test_helpers():
                receipt = self.receipt(self.new("--timeout", "1.60"), 3, "timeout", "timeout")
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
                    if argv == ["/bin/sleep", "20"] or argv[1:] == DIRECT_SERVER_ARGS:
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
        receipt = self.receipt(self.new("--timeout", "2.75"), 6, "recovery_required", "timeout")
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

    def test_namespace_metadata_does_not_block_plain_direct_archive(self):
        self.check_archive_with_metadata(compressed=False)

    def test_namespace_metadata_does_not_block_zstd_direct_archive(self):
        self.check_archive_with_metadata(compressed=True)

    def check_archive_with_metadata(self, *, compressed):
        self.use_paginated_history()
        self.seed_bound_chat()
        projects = self.runtime / "projects"
        metadata = projects / ".DS_Store"
        metadata.write_bytes(b"\0\0\0\1Bud1")
        if compressed:
            path = Path(self.get_field("rollout_path"))
            path.with_suffix(".jsonl.zst").write_bytes(_zstd_frame(path.read_bytes()))
            path.unlink()
            self.options["compressed_archive"] = True
        with mock.patch.object(bridge, "_zstd_command", return_value=_RAW_DECODER):
            status = self.invoke("status", "--project", "target", "--json").json
            self.assertTrue(status["direct_archive_eligible"], status["direct_archive_block_reason"])
            alias = projects / "unsafe"
            alias.symlink_to(self.slot.parent)
            with self.assertRaises(ValueError):
                list(bridge._namespace_states(self.runtime))
            alias.unlink()
            self.receipt(self.archive(), 0, "archived")
        self.assertEqual(metadata.read_bytes(), b"\0\0\0\1Bud1")

    def test_zstd_status_active_questions_and_idle_direct_archive_relocation(self):
        self.use_paginated_history()
        self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        source = original.with_suffix(".jsonl.zst")
        idle = original.read_bytes()
        original.unlink()
        started = self.archive_event("task_started", "live", client_turn_id="client",
                                     turn_attribution={"turn_trigger": "user"})
        started["timestamp"] = "2026-01-01T01:02:03Z"
        call = {"type": "response_item", "payload": {"type": "function_call", "name": "request_user_input_async",
                "call_id": "ask", "arguments": json.dumps({"questions": [{"title": "Choose?", "options": ["A", "B"]}]})}}
        completed = self.archive_event("item_completed", "live", item={"type": "AgentMessage", "id": "ask",
                                                                      "delivery": "async"})
        source.write_bytes(_zstd_frame(idle + b"".join((json.dumps(obj) + "\n").encode()
                                                       for obj in (started, call, completed))))

        def status():
            result = self.invoke("status", "--project", "target", "--json")
            self.assertEqual(result.rc, 0, result.error)
            observation = result.json["rollout_observation"]
            self.assertEqual((observation["backend"], observation["state"], observation["reason"]),
                             ("zstd_jsonl", "compressed_readonly", None))
            return result.json

        with mock.patch.object(bridge, "_zstd_command", return_value=_RAW_DECODER):
            active = status()
            self.assertEqual(active["active_turn_count"], 1)
            self.assertEqual(active["active_turn_id"], "live")
            self.assertEqual(active["active_client_turn_id"], "client")
            self.assertEqual(active["active_turn_trigger"], "user")
            self.assertTrue(active["active_turn_started_at"])
            self.assertEqual(active["pending_questions"][0]["call_id"], "ask")
            self.assertEqual(active["direct_archive_block_reason"], "turn_in_progress")
            self.receipt(self.archive(), 1, "rejected", "turn_in_progress")
            source.write_bytes(_zstd_frame(idle))
            self.writer = "active"
            self.receipt(self.archive(), 1, "rejected", "rollout_compressed_only")
            self.writer = "idle"
            ready = status()
            self.assertEqual(ready["active_turn_count"], 0)
            self.assertEqual(ready["pending_questions"], [])
            self.assertTrue(ready["direct_archive_eligible"])
            self.assertEqual(ready["direct_archive_path"], "app_server")
            self.options["compressed_archive"] = True
            self.receipt(self.archive(), 0, "archived")
            archived = Path(self.get_field("rollout_path"))
            self.assertEqual(archived.with_suffix(".jsonl.zst").read_bytes(), _zstd_frame(idle))
            self.assertFalse(archived.exists() or original.exists() or self.state()["bound"])

    def test_zstd_status_direct_archive_preflight_budget(self):
        self.use_paginated_history()
        self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        original.with_suffix(".jsonl.zst").write_bytes(_zstd_frame(original.read_bytes()))
        original.unlink()

        def delay(name, seconds):
            real = getattr(bridge, name)

            def delayed(*args, **kwargs):
                advance(seconds)
                return real(*args, **kwargs)

            return mock.patch.object(bridge, name, delayed)

        # Lock and slot time precede the budget. The catalog lookup and turn scan share it.
        budget = bridge._RECONCILE_SECONDS
        for lookup, scan, eligible in ((0.25, 0.5, True), (budget - 1.5, 1.25, True), (budget - 1.5, 1.75, False)):
            with (self.subTest(lookup=lookup, scan=scan), virtual_clock() as advance,
                  mock.patch.object(bridge, "_zstd_command", return_value=_RAW_DECODER),
                  delay("_binding_command_lock", 0.25), delay("_binding_slot", 0.375),
                  delay("_direct_archive_binding_row", lookup), delay("_compressed_turns", scan)):
                result = self.invoke("status", "--project", "target", "--json")
                self.assertEqual(result.rc, 0, result.error)
                status = result.json
                self.assertEqual(status["rollout_observation"]["state"], "compressed_readonly")
                self.assertEqual(status["active_turn_count"], 0)
                self.assertIs(status["direct_archive_eligible"], eligible, status["direct_archive_block_reason"])
                self.assertEqual(status["direct_archive_path"], "app_server" if eligible else None)
                self.assertEqual(status["direct_archive_block_reason"], None if eligible else "rollout_compressed_only")

    def test_zstd_direct_archive_rejects_bad_or_unsafe_sources(self):
        thread = self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        source = original.with_suffix(".jsonl.zst")
        idle = original.read_bytes()
        original.unlink()
        before = self.slot.read_bytes()
        with mock.patch.object(bridge, "_zstd_command", return_value=_RAW_DECODER):
            foreign = self.archive_event("task_started", "live", thread_id="other")
            for data in (_zstd_frame(idle + (json.dumps(foreign) + "\n").encode()),
                         _zstd_frame(idle)[:-1], _zstd_frame(idle.replace(thread.encode(), b"other")),
                         _zstd_frame(idle + b"partial")):
                source.write_bytes(data)
                self.receipt(self.archive(), 1, "rejected", "rollout_compressed_only")
            source.write_bytes(_zstd_frame(idle))
            with mock.patch.object(bridge, "_RECONCILE_ROLLOUT_BYTES", len(idle) - 1):
                self.receipt(self.archive(), 1, "rejected", "rollout_compressed_only")
            with mock.patch.object(bridge, "_zstd_command", return_value=[str(self.base / "missing-decoder")]):
                self.receipt(self.archive(), 1, "rejected", "rollout_compressed_only")
            outside = source.rename(self.base / "unsafe")
            source.symlink_to(outside)
            self.receipt(self.archive(), 1, "rejected")
        self.assertEqual(self.slot.read_bytes(), before)
        self.assertEqual(self.get_field("archived"), 0)
        self.assertEqual(self.events(), [])

    def test_archive_direct_confirms_nested_archived_rollout_and_unbinds(self):
        self.options["originator"] = "Codex Desktop"
        self.use_paginated_history()
        thread = self.create_for_archive()
        self.workspace.rmdir()
        result = self.receipt(self.archive(), 0, "archived")
        self.assertEqual(result["archive_mode"], "direct")
        self.assertEqual(result["archive_path"], "app_server")
        self.assertNotIn("request_id", result)
        self.assertEqual(result["thread_id"], thread)
        self.assertEqual(result["state_file"], str(self.slot))
        self.assertEqual(self.requests()[-1], {"id": 2, "method": "thread/archive", "params": {"threadId": thread}})
        self.assertTrue(Path(self.get_field("rollout_path")).is_file())
        self.assertEqual(self.get_field("archived"), 1)
        self.assertFalse(self.state()["bound"])
        self.assertIsNone(self.state()["thread_id"])
        self.check_reaped()

    def test_archive_refuses_missing_or_stale_paginated_rollouts_while_idle_or_active(self):
        self.use_paginated_history()
        thread = self.create_for_archive()
        path = Path(self.get_field("rollout_path"))
        prefix = path.read_bytes()
        before = self.slot.read_bytes()
        calls = self.events()
        for writer in ("idle", "active"):
            self.writer = writer
            twin = path.with_suffix(".jsonl.zst")
            twin.write_bytes(b"compressed fixture")
            stamp = twin.stat().st_mtime_ns
            os.utime(path, ns=(stamp, stamp))
            self.receipt(self.archive(), 1, "rejected", "rollout_mixed_history")
            path.unlink()
            self.receipt(self.archive(), 1, "rejected", "rollout_compressed_only")
            twin.unlink()
            self.receipt(self.archive(), 1, "rejected", "rollout_paginated_only")
            path.write_bytes(prefix)
        self.assertEqual(self.get_field("archived", thread), 0)
        self.assertEqual(self.slot.read_bytes(), before)
        self.assertEqual(self.events(), calls)

    def test_app_server_archive_retains_legacy_active_rollout_fallback(self):
        self.create_for_archive()
        original = Path(self.get_field("rollout_path"))
        self.options["archive_catalog"] = "unmoved"
        result = self.receipt(self.archive(), 0, "archived")
        self.assertEqual(result["archive_path"], "app_server")
        self.assertEqual(self.methods().count("thread/archive"), 1)
        self.assertTrue(original.is_file())
        self.assertFalse(self.state()["bound"])
        self.check_reaped()

    def test_archive_already_archived_uses_no_cli_and_unbound_refusal_has_no_victim(self):
        thread = self.create_for_archive()
        self.change("UPDATE threads SET archived=1 WHERE id=?", (thread,))
        self.change("ALTER TABLE threads DROP COLUMN archived_at")
        before = len(self.events())
        self.selected_cli.unlink()
        self.bundle_cli.unlink()
        archived = self.receipt(self.archive(), 0, "archived")
        self.assertEqual(archived["archive_path"], "already_archived")
        self.assertNotIn("request_id", archived)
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
        thread = self.seed_bound_chat()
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
        target = self.seed_bound_chat()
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
        target = self.seed_bound_chat()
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
        self.seed_bound_chat()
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
        thread = self.seed_bound_chat()
        with mock.patch.object(bridge, "_sync_directory_chain", side_effect=OSError("fixture sync failed")) as sync:
            result = self.receipt(self.archive(), 6, "recovery_required", "durability_unconfirmed")
        self.assertEqual(sync.call_count, 2)
        self.assertEqual(result["thread_id"], thread)
        self.assertTrue(result["desktop_archived"])
        self.assertFalse(result["bound"])
        self.assertFalse(result["binding_durable"])
        self.receipt(self.archive(), 1, "rejected", "unbound")
        self.assertEqual(self.methods().count("thread/archive"), 1)

    @staticmethod
    def archive_event(event, turn=None, **fields):
        return {"type": "event_msg", "payload": {"type": event, "turn_id": turn, **fields}}

    @staticmethod
    def append_archive_events(rollout, *events):
        with rollout.open("a", encoding="utf-8") as stream:
            for event in events:
                stream.write(json.dumps(event) + "\n")

    @contextlib.contextmanager
    def queue_process(self, *, wait=None, launch=None):
        start = subprocess.Popen
        child = mock.Mock(spec=start)
        child.wait.side_effect = wait
        child.wait.return_value = 0
        child.poll.return_value = 0
        calls = []

        def spawn(argv, **kwargs):
            if argv[1:2] != ["queue"]:
                return start(argv, **kwargs)
            calls.append(argv)
            self.assertEqual(kwargs["env"]["CODEX_HOME"], str(self.codex))
            if launch is not None:
                launch()
            return child

        with mock.patch.object(bridge.subprocess, "Popen", side_effect=spawn):
            yield child, calls

    def move_self_archived_rollout(self, original):
        archived = self.codex / "archived_sessions" / original.name
        archived.parent.mkdir(exist_ok=True)
        original.rename(archived)
        return archived

    def test_self_archive_queues_once_in_exact_never_run_target_and_accepts_interruption(self):
        self.use_paginated_history()
        thread = self.create_for_archive()
        original = Path(self.get_field("rollout_path"))
        self.writer = "active"
        self.options["self_archive_queue"] = True

        # The simulated Desktop releases its writer only after the native queue worker commits.
        def desktop_writer(home, victim):
            if self.get_field("archived", victim) == 1:
                self.writer = "idle"
            return self.writer

        before = len(self.events())
        with mock.patch.object(bridge, "_direct_writer_state", side_effect=desktop_writer):
            result = self.receipt(self.archive(), 0, "archived")
        self.assertEqual(result["archive_path"], "self_archive")
        self.assertFalse(result["bound"])
        self.assertTrue(result["desktop_archived"])
        self.assertEqual(result["thread_id"], thread)
        self.assertEqual(result["thread_url"], f"codex://threads/{thread}")
        self.assertEqual(result["state_file"], str(self.slot))
        self.assertRegex(result["request_id"], r"^[a-f0-9]{32}$")
        (queued,) = self.events()[before:]
        self.assertEqual(queued["executable"], str(self.selected_cli))
        self.assertEqual(queued["home"], str(self.codex))
        self.assertEqual(queued["queue"][:4], ["queue", "--thread", thread, "--message"])
        prompt = queued["queue"][4]
        lines = prompt.splitlines()
        self.assertEqual(lines[0], f"[CODEX-BRIDGE-ARCHIVE:{result['request_id']}] Archive this Codex Desktop chat.")
        for guard in ("single", "Do not inspect files", "edit code", "run shell commands", "preflight exec probes"):
            self.assertIn(guard, prompt)
        self.assertEqual(prompt.count("tools.mcp__codex_app__set_thread_archived("), 1)
        self.assertIn(json.dumps(thread), prompt)
        self.assertIn('threadId: request.thread, hostId: "local", source: "codex", archived: true', prompt)
        self.assertIn("text(JSON.stringify(await run()))", prompt)
        self.assertEqual(self.get_field("archived_at"), 1)
        self.assertFalse(original.exists())
        relocated = self.codex / "archived_sessions" / original.name
        records = [json.loads(line) for line in relocated.read_bytes().splitlines()]
        self.assertEqual(records[-1]["payload"]["type"], "turn_aborted")
        self.assertNotIn("task_complete", [record["payload"].get("type") for record in records])
        self.assertFalse(self.state()["bound"])
        self.check_reaped()

    def test_self_archive_normalizes_builtin_macos_rollout_aliases(self):
        for scratch_dir in ("/var/tmp", "/tmp"):
            with self.subTest(scratch_dir=scratch_dir):
                self.make_fixture(scratch_dir=scratch_dir)
                thread = self.seed_bound_chat()
                original = Path(self.get_field("rollout_path"))
                aliased = Path("/") / original.relative_to("/private")
                self.assertTrue(aliased.is_relative_to(scratch_dir))
                self.assertEqual(aliased.resolve(strict=True), original)
                self.slot.write_text(json.dumps({**self.state(), "rollout_path": str(aliased)}))
                self.change("UPDATE threads SET rollout_path=? WHERE id=?", (str(aliased), thread))
                self.writer = "active"

                def wait(*, timeout):
                    self.move_self_archived_rollout(original)
                    self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
                    self.writer = "idle"
                    return 0

                with self.queue_process(wait=wait) as (_, calls):
                    result = self.receipt(self.archive(), 0, "archived")
                self.assertEqual(len(calls), 1)
                self.assertEqual(result["archive_path"], "self_archive")
                self.assertFalse(self.state()["bound"])

    def test_self_archive_turn_history_admits_only_settled_records(self):
        self.seed_bound_chat()
        self.writer = "active"
        original = Path(self.get_field("rollout_path"))
        initial = self.slot.read_bytes()
        prefix = original.read_bytes()
        event = self.archive_event
        cases = (
            ("keyed", [event("task_started", "one"), event("task_complete", "one")], b"", None),
            ("open-alias", [event("turn_started", "one")], b"", "turn_in_progress"),
            ("closed-aliases", [event("turn_started", "one"), event("turn_complete", "one")], b"", None),
            ("error-closed", [event("task_started", "one"),
                              event("task_complete", "one", error={"message": "Fixture failure"})], b"", None),
            ("aliased-start", [event("turn_started", "one"), event("task_complete", "one")], b"", None),
            ("aliased-completion", [event("task_started", "one"), event("turn_complete", "one")], b"", None),
            ("malformed-alias", [event("turn_started", [])], b"", "rollout_unverified"),
            ("duplicate-open", [event("turn_started", "one"), event("task_started", "one")], b"", "rollout_unverified"),
            ("interleaved", [event("task_started", "one"), event("task_started", "two"),
                             event("task_complete", "one"), event("turn_aborted", "two")], b"", None),
            ("legacy", [event("task_started"), event("turn_aborted")], b"", None),
            ("sole-keyed-legacy-abort", [event("task_started", "sole"),
                                         {"type": "event_msg", "payload": {"type": "turn_aborted"}}], b"", None),
            ("keyed-anonymous-completion", [event("task_started", "sole"),
                                            event("task_complete")], b"", "rollout_unverified"),
            ("keyed-ambiguous-abort", [event("task_started", "one"), event("task_started", "two"),
                                      event("turn_aborted"), event("task_complete", "one")], b"", "rollout_unverified"),
            ("known-open", [event("task_started", "one"), event("task_started", "two"),
                            event("task_complete", "one")], b"", "turn_in_progress"),
            ("legacy-open", [event("task_started")], b"", "turn_in_progress"),
            ("wrong-key", [event("task_started", "one"), event("task_complete", "two")], b"", "rollout_unverified"),
            ("ambiguous", [event("task_started"), event("task_started", "one"),
                           event("turn_aborted"), event("task_complete", "one")], b"", "rollout_unverified"),
            ("malformed", [], b"{broken}\n", "rollout_unverified"),
            ("duplicate-json", [], b'{"type":"event_msg","type":"event_msg","payload":{}}\n', "rollout_unverified"),
            ("conflicting-owner", [{"type": "session_meta", "payload": {"id": "different-session"}},
                                   event("task_started", "one")], b"", "rollout_unverified"),
            ("untyped-event", [], b'{"type":"event_msg","payload":{}}\n', "rollout_unverified"),
            ("truncated", [], b'{"type":"event_msg","payload":{}}', "rollout_unverified"),
            ("utf8", [], b"\xff\n", "rollout_unverified"),
            ("oversize", [], b" " * bridge.APP_SERVER_LINE_LIMIT + b"\n", "rollout_unverified"),
        )
        with self.queue_process() as (child, calls):
            child.wait.return_value = 17
            for case, events, raw, reason in cases:
                with self.subTest(case=case):
                    original.write_bytes(prefix)
                    self.append_archive_events(original, *events)
                    with original.open("ab") as stream:
                        stream.write(raw)
                    previous = len(calls)
                    if reason is None:
                        self.receipt(self.archive(), 6, "recovery_required", "queue_failed")
                        self.assertEqual(len(calls), previous + 1)
                    else:
                        result = self.receipt(self.archive(), 1, "rejected", reason)
                        self.assertNotIn("request_id", result)
                        self.assertEqual(len(calls), previous)
                    self.assertEqual(self.slot.read_bytes(), initial)

    def test_direct_archive_reports_latest_open_turn_and_attach_command(self):
        self.seed_bound_chat()
        self.writer = "active"
        original = Path(self.get_field("rollout_path"))
        prefix = original.read_bytes()
        state = self.slot.read_bytes()
        start = self.archive_event
        timestamp = "2026-01-01T00:00:00.123Z"
        attach = "bridge.py watch --project target --attach-active --json"
        cases = (
            ("remote_ios", {"turn_attribution": {"turn_trigger": "remote_ios"}}, "remote_ios"),
            ("desktop", {"turn_attribution": {"turn_trigger": "desktop"}}, "desktop"),
            ("queue", {"turn_attribution": {"turn_trigger": "queue"}}, "queue"),
            ("absent", {}, None),
            ("malformed-attribution", {"turn_attribution": ["remote_ios"]}, None),
            ("lone-surrogate", {"turn_attribution": {"turn_trigger": "\ud800"}}, None),
        )
        before = len(self.events())
        for name, attribution, trigger in cases:
            with self.subTest(name=name):
                original.write_bytes(prefix)
                opening = {**start("turn_started", "resumed", **attribution), "timestamp": timestamp}
                self.append_archive_events(
                    original, start("task_started", "settled"), start("task_complete", "settled", error={"message": "Fixture"}),
                    start("task_started", "older", started_at=1800000000), opening,
                    start("task_started", "closed"), start("turn_complete", "closed"),
                )
                result = self.receipt(self.archive(), 1, "rejected", "turn_in_progress")
                self.assertEqual(result["active_turn_id"], "resumed")
                self.assertEqual(result["active_turn_count"], 2)
                self.assertEqual(result["active_turn_started_at"], timestamp)
                self.assertEqual(result["active_turn_trigger"], trigger)
                self.assertEqual(result["attach_command"], attach)
                self.assertIn(attach, result["detail"])
                self.assertNotIn("request_id", result)
                if trigger is not None:
                    self.assertIn(f"trigger={trigger!r}", result["detail"])
                if name == "remote_ios":
                    plain = self.invoke("archive", "--project", "target", "--direct")
                    self.assertEqual(plain.rc, 1)
                    for fact in ("count=2", "resumed", timestamp, "remote_ios", attach):
                        self.assertIn(fact, plain.output)

        original.write_bytes(prefix)
        self.append_archive_events(original, start("task_started", turn_attribution={"turn_trigger": "desktop"}))
        result = self.receipt(self.archive(), 1, "rejected", "turn_in_progress")
        self.assertEqual(result["active_turn_count"], 1)
        self.assertIsNone(result["active_turn_id"])
        self.assertIsNone(result["active_turn_started_at"])
        self.assertEqual(result["active_turn_trigger"], "desktop")
        self.assertEqual(result["attach_command"], attach)
        live = self.invoke("status", "--project", "target", "--json")
        self.assertEqual(live.rc, 0)
        self.assertIs(live.json["direct_archive_eligible"], False)
        self.assertEqual(live.json["direct_archive_block_reason"], "turn_in_progress")
        self.assertEqual(live.json["active_turn_trigger"], "desktop")
        self.assertEqual(self.slot.read_bytes(), state)
        self.assertEqual(len(self.events()), before)

    def test_direct_archive_attach_command_accepts_option_like_project_names(self):
        self.seed_bound_chat()
        self.writer = "active"
        project = "-option"
        state = {**self.state(), "project": project}
        directory = self.slot.parent.rename(self.slot.parent.with_name(project))
        self.slot = directory / self.slot.name
        self.slot.write_text(json.dumps(state))
        self.append_archive_events(Path(state["rollout_path"]), self.archive_event("task_started", "open"))
        result = self.receipt(self.invoke("archive", f"--project={project}", "--direct", "--json"),
                              1, "rejected", "turn_in_progress")
        with mock.patch.object(bridge, "cmd_watch", return_value=0) as watch:
            command = self.invoke(*shlex.split(result["attach_command"])[1:])
        self.assertEqual(command.rc, 0, command.error)
        args, = watch.call_args.args
        self.assertEqual(args.project, project)
        self.assertTrue(args.attach_active)

    def test_self_archive_rejects_symlink_and_missing_preflight_schema(self):
        self.seed_bound_chat()
        self.writer = "active"
        original = Path(self.get_field("rollout_path"))
        initial = self.slot.read_bytes()
        saved = original.with_suffix(".saved")
        original.rename(saved)
        original.symlink_to(saved)
        with self.queue_process() as (_, calls):
            self.receipt(self.archive(), 1, "rejected", "rollout_unverified")
            original.unlink()
            saved.rename(original)
            self.change("ALTER TABLE threads DROP COLUMN archived_at")
            self.receipt(self.archive(), 1, "rejected", "schema_unavailable")
            self.assertEqual(calls, [])
        self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_rejects_prebound_descendant_and_unverified_lineage(self):
        thread = self.seed_bound_chat()
        self.writer = "active"
        child = self.add_spawned_thread(thread, project="protected")
        self.change("UPDATE thread_spawn_edges SET parent_thread_id=? WHERE child_thread_id=?", (thread.upper(), child))
        initial = self.slot.read_bytes()
        with self.queue_process() as (_, calls):
            result = self.receipt(self.archive(), 1, "rejected", "archive_descendant_bound")
            self.assertEqual(result["descendant_project"], "protected")
            self.assertEqual(self.get_field("archived", child), 0)
            self.change("DROP TABLE thread_spawn_edges")
            self.receipt(self.archive(), 1, "rejected", "archive_scope_unverified")
            self.assertEqual(calls, [])
        self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_rechecks_queue_rollout_database_and_writer_before_launch(self):
        self.create_for_archive()
        self.writer = "active"
        original = Path(self.get_field("rollout_path"))
        initial = self.slot.read_bytes()
        check = bridge._assert_direct_archive_subtree

        def replace_rollout(*args, **kwargs):
            check(*args, **kwargs)
            replacement = original.with_suffix(".replacement")
            replacement.write_bytes(original.read_bytes())
            replacement.replace(original)

        with self.queue_process() as (_, calls):
            with mock.patch.object(bridge, "_direct_writer_state", side_effect=["active", "unknown"]):
                self.receipt(self.archive(), 1, "rejected", "target_busy")
            with mock.patch.object(bridge, "_assert_direct_archive_subtree", side_effect=replace_rollout):
                self.receipt(self.archive(), 1, "rejected", "rollout_unverified")

            def fill_queue(*args, **kwargs):
                _seed_queue_db(self.codex, [("late", self.options["id"], "{}", 1)])
                return self.selected_cli, "fixture"

            with mock.patch.object(bridge, "_discover_codex_binary", side_effect=fill_queue):
                self.receipt(self.archive(), 1, "rejected", "queue_busy")
            _seed_queue_db(self.codex, [])

            def replace_database(*args, **kwargs):
                check(*args, **kwargs)
                replacement = self.db.with_suffix(".replacement")
                replacement.write_bytes(self.db.read_bytes())
                replacement.replace(self.db)

            with mock.patch.object(bridge, "_assert_direct_archive_subtree", side_effect=replace_database):
                self.receipt(self.archive(), 1, "rejected", "state_store_changed")
            self.assertEqual(calls, [])
        self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_rechecks_writer_and_falls_back_to_app_server(self):
        self.seed_bound_chat()
        with (self.queue_process() as (_, calls),
              mock.patch.object(bridge, "_direct_writer_state", side_effect=["active", "idle", "idle", "idle"])):
            result = self.receipt(self.archive(), 0, "archived")
        self.assertEqual(calls, [])
        self.assertEqual(result["archive_path"], "app_server")
        self.assertNotIn("request_id", result)
        self.assertEqual(self.methods().count("thread/archive"), 1)

    def test_self_archive_launch_holds_both_locks_but_wait_allows_unrelated_bind(self):
        thread = self.seed_bound_chat()
        friend = self.add_spawned_thread(str(uuid.uuid4()))
        original = Path(self.get_field("rollout_path"))
        self.writer = "active"
        before = self.slot.read_bytes()

        def launch():
            with self.assertRaises(BlockingIOError), bridge._namespace_lock(self.runtime, nonblocking=True):
                self.fail("launch must hold the namespace")
            with self.assertRaises(BlockingIOError), bridge.state_lock(self.runtime, "target", nonblocking=True):
                self.fail("launch must hold the target project lock")

        def wait(*, timeout):
            self.move_self_archived_rollout(original)
            self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
            self.writer = "idle"
            with mock.patch.object(bridge, "resolve_thread_info", side_effect=AssertionError("must check lock first")):
                bind = self.invoke("bind", "--project", "target", "--thread", thread, "--repo", str(self.workspace))
            dispatch = self.invoke("dispatch", "--project", "target", "--task-text", "fixture", "--json")
            for result in (bind, dispatch):
                self.assertEqual(result.rc, 1, (result.output, result.error))
                self.assertIn("binding_busy", result.error)
            self.receipt(self.archive(), 1, "rejected", "binding_busy")
            unrelated = self.invoke("bind", "--project", "friend", "--thread", friend, "--repo", str(self.workspace))
            self.assertEqual(unrelated.rc, 0, unrelated.error)
            self.assertEqual(unrelated.json["state"]["thread_id"], friend)
            self.assertEqual(self.slot.read_bytes(), before)
            return 0

        with self.queue_process(wait=wait, launch=launch) as (_, calls):
            self.receipt(self.archive(), 0, "archived")
        self.assertEqual(len(calls), 1)

    def test_self_archive_waits_for_relocation_and_writer_after_sqlite_commit(self):
        thread = self.create_for_archive()
        original = Path(self.get_field("rollout_path"))
        self.writer = "active"
        initial = self.slot.read_bytes()
        confirm = bridge._confirm_self_archive
        pending = []

        def wait(*, timeout):
            self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
            return 0

        def observe(*args):
            self.assertEqual(self.slot.read_bytes(), initial)
            try:
                confirm(*args)
            except bridge.DesktopTaskError as exc:
                pending.append(exc.reason)
                if exc.reason == "rollout_unverified":
                    self.move_self_archived_rollout(original)
                elif exc.reason == "target_busy":
                    self.writer = "idle"
                raise

        with self.queue_process(wait=wait), mock.patch.object(bridge, "_confirm_self_archive", side_effect=observe) as confirmation:
            self.receipt(self.archive(), 0, "archived")
        self.assertEqual(pending, ["target_busy", "rollout_unverified"])
        self.assertEqual(confirmation.call_count, 4)

    def test_self_archive_requires_post_enqueue_timestamp_even_after_writer_and_move(self):
        thread = self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        self.writer = "active"
        initial = self.slot.read_bytes()

        def wait(*, timeout):
            self.move_self_archived_rollout(original)
            self.change("UPDATE threads SET archived=1 WHERE id=?", (thread,))
            self.writer = "idle"
            return 0

        with self.queue_process(wait=wait) as (_, calls):
            result = self.receipt(self.archive("--timeout", "0.5"), 6, "recovery_required", "timeout")
        self.assertEqual(len(calls), 1)
        self.assertTrue(result["bound"])
        self.assertEqual(self.get_field("archived"), 1)
        self.assertIsNone(self.get_field("archived_at"))
        self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_detects_only_matching_post_offset_completion(self):
        self.use_paginated_history()
        self.seed_bound_chat()
        self.writer = "active"
        original = Path(self.get_field("rollout_path"))
        initial = self.slot.read_bytes()
        event = self.archive_event
        prefix = original.read_bytes()
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."

        def message(text, turn):
            return {"type": "response_item", "payload": {"type": "message", "role": "user", "content": text,
                                                        "internal_chat_message_metadata_passthrough": {"turn_id": turn}}}

        for case in ("ours", "native", "ours-with-error", "marker-before-start", "foreign-marker", "foreign-turn", "pre-offset"):
            with self.subTest(case=case):
                original.write_bytes(prefix)
                if case == "pre-offset":
                    self.append_archive_events(original, event("task_started", "old"), message(marker, "old"),
                                               event("task_complete", "old"))

                def wait(*, timeout):
                    text = marker.replace(request_id, "b" * 32) if case == "foreign-marker" else marker
                    records = [event("task_started", "ours"), message(text, "ours"), event("task_complete", "ours")]
                    if case == "native":
                        records[1] = event("item_completed", "ours",
                                           item={"type": "UserMessage", "content": [{"type": "text", "text": marker}]})
                    if case == "ours-with-error":
                        records[-1] = event("turn_complete", "ours", error={"message": "Fixture failure"})
                    if case == "marker-before-start":
                        records[:2] = reversed(records[:2])
                    if case == "foreign-turn":
                        records[-1:] = [event("task_started", "other"), event("task_complete", "other")]
                    if case == "pre-offset":
                        records = [event("task_started", "new"), event("task_complete", "new")]
                    self.append_archive_events(original, *records)
                    return 0

                with (self.queue_process(wait=wait), virtual_clock(),
                      mock.patch.object(bridge.secrets, "token_hex", return_value=request_id)):
                    reason = "archive_unconfirmed" if case in ("ours", "native", "ours-with-error", "marker-before-start") else "timeout"
                    result = self.receipt(self.archive("--timeout", "0.6"), 6, "recovery_required", reason)
                self.assertEqual(result["request_id"], request_id)
                self.assertTrue(result["bound"])
                self.assertEqual(self.get_field("archived"), 0)
                self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_correlates_unkeyed_user_message_only_to_sole_eligible_queue_turn(self):
        thread = self.seed_bound_chat()
        self.writer = "active"
        original = Path(self.get_field("rollout_path"))
        initial = self.slot.read_bytes()
        prefix = original.read_bytes()
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
        event = self.archive_event
        queued = event("task_started", "sole", turn_attribution={"turn_trigger": "queue"})
        done = event("task_complete", "sole")
        trigger = {"type": "event_msg", "payload": {"type": "user_message", "message": marker + "\nRun it."}}
        foreign = {"type": "event_msg", "payload": {"type": "user_message", "message": marker.replace(request_id, "b" * 32)}}
        other = event("task_started", "other")
        legacy = event("task_started")
        tool_output = {"type": "response_item", "payload": {"type": "custom_tool_call_output", "output": marker}}
        explicit_other = event("user_message", "other", message=marker)
        cases = (
            ("sole-queue", [queued, trigger, done], "archive_unconfirmed"),
            ("aliased-start", [event("turn_started", "sole", turn_attribution={"turn_trigger": "queue"}),
                               trigger, done], "archive_unconfirmed"),
            ("aliased-completion", [queued, trigger, event("turn_complete", "sole")], "archive_unconfirmed"),
            ("desktop-user", [event("task_started", "sole"), trigger, done], "timeout"),
            ("overlap", [queued, other, trigger, done], "timeout"),
            ("legacy-overlap", [queued, legacy, trigger, done], "timeout"),
            ("late-overlap", [queued, trigger, other, done], "timeout"),
            ("foreign-marker", [queued, foreign, done], "timeout"),
            ("foreign-before", [queued, foreign, trigger, done], "timeout"),
            ("keyed-foreign-before-start", [event("user_message", "sole", message="Other request"),
                                           queued, trigger, done], "timeout"),
            ("foreign-after", [queued, trigger, foreign, done], "timeout"),
            ("tool-output", [queued, tool_output, done], "timeout"),
            ("different-explicit-owner-before", [queued, explicit_other, trigger, done], "timeout"),
            ("different-explicit-owner-after", [queued, trigger, explicit_other, done], "timeout"),
            ("before-start", [trigger, queued, done], "timeout"),
            ("completion-of-reused-turn", [queued, trigger, event("turn_aborted"), queued, done], "timeout"),
        )
        for case, records, reason in cases:
            with self.subTest(case=case):
                original.write_bytes(prefix)

                def wait(*, timeout):
                    self.append_archive_events(original, *records)
                    return 0

                with self.queue_process(wait=wait) as (_, calls), virtual_clock():
                    with mock.patch.object(bridge.secrets, "token_hex", return_value=request_id):
                        result = self.receipt(self.archive("--timeout", "0.55"), 6, "recovery_required", reason)
                    self.assertEqual(len(calls), 1)
                self.assertEqual(result["request_id"], request_id)
                self.assertTrue(result["bound"])
                self.assertEqual(self.get_field("archived", thread), 0)
                self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_distinguishes_typed_startup_from_competing_user_input(self):
        thread = self.seed_bound_chat()
        self.writer = "active"
        original = Path(self.get_field("rollout_path"))
        initial = self.slot.read_bytes()
        prefix = original.read_bytes()
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
        event = self.archive_event
        queued = event("task_started", "sole", turn_attribution={"turn_trigger": "queue"})
        trigger = {"type": "event_msg", "payload": {"type": "user_message", "message": marker}}
        done = event("task_complete", "sole")
        environment = ('<environment_context><environments><environment id="local" primary="true">'
                       f"<cwd>{escape(str(self.workspace))}</cwd><shell>zsh</shell>"
                       "</environment></environments></environment_context>")
        context_texts = ["Synthetic repository instructions", environment]
        context_kinds = ["agents_md.instructions", "environments.environment_context"]
        context_provenance = [{"type": "agents_md"}, {"type": "harness", "hook": False}]

        def response(texts, kinds, provenance, *, turn="sole"):
            metadata = {"turn_id": turn, "content_item_kinds": kinds}
            if provenance is not None:
                metadata["content_item_metadata"] = [{"provenance": item} for item in provenance]
            return {"type": "response_item", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text} for text in texts],
                "internal_chat_message_metadata_passthrough": metadata,
            }}

        startup = response(context_texts, context_kinds, context_provenance)
        keyed = response([marker], ["user.text"], [{"type": "user"}])
        cases = (
            ("native-startup", [startup, trigger], "archive_unconfirmed"),
            ("typed-keyed-marker", [startup, keyed], "archive_unconfirmed"),
            ("missing-provenance", [response(context_texts, context_kinds, None), trigger], "timeout"),
            ("unaligned-provenance", [response(context_texts, context_kinds, context_provenance[:1]), trigger], "timeout"),
            ("forged-provenance", [response(context_texts, context_kinds, [{"type": "user"}, {"type": "harness"}]),
                                   trigger], "timeout"),
            ("wrong-workspace", [response([context_texts[0], environment.replace(
                escape(str(self.workspace)), escape(str(self.base)))], context_kinds, context_provenance), trigger], "timeout"),
            ("unanchored-startup", [response(context_texts, context_kinds, context_provenance, turn=None),
                                    trigger], "timeout"),
            ("different-startup-turn", [response(context_texts, context_kinds, context_provenance, turn="other"),
                                        trigger], "timeout"),
            ("environment-only-missing-provenance", [response([environment], context_kinds[1:], None),
                                                    trigger], "timeout"),
            ("mixed-keyed-marker", [response([marker, environment], ["user.text", context_kinds[1]],
                                             [{"type": "user"}, context_provenance[1]])], "timeout"),
            ("forged-keyed-marker", [response([marker], ["user.text"], [{"type": "harness"}])], "timeout"),
            ("unknown-kind-marker", [response([marker], ["unknown.startup"], [{"type": "user"}])], "timeout"),
            ("startup-with-marker", [response([marker, environment], context_kinds, context_provenance),
                                     trigger], "timeout"),
        )
        for case, records, reason in cases:
            with self.subTest(case=case):
                original.write_bytes(prefix)

                def wait(*, timeout):
                    self.append_archive_events(original, queued, *records, done)
                    return 0

                with self.queue_process(wait=wait) as (_, calls), virtual_clock():
                    with mock.patch.object(bridge.secrets, "token_hex", return_value=request_id):
                        result = self.receipt(self.archive("--timeout", "0.65"), 6, "recovery_required", reason)
                    self.assertEqual(len(calls), 1)
                self.assertTrue(result["bound"])
                self.assertEqual(self.get_field("archived", thread), 0)
                self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_malformed_user_provenance_disqualifies_turn_before_and_after_start(self):
        cases = (
            ("before-start", 0, "sole", True),
            ("after-start", 1, "sole", True),
            ("unknown-owner", 1, "other", True),
            ("matching", 1, None, False),
            ("verified-startup", 1, None, True),
        )
        for case, position, malformed_owner, include_context in cases:
            with self.subTest(case=case):
                self.make_fixture()
                thread = self.seed_bound_chat()
                self.writer = "active"
                initial = self.slot.read_bytes()
                request_id = "a" * 32
                marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
                event = self.archive_event
                records = [
                    event("turn_started", "sole", turn_attribution={"turn_trigger": "queue"}),
                    {"type": "event_msg", "payload": {"type": "user_message", "message": marker}},
                    event("task_complete", "sole"),
                ]
                if include_context:
                    context = f"<environment_context><cwd>{escape(str(self.workspace))}</cwd></environment_context>"
                    metadata = {"turn_id": malformed_owner or "sole",
                                "content_item_kinds": ["environments.environment_context"],
                                "content_item_metadata": ([{}] if malformed_owner
                                                          else [{"provenance": {"type": "harness"}}])}
                    records.insert(position, {"type": "response_item", "payload": {
                        "type": "message", "role": "user", "content": [{"type": "input_text", "text": context}],
                        "internal_chat_message_metadata_passthrough": metadata,
                    }})

                execution = self.archive_with_delayed_readback(thread, records, request_id)
                if malformed_owner:
                    result = self.receipt(execution, 0, "archived")
                    self.assertFalse(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 1)
                else:
                    result = self.receipt(execution, 6, "recovery_required", "archive_unconfirmed")
                    self.assertTrue(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 0)
                    self.assertEqual(self.slot.read_bytes(), initial)

    def archive_with_delayed_readback(self, thread, records, request_id, *, tail_writes=(), archive_delay=0.65):
        original = Path(self.get_field("rollout_path"))
        elapsed = 0.0
        pending_archive = False
        writes = iter(tail_writes)
        next_write = next(writes, None)

        def append_due_bytes():
            nonlocal next_write
            while next_write is not None and next_write[0] <= elapsed:
                with original.open("ab") as stream:
                    stream.write(next_write[1])
                next_write = next(writes, None)

        def wait(*, timeout):
            nonlocal pending_archive
            self.append_archive_events(original, *records)
            append_due_bytes()
            pending_archive = True
            return 0

        def advance(now):
            nonlocal elapsed, pending_archive
            elapsed = now
            append_due_bytes()
            if pending_archive and elapsed >= archive_delay:
                pending_archive = False
                self.move_self_archived_rollout(original)
                self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
                self.writer = "idle"

        with (self.queue_process(wait=wait) as (_, calls),
              mock.patch.object(bridge.secrets, "token_hex", return_value=request_id),
              virtual_clock(advance)):
            result = self.archive("--timeout", "1")
            self.assertEqual(len(calls), 1)
        return result

    def test_self_archive_tail_requires_terminals_to_match_open_turns(self):
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
        event = self.archive_event
        queued = event("turn_started", "sole", turn_attribution={"turn_trigger": "queue"})
        trigger = {"type": "event_msg", "payload": {"type": "user_message", "message": marker}}
        keyed_trigger = event("user_message", "sole", message=marker)
        done = event("task_complete", "sole")
        other = event("task_started", "other")
        malformed = {"type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "Unknown input"}],
            "internal_chat_message_metadata_passthrough": {"turn_id": "sole", "content_item_metadata": [{}]},
        }}
        cases = (
            ("unkeyed-orphan", [malformed, event("task_complete"), queued, trigger, done], False),
            ("keyed-orphan", [malformed, event("task_complete", "sole"), queued, trigger, done], False),
            ("aliased-orphan", [malformed, event("turn_complete"), queued, trigger, done], False),
            ("orphan-other-id", [event("task_complete", "other"), queued, trigger, done], False),
            ("mismatched-keyed", [queued, event("task_complete", "other"), trigger, done], False),
            ("ambiguous-abort", [queued, other, event("turn_aborted"), keyed_trigger, done], False),
            ("unkeyed-complete-for-keyed", [queued, event("task_complete"), keyed_trigger, done], False),
            ("matching-keyed", [queued, keyed_trigger, event("turn_complete", "sole")], True),
            ("matched-terminal-retires-evidence", [malformed, queued, event("turn_aborted", "sole"),
                                                  queued, trigger, done], True),
            ("legacy-complete", [event("task_started"), event("task_complete"), queued, trigger, done], True),
            ("compatible-abort", [other, event("turn_aborted"), queued, trigger, done], True),
        )
        for case, records, expects_early_failure in cases:
            with self.subTest(case=case):
                self.make_fixture()
                thread = self.seed_bound_chat()
                self.writer = "active"
                initial = self.slot.read_bytes()
                execution = self.archive_with_delayed_readback(thread, records, request_id)
                if expects_early_failure:
                    result = self.receipt(execution, 6, "recovery_required", "archive_unconfirmed")
                    self.assertTrue(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 0)
                    self.assertEqual(self.slot.read_bytes(), initial)
                else:
                    result = self.receipt(execution, 0, "archived")
                    self.assertFalse(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 1)

    def test_self_archive_keyed_markers_respect_competing_input_in_all_orders(self):
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
        event = self.archive_event

        def user_response(text, kind, item_metadata):
            return {"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}],
                "internal_chat_message_metadata_passthrough": {
                    "turn_id": "sole", "content_item_kinds": [kind], "content_item_metadata": [item_metadata],
                },
            }}

        user_provenance = {"provenance": {"type": "user"}}
        keyed_trigger = user_response(marker, "user.text", user_provenance)
        done = event("task_complete", "sole")
        cases = (
            ("malformed-before-start", "malformed", 0, False),
            ("malformed-before-marker", "malformed", 1, False),
            ("malformed-after-marker", "malformed", 2, False),
            ("competing-before-start", "competing", 0, False),
            ("competing-before-marker", "competing", 1, False),
            ("competing-after-marker", "competing", 2, False),
            ("startup-before-start", "startup", 0, False),
            ("verified-startup-before-marker", "startup", 1, True),
            ("verified-startup-after-marker", "startup", 2, True),
            ("clean-keyed-without-queue-attribution", None, 0, True),
        )
        for case, input_kind, position, expects_early_failure in cases:
            with self.subTest(case=case):
                self.make_fixture()
                thread = self.seed_bound_chat()
                self.writer = "active"
                initial = self.slot.read_bytes()
                start = event("task_started", "sole")
                records = [start, keyed_trigger, done]
                if input_kind is not None:
                    start["payload"]["turn_attribution"] = {"turn_trigger": "queue"}
                    environment = f"<environment_context><cwd>{escape(str(self.workspace))}</cwd></environment_context>"
                    inputs = {
                        "malformed": user_response("Unknown input", "user.text", {}),
                        "competing": user_response("Other request", "user.text", user_provenance),
                        "startup": user_response(environment, "environments.environment_context",
                                                 {"provenance": {"type": "harness"}}),
                    }
                    records.insert(position, inputs[input_kind])

                execution = self.archive_with_delayed_readback(thread, records, request_id)
                if expects_early_failure:
                    result = self.receipt(execution, 6, "recovery_required", "archive_unconfirmed")
                    self.assertTrue(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 0)
                    self.assertEqual(self.slot.read_bytes(), initial)
                else:
                    result = self.receipt(execution, 0, "archived")
                    self.assertFalse(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 1)

    def test_self_archive_early_completion_requires_one_compatible_request_owner(self):
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
        event = self.archive_event
        queued = event("task_started", "first", turn_attribution={"turn_trigger": "queue"})
        other_queued = event("task_started", "second", turn_attribution={"turn_trigger": "queue"})
        composer = event("task_started", "first", turn_attribution={"turn_trigger": "composer"})
        unkeyed = event("user_message", message=marker)
        keyed = event("user_message", "first", message=marker)
        other_keyed = event("user_message", "second", message=marker)
        done = event("task_complete", "first")
        other_done = event("task_complete", "second")
        cases = (
            ("missing-attribution", [event("task_started", "first"), keyed, done], True),
            ("missing-attribution-marker-first", [keyed, event("task_started", "first"), done], True),
            ("composer", [composer, keyed, done], False),
            ("composer-marker-first", [keyed, composer, done], False),
            ("null-attribution", [event("task_started", "first", turn_attribution=None), keyed, done], False),
            ("missing-trigger", [event("task_started", "first", turn_attribution={}), keyed, done], False),
            ("unknown-trigger", [event("task_started", "first", turn_attribution={"turn_trigger": "unknown"}),
                                 keyed, done], False),
            ("malformed-trigger", [event("task_started", "first", turn_attribution={"turn_trigger": ["queue"]}),
                                   keyed, done], False),
            ("contradictory-starts", [queued, keyed, composer, done], False),
            ("two-keyed-owners", [queued, keyed, other_queued, other_keyed, done, other_done], False),
            ("two-keyed-owners-reversed", [other_keyed, queued, keyed, other_queued, other_done, done], False),
            ("inferred-then-keyed-owner", [queued, unkeyed, other_queued, other_keyed, other_done, done], False),
            ("keyed-then-inferred-owner", [queued, other_keyed, unkeyed, other_queued, other_done, done], False),
            ("ambiguous-unkeyed-then-keyed", [queued, other_queued, unkeyed, keyed, done], False),
            ("duplicate-markers-same-owner", [queued, unkeyed, keyed, done], True),
            ("keyed-owner-with-resolved-overlap", [queued, other_queued, keyed, done, other_done], True),
            ("keyed-corroboration-after-overlap", [queued, unkeyed, other_queued, keyed, done, other_done], True),
            ("matched-abort-keeps-historic-owner", [queued, keyed, event("turn_aborted", "first"),
                                                   other_queued, other_keyed, other_done], False),
        )
        for case, records, expects_early_failure in cases:
            with self.subTest(case=case):
                self.make_fixture()
                thread = self.seed_bound_chat()
                self.writer = "active"
                initial = self.slot.read_bytes()
                execution = self.archive_with_delayed_readback(thread, records, request_id)
                if expects_early_failure:
                    result = self.receipt(execution, 6, "recovery_required", "archive_unconfirmed")
                    self.assertTrue(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 0)
                    self.assertEqual(self.slot.read_bytes(), initial)
                else:
                    result = self.receipt(execution, 0, "archived")
                    self.assertFalse(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 1)

    def test_self_archive_revalidates_the_complete_tail_before_early_failure(self):
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
        event = self.archive_event
        first = event("task_started", "first", turn_attribution={"turn_trigger": "queue"})
        second = event("task_started", "second", turn_attribution={"turn_trigger": "queue"})
        keyed = event("user_message", "first", message=marker)
        other_keyed = event("user_message", "second", message=marker)
        competing = event("user_message", message="Other user input")
        done = event("task_complete", "first")
        other_done = event("task_complete", "second")

        def wire(*records):
            return b"".join(json.dumps(record).encode("utf-8") + b"\n" for record in records)

        clean = [first, keyed, done]
        harmless = wire(event("token_count"))
        cases = (
            ("second-owner-in-snapshot", [first, second, keyed, done, other_keyed, other_done], (), None),
            ("pending-keyed-owner-competes", [keyed, competing, first, done], (), None),
            ("second-owner-during-settle", clean, ((0.1, wire(second, other_keyed, other_done)),), None),
            ("competing-keyed-input-during-settle", clean,
             ((0.1, wire(event("user_message", "first", message="Other user input"))),), None),
            ("open-competitor-after-terminal", [first, second, keyed, done], (), None),
            ("open-competitor-during-settle", clean, ((0.1, wire(second)),), None),
            ("invalid-suffix", clean, ((0.0, b"{bad json}\n"),), None),
            ("untyped-event-suffix", clean, ((0.0, wire({"type": "event_msg", "payload": {}})),), None),
            ("partial-through-storage-confirmation", clean, ((0.1, harmless[:-1]),), None),
            ("partial-resolves-during-settle", clean, ((0.1, harmless[:-1]), (0.4, harmless[-1:])), harmless),
            ("resolved-competitor", [first, second, keyed, done, other_done], (), wire(other_done)),
            ("clean", clean, (), wire(done)),
        )
        for case, records, writes, expected_suffix in cases:
            with self.subTest(case=case):
                self.make_fixture()
                thread = self.seed_bound_chat()
                self.writer = "active"
                original = Path(self.get_field("rollout_path"))
                initial = self.slot.read_bytes()
                execution = self.archive_with_delayed_readback(
                    thread, records, request_id, tail_writes=writes, archive_delay=0.9,
                )
                if expected_suffix is None:
                    result = self.receipt(execution, 0, "archived")
                    self.assertFalse(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 1)
                else:
                    result = self.receipt(execution, 6, "recovery_required", "archive_unconfirmed")
                    self.assertTrue(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 0)
                    self.assertEqual(self.slot.read_bytes(), initial)
                    self.assertTrue(original.read_bytes().endswith(expected_suffix))

    def test_self_archive_normalizes_user_records_and_keeps_the_historic_owner(self):
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
        event = self.archive_event
        first = event("task_started", "first", turn_attribution={"turn_trigger": "queue"})
        second = event("task_started", "second", turn_attribution={"turn_trigger": "queue"})
        keyed = event("user_message", "first", message=marker)
        other_keyed = event("user_message", "second", message=marker)
        competing = event("user_message", "first", message="Other request")
        done = event("task_complete", "first")
        other_done = event("task_complete", "second")
        aborted = event("turn_aborted", "first")

        def user_response(item_metadata):
            return {"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": [{"type": "input_text", "text": marker}],
                "internal_chat_message_metadata_passthrough": {
                    "content_item_kinds": ["user.text"], "content_item_metadata": [item_metadata],
                },
            }}

        def wire(*records):
            return b"".join(json.dumps(record).encode("utf-8") + b"\n" for record in records)

        response = user_response({"provenance": {"type": "user"}})
        unkeyed = event("user_message", message=marker)
        malformed = user_response({})
        clean = [first, keyed, done]
        disqualified = [first, keyed, competing, done]
        cases = (
            ("response-claims-sole-queue-turn", [first, response, done], (), True),
            ("response-and-keyed-agree", [first, response, keyed, done], (), True),
            ("keyed-and-response-agree", [first, keyed, response, done], (), True),
            ("event-and-response-not-separate-owners", [first, unkeyed, response, done], (), True),
            ("later-response-owner", [*clean, second, response, other_done], (), False),
            ("later-event-owner", [*clean, second, unkeyed, other_done], (), False),
            ("response-owner-during-settle", clean, ((0.1, wire(second, response, other_done)),), False),
            ("disqualified-first-owner", [*disqualified, second, other_keyed, other_done], (), False),
            ("disqualified-then-second-owner-in-append",
             disqualified, ((0.1, wire(second, other_keyed, other_done)),), False),
            ("reuse-after-claimed-abort", [first, keyed, competing, aborted, first, keyed, done], (), False),
            ("malformed-response-with-marker", [first, keyed, malformed, done], (), False),
        )
        for case, records, writes, expects_early_failure in cases:
            with self.subTest(case=case):
                self.make_fixture()
                thread = self.seed_bound_chat()
                self.writer = "active"
                initial = self.slot.read_bytes()
                execution = self.archive_with_delayed_readback(thread, records, request_id, tail_writes=writes)
                if expects_early_failure:
                    result = self.receipt(execution, 6, "recovery_required", "archive_unconfirmed")
                    self.assertTrue(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 0)
                    self.assertEqual(self.slot.read_bytes(), initial)
                else:
                    result = self.receipt(execution, 0, "archived")
                    self.assertFalse(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 1)

    def test_self_archive_user_record_forms_share_turn_identity_rules(self):
        request_id = "a" * 32
        marker = f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."
        event = self.archive_event
        first = event("task_started", "first", turn_attribution={"turn_trigger": "queue"})
        first_marker = event("user_message", "first", message=marker)
        first_done = event("task_complete", "first")

        def marker_record(form, identity, turn):
            fields = {} if identity == "absent" else {"turn_id": turn if identity == "explicit" else 17}
            if form == "event":
                return {"type": "event_msg", "payload": {"type": "user_message", "message": marker, **fields}}
            payload = {"type": "message", "role": "user", "content": marker,
                       "internal_chat_message_metadata_passthrough": fields}
            if form == "array":
                payload["content"] = [{"type": "input_text", "text": marker}]
                fields.update(content_item_kinds=["user.text"], content_item_metadata=[{"provenance": {"type": "user"}}])
            return {"type": "response_item", "payload": payload}

        forms = ("event", "string", "array")
        cases = [(form, identity, context) for form in forms
                 for identity in ("explicit", "absent", "invalid") for context in ("single", "second-owner")]
        cases.extend((form, identity, "same-owner") for form in forms for identity in ("absent", "invalid"))
        cases.extend((form, "explicit", "malformed-attribution") for form in forms)
        for form, identity, context in cases:
            with self.subTest(form=form, identity=identity, context=context):
                self.make_fixture()
                thread = self.seed_bound_chat()
                self.writer = "active"
                initial = self.slot.read_bytes()
                turn = "second" if context == "second-owner" else "first"
                attribution = {"turn_trigger": ["queue"] if context == "malformed-attribution" else "queue"}
                records = [first, first_marker, first_done] if context == "second-owner" else []
                records.append(event("task_started", turn, turn_attribution=attribution))
                if context == "same-owner":
                    records.append(first_marker)
                records.extend((marker_record(form, identity, turn), event("task_complete", turn)))

                execution = self.archive_with_delayed_readback(thread, records, request_id)
                if identity != "invalid" and context in ("single", "same-owner"):
                    result = self.receipt(execution, 6, "recovery_required", "archive_unconfirmed")
                    self.assertTrue(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 0)
                    self.assertEqual(self.slot.read_bytes(), initial)
                else:
                    result = self.receipt(execution, 0, "archived")
                    self.assertFalse(result["bound"])
                    self.assertEqual(self.get_field("archived", thread), 1)

    def test_self_archive_rechecks_rollout_after_prompt_assembly(self):
        self.seed_bound_chat()
        self.writer = "active"
        original = Path(self.get_field("rollout_path"))
        initial = self.slot.read_bytes()
        program = bridge._desktop_relay_program

        def assemble(claim):
            script = program(claim)
            self.append_archive_events(original, self.archive_event("task_started", "late"))
            return script

        with self.queue_process() as (child, calls):
            child.wait.return_value = 17
            with mock.patch.object(bridge, "_desktop_relay_program", side_effect=assemble) as build:
                result = self.receipt(self.archive(), 1, "rejected", "rollout_unverified")
            build.assert_called_once()
            self.assertEqual(calls, [])
        self.assertTrue(result["bound"])
        self.assertNotIn("request_id", result)
        self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_preserves_binding_on_queue_wait_and_launch_uncertainty(self):
        self.seed_bound_chat()
        self.writer = "active"
        initial = self.slot.read_bytes()
        for failing_stage, exception, reason in (
            ("wait", subprocess.TimeoutExpired("queue", 1), "timeout"),
            ("wait", KeyboardInterrupt(), "interrupted"),
            ("launch", KeyboardInterrupt(), "interrupted"),
            ("launch", OSError("fixture launch failure"), "unsafe_or_unavailable"),
        ):
            with self.subTest(stage=failing_stage, reason=reason):
                def interrupted(**kwargs):
                    raise exception

                effects = {failing_stage: interrupted}
                with self.queue_process(**effects) as (_, calls):
                    result = self.receipt(self.archive(), 6, "recovery_required", reason)
                self.assertEqual(len(calls), 1)
                self.assertTrue(result["bound"])
                self.assertEqual(result["archive_path"], "self_archive")
                self.assertIn(result["request_id"], calls[0][-1])
                guidance = result["recovery"]["instruction"]
                self.assertIn("Do not resend", guidance)
                self.assertIn("send other work to the target", guidance)
                self.assertIn("spawned descendant", guidance)
                self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_delayed_execution_after_timeout_can_only_clean_up_existing_archive(self):
        thread = self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        self.writer = "active"
        initial = self.slot.read_bytes()
        with self.queue_process() as (_, calls):
            uncertain = self.receipt(self.archive("--timeout", "0.5"), 6, "recovery_required", "timeout")
            self.assertTrue(uncertain["bound"])
            self.assertEqual(self.slot.read_bytes(), initial)
            self.move_self_archived_rollout(original)
            self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
            self.writer = "idle"
            recovered = self.receipt(self.archive(), 0, "archived")
            self.assertEqual(recovered["archive_path"], "already_archived")
            self.assertEqual(len(calls), 1)
        self.assertFalse(self.state()["bound"])

    def test_self_archive_reproves_rollout_after_wait_and_preserves_binding_on_change(self):
        thread = self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        self.writer = "active"
        initial = self.slot.read_bytes()
        wait_for_storage = bridge._wait_self_archive

        def wait(*, timeout):
            self.move_self_archived_rollout(original)
            self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
            self.writer = "idle"
            return 0

        def replace_after_wait(*args):
            wait_for_storage(*args)
            archived = self.codex / "archived_sessions" / original.name
            archived.write_text(json.dumps({"type": "session_meta", "payload": {"id": str(uuid.uuid4())}}) + "\n")

        with self.queue_process(wait=wait) as (_, calls):
            with mock.patch.object(bridge, "_wait_self_archive", side_effect=replace_after_wait):
                self.receipt(self.archive(), 6, "recovery_required", "rollout_unverified")
            self.assertEqual(len(calls), 1)
        self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_refuses_move_back_to_sessions_during_final_rollout_selection(self):
        thread = self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        relocated = self.codex / "archived_sessions" / original.name
        self.writer = "active"
        initial = self.slot.read_bytes()
        verify_archived_rollout = bridge._direct_archived_rollout
        reads = 0

        def wait(*, timeout):
            self.move_self_archived_rollout(original)
            self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
            self.writer = "idle"
            return 0

        def roll_back(*args, **kwargs):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.assertEqual(self.get_field("rollout_path"), str(original))
                self.assertFalse(original.exists())
                relocated.rename(original)
            verify_archived_rollout(*args, **kwargs)

        with self.queue_process(wait=wait) as (_, calls):
            with mock.patch.object(bridge, "_direct_archived_rollout", side_effect=roll_back):
                result = self.receipt(self.archive(), 6, "recovery_required", "rollout_unverified")
            self.assertEqual(len(calls), 1)
        self.assertEqual(reads, 2)
        self.assertTrue(result["bound"])
        self.assertTrue(original.is_file())
        self.assertFalse(relocated.exists())
        self.assertEqual(self.slot.read_bytes(), initial)

    def test_self_archive_bounds_final_namespace_contention_and_keeps_binding(self):
        thread = self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        self.writer = "active"
        initial = self.slot.read_bytes()
        with contextlib.ExitStack() as competitor:
            def wait(*, timeout):
                competitor.enter_context(bridge._namespace_lock(self.runtime, nonblocking=True))
                self.move_self_archived_rollout(original)
                self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
                self.writer = "idle"
                return 0

            with self.queue_process(wait=wait) as (_, calls):
                result = self.receipt(self.archive("--timeout", "0.5"), 6, "recovery_required", "timeout")
            self.assertEqual(len(calls), 1)
            self.assertTrue(result["bound"])
            self.assertEqual(self.slot.read_bytes(), initial)

    def test_archive_refuses_open_turn_unknown_writer_queue_and_inflight(self):
        thread = self.seed_bound_chat()
        before = len(self.events())
        initial = self.slot.read_bytes()
        self.append_archive_events(Path(self.get_field("rollout_path")), self.archive_event("task_started", "open"))
        self.writer = "active"
        self.receipt(self.archive(), 1, "rejected", "turn_in_progress")
        for writer in ("unknown", "probe_failed"):
            self.writer = writer
            receipt = self.receipt(self.archive(), 1, "rejected", "target_busy")
            self.assertIn("Switch away", receipt["detail"])
            self.assertNotIn("--via", receipt["detail"])
        self.writer = "active"
        queue = self.codex / "queue_1.sqlite"
        queue.unlink()
        self.receipt(self.archive(), 1, "rejected", "queue_unavailable")
        _seed_queue_db(self.codex, [("queued-fixture", thread, "{}", 1)])
        self.receipt(self.archive(), 1, "rejected", "queue_busy")
        self.assertEqual(self.slot.read_bytes(), initial)
        _seed_queue_db(self.codex, [])
        self.slot.write_text(json.dumps({**self.state(), "in_flight_rounds": {"round-001": {"round_id": "round-001"}}}))
        self.receipt(self.archive(), 1, "rejected", "in_flight")
        self.assertTrue(self.state()["bound"])
        self.assertEqual(len(self.events()), before)

    def test_direct_modes_refuse_pending_relay_and_unsettled_round_history(self):
        thread = self.seed_bound_chat()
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
        with mock.patch.object(bridge, "_direct_writer_state", side_effect=["idle", "active"]):
            self.receipt(self.archive(), 1, "rejected", "target_busy")
        self.assertEqual(self.methods(), ["initialize", "initialized", "thread/start", "initialize", "initialized"])
        self.assertTrue(self.state()["bound"])
        self.check_reaped()

    def test_archive_refuses_replaced_rollout_and_ambiguous_archived_evidence(self):
        thread = self.seed_bound_chat()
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

    def test_runtime_discovery_model_and_self_archive_readiness(self):
        config = self.codex / "config.toml"
        self.assertIsNone(self.invoke("doctor", "--json").json["default_model"])
        config.write_text('model = "fixture-default"\n[profiles.demo]\nmodel = "fixture-profile"\n')
        result = self.invoke("doctor", "--json")
        self.assertEqual(result.rc, 0)
        self.assertEqual(result.json["plugin_version"], bridge.BRIDGE_VERSION)
        self.assertEqual(result.json["default_model"], "fixture-default")
        self.assertTrue(result.json["ready_for"]["direct_self_archive"])
        self.change("DROP TABLE thread_spawn_edges")
        self.assertFalse(self.invoke("doctor", "--json").json["ready_for"]["direct_self_archive"])

    def test_runtime_discovery_model_python_310_fallback_and_unsafe_config(self):
        config = self.codex / "config.toml"
        cases = (
            ('# model = "ignored"\n[profiles.demo]\nmodel = "nested"', None),
            ('notes = """\nmodel = "ignored"\n"""\n"model" = "fixture\\u002dmodel" # comment', "fixture-model"),
            ("features = [\n  'a', # comment\n  'b',\n]\nmodel = 'fixture-default'", "fixture-default"),
            ('model = "one"\nmodel = "two"', None),
            ('model = "valid"\n[broken', None),
            ('model = "valid"\n[broken\n]', None),
            ('model = "valid"\n[broken\r]', None),
            ('model = "valid"\r\n[spaced]\r\nkey = 1', "valid"),
            ('model = "valid"\n[ [broken] ]', None),
            ('model = "valid"\n[ spaced ]\nkey = 1', "valid"),
            ('model = "valid"\nother = [1,,2]', None),
            ('model = "valid"\n[model]\nfield = 1', None),
            ('model = "valid"\nother = 01', None),
            ('model = "valid"\nother = 1 . 25', None),
            ('model = "valid"\nother = { a=1,\nb=2 }', None),
            ('model = "valid"\nother.key=1\n[other]', None),
            ('model = """left' + 2 * chr(92) + '\nright"""', "left" + chr(92) + "\nright"),
            ('model = "valid"\nother = { invalid = true, }', None),
            ('model = "valid"\nother = { items = [1, 2], clock = 1979-05-27 07:32:00 }', "valid"),
            ('model = "valid"\n[[rules]]\n[rules.child]\nkey = 1\n[[rules]]\n[rules.child]\nkey = 2', "valid"),
            ('model = "unterminated', None),
            ('model = false', None),
        )
        for parser in (bridge.tomllib, None):
            with mock.patch.object(bridge, "tomllib", parser):
                for content, expected in cases:
                    with self.subTest(parser=parser, content=content):
                        config.write_text(content)
                        self.assertEqual(bridge._default_codex_model(str(self.codex)), expected)
                config.unlink()
                self.assertIsNone(bridge._default_codex_model(str(self.codex)))
                target = self.base / "outside.toml"
                target.write_text('model = "outside"')
                config.symlink_to(target)
                self.assertIsNone(bridge._default_codex_model(str(self.codex)))
                config.unlink()

    def test_runtime_discovery_status_paths_and_block_reasons(self):
        thread = self.seed_bound_chat()
        original = Path(self.get_field("rollout_path"))
        initial = self.slot.read_bytes()

        def check(path=None, reason=None, *, home=None, all_projects=False):
            args = ("--all",) if all_projects else ("--project", "target")
            before = self.slot.read_bytes()
            with (mock.patch.object(bridge, "_discover_codex_binary", side_effect=AssertionError("CLI probe")),
                  mock.patch.object(bridge, "_namespace_lock", side_effect=AssertionError("exclusive lock"))):
                result = self.invoke("status", *args, "--json", home=home)
            self.assertEqual(result.rc, 0, result.error)
            row = result.json["projects"][0] if all_projects else result.json
            self.assertEqual(row["direct_archive_eligible"], None if all_projects else path is not None)
            self.assertEqual(row["direct_archive_path"], path)
            self.assertEqual(row["direct_archive_block_reason"], reason)
            self.assertEqual(self.slot.read_bytes(), before)

        check("app_server")
        check(all_projects=True)
        check(reason="non_local_codex_home", home=self.base / "alternate")
        self.writer = "active"
        check("self_archive")
        with mock.patch.object(bridge, "_direct_archive_binding_row", side_effect=bridge.SQLiteSnapshotError("snapshot_busy")):
            check(reason="snapshot_busy")
        self.append_archive_events(original, self.archive_event("task_started", "open"))
        check(reason="turn_in_progress")
        self.append_archive_events(
            original, self.archive_event("turn_complete", "open", error={"message": "Fixture failure"}),
        )
        check("self_archive")
        self.add_spawned_thread(thread, project="protected")
        check(reason="archive_descendant_bound")
        _seed_queue_db(self.codex, [("fixture", thread, "{}", 1)])
        check(reason="queue_busy")
        _seed_queue_db(self.codex, [])
        self.slot.write_text(json.dumps({**self.state(), "in_flight_rounds": {"round-001": {"round_id": "round-001"}}}))
        check(reason="in_flight")
        self.slot.write_bytes(initial)
        claim = {"action": "archive", "project": "target", "launcher_project": "launcher", "launcher_round_id": "round-001",
                 "launcher_thread_id": str(uuid.uuid4()), "codex_home": str(self.codex), "request_id": uuid.uuid4().hex,
                 "requested_at_ms": 1, "target": {"thread_id": thread}}
        self.slot.write_text(json.dumps({**self.state(), "desktop_relay": claim}))
        check(reason="relay_pending")
        self.slot.write_bytes(initial)
        self.move_self_archived_rollout(original)
        self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
        check(reason="target_busy")
        self.writer = "idle"
        check("already_archived")
        self.slot.write_text(json.dumps({**self.state(), **bridge._UNBOUND_FIELDS}))
        check(reason="unbound")

    def test_runtime_discovery_self_archive_retries_snapshot_busy(self):
        relocated = None
        for phase, code, persistent, expected in (
            ("wait", "snapshot_busy", False, None),
            ("final", "snapshot_busy", False, None),
            ("wait", "snapshot_busy", True, "timeout"),
            ("final", "snapshot_busy", True, "timeout"),
            ("wait", "corrupt", True, "corrupt"),
            ("final", "corrupt", True, "corrupt"),
        ):
            with self.subTest(phase=phase, code=code, persistent=persistent):
                # Restore the binding after each case so the same fixture can be reused.
                if not self.slot.exists():
                    thread = self.seed_bound_chat()
                    initial = self.slot.read_bytes()
                    original = Path(self.get_field("rollout_path"))
                else:
                    self.slot.write_bytes(initial)
                    relocated.rename(original)
                    self.change("UPDATE threads SET archived=0, archived_at=NULL WHERE id=?", (thread,))
                self.writer = "active"
                stage = None
                faults = 0
                row = bridge._relay_thread_row
                confirm = bridge._confirm_self_archive

                def wait(*, timeout):
                    nonlocal stage, relocated
                    relocated = self.move_self_archived_rollout(original)
                    self.change("UPDATE threads SET archived=1, archived_at=1 WHERE id=?", (thread,))
                    self.writer = "idle"
                    stage = "wait"
                    return 0

                def read(*args, **kwargs):
                    nonlocal faults
                    if stage == phase and (persistent or not faults):
                        faults += 1
                        raise bridge.SQLiteSnapshotError(code)
                    return row(*args, **kwargs)

                def confirmed(*args, **kwargs):
                    nonlocal stage
                    confirm(*args, **kwargs)
                    stage = "final"

                with (self.queue_process(wait=wait) as (_, calls),
                      mock.patch.object(bridge, "_relay_thread_row", side_effect=read),
                      mock.patch.object(bridge, "_confirm_self_archive", side_effect=confirmed)):
                    command = self.archive("--timeout", "0.45")
                self.assertEqual(len(calls), 1)
                if expected is None:
                    result = self.receipt(command, 0, "archived")
                    self.assertFalse(result["bound"])
                    self.assertFalse(self.state()["bound"])
                else:
                    result = self.receipt(command, 6, "recovery_required", expected)
                    self.assertTrue(result["bound"])
                    self.assertEqual(self.slot.read_bytes(), initial)
                self.assertEqual(self.get_field("archived"), 1)
                if expected == "timeout":
                    self.assertGreater(faults, 1)
                else:
                    self.assertEqual(faults, 1)

    def test_doctor_native_advisory_uses_single_probe_and_preserves_readiness(self):
        config = self.codex / "config.toml"
        self.options["help"] = "--stdio"
        with mock.patch.object(bridge, "_probe_rollout_features", return_value={}):
            baseline = self.invoke("doctor", "--json")
        self.assertTrue(baseline.json["ready_for"]["direct_new_task"])
        self.assertNotIn("direct_multi_agent_v2", [row["id"] for row in baseline.json["checks"]])
        for default, content, expected in (
            (False, None, "warning"), (True, None, "ok"),
            (False, "[features]\nmulti_agent_v2=true", "ok"),
            (True, "[features]\nmulti_agent_v2=false", "warning"),
            (True, "[broken", "warning"),
        ):
            for parser in (bridge.tomllib, None):
                with self.subTest(default=default, config=content, fallback=parser is None):
                    if content is not None:
                        config.write_text(content)
                    before = config.stat() if config.exists() else None
                    with (mock.patch.object(bridge, "tomllib", parser),
                          mock.patch.object(bridge, "_probe_rollout_features",
                                            return_value={"multi_agent_v2": default}) as probe):
                        result = self.invoke("doctor", "--json")
                    probe.assert_called_once_with(self.selected_cli)
                    self.assertEqual(result.rc, baseline.rc)
                    for key in ("exit_code", "ready_for"):
                        self.assertEqual(result.json[key], baseline.json[key])
                    check = next(row for row in result.json["checks"] if row["id"] == "direct_multi_agent_v2")
                    self.assertEqual((check["component"], check["status"]), ("codex", expected))
                    if expected == "warning":
                        self.assertIn("multi_agent_v1", check["detail"])
                        self.assertIn("multi_agent_v2 = true", check["hint"])
                    if before is None:
                        self.assertFalse(config.exists())
                    else:
                        self.assertEqual(config.read_text(), content)
                        self.assertEqual(config.stat().st_mtime_ns, before.st_mtime_ns)
        self.options["help"] = "--stdio-proxy"
        with mock.patch.object(bridge, "_probe_rollout_features", return_value={"multi_agent_v2": True}):
            unavailable = self.invoke("doctor", "--json")
        self.assertFalse(unavailable.json["ready_for"]["direct_new_task"])
        self.assertNotIn("direct_multi_agent_v2", [row["id"] for row in unavailable.json["checks"]])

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

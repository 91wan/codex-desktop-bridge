#!/usr/bin/env python3
"""
Antigravity <-> Codex Desktop Bridge (Option 2: Production-Hardened Event-Driven Pipeline)

Key Engineering Invariants (Hardened across 3 Adversarial Cross-Reviews):
1. Strict First-Line Header Correlation & Zero Cross-Turn Hijacking:
   - Only parses `[AGY-BRIDGE-RUN:<token>]` on the very first line of a user message (body
     quotes of other tokens are never matched in rollout OR queue_1.sqlite).
   - Tracks `foreign_turn_ids` and `tentative_turn_id` so a marker lacking `turn_id` never
     steals another queued or composer turn; resolves multi-turn `turn_aborted(null)` via
     candidate-set elimination.
2. Zero-TOCTOU, Continuous Multi-Segment macOS kqueue Follower:
   - Opens file descriptor FIRST and verifies `(dev, ino, head_len, head_sha256, anchor_sha256)`
     directly via `os.pread(fd, ...)` on that exact descriptor.
   - Snaps start offsets to complete newline boundaries; reads in O(N) via `ChunkLineSplitter`
     even on 32+ MiB single lines; safely skips valid non-object JSON lines.
   - Drains old fd completely BEFORE switching to a rotated inode; replays archived/prior
     segments in chronological order on resume; persists full checkpoint `(offset, fingerprint,
     target_turn_id, active_turns, foreign_turn_ids, pending_null_aborts)` at match cursor so
     prior events before target start are never misattributed on resume.
3. Crash-Consistent, Idempotent 3-File Reconciliation & Terminal-Wins Commits:
   - Protects `state.json`, `dispatch.json`, and `result.json` with `fcntl.flock` and unique
     `tempfile.mkstemp` atomic writes.
   - Reconciles partial crash states idempotently before selecting/returning cached results.
   - Enforces token + monotonic `dispatch_seq` ownership and `verified` delivery monotonicity
     in `commit_round_result`.
   - Persists accepted enqueue evidence immediately; only marks `rejected` and releases
     rework quota when positive rejection is confirmed (no accepted ID, no marker in rollout,
     readable queue absent).
4. Strict Round/Mode/Batch/Repo/CODEX_HOME & Writer-Lock Guards:
   - Locks `mode`, `batch_id`, and `repo_path` in `round_meta.json`; validates repo identity
     at dispatch; requires explicit `--mode` for legacy rounds; disallows `--raw-message`
     bypassing prepared read-only (`design`/`review`) rounds.
   - Persists resolved `CODEX_HOME` in dispatch records and propagates/validates it on both
     queue subprocesses and `--resume-inflight`.
   - Single-read content SHA-256 + Unicode/BOM visible-text report verification unified across
     `dispatch`, `watch`, legacy results, and explicit `--reverify-report`.
   - Fail-closed tri-state writer lock (`idle` only allows `--allow-resume`; `active` and
     `probe_failed` refuse).
"""

from __future__ import annotations

import argparse
import codecs
import contextlib
import datetime as dt
import errno
import fcntl
import functools
import glob
import hashlib
import io
import itertools
import json
import math
import os
import re
import runpy
import secrets
import select
import selectors
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO, Callable, Iterable, Iterator, Literal, Optional, Protocol
from urllib import request
from urllib.parse import quote, urlencode

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None

BRIDGE_VERSION = "2.8.5"
SIDEBAR_BADGE_RUNNING = "🟢 "
SIDEBAR_BADGE_ERROR = "🔴 "
SIDEBAR_BADGE_QUESTION = "🟡 "
EXIT_QUESTION_PENDING = 9
EXIT_LOOP_LIMIT = 10
_SIDEBAR_REQUEST_TIMEOUT = 1.5
_SIDEBAR_FINISH_GRACE = 0.25
_SIDEBAR_RESPONSE_LIMIT = 1024 * 1024
_SELF_ARCHIVE_LINEAGE_COLUMNS = {"parent_thread_id", "child_thread_id", "status"}

# Default paths
SOURCE_FILE = Path(__file__).absolute()
PACKAGE_DIR = SOURCE_FILE.resolve().parent
REPO_ROOT = PACKAGE_DIR.parent.parent if PACKAGE_DIR.parent.name == "skills" else None
DEFAULT_BRIDGES_DIR = "~/.local/share/codex-desktop-bridge"
DEFAULT_CODEX_HOME = Path(os.environ.get("CODEX_HOME", "~/.codex"))
DESKTOP_APP_BUNDLES = (Path("/Applications/ChatGPT.app"), Path("/Applications/Codex.app"))
DESKTOP_CLI_LOCATIONS = (
    Path("Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    Path("Contents/Resources/codex"),
)
DESKTOP_ORIGINATORS = frozenset({"Codex Desktop", "codex-desktop-bridge"})
DIRECT_CLIENT_VERSION = "2.2.0"
APP_SERVER_LINE_LIMIT = 1024 * 1024
_MAX_ROLLOUT_QUESTIONS = 4096
APP_SERVER_OUTPUT_LIMIT = 4 * APP_SERVER_LINE_LIMIT
DIRECT_SETTINGS_ROLLOUT_LIMIT = 4 * 1024 * 1024
_WORKSPACE_SIBLING_SCAN_LIMIT = 128
_WORKSPACE_SIBLING_LIMIT = 16
_WORKSPACE_SIBLING_BUDGET = 0.5
_WORKSPACE_SIBLING_ROLLOUT_LIMIT = 16 * 1024 * 1024
THREAD_HISTORY_DB = "thread_history_1.sqlite"
ROLLOUT_STORAGE_FLAGS = ("background_paginated_rollout_migration", "local_thread_store_compression")
TEMPLATES_DIR = PACKAGE_DIR / "templates"

QUEUED_ID_RE = re.compile(r"Queued message\s+([0-9a-fA-F-]+)\s+for thread\s+(\S+)")
ROUND_NUM_RE = re.compile(r"^round-(\d+)$")
HEADER_TOKEN_RE = re.compile(r"^\[AGY-BRIDGE-RUN:([^\s\]]+)\]$")
ANCHOR_WINDOW_BYTES = 512
_RELAY_LOCK_DEADLINE: ContextVar[Optional[float]] = ContextVar("relay_lock_deadline", default=None)

_ROLLOUT_TERMINAL_EVENTS = frozenset({"task_complete", "turn_aborted"})
TERMINAL_STATUSES = _ROLLOUT_TERMINAL_EVENTS | {"task_error"}
PHASE_RANK = {
    "intent": 1,
    "unknown": 2,
    "queued_after_nonzero_exit": 3,
    "queued": 4,
    "rejected": 5,
    "finalized": 6,
}

MODE_TEMPLATES = {
    "design": "design_task.md",
    "impl": "impl_task.md",
    "review": "review_task.md",
    "custom": "impl_task.md",
}

MODE_PROMPTS = {
    "design": (
        "【阶段：仅输出详细设计方案，严禁修改项目代码】\n"
        "请完整阅读架构任务书：`{task_path}`\n"
        "完成后仅将你的详细设计方案、边界分析与实现计划写入：`{report_path}`（不要改动业务代码），"
        "并在本轮最终回复中给出简明结论。"
    ),
    "impl": (
        "【阶段：施工与验证】\n"
        "请严格阅读并执行任务书：`{task_path}`\n"
        "完成后请将交付摘要、修改文件清单、执行的测试命令与结果、遗留风险写入：`{report_path}`，"
        "并在本轮最终回复中给出简明结论。"
    ),
    "review": (
        "【阶段：交叉审阅，严禁修改业务代码】\n"
        "请阅读审阅任务书：`{task_path}`\n"
        "完成独立审阅后，请将按严重级别分类的问题清单与改进建议写入：`{report_path}`（不要直接修改代码），"
        "并在本轮最终回复中给出简明结论。"
    ),
    "custom": (
        "请完整阅读并执行任务书：`{task_path}`\n"
        "完成后请将结构化结果写入：`{report_path}`，并在本轮最终回复中给出简明结论。"
    ),
}


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def format_ts(epoch: Optional[int]) -> str:
    if not epoch:
        return "-"
    try:
        return dt.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(epoch)


def normalize_path_str(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    return os.path.realpath(os.path.expanduser(path))


def _executable_path(path: Path) -> Optional[Path]:
    try:
        resolved = path.expanduser().resolve(strict=True)
        if resolved.is_file() and os.access(resolved, os.X_OK):
            return resolved
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _desktop_bundle_clis() -> list[tuple[Path, Path]]:
    binaries = []
    for bundle in DESKTOP_APP_BUNDLES:
        try:
            root = Path(bundle).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        for location in DESKTOP_CLI_LOCATIONS:
            binary = _executable_path(root / location)
            if binary is not None and root in binary.parents:
                binaries.append((root, binary))
                break
    return binaries


def _desktop_binaries() -> list[Path]:
    return [binary for _, binary in _desktop_bundle_clis()]


def _path_codex_binary() -> Optional[Path]:
    found = shutil.which("codex")
    return _executable_path(Path(found)) if found else None


def _discover_codex_binary() -> tuple[Path, str]:
    for name in ("CODEX_BIN", "CODEX_BRIDGE_BIN"):
        if name in os.environ:
            binary = _executable_path(Path(os.environ[name])) if os.environ[name] else None
            if binary is None:
                raise FileNotFoundError(f"{name} must name a regular executable Codex CLI file.")
            return binary, name
    desktop = _desktop_binaries()
    if desktop:
        return desktop[0], "desktop"
    binary = _path_codex_binary()
    if binary is not None:
        return binary, "PATH"
    raise FileNotFoundError("No executable Codex CLI found. Set CODEX_BIN or install Codex Desktop.")


def find_codex_binary() -> str:
    return str(_discover_codex_binary()[0])


class SQLiteSnapshotError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _sqlite_source_identity(path: Path) -> Optional[tuple[int, int, int, int, int]]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise SQLiteSnapshotError("unreadable")
    return _file_identity(info)


def _copy_sqlite_snapshot(source: Path, target: Path, *, byte_limit: Optional[int] = None) -> bool:
    paths = (source, source.with_name(source.name + "-wal"))
    copies = (target, target.with_name(target.name + "-wal"))
    before = tuple(_sqlite_source_identity(path) for path in paths)
    if before[0] is None:
        raise SQLiteSnapshotError("missing")
    journal = source.with_name(source.name + "-journal")
    journal_before = _sqlite_source_identity(journal)
    deadline = _RELAY_LOCK_DEADLINE.get()
    with contextlib.ExitStack() as closer:
        journal_stream = None
        if journal_before is not None:
            try:
                fd = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                return False
            journal_stream = closer.enter_context(os.fdopen(fd, "rb"))
            if _file_identity(os.fstat(fd)) != journal_before:
                return False
            # PERSIST commits by zeroing the rollback header without removing the file.
            if journal_before[2] > 0 and os.pread(fd, 28, 0) != bytes(28):
                return False
        inputs = []
        for path, identity in zip(paths, before):
            if identity is None:
                inputs.append(None)
                continue
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                return False
            stream = closer.enter_context(os.fdopen(fd, "rb", buffering=0))
            if _file_identity(os.fstat(fd)) != identity:
                return False
            inputs.append(stream)
        # Identities now match the open descriptors, including the WAL, before any copy.
        if byte_limit is not None and sum(item[2] for item in before if item is not None) > byte_limit:
            raise SQLiteSnapshotError("snapshot_limit")
        for stream, copy, identity in zip(inputs, copies, before):
            if stream is None:
                continue
            remaining = identity[2]
            with copy.open("xb") as output:
                while remaining:
                    _relay_wait_budget(deadline, 0.0)
                    block = stream.read(min(remaining, 1024 * 1024))
                    _relay_wait_budget(deadline, 0.0)
                    if not block:
                        return False
                    output.write(block)
                    remaining -= len(block)
                    _relay_wait_budget(deadline, 0.0)
        journal_stable = _sqlite_source_identity(journal) == journal_before and (
            journal_stream is None or _file_identity(os.fstat(journal_stream.fileno())) == journal_before
        )
        return journal_stable and all(
            _sqlite_source_identity(path) == identity
            and (stream is None or _file_identity(os.fstat(stream.fileno())) == identity)
            for path, identity, stream in zip(paths, before, inputs)
        )


def _sqlite_snapshot_parent(source: Path, *, excluded_roots: tuple[Path, ...] = ()) -> Path:
    candidates = (tempfile.tempdir, *(os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP")), "/tmp", "/var/tmp")
    try:
        home = source.parent.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SQLiteSnapshotError("unreadable") from exc
    for raw in candidates:
        if raw:
            try:
                parent = Path(os.fsdecode(raw)).resolve(strict=True)
                if (parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)
                        and not any(_within_existing_path(parent, root) for root in (home, *excluded_roots))):
                    return parent
            except (OSError, RuntimeError, ValueError):
                continue
    raise SQLiteSnapshotError("unreadable")


@contextlib.contextmanager
def open_ro_sqlite_snapshot(
    path: Path, *, byte_limit: Optional[int] = None, query_deadline: Optional[float] = None,
) -> Iterator[sqlite3.Connection]:
    """Read a stable, private copy of SQLite and WAL without opening the source in SQLite."""
    # Pick an external parent without tempfile.gettempdir() probing inside the live source directory.
    temp_parent = _sqlite_snapshot_parent(path)
    for attempt in range(1 if byte_limit is not None else 3):
        with contextlib.ExitStack() as closer:
            try:
                scratch = closer.enter_context(tempfile.TemporaryDirectory(prefix="codex-bridge-sqlite-", dir=temp_parent))
                target = Path(scratch) / "snapshot.db"
                limits = {} if byte_limit is None else {"byte_limit": byte_limit}
                if not _copy_sqlite_snapshot(path, target, **limits):
                    continue
            except OSError as exc:
                raise SQLiteSnapshotError("unreadable") from exc
            except SQLiteSnapshotError as exc:
                if exc.code != "missing" or attempt == 0:
                    raise
                continue
            try:
                timeout = min(1.0, _relay_wait_budget(_RELAY_LOCK_DEADLINE.get(), 1.0)) if limits else 1.0
                connection = sqlite3.connect(f"{target.as_uri()}?mode=ro", uri=True, timeout=timeout)
                closer.enter_context(contextlib.closing(connection))
                if query_deadline is not None:
                    connection.set_progress_handler(lambda: int(time.monotonic() >= query_deadline), 100)
                connection.execute("PRAGMA query_only = ON")
                connection.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
            except sqlite3.Error as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                if code is None:
                    # Python 3.10 does not expose the SQLite result code on exceptions.
                    unreadable = isinstance(exc, sqlite3.OperationalError)
                else:
                    unreadable = (code & 0xff) in {
                        sqlite3.SQLITE_PERM, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                        sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CANTOPEN,
                    }
                raise SQLiteSnapshotError("unreadable" if unreadable else "corrupt") from exc
            yield connection
            return
    raise SQLiteSnapshotError("snapshot_busy")


def _run_readonly_probe(argv: list[str], cap: float) -> subprocess.CompletedProcess[str]:
    deadline = _RELAY_LOCK_DEADLINE.get()
    timeout = min(cap, _relay_wait_budget(deadline, cap))
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    finally:
        _relay_wait_budget(deadline, cap)


def writer_lock_state(codex_home: Path, thread_id: str) -> str:
    """
    Tri-state writer lock probe:
    - 'idle': lock file absent, or lsof confirmed no open holder
    - 'active': lsof confirmed an active holder PID
    - 'probe_failed': lsof timed out, missing, or errored (fail-closed for --allow-resume)
    """
    lock_file = codex_home / "thread-writer-locks" / f"{thread_id}.lock"
    if not lock_file.exists():
        return "idle"
    try:
        res = _run_readonly_probe(["lsof", "-t", str(lock_file)], 3.0)
    except DesktopTaskError:
        raise
    except Exception:
        return "probe_failed"
    if res.returncode == 0:
        return "active" if res.stdout.strip() else "idle"
    if res.returncode == 1 and not res.stderr.strip():
        return "idle"
    return "probe_failed"


def writer_lock_active(codex_home: Path, thread_id: str) -> bool:
    return writer_lock_state(codex_home, thread_id) == "active"


def _line_boundary_on_fd(fd: int, raw_offset: int) -> int:
    pos = min(raw_offset, os.fstat(fd).st_size)
    while pos > 0:
        start = max(0, pos - 65536)
        last_newline = os.pread(fd, pos - start, start).rfind(b"\n")
        if last_newline >= 0:
            return start + last_newline + 1
        pos = start
    return 0


def snap_offset_to_line_boundary(path: Path, raw_offset: int) -> int:
    try:
        with _open_rollout_snapshot(path) as (fd, _):
            return _line_boundary_on_fd(fd, raw_offset)
    except (OSError, ValueError, _RolloutFormatError):
        return 0


def compute_fd_fingerprint(fd: int, offset: int, *, require_complete: bool = False) -> dict[str, Any]:
    """Capture `(dev, ino)` + fixed-length head SHA-256 + pre-cursor anchor SHA-256 via os.pread."""
    st = os.fstat(fd)
    eff_offset = min(max(0, offset), st.st_size)
    head_len = min(ANCHOR_WINDOW_BYTES, eff_offset)
    anchor_start = max(0, eff_offset - ANCHOR_WINDOW_BYTES)
    anchor_len = eff_offset - anchor_start
    head = os.pread(fd, head_len, 0) if head_len else b""
    anchor = os.pread(fd, anchor_len, anchor_start) if anchor_len else b""
    if require_complete and (eff_offset != offset or len(head) != head_len or len(anchor) != anchor_len):
        raise OSError("Rollout cursor changed while computing its fingerprint.")
    return {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "offset": eff_offset,
        "head_len": head_len,
        "head_sha256": hashlib.sha256(head).hexdigest() if head_len else "",
        "anchor_start": anchor_start,
        "anchor_len": anchor_len,
        "anchor_sha256": hashlib.sha256(anchor).hexdigest() if anchor_len else "",
    }


def compute_file_fingerprint(path: Path, offset: int) -> dict[str, Any]:
    with _open_rollout_snapshot(path) as (fd, _):
        return compute_fd_fingerprint(fd, offset)


def verify_fd_fingerprint(
    fd: int, fp: Optional[dict[str, Any]], *, on_anchor: Optional[Callable[[bytes, int], None]] = None,
) -> bool:
    """Verify `(dev, ino, head, anchor)` directly on an already-open fd (zero TOCTOU)."""
    if not fp:
        return False
    try:
        st = os.fstat(fd)
        if fp.get("dev") is not None and st.st_dev != fp["dev"]:
            return False
        if fp.get("ino") is not None and st.st_ino != fp["ino"]:
            return False
        rec_offset = int(fp.get("offset", 0))
        if st.st_size < rec_offset:
            return False
        head_len = fp.get("head_len")
        if head_len is None:
            head_len = min(ANCHOR_WINDOW_BYTES, rec_offset)
        head_len = int(head_len)
        if head_len > 0:
            hdata = os.pread(fd, head_len, 0)
            if len(hdata) != head_len or hashlib.sha256(hdata).hexdigest() != fp.get("head_sha256"):
                return False
        anchor_len = int(fp.get("anchor_len", 0))
        if anchor_len > 0:
            anchor_start = int(fp["anchor_start"])
            adata = os.pread(fd, anchor_len, anchor_start)
            if len(adata) != anchor_len or hashlib.sha256(adata).hexdigest() != fp.get("anchor_sha256"):
                return False
            if on_anchor is not None:
                on_anchor(adata, anchor_start)
    except OSError:
        return False
    return True


def verify_file_fingerprint(path: Path, fp: Optional[dict[str, Any]]) -> bool:
    if not fp:
        return False
    try:
        with _open_rollout_snapshot(path) as (fd, _):
            return verify_fd_fingerprint(fd, fp)
    except (OSError, ValueError, _RolloutFormatError):
        return False


def query_threads(
    codex_home: Path,
    cwd_filter: Optional[str] = None,
    include_archived: bool = False,
    limit: int = 15,
) -> list[dict[str, Any]]:
    clauses = []
    params: list[Any] = []
    if not include_archived:
        clauses.append("(archived IS NULL OR archived = 0)")
    if cwd_filter:
        norm = os.path.realpath(os.path.expanduser(cwd_filter))
        clauses.append("(cwd = ? OR cwd = ? OR cwd LIKE ?)")
        params.extend([cwd_filter, norm, f"{norm}/%"])
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT id, name, title, rollout_path, updated_at, originator, source, cwd, first_user_message
        FROM threads
        {where_sql}
        ORDER BY updated_at DESC
        LIMIT ?
    """
    params.append(limit)
    try:
        with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as conn:
            rows = conn.execute(sql, params).fetchall()
    except SQLiteSnapshotError as exc:
        if exc.code in ("missing", "unreadable"):
            return []
        raise
    results = []
    for r in rows:
        tid = r[0]
        rpath = r[3]
        lock_st = writer_lock_state(codex_home, tid)
        results.append(
            {
                "id": tid,
                "name": r[1],
                "title": r[2],
                "rollout_path": rpath,
                "rollout_exists": bool(rpath and os.path.exists(rpath)),
                "updated_at": r[4],
                "updated_str": format_ts(r[4]),
                "originator": r[5],
                "source": r[6],
                "cwd": r[7],
                "first_user_message": (r[8] or "")[:120],
                "desktop_lock_state": lock_st,
                "desktop_lock_active": lock_st == "active",
            }
        )
    return results


def resolve_thread_info(
    codex_home: Path,
    thread_ref: Optional[str] = None,
    cwd_filter: Optional[str] = None,
) -> dict[str, Any]:
    """Resolve thread UUID and rollout_path from state_5.sqlite or rollout glob fallback."""
    if thread_ref:
        try:
            with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as conn:
                row = conn.execute(
                    """
                    SELECT id, name, title, rollout_path, updated_at, originator, source, cwd
                    FROM threads
                    WHERE id = ? OR name = ?
                    ORDER BY updated_at DESC
                    LIMIT 1
                    """,
                    (thread_ref, thread_ref),
                ).fetchone()
        except SQLiteSnapshotError as exc:
            if exc.code not in ("missing", "unreadable"):
                raise
            row = None
        if row:
            rpath = row[3]
            if not rpath or not os.path.exists(rpath):
                rpath = find_rollout_by_glob(codex_home, row[0])
            return {
                "id": row[0],
                "name": row[1],
                "title": row[2],
                "rollout_path": rpath,
                "updated_at": row[4],
                "originator": row[5],
                "source": row[6],
                "cwd": row[7],
            }
        rpath = find_rollout_by_glob(codex_home, thread_ref)
        if rpath:
            return {
                "id": thread_ref,
                "name": None,
                "title": None,
                "rollout_path": rpath,
                "updated_at": int(os.path.getmtime(rpath)),
                "originator": None,
                "source": None,
                "cwd": cwd_filter,
            }
    elif cwd_filter:
        matches = query_threads(codex_home, cwd_filter=cwd_filter, limit=20)
        top_level = [
            m
            for m in matches
            if m["rollout_exists"] and not (isinstance(m["source"], str) and "subagent" in m["source"])
        ]
        desktop_live = [m for m in top_level if m["desktop_lock_active"]]
        chosen = (desktop_live or top_level or matches)[:1]
        if chosen:
            return chosen[0]

    raise ValueError(
        f"Unable to resolve Codex thread (thread_ref={thread_ref!r}, cwd={cwd_filter!r}). "
        "Run `bridge.py list` to inspect available sessions."
    )


def _file_birth_ns(st: os.stat_result) -> int:
    return getattr(st, "st_birthtime_ns", int(getattr(st, "st_birthtime", st.st_ctime) * 1_000_000_000))


def _segment_timestamp_ns(path: Path) -> Optional[int]:
    """Find the first rollout timestamp without reading an unbounded JSONL line."""
    try:
        with _open_rollout_snapshot(path) as (fd, size):
            for raw in os.pread(fd, min(size, 131072), 0).splitlines():
                if b'"timestamp"' not in raw:
                    continue
                try:
                    obj = json.loads(raw)
                    stamp = obj.get("timestamp") if isinstance(obj, dict) and obj.get("type") != "session_meta" else None
                    if isinstance(stamp, str):
                        parsed = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                        if parsed.tzinfo is not None:
                            return int(parsed.timestamp() * 1_000_000_000)
                except (ValueError, OverflowError):
                    continue
    except (OSError, ValueError, _RolloutFormatError):
        pass
    return None


def find_all_rollout_segments_chronological(
    codex_home: Path,
    thread_id: str,
    recorded_path: Optional[Path] = None,
) -> list[Path]:
    """
    Collect all readable rollout segments for `thread_id` (active + archived + sibling rotated
    copies in recorded_path.parent), deduplicated by (st_dev, st_ino), ordered oldest -> newest.
    """
    patterns = [
        str(codex_home / "sessions" / "*" / "*" / "*" / f"*{thread_id}.jsonl*"),
        str(codex_home / "archived_sessions" / f"*{thread_id}.jsonl*"),
    ]
    if recorded_path and recorded_path.parent.is_dir():
        basename, sep, _ = recorded_path.name.partition(".jsonl")
        if sep:
            patterns.append(str(recorded_path.parent / (glob.escape(basename + sep) + "*")))

    raw_paths: list[Path] = []
    if recorded_path and _plaintext_rollout_path(recorded_path) == recorded_path:
        raw_paths.append(recorded_path)
    for pat in patterns:
        for p in glob.glob(pat):
            pp = Path(p)
            if _plaintext_rollout_path(pp) == pp:
                raw_paths.append(pp)

    # Deduplicate by (dev, ino), preferring the canonical .jsonl name over .old if hardlinked
    by_inode: dict[tuple[int, int], tuple[Path, os.stat_result]] = {}
    for pp in raw_paths:
        try:
            st = _rollout_lstat(pp)
        except (OSError, ValueError):
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        key = (st.st_dev, st.st_ino)
        if key not in by_inode or pp == recorded_path or (
            pp.name.endswith(".jsonl") and not by_inode[key][0].name.endswith(".jsonl")
        ):
            by_inode[key] = (pp, st)

    timestamps = {path: _segment_timestamp_ns(path) for path, _ in by_inode.values()}
    segs = [
        path
        for path, _ in sorted(
            by_inode.values(),
            key=lambda item: (timestamps[item[0]] or _file_birth_ns(item[1]), item[1].st_mtime_ns, str(item[0])),
        )
    ]

    # Numbered rotations for the same basename age backwards (.2, .1, live).
    # Compare known event times within the numbered slots and keep generation order on ties.
    groups: dict[tuple[Path, str], list[tuple[int, int]]] = {}
    for index, path in enumerate(segs):
        stem, sep, generation = path.name.rpartition(".jsonl.")
        if sep and re.fullmatch(r"[0-9]+", generation):
            groups.setdefault((path.parent, stem), []).append((index, int(generation)))
    for slots in groups.values():
        numbered = [(segs[index], generation) for index, generation in slots]
        numbered.sort(key=lambda item: -item[1])
        dated = iter(sorted(
            (item for item in numbered if timestamps[item[0]] is not None),
            key=lambda item: (timestamps[item[0]], -item[1]),
        ))
        for (index, _), (path, _) in zip(slots, numbered):
            segs[index] = path if timestamps[path] is None else next(dated)[0]
    if recorded_path in segs:
        segs.remove(recorded_path)
        segs.append(recorded_path)
    return segs


def find_rollout_by_glob(codex_home: Path, thread_id: str, *, compressed: bool = False) -> Optional[str]:
    home = Path(glob.escape(str(codex_home)))
    thread = glob.escape(thread_id)
    suffix = f"rollout-*-{thread}.jsonl.zst" if compressed else f"*{thread}.jsonl"
    patterns = [
        str(home / "sessions" / "*" / "*" / "*" / suffix),
        str(home / "archived_sessions" / suffix),
        str(home / "archived_sessions" / "*" / "*" / "*" / suffix),
    ]
    candidates: list[tuple[int, str]] = []
    for pat in patterns:
        for path in glob.iglob(pat):
            try:
                info = _rollout_lstat(Path(path))
                if stat.S_ISREG(info.st_mode):
                    candidates.append((info.st_mtime_ns, path))
            except (OSError, ValueError):
                continue
    return max(candidates)[1] if candidates else None


# ---- Strict First-Line Bridge Header Extraction ----


def format_run_marker(run_token: str) -> str:
    return f"[AGY-BRIDGE-RUN:{run_token}]"


def extract_bridge_header_token(text: str, expected_token: Optional[str] = None) -> Optional[str]:
    """
    Strictly parse `[AGY-BRIDGE-RUN:<token>]` ONLY when it is the exact first line of `text`.
    Mentions of other tokens in line 2+ (e.g. quoted reports/tasks) are never matched.
    """
    if not text:
        return None
    first_line = text.removeprefix("\ufeff").partition("\n")[0].removesuffix("\r")
    if expected_token and first_line == format_run_marker(expected_token):
        return expected_token  # Historical receipts could contain spaces in their already-issued tokens.
    m = HEADER_TOKEN_RE.fullmatch(first_line)
    return m.group(1) if m else None


def _queue_payload_texts(payload_json: Optional[str], *, strict: bool = False) -> Iterator[str]:
    """Yield user text from known Codex queue payload shapes."""
    if not payload_json:
        return
    try:
        obj = _strict_json(payload_json) if strict else json.loads(payload_json)
    except json.JSONDecodeError:
        if strict and payload_json.lstrip().startswith(("{", "[", '"')):
            raise
        yield payload_json
        return

    def _walk_texts(val: Any) -> Iterator[str]:
        if isinstance(val, str):
            yield val
        elif isinstance(val, dict):
            for k in ("text", "message", "prompt", "input_text"):
                v = val.get(k)
                if isinstance(v, str):
                    yield v
            for k in ("input", "items", "content", "payload"):
                if k in val:
                    yield from _walk_texts(val[k])
        elif isinstance(val, list):
            for item in val:
                yield from _walk_texts(item)

    yield from _walk_texts(obj)


def extract_queue_payload_header_token(
    payload_json: Optional[str], expected_token: Optional[str] = None,
) -> Optional[str]:
    """Extract the bridge header token from a queued_items.payload_json column strictly from line 1."""
    return extract_bridge_header_token(next(_queue_payload_texts(payload_json), ""), expected_token)


def get_queued_items_for_thread(codex_home: Path, thread_id: str) -> tuple[bool, list[dict[str, Any]]]:
    """
    Return (db_available, queued_items) for thread_id from a private SQLite snapshot.
    A missing snapshot means a known-empty queue only when the source files are
    genuinely absent inside an existing Codex home. Other failures mean unavailable.
    """
    db_path = codex_home / "queue_1.sqlite"
    try:
        with open_ro_sqlite_snapshot(db_path) as conn:
            rows = conn.execute(
                "SELECT id, queue_order, created_at_ms, payload_json FROM queued_items WHERE thread_id = ? ORDER BY queue_order ASC",
                (thread_id,),
            ).fetchall()
    except SQLiteSnapshotError as exc:
        if exc.code != "missing":
            return False, []
        try:
            # Orphaned sidecars or a reappearing main file make absence ambiguous.
            absent = codex_home.is_dir() and all(
                _sqlite_source_identity(db_path.with_name(db_path.name + suffix)) is None
                for suffix in ("", "-wal", "-journal", "-shm")
            )
            return absent, []
        except (OSError, SQLiteSnapshotError):
            return False, []
    except sqlite3.Error:
        return False, []
    return True, [
        {"id": r[0], "queue_order": r[1], "created_at_ms": r[2], "payload_json": r[3]}
        for r in rows
    ]


def check_target_queue_state(
    codex_home: Path,
    thread_id: str,
    queued_msg_id: Optional[str],
    run_token: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """
    Distinguish queue status strictly for our target message:
    Returns (state, discovered_msg_id) where state is:
    - 'present': target message is still queued in queue_1.sqlite (header token verified if known)
    - 'absent': queue_1.sqlite is readable and target message is no longer queued
    - 'unavailable': queue_1.sqlite could not be queried or target cannot be identified
    """
    ok, items = get_queued_items_for_thread(codex_home, thread_id)
    if not ok:
        return "unavailable", None
    if queued_msg_id:
        for it in items:
            if it["id"] == queued_msg_id:
                # If payload has a bridge header token, ensure it doesn't belong to a different token
                htok = extract_queue_payload_header_token(it.get("payload_json"), run_token)
                if run_token and htok is not None and htok != run_token:
                    continue
                return "present", it["id"]
        return "absent", None
    if run_token:
        for it in items:
            htok = extract_queue_payload_header_token(it.get("payload_json"), run_token)
            if htok == run_token:
                return "present", it["id"]
        return "absent", None
    return "unavailable", None


# ---- Atomic File Writing & Project State Management (flock-protected) ----


class _DirectoryDurabilityError(RuntimeError):
    def __init__(self, path: Path, cause: OSError) -> None:
        super().__init__(
            f"The change to {path} may already be visible. Its directory durability is unconfirmed ({cause})."
        )


@contextlib.contextmanager
def _confirm_directory_durability(path: Path) -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        raise _DirectoryDurabilityError(path, exc) from exc


@contextlib.contextmanager
def _atomic_output(path: Path, before_publish: Optional[Callable[[], None]] = None) -> Iterator[BinaryIO]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            yield stream
            stream.flush()
            os.fsync(stream.fileno())
        if before_publish is not None:
            before_publish()
        os.replace(tmp_path, path)
        with _confirm_directory_durability(path):
            _sync_directory_chain(path.parent)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)


def _write_json_atomic(
    path: Path, data: dict[str, Any], before_publish: Optional[Callable[[], None]] = None,
    *, directory_chain: Optional[list[int]] = None,
) -> None:
    if directory_chain is not None:
        directory = directory_chain[-1]
        raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with _stage_config_file(directory, path.name, raw, 0o600) as staged:
            _publish_config_file(directory, path, staged, before_publish, directory_chain=directory_chain)
        return
    _check_path_type(path, directory=False)
    with _atomic_output(path, before_publish) as stream:
        stream.write((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _write_task_atomic(path: Path, content: str | Path) -> None:
    _check_path_type(path, directory=False, content=_is_content_path(path))
    with _atomic_output(path) as stream:
        if isinstance(content, Path):
            _check_path_type(content, directory=False, content=_is_content_path(content))
            with content.open("rb") as source:
                shutil.copyfileobj(source, stream)
        else:
            stream.write(content.encode("utf-8"))


def _read_runtime_json(path: Path) -> Optional[dict[str, Any]]:
    is_round_metadata = path.name == "round_meta.json"
    _check_path_type(path, directory=False)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        value = _strict_json(raw) if is_round_metadata else json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Invalid runtime JSON: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    if is_round_metadata:
        _pinned_roles(value)
        if "inline_directive" in value:
            _pinned_round_profile(value)
    return value


def _validate_identifier(value: str, label: str) -> None:
    if (not isinstance(value, str) or not value or value.startswith(".") or value.endswith(".")
            or value != value.strip() or "/" in value or "\\" in value
            or any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in value)):
        raise ValueError(f"Invalid {label}: {value!r}")


def _identifier_key(value: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).casefold())


PROFILE_LIMIT = 65536
PROFILE_DISCOVERY_ENTRY_LIMIT = 4096
PROFILE_DISCOVERY_CANDIDATE_LIMIT = 256
PROFILE_DISCOVERY_JSON_LIMIT = 256 * 1024
PROFILE_INLINE_DIRECTIVE_LIMIT = 400
_LEGACY_PROFILE_INLINE_DIRECTIVE_LIMIT = 512
DEFAULT_PROFILE = "default"
BUILTIN_PROFILES = frozenset({DEFAULT_PROFILE, "pr-review-loop"})


def _validate_profile_name(name: str) -> None:
    _validate_identifier(name, "profile name")
    if _identifier_key(name) in BUILTIN_PROFILES and name not in BUILTIN_PROFILES:
        raise ValueError(f"Profile {name!r} aliases a reserved built-in name; use its exact spelling.")


def _extract_profile_inline_directive(
    text: str, *, limit: int = PROFILE_INLINE_DIRECTIVE_LIMIT,
) -> Optional[str]:
    directive = None
    in_comment = False
    for line in re.split(r"\r\n|\r|\n", text.removeprefix("\ufeff")):
        standalone = not in_comment
        if in_comment:
            _, close, line = line.partition("-->")
            if not close:
                continue
            in_comment = False
            line = line.lstrip(" \t")
        elif not line.strip(" \t"):
            continue
        elif not re.match(r" {0,3}<!--", line):
            break
        else:
            line = line.lstrip(" ")

        while line.startswith("<!--"):
            header = re.match(r"<!--[ \t]*INLINE_DIRECTIVE:", line)
            if header:
                if directive is not None:
                    raise ValueError("Duplicate profile INLINE_DIRECTIVE.")
                body, close, tail = line[header.end():].partition("-->")
                if not standalone or not close or tail.strip(" \t"):
                    raise ValueError("Profile INLINE_DIRECTIVE must occupy one physical line with one closing token.")
                if "<!--" in body or "--!>" in body or body.endswith("<!-"):
                    raise ValueError("Profile INLINE_DIRECTIVE contains invalid HTML comment syntax.")
                if (re.search(r"[\x00-\x08\x0b-\x1f\x7f\x85\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]", body)
                        or limit == PROFILE_INLINE_DIRECTIVE_LIMIT and re.search(r"[\x80-\x9f]", body)
                        or any(prefix in body for prefix in ("[AGY-BRIDGE-RUN:", "[CODEX-BRIDGE-"))):
                    raise ValueError("Profile INLINE_DIRECTIVE contains a forbidden character or protocol marker.")
                directive = re.sub(r"[ \t]+", " ", body.strip())
                if len(directive) > limit or not _has_visible_text(directive):
                    raise ValueError(f"Profile INLINE_DIRECTIVE requires visible text within {limit} characters.")
            else:
                _, close, tail = line.partition("-->")
            in_comment = not close
            line = tail.lstrip(" \t")
            standalone = False
        if line:
            break
    return directive


def _profile_pin(name: str, data: bytes) -> dict[str, str]:
    if len(data) > PROFILE_LIMIT:
        raise ValueError(f"Profile {name!r} exceeds {PROFILE_LIMIT} bytes.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Profile {name!r} is not valid UTF-8.") from exc
    if name == DEFAULT_PROFILE:
        if text:
            raise ValueError("The default profile must have empty text.")
    elif not _has_visible_text(text):
        raise ValueError(f"Profile {name!r} must contain visible text.")
    return {"name": name, "sha256": hashlib.sha256(data).hexdigest(), "text": text}


def _load_profile(root: Path, name: str) -> tuple[dict[str, str], Optional[str]]:
    _validate_profile_name(name)
    if name == DEFAULT_PROFILE:
        return _profile_pin(name, b""), None
    filename = f"{name}.md"
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with contextlib.ExitStack() as closer:
            if name in BUILTIN_PROFILES:
                directory = os.open(TEMPLATES_DIR / "profiles", dir_flags)
            else:
                root_fd = os.open(root, dir_flags)
                closer.callback(os.close, root_fd)
                directory = os.open("profiles", dir_flags, dir_fd=root_fd)
            closer.callback(os.close, directory)
            if name not in BUILTIN_PROFILES:
                # A configured profile remains readable and repairable in directories too large to list.
                key = _identifier_key(filename)
                with os.scandir(directory) as entries:
                    if any(entry.name != filename and _identifier_key(entry.name) == key for entry in entries):
                        raise ValueError(f"Profile {name!r} has a case or Unicode alias collision.")
            return _read_profile_at(directory, filename, name)
    except OSError as exc:
        raise ValueError(f"Profile {name!r} could not be read safely: {exc.strerror or 'unavailable'}.") from exc


def _read_profile_at(directory: int, filename: str, name: str) -> tuple[dict[str, str], Optional[str]]:
    info = os.stat(filename, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Profile {name!r} must be a regular non-symlink Markdown file.")
    if info.st_size > PROFILE_LIMIT:
        raise ValueError(f"Profile {name!r} exceeds {PROFILE_LIMIT} bytes.")
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        before = _file_identity(info)
        if before != _file_identity(os.fstat(fd)):
            raise ValueError(f"Profile {name!r} changed while opening it.")
        data = stream.read(PROFILE_LIMIT + 1)
        after = os.stat(filename, dir_fd=directory, follow_symlinks=False)
        if before != _file_identity(after) or before != _file_identity(os.fstat(fd)):
            raise ValueError(f"Profile {name!r} changed while reading it.")
    pin = _profile_pin(name, data)
    return pin, _extract_profile_inline_directive(pin["text"])


def _round_profile(
    root: Path, state: dict[str, Any], explicit: Optional[str], metadata: Optional[dict[str, Any]],
    *, preparing: bool = False, bridge_config: Optional[dict[str, Any]] = None,
) -> tuple[dict[str, str], Optional[str], str]:
    if explicit is not None:
        _validate_profile_name(explicit)
    if metadata is not None:
        pin, directive = _pinned_round_profile(metadata, preparing=preparing)
        if explicit is not None and explicit != pin["name"]:
            raise RuntimeError(f"The round has locked profile {pin['name']!r}; refusing conflicting --profile {explicit!r}.")
        return pin, directive, "pinned" if "profile" in metadata else "legacy"
    if explicit is not None:
        name, source = explicit, "cli"
    elif "default_profile" in state:
        name, source = state["default_profile"], "project_state"
    else:
        if bridge_config is None:
            bridge_config = _read_bridge_config(root) or {}
        name = bridge_config.get("default_profile")
        name, source = (name, "bridge_config") if name is not None else (DEFAULT_PROFILE, "default")
    pin, directive = _load_profile(root, name)
    return pin, directive, source


def _pinned_round_profile(
    metadata: dict[str, Any], *, preparing: bool = False,
) -> tuple[dict[str, str], Optional[str]]:
    if "profile" not in metadata:
        pin = _profile_pin(DEFAULT_PROFILE, b"")
    else:
        recorded = metadata["profile"]
        if not isinstance(recorded, dict) or set(recorded) != {"name", "sha256", "text"} or not isinstance(recorded["text"], str):
            raise ValueError("Malformed pinned round profile.")
        name = recorded["name"]
        _validate_profile_name(name)
        try:
            data = recorded["text"].encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("Pinned profile text is not valid UTF-8.") from exc
        pin = _profile_pin(name, data)
        if recorded["sha256"] != pin["sha256"]:
            raise ValueError(f"Pinned profile {name!r} has a SHA-256 digest mismatch.")
    directive = None
    if pin["name"] != DEFAULT_PROFILE:
        # Dispatch preserves earlier pins without adding the new field to their sidecars.
        legacy = not preparing and "inline_directive" not in metadata
        limit = _LEGACY_PROFILE_INLINE_DIRECTIVE_LIMIT if legacy else PROFILE_INLINE_DIRECTIVE_LIMIT
        directive = _extract_profile_inline_directive(pin["text"], limit=limit)
    if "inline_directive" in metadata:
        recorded_directive = metadata["inline_directive"]
        if (recorded_directive is not None and not isinstance(recorded_directive, str)
                or recorded_directive != directive):
            raise ValueError("Pinned round inline_directive does not match the profile.")
    return pin, directive


def _reject_identifier_alias(parent: Path, name: str) -> None:
    key = _identifier_key(name)
    if parent.is_dir():
        for existing in parent.iterdir():
            if existing.name != name and _identifier_key(existing.name) == key:
                raise ValueError(f"Identifier collision: {name!r} aliases {existing.name!r} in {parent}")


def _is_content_path(path: Path) -> bool:
    return path.suffix.casefold() in (".md", ".markdown")


def _check_path_type(path: Path, *, directory: bool, content: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    safe = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and (
        info.st_nlink >= 1 if content else info.st_nlink == 1
    )
    if not safe:
        raise ValueError(f"Unsafe runtime path (expected {'directory' if directory else 'regular file'}): {path}")
    return True


def _path_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _within_existing_path(path: Path, parent: Path) -> bool:
    if _path_within(path, parent):
        return True
    if parent.exists():
        for candidate in (path, *path.parents):
            if candidate.exists() and candidate.samefile(parent):
                return True
    return False


def _platform_path(path: Path) -> Path:
    # macOS exposes these built-in aliases for /private/{tmp,var,etc}.
    for alias in (Path("/tmp"), Path("/var"), Path("/etc")):
        if _path_within(path, alias) and alias.is_symlink() and alias.resolve() == Path("/private") / alias.name:
            return alias.resolve() / path.relative_to(alias)
    return path


def _checked_root_path(raw: str, option: str = "--bridges-dir") -> Path:
    if not raw or not raw.strip():
        raise ValueError(f"Empty {option}; supply a directory.")
    path = _platform_path(Path(raw).expanduser().absolute())
    for directory in (*reversed(path.parents), path):
        _check_path_type(directory, directory=True)
    return path.resolve()


def _antigravity_plugin_roots() -> set[Path]:
    roots = {Path("~/.gemini/config/plugins").expanduser().absolute()}
    custom = os.environ.get("ANTIGRAVITY_PLUGINS_DIR")
    if custom:
        with contextlib.suppress(RuntimeError, ValueError):
            roots.add(Path(custom).expanduser().absolute())
    return roots


def _checkout_legacy_dir() -> Optional[Path]:
    if REPO_ROOT is None:
        return None
    marker = REPO_ROOT / ".git"
    if marker.is_symlink() or not (marker.is_dir() or marker.is_file()):
        return None
    if any(_path_within(SOURCE_FILE, root) for root in _antigravity_plugin_roots()):
        return None
    directory = REPO_ROOT / "bridges"
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    for project in directory.iterdir():
        path = project / "state.json"
        if not project.is_symlink() and project.is_dir() and not path.is_symlink() and path.is_file():
            return directory
    return None


def _assert_external_root(root: Path, *, repo: Optional[str] = None, codex_home: Optional[str] = None) -> None:
    for directory in (root, *root.parents):
        if os.path.lexists(directory / ".git") or os.path.lexists(directory / "plugin.json"):
            raise ValueError(f"Unsafe runtime root inside a Git checkout or plugin: {directory}")
    homes = ("~/.codex", os.environ.get("CODEX_HOME"), str(DEFAULT_CODEX_HOME), codex_home)
    if any(home and _within_existing_path(root, Path(os.path.realpath(os.path.expanduser(home)))) for home in homes):
        raise ValueError(f"Unsafe runtime root inside CODEX_HOME: {root}")
    if repo and _within_existing_path(root, Path(repo).expanduser().resolve()):
        raise ValueError(f"Runtime root must be outside the bound repository: {repo}")


def _resolve_runtime_root(
    explicit: Optional[str], codex_home: Optional[str], *, migration: bool, discover_profiles: bool = False,
) -> Path:
    raw = explicit if explicit is not None else (
        os.environ.get("CODEX_DESKTOP_BRIDGE_HOME") or os.environ.get("CODEX_BRIDGE_HOME") or DEFAULT_BRIDGES_DIR
    )
    root = _checked_root_path(raw)
    _assert_external_root(root, codex_home=codex_home)
    projects = root / "projects"
    _check_path_type(projects, directory=True)
    if not discover_profiles:
        _check_path_type(root / "profiles", directory=True)
    if explicit is None and not migration:
        legacy = _checkout_legacy_dir()
        if legacy is not None and not _has_project_state(projects):
            raise RuntimeError(f"migration_required: run bridge.py migrate --from {str(legacy)!r} to preview migration.")
    return root


def project_dir(bridges_dir: Path, project: str) -> Path:
    _validate_identifier(project, "project name")
    _check_path_type(bridges_dir, directory=True)
    projects = bridges_dir / "projects"
    _check_path_type(projects, directory=True)
    _reject_identifier_alias(projects, project)
    pdir = projects / project
    _check_path_type(pdir, directory=True)
    return pdir


def _round_parent(pdir: Path, tree: str) -> Path:
    directory = pdir / tree
    _check_path_type(directory, directory=True)
    return directory


class ArchivedRoundError(RuntimeError):
    pass


def _assert_round_scope(path: Path, state: dict[str, Any], *records: Optional[dict[str, Any]]) -> None:
    checked = set()
    for record in (state, *records):
        if record is None:
            continue
        repo, home = record.get("repo_path"), record.get("codex_home")
        if any(value is not None and not isinstance(value, str) for value in (repo, home)):
            raise ValueError(f"Invalid round repository or CODEX_HOME at {path}")
        pair = (repo, home)
        if pair not in checked:
            _assert_external_root(path, repo=repo, codex_home=home)
            checked.add(pair)


def _active_round_path(pdir: Path, round_id: str, state: dict[str, Any], expected: Optional[Path] = None) -> Path:
    """Resolve an active round only while holding its project lock."""
    _validate_identifier(round_id, "round ID")
    archive = _round_parent(pdir, "archive")
    _reject_identifier_alias(archive, round_id)
    if os.path.lexists(archive / round_id):
        raise ArchivedRoundError(f"Round {round_id!r} is archived and read-only.")
    rounds = _round_parent(pdir, "rounds")
    _reject_identifier_alias(rounds, round_id)
    rdir = rounds / round_id
    if expected is not None and expected.resolve() != rdir.resolve():
        raise ValueError(f"Round path does not match {round_id!r}: {expected}")
    _check_round_paths(rdir)
    meta = _read_runtime_json(rdir / "round_meta.json")
    _check_round_identity(meta, state["project"], round_id, rdir / "round_meta.json")
    _assert_round_scope(rdir, state, meta, {"repo_path": _prepared_repo_path(meta, rdir / "task.md")})
    return rdir


def _check_round_paths(rdir: Path) -> None:
    _check_path_type(rdir, directory=True)
    for name in ("round_meta.json", "dispatch.json", "result.json", "task.md", "report.md"):
        path = rdir / name
        _check_path_type(path, directory=False, content=_is_content_path(path))


def _check_migration_staging(root: Path) -> None:
    pending = next(root.glob(".migrate-staging-*"), None)
    if pending is not None:
        raise RuntimeError(f"Incomplete migration at {pending}; inspect staged and published projects before continuing.")


@contextlib.contextmanager
def _file_lock(
    path: Path, *, create: bool = False, shared: bool = False, nonblocking: bool = False, dir_fd: Optional[int] = None,
) -> Iterator[None]:
    if dir_fd is None:
        _check_path_type(path, directory=False)
    flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
    if dir_fd is None:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    else:
        fd = os.open(path.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"Unsafe runtime lock: {path}")
        operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        deadline = _RELAY_LOCK_DEADLINE.get()
        if deadline is None:
            fcntl.flock(fd, operation | (fcntl.LOCK_NB if nonblocking else 0))
        else:
            while True:
                _relay_wait_budget(deadline, 0.0)
                try:
                    fcntl.flock(fd, operation | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if nonblocking:
                        raise
                    time.sleep(min(0.02, _relay_wait_budget(deadline, 0.0)))
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def _namespace_lock(root: Path, *, nonblocking: bool = False) -> Iterator[None]:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _file_lock(root / ".migrate.lock", create=True, nonblocking=nonblocking):
        _check_migration_staging(root)
        yield


@contextlib.contextmanager
def state_lock(
    bridges_dir: Path, project: str, *, create: bool = False, nonblocking: bool = False, shared: bool = False,
) -> Iterator[None]:
    pdir = project_dir(bridges_dir, project)
    _check_migration_staging(bridges_dir)
    if create:
        pdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _file_lock(pdir / ".state.lock", create=create, nonblocking=nonblocking, shared=shared):
        _check_migration_staging(bridges_dir)
        yield


def _normalize_state(state: dict[str, Any]) -> dict[str, Any]:
    inflight_map = state.get("in_flight_rounds")
    if not isinstance(inflight_map, dict):
        inflight_map = {}
    legacy = state.get("in_flight")
    if isinstance(legacy, dict) and legacy.get("round_id"):
        inflight_map.setdefault(legacy["round_id"], legacy)
    state["in_flight_rounds"] = inflight_map
    state.pop("in_flight", None)

    if not isinstance(state.get("batch_loops"), dict):
        state["batch_loops"] = {}
    if "batch_rework_tokens" not in state:
        state["batch_rework_tokens"] = {
            batch: [f"legacy-{i}" for i in range(count)] for batch, count in state["batch_loops"].items()
        }
    if not isinstance(state.get("dispatch_seq"), int):
        state["dispatch_seq"] = 0
    state.setdefault("bound", bool(state.get("thread_id")))
    return state


def _conflicting_run_ownership(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return any(left.get(field) is not None and right.get(field) is not None and left[field] != right[field]
               for field in ("run_token", "dispatch_seq"))


def _read_project_state(pdir: Path, *, legacy: bool = False, byte_limit: Optional[int] = None) -> dict[str, Any]:
    sfile = pdir / "state.json"
    if byte_limit is None:
        state = _read_runtime_json(sfile)
    else:
        raw = _read_bounded_regular_file(pdir.parent.parent, sfile, byte_limit, "Project state")
        state = _strict_json(raw.decode("utf-8"))
    if state is None:
        raise FileNotFoundError(f"Project {pdir.name!r} has no state at {sfile}; run `bridge.py bind` first.")
    if not isinstance(state, dict):
        raise ValueError(f"Expected a JSON object: {sfile}")
    if "default_profile" in state:
        _validate_profile_name(state["default_profile"])
    project = state.get("project")
    allowed_names = {pdir.name}
    if legacy:
        _validate_identifier(project, "legacy project name")
        # The v0.1 directory was derived from the label stored in state.json.
        sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", project).strip("._-")
        if sanitized == pdir.name:
            allowed_names.add(project)
    if not isinstance(project, str) or project not in allowed_names:
        raise ValueError(f"Project identity mismatch in {sfile}: {project!r}")
    for field in ("in_flight_rounds", "batch_loops", "batch_rework_tokens"):
        if field in state and not isinstance(state[field], dict):
            raise ValueError(f"Invalid {field} in {sfile}")
    for field in ("in_flight", "last_round"):
        if state.get(field) is not None and not isinstance(state[field], dict):
            raise ValueError(f"Invalid {field} in {sfile}")
    if "desktop_relay" in state:
        _validate_relay_claim(state["desktop_relay"], project)
    for field in ("repo_path", "codex_home", "rollout_path", "thread_id"):
        if state.get(field) is not None and not isinstance(state[field], str):
            raise ValueError(f"Invalid {field} in {sfile}")
    for field in ("round_seq", "dispatch_seq", "max_auto_loops"):
        if field in state and type(state[field]) is not int:
            raise ValueError(f"Invalid {field} in {sfile}")
    if "bound" in state and (type(state["bound"]) is not bool or state["bound"] != bool(state.get("thread_id"))):
        raise ValueError(f"Invalid binding in {sfile}")
    if state.get("thread_id"):
        _validate_identifier(state["thread_id"], "thread ID")
    inflight = state.get("in_flight_rounds") or {}
    for round_id, record in inflight.items():
        _validate_identifier(round_id, "round ID")
        if not isinstance(record, dict) or record.get("round_id") != round_id:
            raise ValueError(f"Invalid in-flight ownership for {round_id!r} in {sfile}")
        _check_round_identity(record, project, round_id, sfile)
    for field in ("in_flight", "last_round"):
        if state.get(field) is not None:
            record = state[field]
            _validate_identifier(record.get("round_id"), "round ID")
            _check_round_identity(record, project, record["round_id"], sfile)
    legacy_record = state.get("in_flight")
    if legacy_record is not None:
        current = inflight.get(legacy_record["round_id"])
        if current is not None and _conflicting_run_ownership(legacy_record, current):
            raise ValueError(f"Conflicting in-flight ownership for {legacy_record['round_id']!r} in {sfile}")
    counts = state.get("batch_loops", {})
    for batch, count in counts.items():
        if type(count) is not int or count < 0:
            raise ValueError(f"Invalid rework count for batch {batch!r} in {sfile}")
    if "batch_rework_tokens" in state:
        tokens_by_batch = state["batch_rework_tokens"]
        for batch in counts.keys() | tokens_by_batch.keys():
            tokens = tokens_by_batch.get(batch, [])
            if (not isinstance(tokens, list) or any(not isinstance(token, str) or not token for token in tokens)
                    or len(set(tokens)) != len(tokens) or len(tokens) != counts.get(batch, 0)):
                raise ValueError(f"Inconsistent rework tokens and count for batch {batch!r} in {sfile}")
    return state


def _has_project_state(projects: Path) -> bool:
    if projects.exists():
        for pdir in projects.iterdir():
            try:
                _validate_identifier(pdir.name, "project name")
                _check_path_type(pdir, directory=True)
                if not _check_path_type(pdir / ".state.lock", directory=False):
                    continue
                _read_project_state(pdir)
                return True
            except (OSError, ValueError):
                continue
    return False


def _read_state_unlocked(bridges_dir: Path, project: str) -> dict[str, Any]:
    pdir = project_dir(bridges_dir, project)
    state = _read_project_state(pdir)
    _assert_external_root(pdir.resolve(), repo=state.get("repo_path"), codex_home=state.get("codex_home"))
    return _normalize_state(state)


def _write_state_unlocked(
    bridges_dir: Path, project: str, state: dict[str, Any], before_publish: Optional[Callable[[], None]] = None,
) -> Path:
    sfile = project_dir(bridges_dir, project) / "state.json"
    if before_publish is None:
        _write_json_atomic(sfile, state)
    else:
        _write_json_atomic(sfile, state, before_publish)
    return sfile


def _namespace_states(root: Path) -> Iterator[dict[str, Any]]:
    for entry in _project_paths(root, None):
        mode = entry.lstat().st_mode
        if stat.S_ISREG(mode):
            continue  # Non-project files such as Finder metadata cannot own relay claims.
        if not stat.S_ISDIR(mode):
            raise ValueError(f"Unsafe project directory: {entry}")
        if _check_path_type(entry / "state.json", directory=False):
            yield _read_state_unlocked(root, entry.name)


def _binding_identity(codex_home: Any, thread_id: Any) -> Optional[tuple[str, str]]:
    if not isinstance(thread_id, str) or not UUID_RE.fullmatch(thread_id):
        return None
    return str(_resolve_effective_codex_home(codex_home)), thread_id.lower()


def _assert_unique_thread_binding(root: Path, project: str, codex_home: Any, thread_id: Any) -> None:
    identity = _binding_identity(codex_home, thread_id)
    if identity is None:
        return
    for state in _namespace_states(root):
        if state["project"] != project and _binding_identity(state.get("codex_home"), state.get("thread_id")) == identity:
            raise DesktopTaskError("binding_alias", f"The Desktop UUID is already bound to {state['project']!r}.")


def _assert_no_relay_activity(root: Path, project: str, *, allow: Optional[dict[str, Any]] = None) -> None:
    if not _check_path_type(project_dir(root, project) / "state.json", directory=False):
        return
    selected = _read_state_unlocked(root, project)
    claim = selected.get("desktop_relay")
    if claim is not None and claim != allow:
        raise _RelayPendingError(claim)
    # A launcher referenced by another project's claim must have a native UUID binding.
    if not _is_uuid(selected.get("thread_id")):
        return
    for state in _namespace_states(root):
        claim = state.get("desktop_relay")
        if claim is not None and claim != allow and claim["launcher_project"] == project:
            raise _RelayPendingError(claim)


def _choose_checkpoint(first: Any, second: Any, first_turn: Optional[str], second_turn: Optional[str]) -> Any:
    first = first if isinstance(first, dict) and first.get("target_turn_id") in (None, first_turn) else None
    second = second if isinstance(second, dict) and second.get("target_turn_id") in (None, second_turn) else None
    if first is None or second is None:
        return second if first is None else first
    if _checkpoint_terminal_status(first, first_turn):
        if _checkpoint_terminal_status(second, second_turn) and any(
            first.get(key) != second.get(key) for key in ("terminal_event", "terminal_observation_v1")
        ):
            print("WARNING: Conflicting terminal checkpoints for one dispatch. Retaining the first checkpoint.", file=sys.stderr)
        return first
    if _checkpoint_terminal_status(second, second_turn):
        return second
    fp_a, fp_b = first.get("fingerprint"), second.get("fingerprint")
    if isinstance(fp_a, dict) and isinstance(fp_b, dict):
        generation = (fp_a.get("dev"), fp_a.get("ino"))
        if None not in generation and generation == (fp_b.get("dev"), fp_b.get("ino")):
            a, b = first.get("offset"), second.get("offset")
            if type(a) is int and type(b) is int and a > b:
                return first
    return second  # Sidecar writes lead index writes. Offsets across generations cannot be ordered.


def _merge_dispatch_records(a: Optional[dict[str, Any]], b: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Recover the newer attempt or merge richer receipts for the same attempt."""
    if not a:
        return dict(b) if b else None
    if not b:
        return dict(a)
    token_a, token_b = a.get("run_token"), b.get("run_token")
    seq_a, seq_b = a.get("dispatch_seq"), b.get("dispatch_seq")
    if token_a and token_b and token_a != token_b:
        if not (type(seq_a) is int and type(seq_b) is int and min(seq_a, seq_b) > 0 and seq_a != seq_b):
            raise ValueError("Conflicting dispatch ownership: different run tokens require distinct positive sequences.")
        return dict(b if seq_b > seq_a else a)
    if seq_a is not None and seq_b is not None and seq_a != seq_b:
        raise ValueError("Conflicting dispatch ownership: the same attempt has different sequences.")
    rank_a = PHASE_RANK.get(str(a.get("phase")), 0)
    rank_b = PHASE_RANK.get(str(b.get("phase")), 0)
    base = dict(b if rank_b >= rank_a else a)
    other = a if rank_b >= rank_a else b
    for key in (
        "round_id",
        "run_token",
        "dispatch_seq",
        "queued_message_id",
        "target_turn_id",
        "queue_stdout",
        "start_fingerprint",
        "report_before_meta",
        "codex_home",
    ):
        if not base.get(key) and other.get(key):
            base[key] = other[key]
    if "checkpoint" in a or "checkpoint" in b:
        cp_a, cp_b = a.get("checkpoint"), b.get("checkpoint")
        turn_a = a.get("target_turn_id") or (cp_a.get("target_turn_id") if isinstance(cp_a, dict) else None)
        turn_b = b.get("target_turn_id") or (cp_b.get("target_turn_id") if isinstance(cp_b, dict) else None)
        checkpoint = _choose_checkpoint(cp_a, cp_b, turn_a, turn_b)
        base["checkpoint"] = checkpoint
        if checkpoint is not None and checkpoint.get("target_turn_id") is not None:
            base["target_turn_id"] = checkpoint["target_turn_id"]
    return base


def _result_error_projection(result: dict[str, Any]) -> dict[str, Any]:
    code, http, kind = (result.get(key) for key in _ERROR_SUMMARY_KEYS)
    if not isinstance(code, str) or not _STATUS_ERROR_CODE.fullmatch(code) or _ERROR_REDACTIONS.search(code):
        code = None
    return {"error_code": code,
            "error_http_status": http if _valid_http_status(http) else None,
            "error_limit_kind": kind if isinstance(kind, str) and kind in _ERROR_KINDS else None}


def _conflicting_result_target(dispatch: dict[str, Any], result: dict[str, Any]) -> bool:
    return any(dispatch.get(left) is not None and result.get(right) is not None and dispatch[left] != result[right]
               for left, right in (("thread_id", "thread_id"), ("target_turn_id", "turn_id")))


def _last_round_summary(round_id: str, path: Path, result: dict[str, Any]) -> dict[str, Any]:
    return {"round_id": round_id, "mode": result.get("mode"), "status": result["status"],
            "delivery_status": result.get("delivery_status"), "turn_id": result.get("turn_id"),
            "client_turn_id": _extract_client_turn_id(result),
            "completed_at": result.get("completed_at"), "report_updated": result.get("report_updated"),
            "result_path": str(path), **_result_error_projection(result)}


def _release_rework_token_unlocked(state: dict[str, Any], bkey: Optional[str], run_token: Optional[str]) -> bool:
    if not bkey or not run_token:
        return False
    toks = state["batch_rework_tokens"].get(bkey)
    if not isinstance(toks, list) or run_token not in toks:
        return False
    new_toks = [t for t in toks if t != run_token]
    state["batch_rework_tokens"][bkey] = new_toks
    state["batch_loops"][bkey] = len(new_toks)
    return True


def _restore_rework_reservation(state: dict[str, Any], record: dict[str, Any]) -> None:
    batch, token = record.get("rework_batch_key"), record.get("run_token")
    if batch and token:
        tokens = state["batch_rework_tokens"].setdefault(batch, [])
        if token not in tokens:
            tokens.append(token)
        state["batch_loops"][batch] = len(tokens)


def reconcile_project_state_unlocked(bridges_dir: Path, project: str, state: dict[str, Any], *, write: bool = True, keep_preview: bool = False) -> bool:
    """
    Idempotently reconcile `state.json`, per-round `dispatch.json`, and `result.json` under lock.
    Fixes partial-crash windows where `result.json` or `dispatch.json` committed before `state.json`!
    Returns True if state or sidecar repair is needed. With write=False, repairs are only simulated.
    Pass keep_preview=True to retain the simulated changes in the supplied state.
    """
    if not write and not keep_preview:
        state = deepcopy(state)
    pdir = project_dir(bridges_dir, project)
    rounds = _round_parent(pdir, "rounds")
    archive = _round_parent(pdir, "archive")
    archive_keys = {_identifier_key(entry.name) for entry in archive.iterdir()} if archive.exists() else set()
    dirty = False
    # An intent is written before its project index. Recover that first write even
    # if the interrupted caller never got far enough to register the round.
    inflight = state["in_flight_rounds"]
    last = state.get("last_round") or {}
    for rid in (*inflight, *((last["round_id"],) if last.get("round_id") else ())):
        _active_round_path(pdir, rid, state)
    if rounds.exists():
        for rdir in rounds.iterdir():
            rid = rdir.name
            if rid in inflight or _identifier_key(rid) in archive_keys:
                continue
            _validate_identifier(rid, "round ID")
            _check_path_type(rdir, directory=True)
            rec = _read_runtime_json(rdir / "dispatch.json")
            _check_round_identity(rec, project, rid, rdir / "dispatch.json")
            if not rec or rec.get("round_id") != rid or not rec.get("dispatch_seq"):
                continue
            was_accepted = rec.get("queued_message_id") or rec.get("target_turn_id")
            if (rec.get("phase") not in ("intent", "queued", "unknown", "queued_after_nonzero_exit")
                    and not (rec.get("phase") == "rejected" and was_accepted)):
                continue
            tok = rec.get("run_token")
            if not tok:
                continue
            _active_round_path(pdir, rid, state)
            inflight[rid] = rec
            state["dispatch_seq"] = max(state["dispatch_seq"], int(rec["dispatch_seq"]))
            _sync_round_seq_from_explicit_id(state, rid)
            _restore_rework_reservation(state, rec)
            dirty = True
    # Check ownership for every indexed attempt before repairing any sidecar.
    checked = []
    for rid, srec in inflight.items():
        rdir = pdir / "rounds" / rid
        dpath = rdir / "dispatch.json"
        rpath = rdir / "result.json"
        drec = _read_runtime_json(dpath)
        res = _read_runtime_json(rpath)
        _check_round_identity(drec, project, rid, dpath)
        _check_round_identity(res, project, rid, rpath)
        _assert_round_scope(rdir, state, srec, drec, res)
        merged = _merge_dispatch_records(srec, drec)
        if merged is None:
            continue
        if res and _terminal_receipt(res):
            owner = _receipt_owner(merged, rid, require_sequence=False)
            result_owner = _receipt_owner(res, rid, require_sequence=False)
            if (owner is None or result_owner is None or _conflicting_run_ownership(merged, res)
                    or _conflicting_result_target(merged, res)):
                raise ValueError(f"Terminal result does not prove dispatch ownership for round {rid!r}.")
        checked.append((rid, srec, drec, res, merged))

    for rid, srec, drec, res, merged in checked:
        rdir = rounds / rid
        dpath = rdir / "dispatch.json"
        rpath = rdir / "result.json"
        tok = merged.get("run_token")
        # 1. Only a matching terminal result proves completion of the indexed attempt.
        if res and _terminal_receipt(res):
            if drec and drec.get("phase") != "finalized" and drec.get("run_token") == tok:
                drec["phase"] = "finalized"
                if res.get("turn_id"):
                    drec["target_turn_id"] = res["turn_id"]
                if write:
                    _write_json_atomic(dpath, drec)
            state["in_flight_rounds"].pop(rid, None)
            state["last_round"] = _last_round_summary(rid, rpath, res)
            dirty = True
            continue
        if merged.get("phase") == "finalized":
            # The finalized marker still fences redispatch while completion evidence is missing.
            continue

        # 2. Rejected dispatch.json -> remove from in_flight_rounds AND release rework token idempotently
        if merged.get("phase") == "rejected" and (merged.get("queued_message_id") or merged.get("target_turn_id")):
            # Older versions could leave a rejected sidecar carrying an actual acknowledgement.
            merged["phase"] = "queued_after_nonzero_exit"
            _restore_rework_reservation(state, merged)
            if write:
                _write_json_atomic(dpath, merged)
            dirty = True
        elif merged.get("phase") == "rejected":
            state["in_flight_rounds"].pop(rid, None)
            _release_rework_token_unlocked(state, merged.get("rework_batch_key"), tok)
            dirty = True
            continue

        # 3. Propagate richer dispatch.json fields (phase, queued_message_id, target_turn_id, checkpoint) to state.json
        if merged != srec:
            state["in_flight_rounds"][rid] = merged
            dirty = True

    # Reverification can update a finalized result after it left the in-flight
    # index. Complete an interrupted update of its project summary on recovery.
    last = state.get("last_round") or {}
    if last.get("round_id"):
        rdir = pdir / "rounds" / last["round_id"]
        latest = _read_runtime_json(rdir / "result.json")
        owner = _read_runtime_json(rdir / "dispatch.json") or {}
        _check_round_identity(latest, project, last["round_id"], rdir / "result.json")
        _check_round_identity(owner, project, last["round_id"], rdir / "dispatch.json")
        try:
            _check_last_round(last, rdir, owner, latest)
        except ValueError:
            # Leave inconsistent history for the lifecycle snapshot to diagnose.
            pass
        else:
            diagnostics = _result_error_projection(latest)
            projection = {key: value for key, value in diagnostics.items() if key in last}
            projection.update({key: latest[key] for key in ("report_updated", "delivery_status") if key in latest})
            for key, value in projection.items():
                if key not in last or last[key] != value:
                    last[key] = value
                    dirty = True
            if not write:
                # Missing diagnostics on a legacy summary are populated only in the preview.
                last.update(diagnostics)
    if dirty and write:
        _write_state_unlocked(bridges_dir, project, state)
    return dirty


def load_state(bridges_dir: Path, project: str, reconcile: bool = True) -> dict[str, Any]:
    with state_lock(bridges_dir, project):
        state = _read_state_unlocked(bridges_dir, project)
        if reconcile:
            reconcile_project_state_unlocked(bridges_dir, project, state)
        return state


def _allocate_free_round_id_unlocked(pdir: Path, state: dict[str, Any]) -> str:
    occupied = {_identifier_key(rid) for rid in state["in_flight_rounds"]}
    for tree in ("rounds", "archive"):
        directory = _round_parent(pdir, tree)
        if directory.exists():
            occupied.update(_identifier_key(entry.name) for entry in directory.iterdir())
    seq = int(state.get("round_seq", 0))
    while True:
        seq += 1
        candidate = f"round-{seq:03d}"
        if _identifier_key(candidate) not in occupied:
            state["round_seq"] = seq
            return candidate


def _sync_round_seq_from_explicit_id(state: dict[str, Any], round_id: str) -> None:
    m = ROUND_NUM_RE.match(round_id)
    if m:
        num = int(m.group(1))
        if num > int(state.get("round_seq", 0)):
            state["round_seq"] = num


# ---- Git Snapshot & Single-Read Report Digest Helpers ----


def _run_git(repo_path: Path, args: list[str]) -> Optional[str]:
    try:
        res = _run_readonly_probe(["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo_path), *args], 10.0)
        if res.returncode == 0:
            return res.stdout.strip()
    except DesktopTaskError:
        raise
    except Exception:
        pass
    return None


def capture_git_head(repo_path: Optional[str]) -> Optional[str]:
    if not repo_path or not os.path.isdir(repo_path):
        return None
    p = Path(repo_path)
    if _run_git(p, ["rev-parse", "--is-inside-work-tree"]) != "true":
        return None
    return _run_git(p, ["rev-parse", "HEAD"])


def capture_git_snapshot(repo_path: Optional[str], pre_head: Optional[str] = None) -> dict[str, Any]:
    if not repo_path or not os.path.isdir(repo_path):
        return {"is_git_repo": False}
    p = Path(repo_path)
    if _run_git(p, ["rev-parse", "--is-inside-work-tree"]) != "true":
        return {"is_git_repo": False}

    post_head = _run_git(p, ["rev-parse", "HEAD"])
    branch = _run_git(p, ["rev-parse", "--abbrev-ref", "HEAD"])
    status_short = _run_git(p, ["status", "--short"]) or ""
    unstaged_stat = _run_git(p, ["diff", "--stat"]) or ""
    staged_stat = _run_git(p, ["diff", "--cached", "--stat"]) or ""

    commits_added = ""
    commit_diff_stat = ""
    if pre_head and post_head and pre_head != post_head:
        commits_added = _run_git(p, ["log", "--oneline", f"{pre_head}..{post_head}"]) or ""
        commit_diff_stat = _run_git(p, ["diff", "--stat", f"{pre_head}..{post_head}"]) or ""

    return {
        "is_git_repo": True,
        "repo_path": str(p),
        "branch": branch,
        "pre_head": pre_head,
        "post_head": post_head,
        "commits_added": commits_added,
        "commit_diff_stat": commit_diff_stat,
        "status_short": status_short,
        "staged_diff_stat": staged_stat,
        "unstaged_diff_stat": unstaged_stat,
    }


def _has_visible_text(text: str) -> bool:
    """Require a visible Unicode letter, number, punctuation mark, or symbol."""
    # Hangul fillers, blank braille, and Egyptian hieroglyph blanks fall into L or S.
    blank_characters = "\u115f\u1160\u3164\uffa0\u2800\U00013441\U00013442"
    return any(ch not in blank_characters and unicodedata.category(ch)[0] in "LNPS" for ch in text)


def read_report_snapshot(path: Optional[Path]) -> tuple[dict[str, Any], Optional[str]]:
    """
    Single-read atomic snapshot of a report file so digest, non_empty, and preview ALWAYS match
    the exact same byte sequence!
    """
    if not path or not _check_path_type(path, directory=False, content=_is_content_path(path)):
        return {"exists": False, "size": 0, "non_empty": False, "sha256": None}, None
    try:
        raw = path.read_bytes()
    except OSError:
        return {"exists": False, "size": 0, "non_empty": False, "sha256": None}, None
    return _report_snapshot_from_bytes(raw)


def _report_snapshot_from_bytes(raw: bytes) -> tuple[dict[str, Any], str]:
    encoding = "utf-8"
    if raw.startswith((codecs.BOM_UTF32_BE, codecs.BOM_UTF32_LE)):
        encoding = "utf-32"
    elif raw.startswith((codecs.BOM_UTF16_BE, codecs.BOM_UTF16_LE)):
        encoding = "utf-16"
    try:
        text = raw.decode(encoding)
        content = text
    except UnicodeDecodeError:
        # Preserve decoding diagnostics in the preview without counting them as body text.
        text = raw.decode(encoding, errors="replace")
        content = raw.decode(encoding, errors="ignore")
    digest = {
        "exists": True,
        "size": len(raw),
        "non_empty": _has_visible_text(content),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    return digest, text


def stat_file_digest(path: Optional[Path]) -> dict[str, Any]:
    digest, _ = read_report_snapshot(path)
    return digest


# ---- O(N) Chunk-List JSONL Line Reader ----


class ChunkLineSplitter:
    """True O(N) line splitter: scans newlines only inside newly fed chunks and joins once per line."""

    def __init__(self, max_line_bytes: Optional[int] = None) -> None:
        self._parts: list[bytes] = []
        self._partial_len: int = 0
        self._max_line_bytes = max_line_bytes

    def clear(self) -> None:
        self._parts.clear()
        self._partial_len = 0

    def feed_with_lengths(self, data: bytes) -> Iterator[tuple[bytes, int]]:
        """Yield `(raw_line_without_nl, total_raw_bytes_consumed_including_nl)` in O(N)."""
        if not data:
            return
        pos = 0
        n = len(data)
        while pos < n:
            nl = data.find(b"\n", pos)
            if nl == -1:
                if self._max_line_bytes is not None and self._partial_len + n - pos >= self._max_line_bytes:
                    raise ValueError("Rollout line exceeds the observation limit.")
                rem = data[pos:]
                self._parts.append(rem)
                self._partial_len += len(rem)
                return
            seg_len = nl - pos
            consumed = self._partial_len + seg_len + 1
            if self._max_line_bytes is not None and consumed > self._max_line_bytes:
                raise ValueError("Rollout line exceeds the observation limit.")
            if self._parts:
                self._parts.append(data[pos:nl])
                line = b"".join(self._parts)
                self._parts.clear()
                self._partial_len = 0
            else:
                line = data[pos:nl]
            yield line, consumed
            pos = nl + 1

    def feed(self, data: bytes) -> Iterator[bytes]:
        for line, _ in self.feed_with_lengths(data):
            yield line


# ---- Antigravity Sidebar Status ----


class _NoSidebarRedirects(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_SIDEBAR_LEASE_LIMIT = 64 * 1024
_SIDEBAR_SCAN_LIMIT = 4096
_SidebarLease = int | dict[str, int]


def _is_lease_alive(entry: Any, *, deadline: Optional[float] = None) -> bool:
    pid = entry.get("pid") if isinstance(entry, dict) else entry
    origin_ppid = entry.get("ppid") if isinstance(entry, dict) else None
    if type(pid) is not int or not 0 < pid <= 2**31 - 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    if type(origin_ppid) is int and 1 < origin_ppid <= 2**31 - 1:
        try:
            os.kill(origin_ppid, 0)
        except ProcessLookupError:
            timeout = 1.0 if deadline is None else min(1.0, deadline - time.monotonic())
            if timeout <= 0:
                return True
            try:
                parent = subprocess.run(
                    ["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, check=True, timeout=timeout,
                )
                return parent.stdout.strip() != b"1"
            except (OSError, subprocess.SubprocessError):
                pass
        except OSError:
            pass
    return True


def _read_sidebar_leases(name: str, directory: int) -> Optional[dict[str, Any]]:
    raw, info = _read_config_file(directory, name, _SIDEBAR_LEASE_LIMIT)
    if info is None:
        return None
    leases = _strict_json(raw.decode("utf-8"))
    if not isinstance(leases, dict):
        raise ValueError("Expected a sidebar badge lease object.")
    return leases


def _live_sidebar_leases(leases: dict[str, Any], *, deadline: Optional[float] = None) -> dict[str, _SidebarLease]:
    return {token: entry for token, entry in leases.items() if _is_lease_alive(entry, deadline=deadline)}


def _save_sidebar_leases(path: Path, leases: dict[str, _SidebarLease], chain: list[int]) -> None:
    if leases:
        _write_json_atomic(path, leases, directory_chain=chain)
    else:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path.name, dir_fd=chain[-1])
            os.fsync(chain[-1])


def _sidebar_lease_checks(root: Path, *, apply: bool = False) -> list[dict[str, Any]]:
    folder = root / ".sidebar_badges"
    rows = []
    chain: list[int] = []
    try:
        with _config_directory(
            folder / "lease.json", directory_chain=chain,
        ) as directory, os.scandir(directory) as entries:
            names = sorted(entry.name for entry in itertools.islice(entries, _SIDEBAR_SCAN_LIMIT)
                           if re.fullmatch(r"[0-9a-f]{64}[.]json", entry.name))
            deadline = time.monotonic() + 3.0
            for name in names:
                if time.monotonic() >= deadline:
                    break
                path = folder / name
                row = {"kind": "sidebar_badges", "lease_path": str(path), "status": "stale", "mutated": False,
                       "reason": "Stale or empty sidebar badge lease file."}
                try:
                    leases = _read_sidebar_leases(name, directory)
                    if leases is None or (leases and _live_sidebar_leases(leases, deadline=deadline) == leases):
                        continue
                    if apply:
                        with _file_lock(path.with_suffix(".lock"), create=True, nonblocking=True, dir_fd=directory):
                            leases = _read_sidebar_leases(name, directory)
                            if leases is None:
                                continue
                            live = _live_sidebar_leases(leases, deadline=deadline)
                            if live and live == leases:
                                continue
                            _save_sidebar_leases(path, live, chain)
                            row.update(status="pruned", mutated=True)
                    rows.append(row)
                except BlockingIOError:
                    row.update(status="busy", reason="Sidebar badge lease lock is held.")
                    rows.append(row)
                except (OSError, ValueError, RecursionError):
                    continue
    except (OSError, ValueError):
        pass
    return rows


class _SidebarBadge:
    def __init__(self, root: Path, address: str, csrf: str, conversation_id: str) -> None:
        self.url = f"http://{address}/product.v1.ConversationService/"
        self.csrf = csrf
        self.conversation_id = conversation_id
        self.directory = root / ".sidebar_badges"
        key = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()
        self.lock_path = self.directory / f"{key}.lock"
        self.lease_path = self.directory / f"{key}.json"
        self.lease_token = uuid.uuid4().hex
        self.exit_code = 1
        self.finished = threading.Event()
        self.worker = threading.Thread(target=self._manage_lease, daemon=True)
        self.opener = request.build_opener(request.ProxyHandler({}), _NoSidebarRedirects())

    def begin(self) -> None:
        with contextlib.suppress(Exception):
            self.worker.start()

    def finish(self) -> None:
        self.finished.set()
        if self.worker.ident is not None:
            # Responsive loopback peers can clear the badge before return. Never wait
            # out a stalled HTTP request or lease lock on the command's exit path.
            self.worker.join(_SIDEBAR_FINISH_GRACE)
            # Give a user cancellation already in progress one request timeout to
            # restore the clean title, including a signal delivered during the first join.
            if self.worker.is_alive() and self.exit_code in (130, 143):
                self.worker.join(_SIDEBAR_REQUEST_TIMEOUT)

    def _post(self, method: str, **payload: Any) -> Any:
        body = json.dumps({"conversationId": self.conversation_id, **payload}).encode("utf-8")
        req = request.Request(self.url + method, data=body, headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": self.csrf,
        })
        with self.opener.open(req, timeout=_SIDEBAR_REQUEST_TIMEOUT) as response:
            if method == "GetConversation":
                data = response.read(_SIDEBAR_RESPONSE_LIMIT + 1)
                if len(data) <= _SIDEBAR_RESPONSE_LIMIT:
                    return json.loads(data)

    def _set_prefix(self, *, running: bool, entering: bool = False) -> None:
        conversation = self._post("GetConversation")
        if not isinstance(conversation, dict):
            return
        annotations = conversation.get("annotations")
        if not isinstance(annotations, dict):
            wrapped = conversation.get("conversation")
            annotations = wrapped.get("annotations") if isinstance(wrapped, dict) else None
        title = annotations.get("title") if isinstance(annotations, dict) else None
        if not isinstance(title, str):
            return
        if entering and self.finished.is_set():
            return
        base = title
        while base.startswith((SIDEBAR_BADGE_RUNNING, SIDEBAR_BADGE_ERROR, SIDEBAR_BADGE_QUESTION)):
            base = base[2:]
        if not base.strip():
            return
        prefix = SIDEBAR_BADGE_RUNNING if running else (
            SIDEBAR_BADGE_QUESTION if self.exit_code in (EXIT_QUESTION_PENDING, EXIT_LOOP_LIMIT) else
            SIDEBAR_BADGE_ERROR if 1 <= self.exit_code <= 8 else ""
        )
        if prefix + base != title:
            self._post("UpdateConversation", annotations={"title": prefix + base})
            if prefix == SIDEBAR_BADGE_ERROR and self.exit_code in (130, 143):
                self._set_prefix(running=False)

    def _live_leases(self, chain: list[int]) -> dict[str, _SidebarLease]:
        leases = _read_sidebar_leases(self.lease_path.name, chain[-1])
        if leases is None:
            return {}
        live = _live_sidebar_leases(leases, deadline=time.monotonic() + 3.0)
        if live != leases or not live:
            _save_sidebar_leases(self.lease_path, live, chain)
        return live

    @contextlib.contextmanager
    def _lease_lock(self) -> Iterator[list[int]]:
        chain: list[int] = []
        with _config_directory(self.lease_path, directory_chain=chain) as directory:
            with _file_lock(self.lock_path, create=True, dir_fd=directory):
                yield chain

    def _manage_lease(self) -> None:
        registered = False
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True)
            with self._lease_lock() as chain:
                if self.finished.is_set():
                    return
                leases = self._live_leases(chain)
                leases[self.lease_token] = {"pid": os.getpid(), "ppid": os.getppid()}
                registered = True  # An atomic write can fail after publishing the lease.
                _save_sidebar_leases(self.lease_path, leases, chain)
                self._set_prefix(running=True, entering=True)
        except Exception:
            pass
        finally:
            if registered:
                self.finished.wait()
                with contextlib.suppress(Exception), self._lease_lock() as chain:
                    leases = self._live_leases(chain)
                    leases.pop(self.lease_token, None)
                    _save_sidebar_leases(self.lease_path, leases, chain)
                    self._set_prefix(running=bool(leases))


def _exit_on_signal(signum: int, _frame: Any) -> None:
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def _sidebar_badge_wait(args: argparse.Namespace, deadline: Optional[float]) -> Iterator[Optional[_SidebarBadge]]:
    badge = None
    if deadline is None and not getattr(args, "no_sidebar_badge", False):
        setting = os.environ.get("CODEX_BRIDGE_SIDEBAR_BADGE", "").strip().casefold()
        address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
        cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
        endpoint = re.fullmatch(r"(127[.]0[.]0[.]1|localhost|\[::1\]):([0-9]{1,5})", address, re.IGNORECASE | re.ASCII)
        if setting not in {"0", "false", "no", "off"} and csrf and cid and endpoint:
            host, port = endpoint.groups()
            if 0 < int(port) < 65536:
                # Pin localhost to loopback even if the system's name resolution is overridden.
                host = "127.0.0.1" if host.lower() == "localhost" else host
                with contextlib.suppress(Exception):
                    badge = _SidebarBadge(args.bridges_dir, f"{host}:{port}", csrf, cid)
    if badge is None:
        yield None
        return

    finishing = False
    deferred_exit = None

    def on_cancel(signum: int, frame: Any) -> None:
        nonlocal deferred_exit
        if not finishing:
            _exit_on_signal(signum, frame)
        deferred_exit = badge.exit_code = 128 + signum

    with contextlib.ExitStack() as cleanup:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(sig, on_cancel)
                cleanup.callback(signal.signal, sig, previous)
        try:
            yield badge
        except KeyboardInterrupt:
            badge.exit_code = 130
            raise
        except SystemExit as exc:
            badge.exit_code = exc.code if isinstance(exc.code, int) else 1
            raise
        finally:
            finishing = True
            with contextlib.suppress(Exception):
                badge.finish()
            if deferred_exit is not None:
                raise SystemExit(deferred_exit)


# ---- Rollout Event Parsing, Pre-Offset State Recovery & kqueue Watcher ----


_ROLLOUT_EVENT_ALIASES = {"turn_started": "task_started", "turn_complete": "task_complete"}
_TIMING_TIMESTAMP_RE = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2})"
    r"(?::([0-9]{2})(?:[.,]([0-9]+))?)?([Zz]|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)"
)


def _rollout_event_type(value: Any) -> Optional[str]:
    return _ROLLOUT_EVENT_ALIASES.get(value, value) if isinstance(value, str) else None


_ERROR_KINDS = {
    "auth": ("daybreak_red_strong_session_required", "strong_session_required", "access_program_not_enabled"),
    "spend_limit": ("gateway_spend_limit_exceeded", "api_key_spend_limit_exceeded", "project_spend_limit_exceeded",
                    "organization_spend_limit_exceeded", "spend_limit"),
    "rate_limit": ("rate_limit_exceeded", "rate_limit", "slow_down"),
    "usage_limit": ("usage_limit_exceeded", "usage_limit", "insufficient_quota"),
    "session_budget": ("session_budget_exceeded",),
    "context_window": ("context_window_exceeded",),
    "policy": ("cyber_policy", "bio_policy", "misalignment_policy_violation", "inference_hook_denied",
               "too_many_denials", "policy_capacity_unavailable", "policy_violation"),
    "transport": ("http_connection_failed", "response_stream_connection_failed",
                  "response_stream_disconnected", "response_too_many_failed_attempts"),
}
_NON_TERMINAL_ERROR_CODES = frozenset({"active_turn_not_steerable"})
_ERROR_KIND_BY_CODE = {code: kind for kind, codes in _ERROR_KINDS.items() for code in codes}
_HTTP_STATUS_KEYS = ("httpStatusCode", "http_status_code")
_ERROR_DETAIL_KEYS = ("additional_details", "additionalDetails")
_ERROR_SUMMARY_KEYS = ("error_code", "error_http_status", "error_limit_kind")
_ERROR_TEXT_KEYS = ("error_message", "error_additional_details")
_STATUS_ERROR_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_PRIVATE_KEY_BLOCK = re.compile(
    r"(?is)-----BEGIN (?P<label>(?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?)-----"
    r".*?(?:-----END (?P=label)-----|$)"
)
_ERROR_REDACTIONS = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[a-z0-9._~+/=-]+"
    r"|\b(?:sk-[a-z0-9_-]{8,}|gh[pousr]_[a-z0-9_]{8,}|github_pat_[a-z0-9_]{8,}|xox[baprs]-[a-z0-9-]{20,}|AKIA[A-Z0-9]{16})\b"
    r"|\b(?:api[ _-]?key|(?:access|refresh|auth)[ _-]?token|token|password|secret|authorization)"
    r"[\"']?\s*[:=]\s*(?:(?:bearer|basic)\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;\]}]+)"
    r"|(?<![\w])(?:/(?:Users|home)/[^\s\"'<>]+|/(?:root|var/root)(?:/[^\s\"'<>]*)?"
    r"|[A-Z]:[\\/](?:Users|Documents and Settings)[\\/][^\s\"'<>]+)"
    r"|(?<![\w.%+-])[\w.%+-]+@[\w.-]+\.[a-z]{2,}\b"
)


def _error_code_key(code: Optional[str]) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", code or "").lower()


def _nonempty_text(value: Any) -> Optional[str]:
    return value.strip() or None if isinstance(value, str) else None


def _redact_error_text(value: str, byte_limit: int, *, one_line: bool = False) -> Optional[str]:
    if one_line:
        value = " ".join(value.split())
    value = "".join(" " if char.isspace() else char for char in value
                    if char.isspace() or unicodedata.category(char) not in ("Cc", "Cf", "Cs"))
    value = _ERROR_REDACTIONS.sub("[redacted]", _PRIVATE_KEY_BLOCK.sub("[redacted]", value)).strip()
    if not value.replace("[redacted]", "").strip():
        return None
    encoded = value.encode("utf-8")
    if len(encoded) > byte_limit:
        suffix = "..." if one_line else ""
        return encoded[:byte_limit - len(suffix)].decode("utf-8", errors="ignore").rstrip() + suffix
    return value


def _error_variant(value: Any) -> tuple[Optional[str], dict[str, Any]]:
    if isinstance(value, dict):
        if "type" in value and set(value) <= {"type", *_HTTP_STATUS_KEYS, "status"}:
            return _nonempty_text(value["type"]), value
        if len(value) == 1:
            tag, body = next(iter(value.items()))
            return _nonempty_text(tag), body if isinstance(body, dict) else {}
        return None, {}
    return _nonempty_text(value), {}


def _valid_http_status(value: Any) -> bool:
    return type(value) is int and 100 <= value <= 599


def _decode_turn_error(error: Any) -> dict[str, Any]:
    fields = dict.fromkeys((*_ERROR_SUMMARY_KEYS, *_ERROR_TEXT_KEYS))
    if isinstance(error, str):
        fields["error_message"] = _nonempty_text(error)
    elif isinstance(error, dict) and error:
        info = error.get("codex_error_info")
        legacy = info
        if isinstance(info, dict):
            legacy = _nonempty_text(info.get("type")) or next(
                (key for key in info if _nonempty_text(key)), None,
            )
        variants = [_error_variant(error[key]) for key in ("codex_error_info", "codexErrorInfo") if key in error]
        tags = [tag for tag, _ in variants]
        code = (_nonempty_text(legacy) or next((tag for tag in tags if tag), None)
                or _nonempty_text(error.get("code")) or _nonempty_text(error.get("type")))
        fields["error_code"] = code
        if not tags or (all(tags) and len({_error_code_key(tag) for tag in tags}) == 1):
            kind = _ERROR_KIND_BY_CODE.get(_error_code_key(tags[0] if tags else code))
            fields["error_limit_kind"] = kind
            variant_status_keys = (*_HTTP_STATUS_KEYS, "status") if kind == "transport" else _HTTP_STATUS_KEYS
            statuses = [error[key] for key in _HTTP_STATUS_KEYS if key in error]
            statuses.extend(body[key] for _, body in variants for key in variant_status_keys if key in body)
            if statuses and all(_valid_http_status(value) and value == statuses[0] for value in statuses):
                fields["error_http_status"] = statuses[0]
        details = [error[key] for key in _ERROR_DETAIL_KEYS if key in error]
        if details and all(isinstance(value, str) and value == details[0] for value in details):
            fields["error_additional_details"] = _redact_error_text(details[0], 1024)
        message = error.get("message")
        if isinstance(message, str) and message.strip():
            fields["error_message"] = message
        elif code is None:
            # Keep the historical fallback without treating the new detail field as a message.
            fields["error_message"] = json.dumps(
                {key: value for key, value in error.items() if key not in _ERROR_DETAIL_KEYS}, separators=(",", ":"),
            )
    elif error:
        fields["error_message"] = json.dumps(error, separators=(",", ":"))
    return fields


def _extract_task_error(payload: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    fields = _decode_turn_error(payload.get("error"))
    return fields["error_code"], fields["error_message"]


def _task_completion_status(payload: dict[str, Any]) -> str:
    return "task_error" if any(_extract_task_error(payload)) else "task_complete"


def _parse_timing_timestamp(value: Any) -> Optional[dt.datetime]:
    if not isinstance(value, str):
        return None
    match = _TIMING_TIMESTAMP_RE.fullmatch(value)
    if match is None:
        return None
    clock, seconds, fraction, zone = match.groups()
    clock += ":" + (seconds or "00")
    if fraction:
        # Normalize for Python 3.10 while keeping the original stamp in the receipt.
        clock += "." + fraction[:6].ljust(6, "0")
    zone = "+0000" if zone in ("Z", "z") else zone.replace(":", "")
    try:
        return dt.datetime.fromisoformat(f"{clock}{zone[:3]}:{zone[3:] or '00'}")
    except ValueError:
        return None


def _rollout_timestamp(iso_timestamp: Any, epoch: Any) -> Optional[str]:
    if _parse_timing_timestamp(iso_timestamp) is not None:
        return iso_timestamp
    if type(epoch) not in (int, float):
        return None
    try:
        return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _rollout_turn_trigger(payload: dict[str, Any]) -> Optional[str]:
    attribution = payload.get("turn_attribution")
    trigger = attribution.get("turn_trigger") if isinstance(attribution, dict) else None
    if isinstance(trigger, str) and 0 < len(trigger) <= 64 and trigger.isprintable() and trigger.strip():
        return trigger
    return None


def _client_turn_values(payload: dict[str, Any]) -> tuple[Any, ...]:
    attribution = payload.get("turn_attribution")
    sources = (payload, attribution) if isinstance(attribution, dict) else (payload,)
    return tuple(source[key] for source in sources for key in ("client_turn_id", "clientTurnId")
                 if source.get(key) is not None)


def _consistent_client_turn_id(values: tuple[Any, ...]) -> Optional[str]:
    if not values:
        return None
    first = values[0]
    if (isinstance(first, str) and len(first) <= 256 and _bounded_utf8(first, 4 * 256)
            and all(isinstance(value, str) and value == first for value in values)):
        return first
    return None


def _extract_client_turn_id(payload: dict[str, Any]) -> Optional[str]:
    return _consistent_client_turn_id(_client_turn_values(payload))


def _merge_client_turn_ids(prior: tuple[Optional[str], ...], payload: dict[str, Any]) -> tuple[Optional[str], ...]:
    # An empty tuple means absent. A single None records inconsistent or invalid evidence.
    values = (*prior, *_client_turn_values(payload))
    return (_consistent_client_turn_id(values),) if values else ()


def _stored_client_turn_ids(raw: Any) -> dict[str, tuple[Optional[str], ...]]:
    if not isinstance(raw, dict):
        return {}
    return {turn: (_consistent_client_turn_id((value,)),) for turn, value in raw.items() if isinstance(turn, str)}


def _strict_rollout_object(line: bytes) -> dict[str, Any]:
    return _typed_rollout_object(_strict_json(line.decode("utf-8")))


def _typed_rollout_object(obj: Any) -> dict[str, Any]:
    if (not isinstance(obj, dict) or not isinstance(obj.get("type"), str) or not obj["type"]
            or not isinstance(obj.get("payload"), dict)):
        raise ValueError("Expected a typed rollout record.")
    if obj["type"] == "event_msg":
        payload = obj["payload"]
        event = _rollout_event_type(payload.get("type"))
        if not event or not event.strip():
            raise ValueError("Expected a typed rollout event.")
        turn = payload.get("turn_id")
        if (event == "task_started" or event in _ROLLOUT_TERMINAL_EVENTS) and turn is not None and not isinstance(turn, str):
            raise ValueError("Expected a rollout turn ID.")
    return obj


_UNREADABLE_ROLLOUT_RECORD = object()


def _followed_rollout_object(line: bytes, *, strict: bool) -> Any:
    try:
        return _strict_rollout_object(line) if strict else json.loads(line.strip().decode("utf-8", errors="replace"))
    except (ValueError, RecursionError) as exc:
        if strict:
            raise _RolloutFormatError("mixed_history") from exc
        return _UNREADABLE_ROLLOUT_RECORD


class _OversizedRolloutRecord:
    def __init__(self, *, skip_tool_output: bool = False) -> None:
        self.skeleton = _question_wire().OversizedRolloutSkeleton(skip_tool_output=skip_tool_output)

    def feed(self, data: bytes) -> None:
        self.skeleton.feed(data)

    def finish(self) -> dict[str, Any]:
        obj = _typed_rollout_object(self.skeleton.finish())
        kind, payload = obj["type"], obj["payload"]
        payload_type = payload.get("type")
        event = _rollout_event_type(payload_type)
        # Never let a skeleton substitute for data used by turn correlation or accounting.
        if (kind in ("session_meta", "event_msg", "compacted", "turn_context", "token_usage_record")
                or event == "task_started" or event in _ROLLOUT_TERMINAL_EVENTS
                or (kind == "response_item" and payload_type == "message" and payload.get("role") == "user")):
            raise ValueError("Oversized rollout record may carry lifecycle or correlation evidence.")
        return obj


def _audit_rollout_lines(
    chunks: Iterator[bytes], *, first: bool = True, skip_tool_output: bool = False,
) -> Iterator[tuple[bytes | _OversizedRolloutRecord, int]]:
    """Frame physical lines while retaining original lengths, including the newline."""
    parts: list[bytes] = []
    size = 0
    oversized = None
    for chunk in chunks:
        pos = 0
        while pos < len(chunk):
            newline = chunk.find(b"\n", pos)
            end = len(chunk) if newline == -1 else newline
            part = chunk[pos:end]
            size += len(part)
            if oversized is None and size >= APP_SERVER_LINE_LIMIT:
                if first:
                    raise ValueError("The first rollout line exceeds the observation limit.")
                oversized = _OversizedRolloutRecord(skip_tool_output=skip_tool_output)
                for prior in parts:
                    oversized.feed(prior)
                parts.clear()
            if oversized is not None:
                oversized.feed(part)
            else:
                parts.append(part)
            if newline == -1:
                break
            yield oversized if oversized is not None else b"".join(parts), size + 1
            parts.clear()
            size, first, oversized = 0, False, None
            pos = newline + 1


def _snapshot_rollout_chunks(
    fd: int, limit: int, deadline: Optional[float], *, start: int = 0,
) -> Iterator[bytes]:
    offset = start
    while offset < limit:
        if deadline is not None:
            _relay_wait_budget(deadline, 0.0)
        chunk = os.pread(fd, min(131072, limit - offset), offset)
        if not chunk:
            raise OSError("Rollout was truncated during the scan.")
        offset += len(chunk)
        yield chunk


def _snapshot_rollout_records(
    fd: int, limit: int, *, strict: bool, deadline: Optional[float], expected_thread: Optional[str],
    record_limit: Optional[int] = None,
) -> Iterator[tuple[int, int, dict[str, Any], Optional[bytes]]]:
    chunks = _snapshot_rollout_chunks(fd, limit, deadline)
    if record_limit is not None:
        strict = True
        lines = _audit_rollout_lines(chunks)
    else:
        splitter = ChunkLineSplitter()
        lines = (record for chunk in chunks for record in splitter.feed_with_lengths(chunk))
    line_offset = 0
    for record, length in lines:
        if record_limit is not None:
            _relay_wait_budget(deadline, 0.0)
            record_limit -= 1
            if record_limit < 0:
                raise ValueError("Rollout replay exceeded the record limit.")
        offset, line_offset = line_offset, line_offset + length
        line = record if isinstance(record, bytes) else None
        if line is not None and not strict and not any(event in line for event in (
            b"task_started", b"turn_started", b"task_complete", b"turn_complete", b"turn_aborted", b"\\u",
        )):
            continue
        try:
            if isinstance(record, _OversizedRolloutRecord):
                obj = record.finish()
            else:
                obj = _strict_rollout_object(record) if strict else json.loads(record.decode("utf-8", errors="replace"))
        except (ValueError, RecursionError) as exc:
            if strict:
                raise ValueError(f"Malformed rollout JSON at byte {offset}.") from exc
            continue
        if not isinstance(obj, dict):
            continue
        kind = obj.get("type")
        if expected_thread is not None:
            if offset == 0 and kind != "session_meta":
                raise _RolloutFormatError("session_mismatch")
            _require_rollout_session(obj, expected_thread)
        yield offset, line_offset, obj, line
    if strict and line_offset != limit:
        raise OSError("Rollout changed at the captured line boundary during the scan.")
    if record_limit is not None:
        _relay_wait_budget(deadline, 0.0)


def _require_rollout_session(obj: Any, thread: str, raw: Optional[bytes] = None) -> Any:
    if raw is not None and (b"session_meta" in raw or b"\\u" in raw):
        # A lenient decoder can hide duplicate type fields. When the record
        # could encode a session declaration, validate its original JSON.
        try:
            obj = _strict_json(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise _RolloutFormatError("session_mismatch") from None
    if isinstance(obj, dict) and obj.get("type") == "session_meta":
        if not _question_wire().session_header_matches(obj, thread):
            raise _RolloutFormatError("session_mismatch")
    return obj


def _skipped_question_calls(obj: dict[str, Any], thread: str, *, oversized: bool) -> Optional[Iterable[str]]:
    """Classify skipped call, projection, or reply evidence without retaining question bodies."""
    wire = _question_wire()
    payload = obj["payload"]
    kind, event = obj["type"], payload.get("type")
    if kind == "response_item" and event == "function_call":
        # An oversized skeleton retains the call ID and can omit the tool name.
        if oversized or payload.get("name") in (wire.ASYNC_TOOL, "request_user_input"):
            call = payload.get("call_id")
            if wire.call_id_valid(call) and wire.question_record_owner(obj, thread)[0]:
                return (call,)
        return ()
    if not (
        kind == "response_item" and event == "message" and payload.get("role") in ("user", "developer")
        or kind == "event_msg" and event in ("item_completed", "user_message")
    ):
        return ()
    if oversized:
        return None  # A skeleton cannot prove the item or reply's contents.
    if not wire.question_record_owner(obj, thread)[0]:
        return ()
    item = payload.get("item") if event == "item_completed" else None
    if isinstance(item, dict) and item.get("type") == "AgentMessage" and item.get("delivery") == "async":
        call = item.get("id")
        return (call,) if wire.call_id_valid(call) else ()
    _, reply = wire.question_message(obj)
    return None if reply.uncertain else reply.calls


def _validate_rollout_session_range(
    fd: int, start: int, end: int, thread: str, *, survey_questions: bool = False, deadline: Optional[float] = None,
) -> tuple[int, Optional[set[str]]]:
    """Validate session identity and optionally collect skipped question call IDs."""
    if end <= start:
        return 0, set()
    before = os.fstat(fd)
    cursor = start
    records = 0
    calls: Optional[set[str]] = set()
    # Passive watch may skip an arbitrarily long history. Bound memory per
    # line, while using the caller's verified byte range as the scan boundary.
    chunks = _snapshot_rollout_chunks(fd, end, deadline, start=start)
    try:
        for record, length in _audit_rollout_lines(chunks, first=False, skip_tool_output=True):
            if survey_questions:
                records += 1
            oversized = isinstance(record, _OversizedRolloutRecord)
            if oversized:
                obj = _require_rollout_session(record.skeleton.finish(), thread)
            else:
                obj = _require_rollout_session(None, thread, record)
            if survey_questions and calls is not None:
                try:
                    obj = _strict_rollout_object(record) if obj is None and not oversized else _typed_rollout_object(obj)
                    observed = _skipped_question_calls(obj, thread, oversized=oversized)
                except (ValueError, RecursionError):
                    observed = None
                if observed is None:
                    calls = None
                else:
                    calls.update(observed)
                    if len(calls) > _MAX_ROLLOUT_QUESTIONS:
                        calls = None
            cursor += length
    except (ValueError, RecursionError, OSError) as exc:
        raise _RolloutFormatError("unavailable") from exc
    after = os.fstat(fd)
    if cursor != end or after.st_size < before.st_size or (
        after.st_size == before.st_size and _file_identity(after) != _file_identity(before)
    ):
        raise _RolloutFormatError("unavailable")
    return records, calls


def _rollout_turn_events(
    fd: int, limit: int, *, strict: bool = False, deadline: Optional[float] = None,
    expected_thread: Optional[str] = None, record_limit: Optional[int] = None,
) -> Iterator[tuple[int, dict[str, Any], str, bytes]]:
    """Stream complete lifecycle events in a fixed prefix of an open rollout."""
    for offset, _, obj, line in _snapshot_rollout_records(
        fd, limit, strict=strict or expected_thread is not None, deadline=deadline, expected_thread=expected_thread,
        record_limit=record_limit,
    ):
        if obj.get("type") != "event_msg":
            continue
        payload = obj.get("payload")
        event = _rollout_event_type(payload.get("type")) if isinstance(payload, dict) else None
        if event == "task_started" or event in _ROLLOUT_TERMINAL_EVENTS:
            assert line is not None
            yield offset, obj, event, line


_ROLLOUT_OBSERVATIONS = {
    "plain": (None, "Plaintext rollout is observable.", ""),
    "plain_with_compressed_twin": (None, "Verified plaintext rollout has a compressed twin.", ""),
    "paginated_with_plaintext": (None, "Paginated thread has a verified plaintext rollout.", ""),
    "compressed_readonly": (
        None, "The compressed rollout is readable as a verified snapshot.",
        "Open or continue this chat in Codex Desktop to restore plaintext before dispatch or live watch.",
    ),
    "compressed_only": (
        "rollout_compressed_only", "The bound thread has only a compressed rollout.",
        "Codex may compress cold chats after 7 days. Open or continue the chat in Codex Desktop to restore plaintext, "
        "or use bridge.py archive --direct for an idle chat with a verifiable compressed rollout.",
    ),
    "mixed_history": (
        "rollout_mixed_history", "The plaintext twin does not prove the required history range.",
        "Recheck the thread in Desktop and wait for a verified plaintext history.",
    ),
    "paginated_only": (
        "rollout_paginated_only", "The bound thread uses paginated history without a plaintext rollout.",
        "Use a thread with a verified plaintext rollout or recheck after Codex materializes one.",
    ),
    "session_mismatch": (
        "rollout_session_mismatch", "The rollout contains an invalid or mismatched session header.",
        "Verify the bound thread and its rollout before resuming.",
    ),
    "unavailable": (
        "rollout_history_unavailable", "The bound rollout could not be verified.",
        "Verify the bound thread and selected Codex home in Desktop, then recheck status.",
    ),
}


@dataclass(frozen=True)
class _PlaintextStorage:
    paginated: bool = False
    compressed_twin: bool = False

    @property
    def state(self) -> str:
        if self.paginated:
            return "paginated_with_plaintext"
        return "plain_with_compressed_twin" if self.compressed_twin else "plain"


def _rollout_observation(state: str) -> dict[str, Any]:
    reason, detail, hint = _ROLLOUT_OBSERVATIONS[state]
    backend = "zstd_jsonl" if state == "compressed_readonly" else "plaintext_jsonl"
    return {"backend": backend if reason is None else None, "state": state,
            "reason": reason, "detail": detail, "hint": hint}


def _plaintext_rollout_path(path: Path) -> Path:
    return path.with_suffix("") if path.name.endswith(".jsonl.zst") else path


def _rollout_lstat(path: Path) -> os.stat_result:
    checked = _platform_path(path.absolute())
    try:
        with _desktop_parent_fd(Path(checked.anchor), checked) as parent:
            return os.stat(checked.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise OSError(f"Rollout path could not be checked: {path} ({exc})") from exc


def _compressed_twin(path: Path) -> Optional[os.stat_result]:
    if not path.name.endswith(".jsonl"):
        return None
    try:
        twin = _rollout_lstat(path.with_suffix(".jsonl.zst"))
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(twin.st_mode):
        raise _RolloutFormatError("unavailable")
    return twin


def _has_zstd_magic(fd: int) -> bool:
    magic = os.pread(fd, 4, 0)
    return magic == b"\x28\xb5\x2f\xfd" or (
        len(magic) == 4 and magic[0] & 0xf0 == 0x50 and magic[1:] == b"\x2a\x4d\x18"
    )


def _reject_compressed_bytes(path: Path, fd: int) -> None:
    if _has_zstd_magic(fd):
        raise _RolloutFormatError("mixed_history" if _compressed_twin(path) is not None else "compressed_only")


def _rollout_header(fd: int) -> Optional[dict[str, Any]]:
    raw = os.pread(fd, 65536, 0)
    if b"\n" not in raw and len(raw) == 65536:
        raw = os.pread(fd, APP_SERVER_LINE_LIMIT, 0)
    line, sep, _ = raw.partition(b"\n")
    if sep:
        try:
            kind, payload, _ = _direct_rollout_record(line + sep)
        except (ValueError, RecursionError):
            return None
        if kind == "session_meta":
            return payload
    return None


# Run both decoders behind the same pipe budget. In-process reads could hang
# on long sequences of skippable frames, even with a bounded output buffer.
_ZSTD_STDLIB = """
import sys
from compression.zstd import ZstdDecompressor

decoder = None
while chunk := sys.stdin.buffer.read(65536):
    while chunk or not decoder.needs_input:
        decoder = decoder or ZstdDecompressor()
        sys.stdout.buffer.write(decoder.decompress(chunk, max_length=65536))
        chunk = b""
        if decoder.eof:
            chunk = decoder.unused_data
            decoder = None
            if not chunk:
                break
if decoder is not None:
    sys.exit(1)
"""


def _zstd_command() -> list[str]:
    if sys.version_info >= (3, 14):
        try:
            from compression.zstd import ZstdDecompressor
        except ImportError:
            pass
        else:
            return [sys.executable, "-I", "-S", "-B", "-c", _ZSTD_STDLIB]
    for name in (shutil.which("zstd"), "/opt/homebrew/bin/zstd", "/usr/local/bin/zstd"):
        binary = _executable_path(Path(name)) if name else None
        if binary:
            return [str(binary), "-dc"]
    raise _RolloutFormatError("compressed_only")


def _decode_zstd(fd: int, output: BinaryIO, deadline: float) -> int:
    deadline = min(deadline, time.monotonic() + _RECONCILE_SECONDS)

    def remaining() -> float:
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise _RolloutFormatError("compressed_only")
        return budget

    remaining()
    child = subprocess.Popen(_zstd_command(), stdin=fd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             start_new_session=True, bufsize=0)
    total = 0
    try:
        assert child.stdout is not None
        pipe = child.stdout.fileno()
        os.set_blocking(pipe, False)
        while select.select([pipe], [], [], remaining())[0]:
            chunk = os.read(pipe, min(131072, _RECONCILE_ROLLOUT_BYTES - total + 1))
            if not chunk:
                if child.wait(timeout=remaining()) != 0:
                    break
                output.flush()
                remaining()
                return total
            total += len(chunk)
            if total > _RECONCILE_ROLLOUT_BYTES or output.write(chunk) != len(chunk):
                break
        raise _RolloutFormatError("compressed_only")
    finally:
        if child.poll() is None:
            _signal_cli_process(child, signal.SIGKILL)
            child.wait()
        _close_cli_pipes(child)


@contextlib.contextmanager
def _open_compressed_rollout(
    home: Path, plain: Path, thread: str, deadline: float,
) -> Iterator[tuple[int, int]]:
    """Read one exact source and retain its identity through the caller's snapshot checks."""
    path = plain.with_suffix(".jsonl.zst")
    with contextlib.ExitStack() as stack:
        try:
            parent = stack.enter_context(_desktop_parent_fd(home, path))
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _has_zstd_magic(fd):
                raise _RolloutFormatError("compressed_only")
            identity = _file_identity(info)

            def verify_source() -> None:
                if (_file_identity(os.fstat(fd)) != identity or _reconcile_identity(path) != identity
                        or _reconcile_identity(plain) is not None):
                    raise _RolloutFormatError("compressed_only")

            verify_source()
            output = stack.enter_context(tempfile.TemporaryFile())
            size = _decode_zstd(fd, output, deadline)
            decoded = output.fileno()
            verify_source()
            header = _rollout_header(decoded)
            if (not header or header.get("id") != thread or header.get("history_base") is not None
                    or header.get("history_mode", "legacy") not in ("legacy", "paginated")
                    or os.pread(decoded, 1, size - 1) != b"\n"):
                raise _RolloutFormatError("compressed_only")
            _validate_rollout_session_range(decoded, 0, size, thread, deadline=deadline)
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError, DesktopTaskError) as exc:
            raise _RolloutFormatError("compressed_only") from exc
        yield decoded, size
        try:
            verify_source()
        except OSError as exc:
            raise _RolloutFormatError("compressed_only") from exc


def _compressed_turns(fd: int, size: int, thread: str, deadline: float) -> _OpenRolloutHistory:
    try:
        return _check_rollout_turns(fd, size, _PlaintextStorage(), expected_thread=thread,
                                    deadline=deadline, compressed_snapshot=True)
    except (OSError, ValueError, DesktopTaskError) as exc:
        raise _RolloutFormatError("compressed_only") from exc


def _verify_plaintext_rollout(
    home: Path, thread: str, path: Path, fd: int, *, require_header: bool = False,
    catalog: Optional[_RolloutCatalog] = None, require_current_path: bool = False,
) -> _PlaintextStorage:
    """Admit the exact open descriptor. Reducers separately validate their cursor and turn evidence."""
    before = os.fstat(fd)
    _reject_compressed_bytes(path, fd)
    header = _rollout_header(fd)
    twin = _compressed_twin(path)
    owned = header is not None and header.get("id") == thread
    mode = header.get("history_mode") if owned else None
    history = None
    if catalog is not None and catalog.checked:
        history = catalog.history
    elif require_current_path or mode != "paginated":
        history = catalog.read() if catalog is not None else _bounded_thread_history(home, thread)
    catalog_paginated = _catalog_uses_pagination(history)
    paginated = mode == "paginated" or catalog_paginated
    if require_current_path and paginated and history is not None and history.path is not None:
        indexed = _platform_path(_plaintext_rollout_path(history.path))
        if indexed != _platform_path(path.absolute()):
            # An owned historical descriptor can remain readable after the current path changes.
            raise _RolloutFormatError("unavailable")
    known_header = owned and ("history_mode" not in header or mode in ("legacy", "paginated"))
    if twin is not None:
        if (not known_header or (mode is None and not catalog_paginated) or header.get("history_base") is not None
                or twin.st_size and before.st_mtime_ns <= twin.st_mtime_ns):
            raise _RolloutFormatError("mixed_history")
        if _file_identity(before) != _file_identity(os.fstat(fd)):
            raise _RolloutFormatError("mixed_history")
    elif ((require_header or paginated) and not owned or header is not None and not known_header
          or owned and header.get("history_base") is not None):
        raise _RolloutFormatError("unavailable")
    current = _rollout_lstat(path)
    if (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
        raise _RolloutFormatError("mixed_history" if twin is not None else "unavailable")
    if twin is not None and _file_identity(before) != _file_identity(current):
        raise _RolloutFormatError("mixed_history")
    current_twin = _compressed_twin(path)
    if ((None if twin is None else _file_identity(twin))
            != (None if current_twin is None else _file_identity(current_twin))):
        raise _RolloutFormatError("mixed_history")
    return _PlaintextStorage(paginated=paginated, compressed_twin=twin is not None)


@contextlib.contextmanager
def _open_plaintext_rollout(
    path: Path, home: Optional[Path] = None, thread: Optional[str] = None, *,
    require_header: bool = False, catalog: Optional[_RolloutCatalog] = None, require_current_path: bool = False,
) -> Iterator[tuple[int, int, _PlaintextStorage]]:
    if _plaintext_rollout_path(path) != path:
        raise _RolloutFormatError("compressed_only")
    checked = _platform_path(path.absolute())
    # A substituted FIFO must not block. Directory and leaf opens refuse symlinks.
    try:
        with _desktop_parent_fd(Path(checked.anchor), checked) as parent:
            fd = os.open(checked.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise OSError(f"Rollout must be a readable regular file: {path} ({exc})") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Rollout must be a readable regular file: {path}")
        storage = _PlaintextStorage()
        if home is not None and thread:
            storage = _verify_plaintext_rollout(home, thread, path, fd, require_header=require_header,
                                                catalog=catalog, require_current_path=require_current_path)
        else:
            _reject_compressed_bytes(path, fd)
        yield fd, info.st_size, storage
    finally:
        os.close(fd)


@contextlib.contextmanager
def _open_rollout_snapshot(
    path: Path, home: Optional[Path] = None, thread: Optional[str] = None, *, require_header: bool = False,
    catalog: Optional[_RolloutCatalog] = None,
) -> Iterator[tuple[int, int]]:
    with _open_plaintext_rollout(path, home, thread, require_header=require_header, catalog=catalog) as (fd, size, _):
        yield fd, size


@dataclass(frozen=True)
class _OpenRolloutTurn:
    turn_id: Optional[str]
    start_offset: int
    started_at: Optional[str]
    opening_sha256: str
    turn_trigger: Optional[str] = None
    root_turn_id: Optional[str] = None
    client_turn_ids: tuple[Optional[str], ...] = field(default=(), compare=False)


class _OpenRolloutHistory:
    def __init__(self) -> None:
        # Identified turns use their ID. Anonymous openings get consecutive integer keys.
        self.active: dict[str | int, _OpenRolloutTurn] = {}
        self.pending: list[tuple[dict[str, Any], set[str | int]]] = []
        self.uncertain_terminals: set[str] = set()
        self.next_anonymous = 0
        self.prefix_complete = True

    @property
    def idle(self) -> bool:
        return self.prefix_complete and not (self.active or self.pending)

    @property
    def count(self) -> int:
        return len(self.active) - len(self.pending)

    def open_turn(self, key: str | int) -> Optional[_OpenRolloutTurn]:
        if any(key in candidates for _, candidates in self.pending):
            return None
        return self.active.get(key)

    def latest(self) -> Optional[_OpenRolloutTurn]:
        return self.open_turn(next(reversed(self.active))) if self.active else None

    def start(self, obj: dict[str, Any], offset: int = 0, line: bytes = b"") -> Optional[str | int]:
        payload = obj["payload"]
        turn_id = _question_wire().lifecycle_turn_id(payload)
        if turn_id is None:
            key = self.next_anonymous
            self.next_anonymous += 1
        elif isinstance(turn_id, str):
            key = turn_id
        else:
            return None
        if key not in self.active:
            self.active[key] = _OpenRolloutTurn(
                turn_id, offset, _rollout_timestamp(obj.get("timestamp"), payload.get("started_at")),
                hashlib.sha256(line).hexdigest() if line else "",
                _rollout_turn_trigger(payload), _subagent_opening_root(payload, turn_id),
                _merge_client_turn_ids((), payload),
            )
        else:
            opened = self.active[key]
            ids = _merge_client_turn_ids(opened.client_turn_ids, payload)
            if ids != opened.client_turn_ids:
                self.active[key] = replace(opened, client_turn_ids=ids)
        return key

    def client_turn_ids(self) -> dict[str, tuple[Optional[str], ...]]:
        return {key: turn.client_turn_ids for key, turn in self.active.items()
                if isinstance(key, str) and turn.client_turn_ids}

    def note_conflicting_terminal(
        self, obj: dict[str, Any], event: str, thread: Optional[str], *, open_only: bool = False,
    ) -> None:
        payload = obj["payload"]
        wire = _question_wire()
        if event == "turn_aborted" and thread is not None:
            valid, session, turn = wire.rollout_record_identity(payload, anonymous_lifecycle=True)
            if valid and session not in (None, thread) and turn is None:
                # A proven foreign abort cannot close any anonymous turn here.
                return
        metadata = payload.get(wire.MESSAGE_METADATA)
        ids = {payload[key] for key in _TURN_KEYS if isinstance(payload.get(key), str) and payload[key]}
        if isinstance(metadata, dict):
            ids.update(metadata[key] for key in _TURN_KEYS if isinstance(metadata.get(key), str) and metadata[key])
        if not ids and event == "turn_aborted":
            ids = {key for key in self.active if isinstance(key, str)}
        if open_only:
            ids.intersection_update(self.active)
        self.uncertain_terminals.update(ids)

    def close(self, obj: dict[str, Any], event: str) -> dict[str | int, Optional[dict[str, Any]]]:
        turn_id = _question_wire().lifecycle_turn_id(obj["payload"])
        if isinstance(turn_id, str):
            self.uncertain_terminals.discard(turn_id)
        if turn_id is None:
            candidates = (
                set(self.active) if event == "turn_aborted"
                else {key for key in self.active if isinstance(key, int)}
            )
        elif isinstance(turn_id, str) and turn_id in self.active:
            candidates = {turn_id}
        else:
            return {}
        if len(candidates) == 1:
            key = next(iter(candidates))
            del self.active[key]
            return {key: obj, **self._resolve_pending()}
        if candidates:
            self.pending.append((obj, candidates))
            return self._resolve_pending()
        return {}

    def question_checkpoint(self) -> dict[str, Any]:
        ids = {turn: values[0] for turn, values in self.client_turn_ids().items()}
        return {
            "active": list(self.active),
            "pending": [{"event": event, "candidates": sorted(candidates, key=lambda key: (isinstance(key, str), key))}
                        for event, candidates in self.pending],
            "next_anonymous": self.next_anonymous,
            "prefix_complete": self.prefix_complete,
            **({"client_turn_ids": ids} if ids else {}),
        }

    @classmethod
    def from_question_checkpoint(cls, raw: dict[str, Any]) -> _OpenRolloutHistory:
        history = cls()
        ids = _stored_client_turn_ids(raw.get("client_turn_ids"))
        for key in raw["active"]:
            history.active[key] = _OpenRolloutTurn(key if isinstance(key, str) else None, 0, None, "",
                                                  client_turn_ids=ids.get(key, ()))
        history.pending = [(record["event"], set(record["candidates"])) for record in raw["pending"]]
        history.next_anonymous = raw["next_anonymous"]
        history.prefix_complete = raw["prefix_complete"] is True
        return history

    def _terminal_path(
        self, event_index: int, matched: dict[str | int, int], freed_key: Optional[str | int] = None,
    ) -> tuple[list[tuple[int, str | int]], bool]:
        """Find an alternating path to an unmatched turn or back to the freed turn."""
        frontier = [event_index]
        previous: dict[int, tuple[int, str | int]] = {}
        can_reassign = False
        for index in frontier:
            for key in self.pending[index][1]:
                if key == freed_key:
                    # The original pairing is excluded. A different event can end
                    # the path at this key, assigning it a different terminal.
                    can_reassign |= index != event_index
                    continue
                owner = matched.get(key)
                if owner is None:
                    path = [(index, key)]
                    while index != event_index:
                        index, key = previous[index]
                        path.append((index, key))
                    return path, can_reassign
                if owner != event_index and owner not in previous:
                    previous[owner] = (index, key)
                    frontier.append(owner)
        return [], can_reassign

    def _resolve_pending(self) -> dict[str | int, Optional[dict[str, Any]]]:
        for _, candidates in self.pending:
            candidates.intersection_update(self.active)

        matched: dict[str | int, int] = {}
        for index in range(len(self.pending)):
            path, _ = self._terminal_path(index, matched)
            for event_index, key in path:
                matched[key] = event_index

        # For each tentative pair, ask whether reassigning its terminal can
        # leave that turn open or assign it a different terminal. The decisions
        # depend on all valid pairings, irrespective of the initial matching.
        closed: dict[str | int, Optional[dict[str, Any]]] = {}
        unresolved_events = set(matched.values())
        for key, index in matched.items():
            path, can_reassign = self._terminal_path(index, matched, freed_key=key)
            if not path:
                closed[key] = None if can_reassign else self.pending[index][0]
                unresolved_events.discard(index)
        for key, terminal in closed.items():
            del self.active[key]
            if isinstance(key, str) and terminal is None:
                self.uncertain_terminals.add(key)
        self.pending = [entry for index, entry in enumerate(self.pending) if index in unresolved_events]
        return closed


def _restore_rollout_history(raw: Any) -> Optional[_OpenRolloutHistory]:
    if not isinstance(raw, dict):
        return None
    active, pending = raw.get("active"), raw.get("pending")
    next_anonymous, prefix_complete = raw.get("next_anonymous"), raw.get("prefix_complete")
    if (not isinstance(active, list) or not isinstance(pending, list)
            or type(next_anonymous) is not int or next_anonymous < 0
            or not isinstance(prefix_complete, bool)
            or any(not (isinstance(key, str) or (type(key) is int and 0 <= key < next_anonymous)) for key in active)):
        return None
    for item in pending:
        if (not isinstance(item, dict) or not isinstance(item.get("event"), dict)
                or not isinstance(item.get("candidates"), list)
                or any(not (isinstance(key, str) or (type(key) is int and 0 <= key < next_anonymous))
                       for key in item["candidates"])):
            return None
    return _OpenRolloutHistory.from_question_checkpoint(raw)


def _scan_open_rollout_turns(
    fd: int, limit: int, *, strict: bool = False, deadline: Optional[float] = None,
    expected_thread: Optional[str] = None, record_limit: Optional[int] = None,
    identity_thread: Optional[str] = None, require_consistent_events: bool = False,
) -> _OpenRolloutHistory:
    history = _OpenRolloutHistory()
    for offset, obj, event, line in _rollout_turn_events(
        fd, limit, strict=strict, deadline=deadline, expected_thread=expected_thread, record_limit=record_limit,
    ):
        if deadline is not None:
            _relay_wait_budget(deadline, 0.0)
            # An advisory scan also bounds the cost of matching ambiguous terminals.
            if len(history.active) > 32:
                raise ValueError("Too many concurrent turns for the advisory scan.")
        thread = identity_thread or expected_thread
        if thread is not None and not _question_event_identity_agrees(obj, thread):
            if require_consistent_events:
                raise ValueError("Conflicting turn identity in snapshot.")
            if event in _ROLLOUT_TERMINAL_EVENTS:
                history.note_conflicting_terminal(obj, event, thread, open_only=True)
            continue
        if event == "task_started":
            history.start(obj, offset, line)
        else:
            closed = history.close(obj, event)
            history.uncertain_terminals.difference_update(closed)
    return history


@functools.lru_cache(maxsize=1)
def _question_wire() -> SimpleNamespace:
    # The standalone -I hook is also the source of truth for exchange and wire validation.
    # Running the definitions by path supports both the wheel and the direct bridge.py CLI.
    return SimpleNamespace(**runpy.run_path(str(TEMPLATES_DIR / "hooks" / "question_reply.py")))


class _QuestionTracker:
    def __init__(
        self, history: Optional[_OpenRolloutHistory] = None, *, skipped_calls: Optional[set[str]] = None,
    ) -> None:
        self.history = history if history is not None else _OpenRolloutHistory()
        self.skipped_calls = skipped_calls if skipped_calls is not None else set()
        self.entries: dict[str, dict[str, Any]] = {}
        # Record when a close was proven so delayed projections can evaluate
        # a native reply against the lifecycle known at the time of that reply.
        self.ended_turns: dict[str, int] = {}
        self.reply_scan_uncertain = False
        self.tool_calls: dict[str, Any] = {}

    def observe(
        self, obj: Any, offset: int = 0, line: bytes = b"", *, thread: Optional[str] = None,
    ) -> Optional[dict[str | int, Optional[dict[str, Any]]]]:
        if not isinstance(obj, dict) or not isinstance(obj.get("payload"), dict):
            return
        payload = obj["payload"]
        wire = _question_wire()
        kind, event = obj.get("type"), payload.get("type")
        if kind == "event_msg":
            event = _rollout_event_type(event)
        lifecycle = kind == "event_msg" and (event in _ROLLOUT_TERMINAL_EVENTS or event == "task_started")
        valid, owner = wire.question_record_owner(obj, thread)
        if not valid or lifecycle and owner != wire.lifecycle_turn_id(payload):
            if kind == "event_msg" and event in _ROLLOUT_TERMINAL_EVENTS:
                self.history.note_conflicting_terminal(obj, event, thread)
            return
        if kind == "event_msg":
            if event == "task_started":
                self.history.start(obj, offset, line)
                return
            if event in _ROLLOUT_TERMINAL_EVENTS:
                if not self.history.prefix_complete and not payload.get("turn_id"):
                    return {}
                closed = self.history.close(obj, event)
                for turn, terminal in closed.items():
                    if isinstance(turn, str) and terminal is not None:
                        self.ended_turns.setdefault(turn, len(self.ended_turns) + 1)
                for entry in self.entries.values():
                    if entry["turn_id"] in self.ended_turns:
                        entry["ended"] = True
                return closed
        if (kind == "response_item" and event not in ("function_call", "function_call_output", "message")
                or kind == "event_msg" and event not in ("item_completed", "user_message")
                or kind not in ("response_item", "event_msg")):
            return
        if kind == "response_item" and event == "function_call":
            tool, call = payload.get("name"), payload.get("call_id")
            wire.record_tool_call(payload, owner, self.tool_calls)
            if tool not in (wire.ASYNC_TOOL, "request_user_input") or not wire.call_id_valid(call):
                return
            if call in self.entries or call in self.skipped_calls:
                return
            if len(self.entries) >= _MAX_ROLLOUT_QUESTIONS:
                raise ValueError("Too many questions in the inspected rollout.")
            questions = wire.questions_from_call(payload)
            is_async = tool == wire.ASYNC_TOOL
            latest = self.history.latest() if self.history.count == 1 else None
            inferred = owner if owner is not None else latest.turn_id if latest else None
            # For async tools an unkeyed function_call is only provisional. Its
            # matching AgentMessage supplies the owning turn, even if delayed.
            self.entries[call] = {
                "call_id": call, "question_kind": "async" if is_async else "blocking",
                "turn_id": inferred if not is_async and inferred in self.history.active else None,
                "created_at": _rollout_timestamp(obj.get("timestamp"), None), "questions": questions,
                "answered": False, "answered_by": None, "ended": False,
                "explicit_turn": owner,
            }
            return
        if kind == "event_msg" and event == "item_completed":
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") == "AgentMessage" and item.get("delivery") == "async":
                call, turn = item.get("id"), owner
                entry = self.entries.get(call) if wire.call_id_valid(call) else None
                if (entry and entry["question_kind"] == "async" and isinstance(turn, str)
                        and entry["explicit_turn"] in (None, turn) and not entry.get("ambiguous_owner")):
                    if entry["turn_id"] not in (None, turn):
                        entry["turn_id"] = None
                        entry["ambiguous_owner"] = True
                        return
                    entry["turn_id"] = turn
                    entry["ended"] = turn in self.ended_turns
                    entry["questions"] = entry["questions"] or wire.normalize_questions(item.get("questions"))
                    self._apply_deferred_replies(entry, turn)
                return
        if kind == "response_item" and event == "function_call_output":
            call = payload.get("call_id")
            entry = self.entries.get(call) if wire.call_id_valid(call) else None
            if (entry and entry["question_kind"] == "blocking"
                    and owner in (None, entry["turn_id"] or entry["explicit_turn"])):
                self._answer(entry, "tool_output")
            return
        source, reply = wire.question_message(obj)
        self.reply_scan_uncertain |= reply.uncertain
        for call in reply.calls:
            entry = self.entries.get(call)
            if not entry or entry["question_kind"] != "async" or entry["answered"]:
                continue
            turn = entry["turn_id"]
            if turn is None:
                deferred = entry.setdefault("deferred_replies", [])
                evidence = [owner, source, len(self.ended_turns) if source == "desktop_user" else 0]
                if evidence not in deferred:
                    if len(deferred) < 64:
                        deferred.append(evidence)
                    else:
                        entry["deferred_reply_overflow"] = True
            elif self._reply_applies(owner, source, turn, entry["ended"]):
                self._answer(entry, source)

    def _apply_deferred_replies(self, entry: dict[str, Any], turn: str) -> None:
        # Old checkpoints only recorded a candidate owner and source. They
        # can still prove a same-turn reply without a closure position.
        old_owner = entry.pop("reply_turn", None)
        old_source = entry.pop("reply_source", None)
        deferred = entry.pop("deferred_replies", [])
        if old_source in ("desktop_user", "bridge_hook"):
            deferred.insert(0, [old_owner, old_source, 0])
        closed_at = self.ended_turns.get(turn)
        for owner, source, closed_count in deferred:
            if self._reply_applies(owner, source, turn, closed_at is not None and closed_at <= closed_count):
                self._answer(entry, source)
                break

    @staticmethod
    def _reply_applies(owner: Optional[str], source: str, turn: str, ended_before_reply: bool) -> bool:
        # Native replies can reference an ended call from a later turn.
        return owner in (None, turn) or (source == "desktop_user" and ended_before_reply)

    @staticmethod
    def _answer(entry: dict[str, Any], source: str) -> None:
        if not entry["answered"]:
            entry["answered"] = True
            entry["answered_by"] = source

    def tracks_turn(self, turn: Optional[str]) -> bool:
        return turn is not None and any(entry["turn_id"] == turn for entry in self.entries.values())

    def terminal_unproved(self, turn: Optional[str]) -> bool:
        return turn is not None and (turn in self.history.uncertain_terminals
                                     or any(turn in ids for _, ids in self.history.pending))

    def pending(self, turn: Optional[str]) -> list[dict[str, Any]]:
        if turn is None or turn not in self.history.active or self.terminal_unproved(turn):
            return []
        return [entry for entry in self.entries.values() if entry["turn_id"] == turn
                and entry["questions"] and not entry["ended"] and not entry["answered"]
                and not entry.get("deferred_reply_overflow")]

    def checkpoint(self) -> dict[str, Any]:
        # Keep other cards from the same drain and retain closed call identities
        # to rule out pauses on duplicated projections after a restart.
        return {call: (entry if entry["turn_id"] is None or not (entry["ended"] or entry["answered"]) else
                       {**entry, "questions": []}) for call, entry in self.entries.items()}


def _question_watch_history(
    active: Iterable[str], pending: list[tuple[dict[str, Any], set[str]]], *, prefix_complete: bool = False,
) -> _OpenRolloutHistory:
    history = _OpenRolloutHistory()
    for turn in active:
        history.start({"payload": {"turn_id": turn}})
    history.pending = [(event, set(candidates)) for event, candidates in pending]
    history.prefix_complete = prefix_complete
    return history


def _verify_question_skeleton(obj: dict[str, Any], thread: str, tracker: _QuestionTracker) -> None:
    if obj.get("type") != "response_item":
        return
    payload = obj["payload"]
    if payload.get("type") == "function_call_output":
        if not _question_wire().verified_unrelated_output(obj, thread, tracker.tool_calls):
            raise ValueError("Oversized output could belong to a question.")
    elif payload.get("type") == "function_call" or (
        payload.get("type") == "message" and payload.get("role") == "developer"
    ):
        raise ValueError("Oversized rollout record may carry question evidence.")


def _scan_questions(fd: int, size: int, thread: str) -> tuple[_QuestionTracker, dict[str, Any]]:
    deadline = time.monotonic() + _RECONCILE_SECONDS
    if size > _RECONCILE_ROLLOUT_BYTES:
        raise ValueError("Question inspection exceeds the rollout size limit.")
    tracker = _QuestionTracker()
    fingerprint = compute_fd_fingerprint(fd, size)
    for start, _, obj, line in _snapshot_rollout_records(
        fd, size, strict=True, deadline=deadline, expected_thread=thread, record_limit=_RECONCILE_RECORDS,
    ):
        if line is None:
            _verify_question_skeleton(obj, thread, tracker)
        tracker.observe(obj, start, line or b"", thread=thread)
    if not verify_fd_fingerprint(fd, fingerprint):
        raise OSError("Rollout changed during question inspection.")
    return tracker, fingerprint


def _settled_question_ack(fd: int, call: str, thread: str, turn: str, submitted_at: str) -> bool:
    wire = _question_wire()
    name = wire.sidecar_name(call, "ack")
    marker_name = wire.sidecar_name(call, "hook")
    ack = wire.read_json_file(fd, name)
    if not (wire.matches(ack, call, thread, turn)
            and wire.timestamp_at_least(ack.get("delivered_at"), submitted_at)):
        return False

    def marker_absent() -> bool:
        try:
            os.stat(marker_name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return True
        return False

    try:
        marker = wire.read_json_file(fd, marker_name)
    except (FileNotFoundError, ValueError, RecursionError):
        # Cleanup can unlink a marker while its descriptor is open.
        marker = None
    # The hook retracts an un-emitted acknowledgment before clearing the
    # marker. A missing or unstable read needs exact directory-entry proof.
    return (marker is None and marker_absent()
            and wire.read_json_file(fd, name) == ack and marker_absent())


def _question_flags(fd: Optional[int], project: str, thread: str, entry: dict[str, Any]) -> dict[str, bool]:
    wire = _question_wire()
    call, turn = entry["call_id"], entry["turn_id"]
    def read(kind: str) -> Optional[dict[str, Any]]:
        if fd is not None:
            with contextlib.suppress(OSError, ValueError, RecursionError):
                return wire.read_json_file(fd, wire.sidecar_name(call, kind))
        return None
    reply = read("reply")
    submitted = (wire.reply_valid(reply, project, call, thread, turn)
                 and wire.reply_matches_card(reply, entry["questions"]))
    acknowledged = False
    if fd is not None and submitted:
        with contextlib.suppress(OSError, ValueError, RecursionError):
            acknowledged = _settled_question_ack(fd, call, thread, turn, reply["submitted_at"])
    return {
        "reply_submitted": submitted,
        "hook_active": not acknowledged and wire.live_marker(read("hook"), call, thread, turn),
        "hook_acknowledged": acknowledged,
    }


@contextlib.contextmanager
def _question_reply_dir(pdir: Path, *, create: bool = False) -> Iterator[int]:
    wire = _question_wire()
    with wire.absolute_directory(_platform_path(pdir)) as project_fd:
        with wire.reply_directory(project_fd, create=create) as fd:
            yield fd


def _pending_questions(root: Path, project: str, thread: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not entries:
        return []
    def project_entries(fd: Optional[int]) -> list[dict[str, Any]]:
        return [{**{key: value for key, value in entry.items() if key not in ("ended", "explicit_turn", "ambiguous_owner")},
                 **_question_flags(fd, project, thread, entry)} for entry in entries]
    try:
        with _question_reply_dir(project_dir(root, project)) as fd:
            return project_entries(fd)
    except (OSError, ValueError):
        return project_entries(None)


def scan_history_state_before_offset(
    rollout_path: Path, limit_offset: int, *, fd: Optional[int] = None, require_complete: bool = False,
    open_history: Optional[_OpenRolloutHistory] = None, identity_thread: Optional[str] = None,
) -> tuple[set[str], list[tuple[dict[str, Any], set[str]]]]:
    """Reconstruct keyed turns and unresolved anonymous aborts strictly before the cursor."""
    active: set[str] = set()
    pending_null_aborts: list[tuple[dict[str, Any], set[str]]] = []
    if limit_offset <= 0:
        return active, pending_null_aborts
    try:
        with contextlib.ExitStack() as cleanup:
            if fd is None:
                fd, _ = cleanup.enter_context(_open_rollout_snapshot(rollout_path))
            for offset, obj, event, line in _rollout_turn_events(fd, limit_offset):
                if identity_thread is not None and not _question_event_identity_agrees(obj, identity_thread):
                    if open_history is not None and event in _ROLLOUT_TERMINAL_EVENTS:
                        open_history.note_conflicting_terminal(obj, event, identity_thread, open_only=True)
                    continue
                if open_history is not None:
                    if event == "task_started":
                        open_history.start(obj, offset, line)
                    else:
                        closed = open_history.close(obj, event)
                        open_history.uncertain_terminals.difference_update(closed)
                tid = _question_wire().lifecycle_turn_id(obj["payload"])
                if event == "task_started" and isinstance(tid, str):
                    active.add(tid)
                elif event in _ROLLOUT_TERMINAL_EVENTS and isinstance(tid, str):
                    active.discard(tid)
                    _prune_history_abort_snapshots(pending_null_aborts, tid, active)
                elif event == "turn_aborted":
                    if len(active) == 1:
                        active.clear()
                        pending_null_aborts.clear()
                    elif len(active) > 1:
                        pending_null_aborts.append((obj, set(active)))
    except OSError:
        if open_history is not None:
            open_history.prefix_complete = False
        if require_complete:
            raise
    return active, pending_null_aborts


def scan_active_turns_before_offset(rollout_path: Path, limit_offset: int) -> set[str]:
    active, _ = scan_history_state_before_offset(rollout_path, limit_offset)
    return active


def _prune_history_abort_snapshots(
    pending: list[tuple[dict[str, Any], set[str]]],
    resolved_tid: str,
    active: set[str],
) -> None:
    q = [resolved_tid]
    while q:
        rtid = q.pop(0)
        next_list: list[tuple[dict[str, Any], set[str]]] = []
        for ev, cand in pending:
            cand.discard(rtid)
            cand.intersection_update(active)
            if len(cand) == 1:
                only = next(iter(cand))
                active.discard(only)
                q.append(only)
            elif len(cand) > 1:
                next_list.append((ev, cand))
        pending[:] = next_list


def serialize_pending_null_aborts(pending: list[tuple[dict[str, Any], set[str]]]) -> list[dict[str, Any]]:
    return [{"event": ev, "candidates": sorted(cands)} for ev, cands in pending]


def deserialize_pending_null_aborts(raw: Any) -> list[tuple[dict[str, Any], set[str]]]:
    out: list[tuple[dict[str, Any], set[str]]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("event"), dict) and isinstance(item.get("candidates"), list):
            out.append((item["event"], {str(x) for x in item["candidates"] if isinstance(x, str)}))
    return out


@dataclass
class TurnWatchState:
    run_token: Optional[str] = None
    thread_id: Optional[str] = None
    target_turn_id: Optional[str] = None
    tentative_turn_id: Optional[str] = None
    # A target remembered without a matching cursor is evidence for explicit IDs only.
    remembered_turn_id: Optional[str] = None
    unassigned_headers: set[str] = field(default_factory=set)
    ordinary_turn_ids: set[str] = field(default_factory=set)
    ambiguous_user_message: bool = False
    saw_target_marker: bool = False
    pending_correlation: bool = False
    pending_since: Optional[float] = None
    active_turns: set[str] = field(default_factory=set)
    active_queue_turns: list[str] = field(default_factory=list)
    turn_start_times: dict[str, str] = field(default_factory=dict)
    turn_root_ids: dict[str, str] = field(default_factory=dict)
    turn_client_ids: dict[str, tuple[Optional[str], ...]] = field(default_factory=dict)
    observed_opening_client_ids: Optional[tuple[Optional[str], ...]] = None
    resolved_terminal_client_turn_id: Optional[tuple[Optional[str]]] = None
    telemetry_history: Optional[_OpenRolloutHistory] = None
    loop_limit_observation: Optional[tuple[str, dict[str, Any]]] = None
    foreign_turn_ids: set[str] = field(default_factory=set)
    pending_null_aborts: list[tuple[dict[str, Any], set[str]]] = field(default_factory=list)
    requires_explicit_abort: bool = False
    compactions: int = 0
    events_seen: int = 0
    non_object_lines_skipped: int = 0
    matched_at: Optional[float] = None
    terminal_event: Optional[dict[str, Any]] = None
    terminal_status: Optional[str] = None  # A member of TERMINAL_STATUSES.
    standalone_abort_turn_id: Optional[str] = None
    attached_turn: Optional[_OpenRolloutTurn] = None
    attached_history: Optional[_OpenRolloutHistory] = None
    attached_key: Optional[str | int] = None
    checkpoint_warning: Optional[str] = None
    queued_message_id: Optional[str] = None
    observation_prefix_idle: Optional[bool] = None
    terminal_observation: Optional[dict[str, Any]] = None
    question_tracker: Optional[_QuestionTracker] = None
    question_history: Optional[_OpenRolloutHistory] = None
    question_observation_enabled: bool = True
    pending_questions: list[dict[str, Any]] = field(default_factory=list)
    expected_queue_reply: Optional[list[dict[str, Any]]] = None
    queue_reply_openings: dict[str, bool] = field(default_factory=dict)
    early_queue_replies: set[str] = field(default_factory=set)

    @property
    def marker(self) -> Optional[str]:
        return format_run_marker(self.run_token) if self.run_token else None

    @property
    def is_correlated(self) -> bool:
        return self.target_turn_id is not None or self.pending_correlation

    @property
    def client_turn_id(self) -> Optional[str]:
        if self.resolved_terminal_client_turn_id is not None:
            return self.resolved_terminal_client_turn_id[0]
        payload = (self.terminal_event or {}).get("payload")
        if not isinstance(payload, dict):
            return None
        turn = _question_wire().lifecycle_turn_id(payload) or self.target_turn_id or self.standalone_abort_turn_id
        prior = self.observed_opening_client_ids
        if prior is None:
            prior = () if self.attached_turn is not None else self.turn_client_ids.get(turn, ())
        if not prior:
            return _extract_client_turn_id(payload)
        return _merge_client_turn_ids(prior, payload)[0]

    def unclaimed_queue_turn(self, turn_id: str) -> bool:
        return (self.remembered_turn_id in (None, turn_id)
                and turn_id not in self.foreign_turn_ids and turn_id not in self.ordinary_turn_ids)

    def match_single_queued_turn(self) -> None:
        self.tentative_turn_id = None
        if (
            self.target_turn_id is not None
            or self.ambiguous_user_message
            or self.unassigned_headers != {self.run_token}
        ):
            return
        candidates = [turn_id for turn_id in self.active_queue_turns if self.unclaimed_queue_turn(turn_id)]
        if len(candidates) == 1:
            self.tentative_turn_id = candidates[0]

    def snapshot_for_checkpoint(self, rollout_path: Path, offset: int, fp: dict[str, Any]) -> dict[str, Any]:
        ids = {turn: values[0] for turn, values in self.turn_client_ids.items()
               if turn in self.active_turns or turn == self.target_turn_id}
        has_terminal = (self.terminal_status in TERMINAL_STATUSES
                        and isinstance((self.terminal_event or {}).get("payload"), dict))
        return {
            "rollout_path": str(rollout_path),
            "offset": offset,
            "fingerprint": fp,
            "target_turn_id": self.target_turn_id,
            "active_turns": sorted(self.active_turns),
            "active_queue_turns": list(self.active_queue_turns),
            "turn_start_times": {
                turn_id: timestamp for turn_id, timestamp in self.turn_start_times.items()
                if turn_id in self.active_turns or turn_id == self.target_turn_id
            },
            **({"turn_root_ids": {self.target_turn_id: self.turn_root_ids[self.target_turn_id]}}
               if self.target_turn_id in self.turn_root_ids else {}),
            **({"turn_client_ids": ids} if ids else {}),
            **({"terminal_client_turn_id": self.client_turn_id} if has_terminal else {}),
            "foreign_turn_ids": sorted(self.foreign_turn_ids),
            "pending_null_aborts": serialize_pending_null_aborts(self.pending_null_aborts),
            "requires_explicit_abort": self.requires_explicit_abort,
            "terminal_status": self.terminal_status,
            "terminal_event": self.terminal_event,
            **({"terminal_observation_v1": self.terminal_observation} if self.terminal_observation else {}),
            **({"telemetry_history_v1": self.telemetry_history.question_checkpoint()}
               if self.telemetry_history is not None else {}),
            **({"question_entries_v1": self.question_tracker.checkpoint(),
                "question_ended_turns_v1": list(self.question_tracker.ended_turns),
                "question_uncertain_terminals_v1": sorted(self.question_tracker.history.uncertain_terminals),
                "question_history_v1": self.question_tracker.history.question_checkpoint()}
               if self.question_tracker is not None else {}),
            "compactions": self.compactions,
            "non_object_lines_skipped": self.non_object_lines_skipped,
        }

    def unresolved_question_terminal(self) -> bool:
        tracker = self.question_tracker
        return bool(tracker and tracker.tracks_turn(self.target_turn_id)
                    and tracker.terminal_unproved(self.target_turn_id))

    def lose_cursor(self) -> None:
        """Keep explicit evidence when an in-place rewrite removes the verified timeline."""
        if self.expected_queue_reply is not None:
            raise RuntimeError("The fallback watch lost its pre-enqueue rollout boundary.")
        if self.attached_turn is not None:
            raise RuntimeError("The attached rollout history changed. Retry watch --attach-active.")
        remembered = self.target_turn_id or self.remembered_turn_id
        self.remembered_turn_id = remembered
        self.target_turn_id = self.tentative_turn_id = None
        self.active_turns.clear()
        self.question_tracker = None
        self.question_history = None
        self.telemetry_history = None
        self.active_queue_turns.clear()
        self.turn_start_times = (
            {remembered: self.turn_start_times[remembered]}
            if remembered is not None and remembered in self.turn_start_times else {}
        )
        self.turn_root_ids.clear()
        self.turn_client_ids = {remembered: self.turn_client_ids[remembered]} if remembered in self.turn_client_ids else {}
        self.pending_null_aborts.clear()
        self.requires_explicit_abort = True
        self.unassigned_headers.clear()
        self.ambiguous_user_message = False
        self.pending_correlation = False
        self.pending_since = None


def extract_message_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    content = payload.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
    elif isinstance(content, str):
        parts.append(content)
    return "\n".join(parts)


def _completed_user_message(payload: dict[str, Any]) -> Optional[tuple[str, str]]:
    item, turn = payload.get("item"), payload.get("turn_id")
    if (payload.get("type") != "item_completed" or not isinstance(item, dict)
            or item.get("type") != "UserMessage" or not isinstance(turn, str) or not turn.strip()):
        return None
    content = item.get("content")
    first = content[0] if isinstance(content, list) and content else None
    text = first.get("text") if isinstance(first, dict) and first.get("type") == "text" else None
    return (text if isinstance(text, str) else ""), turn


def _rollout_user_message(kind: Any, payload: dict[str, Any]) -> Optional[tuple[str, Optional[str]]]:
    if kind == "event_msg":
        return _completed_user_message(payload)
    if kind == "response_item" and payload.get("type") == "message" and payload.get("role") == "user":
        metadata = payload.get("internal_chat_message_metadata_passthrough")
        turn = metadata.get("turn_id") if isinstance(metadata, dict) else None
        return extract_message_text(payload), turn if isinstance(turn, str) and turn else None
    return None


def _process_queue_reply_watch(
    obj: dict[str, Any], st: TurnWatchState, event: Optional[str], owner: Optional[str],
    closures: Optional[dict[str | int, Optional[dict[str, Any]]]],
) -> bool:
    """Pair the exact reply with its verified queue opening in either order."""
    wire = _question_wire()
    if len(st.queue_reply_openings) >= _RECONCILE_RECORDS:
        raise RuntimeError("Too many turn identities to verify the fallback watch.")
    if event in _ROLLOUT_TERMINAL_EVENTS:
        if wire.identity_text(owner):
            # An explicit terminal can arrive before any opening we can prove.
            st.queue_reply_openings[owner] = False
            st.early_queue_replies.discard(owner)
        for turn in closures or ():
            if turn in st.queue_reply_openings:
                st.queue_reply_openings[turn] = False
            st.early_queue_replies.discard(turn)
        return _process_question_terminal(st, closures)
    if not wire.identity_text(owner):
        return process_rollout_object(obj, st)

    has_reply = False
    if event == "task_started":
        # Keep one eligible queue opening per ID. A seen non-queue opening,
        # terminal, or duplicate opening prevents an ID from qualifying again.
        if owner in st.queue_reply_openings:
            if st.target_turn_id == owner:
                raise RuntimeError("The fallback turn has more than one opening.")
            st.queue_reply_openings[owner] = False
        else:
            st.queue_reply_openings[owner] = _rollout_turn_trigger(obj["payload"]) == "queue"
        has_reply = owner in st.early_queue_replies
        st.early_queue_replies.discard(owner)
    elif st.queue_reply_openings.get(owner) is not False:
        source, reply = wire.question_message(obj)
        has_reply = (source == "desktop_user" and not reply.uncertain
                     and st.expected_queue_reply in reply.envelopes)
        if has_reply and owner not in st.queue_reply_openings and owner not in st.early_queue_replies:
            if len(st.early_queue_replies) >= 64:
                raise RuntimeError("Too many unmatched reply projections to verify the fallback watch.")
            st.early_queue_replies.add(owner)

    tracker = st.question_tracker
    assert tracker is not None
    if has_reply and st.queue_reply_openings.get(owner) and tracker.history.open_turn(owner) is not None:
        if st.target_turn_id not in (None, owner):
            raise RuntimeError("The fallback reply appeared in more than one queued turn.")
        st.target_turn_id = owner
    return process_rollout_object(obj, st)


def _process_question_terminal(
    st: TurnWatchState, closures: Optional[dict[str | int, Optional[dict[str, Any]]]],
) -> bool:
    if not closures:
        return False
    st.active_turns.difference_update(closures)
    st.active_queue_turns[:] = [turn for turn in st.active_queue_turns if turn not in closures]
    terminal = closures.get(st.target_turn_id) if st.target_turn_id else None
    if terminal is None or (st.requires_explicit_abort and not terminal["payload"].get("turn_id")):
        return False
    # The shared history has already settled competing openings. The legacy
    # keyed watch must not run a second anonymous-abort inference.
    if not terminal["payload"].get("turn_id"):
        st.terminal_event, st.terminal_status = terminal, "turn_aborted"
        return True
    return process_rollout_object(terminal, st)


def _process_question_watch_record(obj: Any, st: TurnWatchState, thread: str) -> bool:
    st.thread_id = st.thread_id or thread
    tracker = st.question_tracker
    closures = tracker.observe(obj, thread=thread) if tracker is not None else None
    if isinstance(obj, dict) and isinstance(obj.get("payload"), dict):
        payload = obj["payload"]
        event = _rollout_event_type(payload.get("type")) if obj.get("type") == "event_msg" else None
        wire = _question_wire()
        valid, owner = wire.question_record_owner(obj, thread)
        if (not valid or (event == "task_started" or event in _ROLLOUT_TERMINAL_EVENTS)
                and owner != wire.lifecycle_turn_id(payload)):
            return False
        if st.expected_queue_reply is not None:
            return _process_queue_reply_watch(obj, st, event, owner, closures)
        if (event in _ROLLOUT_TERMINAL_EVENTS and st.run_token and tracker is not None
                and tracker.tracks_turn(st.target_turn_id)):
            target = st.target_turn_id
            if payload.get("turn_id") == target and target not in (closures or {}):
                # Exact keyed terminals still prove ownership after recovery
                # without the original opening record.
                closures = {target: obj}
            return _process_question_terminal(st, closures)
    return process_rollout_object(obj, st)


def _is_explicit_terminal(obj: Any, turn_id: str) -> bool:
    if not isinstance(obj, dict) or obj.get("type") != "event_msg":
        return False
    payload = obj.get("payload")
    return (
        isinstance(payload, dict) and _rollout_event_type(payload.get("type")) in _ROLLOUT_TERMINAL_EVENTS
        and payload.get("turn_id") == turn_id
    )


@dataclass(frozen=True)
class _CopiedCursorProof:
    end_offset: int
    digest: bytes


def _fd_recovery_evidence(
    fd: int, offset: int, token: Optional[str], turn_id: Optional[str],
) -> Optional[_CopiedCursorProof]:
    """Find the record that proves the copied tail, preferring a known turn's explicit terminal."""
    marker = None
    with os.fdopen(os.dup(fd), "rb") as stream:
        stream.seek(offset)
        for raw in stream:
            if not raw.endswith(b"\n"):
                break
            offset += len(raw)
            if b"AGY-BRIDGE-RUN:" not in raw and not (
                turn_id and (b"task_complete" in raw or b"turn_complete" in raw or b"turn_aborted" in raw)
            ):
                continue
            try:
                obj = json.loads(raw)
            except (ValueError, UnicodeError):
                continue
            if turn_id and _is_explicit_terminal(obj, turn_id):
                return _CopiedCursorProof(offset, hashlib.sha256(raw[:-1]).digest())
            if marker is None and token and isinstance(obj, dict):
                payload = obj.get("payload")
                message = _rollout_user_message(obj.get("type"), payload) if isinstance(payload, dict) else None
                if message is not None:
                    text, message_turn = message
                    if (turn_id is None or message_turn == turn_id) and extract_bridge_header_token(text, token) == token:
                        marker = _CopiedCursorProof(offset, hashlib.sha256(raw[:-1]).digest())
                        if turn_id is None:
                            break
    return marker


def _fingerprint_content(fingerprint: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in fingerprint.items() if key not in ("dev", "ino")}


def _resolve_pending_null_aborts(st: TurnWatchState, resolved_tid: str) -> bool:
    """
    Propagate explicit turn termination across earlier ambiguous `turn_aborted(null)` snapshots.
    If any snapshot narrows down uniquely to `{target_turn_id}` (or `{tentative_turn_id}` not foreign),
    terminate cleanly!
    """
    if st.requires_explicit_abort:
        return False
    queue_resolved = [resolved_tid]
    while queue_resolved:
        rtid = queue_resolved.pop(0)
        remaining: list[tuple[dict[str, Any], set[str]]] = []
        for ev_obj, cand in st.pending_null_aborts:
            cand.discard(rtid)
            cand.intersection_update(st.active_turns)
            if len(cand) == 1:
                only = next(iter(cand))
                st.active_turns.discard(only)
                if only in st.active_queue_turns:
                    st.active_queue_turns.remove(only)
                if st.target_turn_id is not None and only == st.target_turn_id:
                    st.terminal_status = "turn_aborted"
                    st.terminal_event = ev_obj
                    st.pending_null_aborts.clear()
                    return True
                if (
                    st.target_turn_id is None
                    and st.tentative_turn_id is not None
                    and only == st.tentative_turn_id
                    and only not in st.foreign_turn_ids
                ):
                    st.target_turn_id = only
                    st.tentative_turn_id = None
                    st.pending_correlation = False
                    st.pending_since = None
                    st.terminal_status = "turn_aborted"
                    st.terminal_event = ev_obj
                    st.pending_null_aborts.clear()
                    return True
                queue_resolved.append(only)
            elif len(cand) > 1:
                remaining.append((ev_obj, cand))
        st.pending_null_aborts = remaining
    return False


def _process_attached_turn_event(obj: dict[str, Any], event: str, st: TurnWatchState) -> bool:
    history = st.attached_history
    assert history is not None and st.attached_turn is not None
    if event == "task_started":
        key = history.start(obj)
        if isinstance(key, str):
            st.active_turns.add(key)
        if st.attached_key is None:
            # The follower has verified this opening record against discovery.
            st.attached_key = key
            first = st.attached_turn
            if first.turn_id is not None and first.started_at is not None:
                st.turn_start_times[first.turn_id] = first.started_at
                if first.root_turn_id is not None:
                    st.turn_root_ids[first.turn_id] = first.root_turn_id
        return False
    if st.requires_explicit_abort and _question_wire().lifecycle_turn_id(obj["payload"]) is None:
        return False
    opening = history.active.get(st.attached_key)
    closures = history.close(obj, event)
    st.active_turns.difference_update(closures)
    if st.attached_key not in closures:
        return False
    terminal = closures[st.attached_key]
    if terminal is None:
        raise RuntimeError("The attached turn closed without a uniquely attributable terminal event.")
    payload = terminal["payload"]
    st.terminal_event = terminal
    if opening is not None:
        st.observed_opening_client_ids = opening.client_turn_ids
    st.terminal_status = (
        "turn_aborted" if _rollout_event_type(payload.get("type")) == "turn_aborted"
        else _task_completion_status(payload)
    )
    return True


def _observe_lifecycle_client_ids(
    history: _OpenRolloutHistory, obj: Any, terminal: Optional[dict[str, Any]], thread: str,
    target_turn: Optional[str] = None,
) -> Optional[tuple[Optional[str], ...]]:
    if not isinstance(obj, dict) or obj.get("type") != "event_msg" or not isinstance(obj.get("payload"), dict):
        return None
    payload = obj["payload"]
    event = _rollout_event_type(payload.get("type"))
    if event != "task_started" and event not in _ROLLOUT_TERMINAL_EVENTS:
        return None
    if not _question_event_identity_agrees(obj, thread):
        if terminal is not None and _question_wire().lifecycle_turn_id(terminal["payload"]) is None:
            return ()
        return None
    if event == "task_started":
        history.start(obj)
        return None
    openings = history.active.copy()
    closures = history.close(obj, event)
    if terminal is not None and _question_wire().lifecycle_turn_id(terminal["payload"]) is None:
        # An unkeyed terminal merges opening telemetry only when lifecycle history proves a unique opening.
        if target_turn is not None:
            return openings[target_turn].client_turn_ids if closures.get(target_turn) == terminal else ()
        return next((openings[key].client_turn_ids for key, closed in closures.items()
                     if closed == terminal), ())
    return None


def process_rollout_object(obj: Any, st: TurnWatchState) -> bool:
    """
    Process a single parsed JSONL object from Codex rollout.
    Returns True if a matching terminal event was reached.
    """
    if not isinstance(obj, dict):
        st.non_object_lines_skipped += 1
        return False

    st.events_seen += 1
    top_type = obj.get("type")
    payload = obj.get("payload")

    if top_type == "compacted":
        st.compactions += 1
        return False

    if not isinstance(payload, dict):
        return False

    ptype = payload.get("type")
    if top_type == "event_msg":
        ptype = _rollout_event_type(ptype)
        if st.attached_history is not None and (ptype == "task_started" or ptype in _ROLLOUT_TERMINAL_EVENTS):
            return _process_attached_turn_event(obj, ptype, st)

    if top_type == "event_msg" and ptype == "task_started":
        turn_id = _question_wire().lifecycle_turn_id(payload)
        if isinstance(turn_id, str):
            identity_ok = (
                _question_event_identity_agrees(obj, st.thread_id)
                if st.thread_id is not None
                else _question_wire().rollout_record_identity(payload, anonymous_lifecycle=True)[0]
            )
            if identity_ok:
                ids = _merge_client_turn_ids(st.turn_client_ids.get(turn_id, ()), payload)
                if ids:
                    st.turn_client_ids[turn_id] = ids
            started_at = _rollout_timestamp(obj.get("timestamp"), payload.get("started_at"))
            if started_at is not None:
                st.turn_start_times.setdefault(turn_id, started_at)
                root_turn = _subagent_opening_root(payload, turn_id)
                if root_turn is not None:
                    st.turn_root_ids.setdefault(turn_id, root_turn)
            st.active_turns.add(turn_id)
            attr = payload.get("turn_attribution")
            is_queue = isinstance(attr, dict) and attr.get("turn_trigger") == "queue"
            if is_queue and turn_id not in st.active_queue_turns:
                st.active_queue_turns.append(turn_id)
            if is_queue and st.pending_correlation:
                st.match_single_queued_turn()
        return False

    message = _rollout_user_message(top_type, payload)
    if message is not None:
        text, tid_str = message
        header_token = extract_bridge_header_token(text, st.run_token)

        if st.run_token and header_token is None:
            if tid_str:
                st.ordinary_turn_ids.add(tid_str)
            else:
                st.ambiguous_user_message = True
            if st.pending_correlation:
                st.match_single_queued_turn()
        if st.run_token and header_token is not None:
            if tid_str is None and header_token == st.run_token and st.target_turn_id is not None:
                return False  # The same input may also be projected without its turn ID.
            if tid_str:
                st.unassigned_headers.discard(header_token)
            else:
                st.unassigned_headers.add(header_token)
            known_turn = st.target_turn_id or st.remembered_turn_id
            if header_token != st.run_token or (tid_str is not None and known_turn not in (None, tid_str)):
                if tid_str:
                    st.foreign_turn_ids.add(tid_str)
                    if st.target_turn_id == tid_str:
                        st.target_turn_id = None
                        st.remembered_turn_id = None
                        st.pending_correlation = True
                        st.pending_since = time.monotonic()
                if st.pending_correlation:
                    st.match_single_queued_turn()
                return False

            # Exact first-line header match for OUR run_token!
            st.saw_target_marker = True
            if st.target_turn_id is None:
                if tid_str and tid_str not in st.foreign_turn_ids:
                    st.target_turn_id = tid_str
                    st.tentative_turn_id = None
                    st.active_turns.add(tid_str)
                    st.pending_correlation = False
                    st.pending_since = None
                    st.matched_at = st.matched_at or time.monotonic()
                elif not tid_str:
                    st.pending_correlation = True
                    st.pending_since = st.pending_since or time.monotonic()
                    st.match_single_queued_turn()
                    st.matched_at = time.monotonic()
        return False

    if top_type == "event_msg" and ptype in _ROLLOUT_TERMINAL_EVENTS:
        tid = payload.get("turn_id")
        if (
            st.target_turn_id is None
            and tid
            and tid == st.remembered_turn_id
            and st.unclaimed_queue_turn(tid)
        ):
            st.target_turn_id = tid

    if top_type == "event_msg" and ptype == "task_complete":
        turn_id = _question_wire().lifecycle_turn_id(payload)
        if isinstance(turn_id, str):
            st.active_turns.discard(turn_id)
            if turn_id in st.active_queue_turns:
                st.active_queue_turns.remove(turn_id)

        if (
            st.run_token is not None
            and st.target_turn_id is None
            and st.tentative_turn_id is not None
            and turn_id == st.tentative_turn_id
            and turn_id not in st.foreign_turn_ids
        ):
            st.target_turn_id = turn_id
            st.tentative_turn_id = None
            st.pending_correlation = False
            st.pending_since = None

        if st.run_token is None or (st.target_turn_id is not None and turn_id == st.target_turn_id):
            st.terminal_status = _task_completion_status(payload)
            st.terminal_event = obj
            return True

        if isinstance(turn_id, str) and st.pending_null_aborts:
            if _resolve_pending_null_aborts(st, turn_id):
                return True
        return False

    if top_type == "event_msg" and ptype == "turn_aborted":
        turn_id = _question_wire().lifecycle_turn_id(payload)
        if isinstance(turn_id, str):
            st.active_turns.discard(turn_id)
            if turn_id in st.active_queue_turns:
                st.active_queue_turns.remove(turn_id)

        if st.run_token is None:
            if turn_id is None and not st.requires_explicit_abort and len(st.active_turns) == 1:
                st.standalone_abort_turn_id = next(iter(st.active_turns))
                st.active_turns.clear()
                st.active_queue_turns.clear()
            st.terminal_status = "turn_aborted"
            st.terminal_event = obj
            return True

        if turn_id is None and st.requires_explicit_abort:
            return False

        eff_target = st.target_turn_id or (
            st.tentative_turn_id if (st.tentative_turn_id and st.tentative_turn_id not in st.foreign_turn_ids) else None
        )
        if eff_target is not None:
            if turn_id == eff_target:
                st.target_turn_id = eff_target
                st.tentative_turn_id = None
                st.pending_correlation = False
                st.pending_since = None
                st.terminal_status = "turn_aborted"
                st.terminal_event = obj
                return True
            if turn_id is None:
                other_active = st.active_turns - {eff_target}
                if not other_active and eff_target in st.active_turns:
                    st.active_turns.discard(eff_target)
                    if eff_target in st.active_queue_turns:
                        st.active_queue_turns.remove(eff_target)
                    st.target_turn_id = eff_target
                    st.tentative_turn_id = None
                    st.pending_correlation = False
                    st.pending_since = None
                    st.terminal_status = "turn_aborted"
                    st.terminal_event = obj
                    return True
                if st.active_turns:
                    st.pending_null_aborts.append((obj, set(st.active_turns)))
                return False
            if isinstance(turn_id, str) and st.pending_null_aborts:
                if _resolve_pending_null_aborts(st, turn_id):
                    return True
        else:
            if turn_id is None:
                if len(st.active_turns) == 1:
                    st.active_turns.clear()
                    st.active_queue_turns.clear()
                    st.pending_null_aborts.clear()
                elif len(st.active_turns) > 1:
                    st.pending_null_aborts.append((obj, set(st.active_turns)))
            elif isinstance(turn_id, str) and st.pending_null_aborts:
                _resolve_pending_null_aborts(st, turn_id)
        return False

    return False


def replay_segment_into_state(
    segment_path: Path, st: TurnWatchState, *, home: Path, thread: str, start_fingerprint: dict[str, Any],
    already_open: Optional[int] = None, strict_records: bool = False,
) -> bool:
    """Replay a rollout segment sequentially into an existing TurnWatchState. Returns True on terminal match."""
    st.thread_id = st.thread_id or thread
    splitter = ChunkLineSplitter()
    strict = strict_records
    try:
        if already_open is None:
            source = _open_plaintext_rollout(segment_path, home, thread)
        else:
            # The fd was admitted before queueing. A rename can leave its accepted marker
            # readable even while the live pathname now contains a compressed successor.
            _reject_compressed_bytes(segment_path, already_open)
            source = contextlib.nullcontext((already_open, os.fstat(already_open).st_size, _PlaintextStorage()))
        with source as (fd, size, storage):
            strict = strict_records or storage.compressed_twin or (
                already_open is not None and _compressed_twin(segment_path) is not None
            )
            matches = verify_fd_fingerprint(fd, start_fingerprint)
            if not matches and already_open is not None:
                return False
            if not matches and storage.compressed_twin:
                raise _RolloutFormatError("mixed_history")
            offset = start_fingerprint["offset"] if matches else 0
            parsed_offset = offset
            while offset < size:
                chunk = os.pread(fd, min(size - offset, 131072), offset)
                if not chunk:
                    break
                offset += len(chunk)
                for raw_line, consumed in splitter.feed_with_lengths(chunk):
                    parsed_offset += consumed
                    obj = _followed_rollout_object(raw_line, strict=strict)
                    if obj is not _UNREADABLE_ROLLOUT_RECORD and process_rollout_object(obj, st):
                        return True
            if strict and parsed_offset != size:
                raise _RolloutFormatError("mixed_history")
    except (OSError, ValueError) as exc:
        if strict:
            raise _RolloutFormatError("mixed_history") from exc
        return False
    return False


@dataclass(frozen=True)
class WatchEvent:
    fd: int
    invalidated: bool


class FileWatcher(Protocol):
    def watch_fd(self, fd: int) -> None: ...

    def unwatch_fd(self, fd: int) -> None: ...

    def wait(self, timeout: float) -> list[WatchEvent]: ...

    def close(self) -> None: ...


class KqueueWatcher:
    def __init__(self) -> None:
        self._kqueue = select.kqueue()

    def watch_fd(self, fd: int) -> None:
        event = select.kevent(
            fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR,
            fflags=(select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE
                    | select.KQ_NOTE_RENAME | select.KQ_NOTE_ATTRIB),
        )
        self._kqueue.control([event], 0, 0)

    def unwatch_fd(self, fd: int) -> None:
        event = select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_DELETE)
        try:
            self._kqueue.control([event], 0, 0)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.EBADF):
                raise

    def wait(self, timeout: float) -> list[WatchEvent]:
        return [WatchEvent(event.ident, bool(event.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME)))
                for event in self._kqueue.control(None, 8, timeout)]

    def close(self) -> None:
        self._kqueue.close()


_OBSERVATION_CHUNK = 128 * 1024
_OBSERVATION_WINDOW = 64 * 1024 * 1024
_OBSERVATION_LINE = 1024 * 1024
_OBSERVATION_SECONDS = 0.750
_OBSERVATION_RECEIPT_LIMIT = 32 * 1024
_MAX_OBSERVED_OPENINGS = 16
_MAX_TOKEN_RESPONSES = 4096
_MAX_TOKEN_MODELS = 32
_MAX_TOKEN_COUNT = 2**53 - 1
_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")
_TOKEN_SUBCOUNTS = ("cached_input_tokens", "reasoning_output_tokens")
_TOKEN_MODEL = re.compile(r"[A-Za-z0-9._-]{1,128}")
_HEX_SHA256 = re.compile(r"[a-f0-9]{64}")
_THREAD_KEYS = ("thread_id", "threadId")
_TURN_KEYS = ("turn_id", "turnId")
_TOKEN_EPOCH_EVENTS = {"context_compacted", "thread_rolled_back"}


def _consensus_text(record: dict[str, Any], keys: tuple[str, str]) -> Optional[str]:
    values = [record[key] for key in keys if key in record]
    if values and all(isinstance(value, str) and value.strip() and value == values[0] for value in values):
        return values[0]
    return None


def _observation_ids_agree(record: dict[str, Any], thread: str, turn: Optional[str]) -> bool:
    for keys, expected in ((_THREAD_KEYS, thread), (_TURN_KEYS, turn)):
        if any(record.get(key) is not None for key in keys):
            actual = _consensus_text(record, keys)
            if actual is None or (expected is not None and actual != expected):
                return False
    return True


def _bounded_utf8(value: Any, byte_limit: int) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > byte_limit:
        return False
    try:
        return len(value.encode("utf-8")) <= byte_limit
    except UnicodeError:
        return False


def _token_integer(value: Any) -> bool:
    return type(value) is int and 0 <= value <= _MAX_TOKEN_COUNT


def _token_counts(raw: Any, *, stored: bool = False) -> Optional[dict[str, Optional[int]]]:
    if not isinstance(raw, dict) or (stored and raw.keys() != set(_TOKEN_FIELDS)):
        return None
    counts: dict[str, Optional[int]] = {}
    for key in ("input_tokens", "output_tokens", *_TOKEN_SUBCOUNTS):
        keys = (key, "cache_read_input_tokens") if key == "cached_input_tokens" else (key,)
        values = [raw[name] for name in keys if name in raw]
        if key in _TOKEN_SUBCOUNTS and (not values or stored and values == [None]):
            counts[key] = None
            continue
        if not values or not all(_token_integer(value) and value == values[0] for value in values):
            return None
        counts[key] = values[0]
    total = counts["input_tokens"] + counts["output_tokens"]
    supplied = raw.get("total_tokens", total)
    if not _token_integer(total) or not _token_integer(supplied) or supplied != total:
        return None
    if ((counts["cached_input_tokens"] or 0) > counts["input_tokens"]
            or (counts["reasoning_output_tokens"] or 0) > counts["output_tokens"]):
        return None
    return {key: total if key == "total_tokens" else counts[key] for key in _TOKEN_FIELDS}


def _sum_token_counts(left: dict[str, Any], right: dict[str, Any]) -> Optional[dict[str, Optional[int]]]:
    return _token_counts({
        key: None if left[key] is None or right[key] is None else left[key] + right[key] for key in _TOKEN_FIELDS
    }, stored=True)


def _observed_token_usage(source: str, buckets: dict[Optional[str], dict[str, Any]]) -> Optional[dict[str, Any]]:
    if not buckets:
        return None
    totals: Optional[dict[str, Any]] = dict.fromkeys(_TOKEN_FIELDS, 0)
    by_model = []
    for model in sorted(buckets, key=lambda model: (model is None, model or "")):
        counts = buckets[model]
        totals = _sum_token_counts(totals, counts)
        if totals is None:
            return None
        by_model.append({"model": model, "totals": counts})
    return {"coverage": "observed", "source": source, "totals": totals, "by_model": by_model}


def _legacy_snapshot(payload: dict[str, Any]) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    info = payload.get("info")
    if not isinstance(info, dict):
        return None, None
    total = _token_counts(info.get("total_token_usage"))
    capacity = info.get("model_context_window")
    if total is None or (capacity is not None and (
        not _token_integer(capacity) or total["total_tokens"] >= capacity
    )):
        return None, None
    return total, _token_counts(info.get("last_token_usage"))


def _legacy_delta(before: dict[str, Any], after: dict[str, Any], last: dict[str, Any]) -> Optional[dict[str, Any]]:
    delta = {}
    for key in _TOKEN_FIELDS:
        old, new = before[key], after[key]
        change = None if old is None or new is None else new - old
        if change is not None and (change < 0 or last[key] is not None and change != last[key]):
            return None
        delta[key] = change if last[key] is not None else None
    candidate = _token_counts(delta, stored=True)
    # Check known subset differences even if the corresponding last count was omitted.
    if candidate is None or any(
        before[key] is not None and after[key] is not None and after[key] - before[key] > delta[parent]
        for key, parent in zip(_TOKEN_SUBCOUNTS, ("input_tokens", "output_tokens"))
    ):
        return None
    return candidate


def _anchor_token_baseline(anchor: bytes, offset: int, thread_id: str) -> Optional[dict[str, Any]]:
    # Reuse bytes verified by the cursor fingerprint. The first record of a
    # nonzero anchor may have started before the verified bytes.
    baseline = None
    lines = anchor.split(b"\n")
    for raw in lines[1 if offset else 0:-1]:
        try:
            record = _strict_json(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            baseline = None
            continue
        if not isinstance(record, dict):
            continue
        kind, payload = record.get("type"), record.get("payload")
        event = _rollout_event_type(payload.get("type")) if kind == "event_msg" and isinstance(payload, dict) else None
        if kind in ("compacted", "token_usage_record") or event in _TOKEN_EPOCH_EVENTS:
            baseline = None
        elif event == "token_count":
            if _observation_ids_agree(payload, thread_id, None):
                baseline, _ = _legacy_snapshot(payload)
            else:
                baseline = None
    return baseline


class _WindowAccounting:
    def __init__(self, thread_id: str, turn_id: str, *, exclusive: bool, baseline: Optional[dict[str, Any]]):
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.exclusive = exclusive
        self.native_seen = False
        self.native_valid = True
        self.responses: dict[str, tuple[Optional[str], dict[str, Any]]] = {}
        self.buckets: dict[Optional[str], dict[str, Any]] = {}
        self.legacy_valid = True
        self.previous = baseline
        self.legacy_totals: Optional[dict[str, Any]] = None
        self.abort_error: Optional[dict[str, Any]] = None

    def _native_usage(self, payload: dict[str, Any], thread: Optional[str], turn: Optional[str]) -> None:
        if thread not in (None, self.thread_id) or turn not in (None, self.turn_id):
            return
        self.native_seen = True
        if not self.native_valid:
            return
        response = payload.get("response_id")
        counts = _token_counts(payload.get("usage"))
        if (thread != self.thread_id or turn != self.turn_id or not _nonempty_text(payload.get("session_id"))
                or not _bounded_utf8(response, 256) or counts is None):
            self.native_valid = False
            return
        value = payload.get("model")
        model = value if isinstance(value, str) and _TOKEN_MODEL.fullmatch(value) else None
        record = (model, counts)
        if response in self.responses:
            self.native_valid = self.responses[response] == record
            return
        if len(self.responses) >= _MAX_TOKEN_RESPONSES or (
            model is not None and model not in self.buckets and len(self.buckets) - (None in self.buckets) >= _MAX_TOKEN_MODELS
        ):
            self.native_valid = False
            return
        self.responses[response] = record
        prior = self.buckets.get(model)
        summed = counts if prior is None else _sum_token_counts(prior, counts)
        if summed is None:
            self.native_valid = False
        else:
            self.buckets[model] = summed

    def _legacy_usage(self, payload: dict[str, Any], *, before_opening: bool) -> None:
        total, last = _legacy_snapshot(payload)
        if before_opening:
            self.previous = total
            return
        if not self.legacy_valid or total is None or self.previous is None:
            self.legacy_valid = False
            return
        if total == self.previous:
            return
        delta = _legacy_delta(self.previous, total, last) if last is not None else None
        if delta is not None and self.legacy_totals is not None:
            delta = _sum_token_counts(self.legacy_totals, delta)
        self.legacy_valid = delta is not None
        self.legacy_totals, self.previous = delta, total

    def accept(self, obj: Any, *, before_opening: bool, opening: bool) -> None:
        if not isinstance(obj, dict):
            return
        kind, payload = obj.get("type"), obj.get("payload")
        if not isinstance(payload, dict):
            if kind == "token_usage_record" and not before_opening:
                self.native_seen, self.native_valid = True, False
            return
        thread, turn = _consensus_text(payload, _THREAD_KEYS), _consensus_text(payload, _TURN_KEYS)
        event = _rollout_event_type(payload.get("type")) if kind == "event_msg" else None
        own_scope = _observation_ids_agree(payload, self.thread_id, self.turn_id)
        if kind == "response_item":
            metadata = payload.get("internal_chat_message_metadata_passthrough")
            if isinstance(metadata, dict):
                own_scope = own_scope and _observation_ids_agree(metadata, self.thread_id, self.turn_id)
        if not own_scope and kind in ("event_msg", "token_usage_record", "turn_context", "response_item"):
            self.exclusive = False
        if kind == "compacted" or event in _TOKEN_EPOCH_EVENTS:
            if before_opening:
                self.previous = None
            else:
                self.legacy_valid = False
        elif kind == "token_usage_record":
            if before_opening:
                self.previous = None
                if thread == self.thread_id and turn == self.turn_id:
                    self.native_seen, self.native_valid = True, False
            else:
                self._native_usage(payload, thread, turn)
        elif event == "token_count" and own_scope:
            self._legacy_usage(payload, before_opening=before_opening)
        if not opening and (event == "task_started" or event in _ROLLOUT_TERMINAL_EVENTS):
            self.exclusive = False
        if before_opening or opening or not self.exclusive:
            return
        # A later unscoped record may be output or sampling for the same turn.
        # Only the last explicitly non-retrying error can survive to the abort.
        self.abort_error = None
        if event == "error" and thread == self.thread_id and turn == self.turn_id:
            retry = [payload[key] for key in ("will_retry", "willRetry") if key in payload]
            if retry and all(value is False for value in retry):
                flat = {key: value for key, value in payload.items()
                        if key not in {"type", *_THREAD_KEYS, *_TURN_KEYS, "will_retry", "willRetry"}}
                fields = _decode_turn_error(payload.get("error", flat))
                if _error_code_key(fields["error_code"]) in _NON_TERMINAL_ERROR_CODES:
                    return
                if fields["error_code"] is not None or fields["error_message"] is not None:
                    self.abort_error = _bounded_side_error(fields)

    def usage(self) -> Optional[dict[str, Any]]:
        if self.native_seen:
            return _observed_token_usage("token_usage_record", self.buckets) if self.native_valid else None
        if self.exclusive and self.legacy_valid and self.legacy_totals is not None:
            return _observed_token_usage("token_count", {None: self.legacy_totals})
        return None


def _canonical_observation_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _bounded_side_error(fields: dict[str, Any]) -> dict[str, Any]:
    bounded = dict(fields)
    for key, limit in (("error_code", 128), ("error_message", 2048)):
        value = fields[key]
        if value:
            encoded = value.encode("utf-8", errors="replace")[:limit]
            text = encoded.decode("utf-8", errors="ignore")
            bounded[key] = text if text.strip() else None
    return bounded


class _TerminalWindow:
    """Bind supplemental data to the complete raw lines already observed on one FD."""

    def __init__(self, fingerprint: dict[str, Any], *, exclusive: bool):
        self.fingerprint = fingerprint
        self.floor = fingerprint["offset"]
        self.exclusive = exclusive
        self.baseline: Optional[dict[str, Any]] = None
        self.sha256 = hashlib.sha256()
        self.openings: dict[str, Optional[int]] = {}

    def add(self, raw_line: bytes, start: int, end: int) -> bool:
        if end - self.floor > _OBSERVATION_WINDOW or end - start > _OBSERVATION_LINE:
            return False
        self.sha256.update(raw_line)
        self.sha256.update(b"\n")
        return True

    def track_opening(self, obj: Any, start: int, thread_id: str) -> bool:
        if not isinstance(obj, dict) or obj.get("type") != "event_msg":
            return True
        payload = obj.get("payload")
        if not isinstance(payload, dict) or _rollout_event_type(payload.get("type")) != "task_started":
            return True
        thread = _consensus_text(payload, _THREAD_KEYS)
        turn = _consensus_text(payload, _TURN_KEYS)
        if (turn != payload.get("turn_id") or not _bounded_utf8(turn, 256)
                or (any(key in payload for key in _THREAD_KEYS) and thread != thread_id)):
            return True
        if turn in self.openings:
            self.openings[turn] = None  # Repeated openings cannot prove a unique start.
        else:
            self.openings[turn] = start
        return len(self.openings) <= _MAX_OBSERVED_OPENINGS

    def finish(
        self, fd: int, end: int, thread_id: str, turn_id: str, state: TurnWatchState,
        dispatch_seq: Optional[int], deadline: float,
    ) -> Optional[tuple[dict[str, Any], dict[str, Any]]]:
        opening = self.openings.get(turn_id)
        if opening is None or not 0 <= self.floor <= opening < end <= self.floor + _OBSERVATION_WINDOW:
            return None
        cutoff = min(deadline, time.monotonic() + _OBSERVATION_SECONDS)
        if time.monotonic() >= cutoff:
            return None
        try:
            before = os.fstat(fd)
            if (end > before.st_size or (before.st_dev, before.st_ino) != (self.fingerprint["dev"], self.fingerprint["ino"])
                    or not verify_fd_fingerprint(fd, self.fingerprint)):
                return None
            accounting = _WindowAccounting(thread_id, turn_id, exclusive=self.exclusive, baseline=self.baseline)
            splitter = ChunkLineSplitter(_OBSERVATION_LINE)
            digest = hashlib.sha256()
            position = line_end = self.floor
            while position < end:
                if time.monotonic() >= cutoff:
                    return None
                size = min(_OBSERVATION_CHUNK, end - position)
                raw = os.pread(fd, size, position)
                if len(raw) != size:
                    return None
                position += size
                digest.update(raw)
                for line, length in splitter.feed_with_lengths(raw):
                    start, line_end = line_end, line_end + length
                    obj = _strict_json(line.decode("utf-8"))
                    if line_end < end:
                        accounting.accept(obj, before_opening=start < opening, opening=start == opening)
            if line_end != end or digest.digest() != self.sha256.digest():
                return None
            cursor = compute_fd_fingerprint(fd, end, require_complete=True)
            if _file_identity(os.fstat(fd)) != _file_identity(before) or time.monotonic() >= cutoff:
                return None
            side = accounting.abort_error if (accounting.exclusive and state.terminal_status == "turn_aborted"
                                               and state.terminal_event["payload"].get("error") is None) else None
            observation = {
                "v": 1, "thread_id": thread_id, "turn_id": turn_id, "run_token": state.run_token,
                "dispatch_seq": dispatch_seq, "dev": before.st_dev, "ino": before.st_ino,
                "floor": self.floor, "opening": opening, "end": end, "range_sha256": digest.hexdigest(),
                "terminal_sha256": hashlib.sha256(_canonical_observation_json(state.terminal_event)).hexdigest(),
                "abort_error": side, "token_usage": accounting.usage(),
            }
            if len(_canonical_observation_json(observation)) <= _OBSERVATION_RECEIPT_LIMIT and time.monotonic() < cutoff:
                return observation, cursor
        except (OSError, ValueError, RecursionError):
            return None
        return None


def _valid_observation_cursor(fp: Any, offset: int, dev: Any, ino: Any) -> bool:
    if not isinstance(fp, dict) or not all(type(value) is int for value in (offset, dev, ino)):
        return False
    if offset < 0 or dev < 0 or ino <= 0:
        return False
    size = min(ANCHOR_WINDOW_BYTES, offset)
    expected = {"dev": dev, "ino": ino, "offset": offset, "head_len": size,
                "anchor_start": offset - size, "anchor_len": size}
    if any(type(fp.get(key)) is not int or fp[key] != value for key, value in expected.items()):
        return False
    hashes = (fp.get("head_sha256"), fp.get("anchor_sha256"))
    return all(isinstance(value, str) and (_HEX_SHA256.fullmatch(value) if size else value == "") for value in hashes)


def _checkpoint_terminal_status(checkpoint: dict[str, Any], expected_turn: Optional[str]) -> Optional[str]:
    target = checkpoint.get("target_turn_id") or expected_turn
    if not isinstance(target, str) or not target or expected_turn not in (None, target):
        return None
    event = checkpoint.get("terminal_event")
    payload = event.get("payload") if isinstance(event, dict) and event.get("type") == "event_msg" else None
    if not isinstance(payload, dict):
        return None
    wire = _rollout_event_type(payload.get("type"))
    if wire not in _ROLLOUT_TERMINAL_EVENTS:
        return None
    if payload.get("turn_id") != target and not (
        wire == "turn_aborted" and _question_wire().lifecycle_turn_id(payload) is None
        and isinstance(checkpoint.get("turn_start_times"), dict) and checkpoint.get("requires_explicit_abort") is not True
    ):
        return None
    status = _task_completion_status(payload) if wire == "task_complete" else wire
    return status if checkpoint.get("terminal_status") in (wire, status) else None


def _valid_stored_token_usage(usage: Any) -> bool:
    if usage is None:
        return True
    if (not isinstance(usage, dict) or usage.keys() != {"coverage", "source", "totals", "by_model"}
            or usage["coverage"] != "observed" or usage["source"] not in ("token_usage_record", "token_count")
            or _token_counts(usage["totals"], stored=True) is None):
        return False
    rows = usage["by_model"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_TOKEN_MODELS + 1:
        return False
    buckets = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"model", "totals"}:
            return False
        model, counts = row["model"], _token_counts(row["totals"], stored=True)
        if (model is not None and (not isinstance(model, str) or not _TOKEN_MODEL.fullmatch(model))
                or counts is None or model in buckets):
            return False
        buckets[model] = counts
    if len(buckets) - (None in buckets) > _MAX_TOKEN_MODELS or (usage["source"] == "token_count" and set(buckets) != {None}):
        return False
    return usage == _observed_token_usage(usage["source"], buckets)


def _valid_stored_side_error(fields: Any) -> bool:
    if fields is None:
        return True
    if not isinstance(fields, dict) or fields.keys() != {*_ERROR_SUMMARY_KEYS, *_ERROR_TEXT_KEYS}:
        return False
    if not all(fields[key] is None or _bounded_utf8(fields[key], limit) for key, limit in (
        ("error_code", 128), ("error_message", 2048), ("error_additional_details", 1024),
    )):
        return False
    kind, status, details = (fields[key] for key in ("error_limit_kind", "error_http_status", "error_additional_details"))
    return ((kind is None or isinstance(kind, str) and kind in _ERROR_KINDS)
            and (status is None or _valid_http_status(status))
            and (details is None or details == _redact_error_text(details, 1024))
            and (fields["error_code"] is not None or fields["error_message"] is not None))


def _validated_terminal_observation(
    dispatch: dict[str, Any], checkpoint: dict[str, Any], thread_id: str,
) -> Optional[dict[str, Any]]:
    obs = checkpoint.get("terminal_observation_v1")
    required = {"v", "thread_id", "turn_id", "run_token", "dispatch_seq", "dev", "ino", "floor", "opening", "end",
                "range_sha256", "terminal_sha256", "abort_error", "token_usage"}
    if not isinstance(obs, dict) or obs.keys() != required or type(obs["v"]) is not int or obs["v"] != 1:
        return None
    target = checkpoint.get("target_turn_id") or dispatch.get("target_turn_id")
    token, seq = dispatch.get("run_token"), dispatch.get("dispatch_seq")
    status = _checkpoint_terminal_status(checkpoint, dispatch.get("target_turn_id"))
    if (status is None or dispatch.get("thread_id") != thread_id or obs["thread_id"] != thread_id
            or obs["turn_id"] != target or not isinstance(token, str) or not token or obs["run_token"] != token
            or type(seq) is not int or seq <= 0 or type(obs["dispatch_seq"]) is not int or obs["dispatch_seq"] != seq):
        return None
    floor, opening, end = (obs[key] for key in ("floor", "opening", "end"))
    if (not all(type(value) is int for value in (floor, opening, end, checkpoint.get("offset")))
            or not 0 <= floor <= opening < end <= floor + _OBSERVATION_WINDOW
            or end != checkpoint["offset"] or floor != dispatch.get("start_offset")
            or not _valid_observation_cursor(checkpoint.get("fingerprint"), end, obs["dev"], obs["ino"])
            or not _valid_observation_cursor(dispatch.get("start_fingerprint"), floor, obs["dev"], obs["ino"])):
        return None
    if not all(isinstance(obs[key], str) and _HEX_SHA256.fullmatch(obs[key]) for key in ("range_sha256", "terminal_sha256")):
        return None
    event = checkpoint["terminal_event"]
    payload = event["payload"]
    if (any(key in payload for key in _THREAD_KEYS) and _consensus_text(payload, _THREAD_KEYS) != thread_id
            or obs["abort_error"] is not None and (status != "turn_aborted" or payload.get("error") is not None)):
        return None
    if not _valid_stored_token_usage(obs["token_usage"]) or not _valid_stored_side_error(obs["abort_error"]):
        return None
    try:
        if (len(_canonical_observation_json(obs)) <= _OBSERVATION_RECEIPT_LIMIT
                and hashlib.sha256(_canonical_observation_json(event)).hexdigest() == obs["terminal_sha256"]):
            # Older checkpoints could attribute a failed steer to a later manual stop.
            if _error_code_key((obs["abort_error"] or {}).get("error_code")) in _NON_TERMINAL_ERROR_CODES:
                return {**obs, "abort_error": None}
            return obs
    except (ValueError, RecursionError):
        pass
    return None


class RolloutFollower:
    """
    Zero-polling macOS kqueue follower with:
    - Zero-TOCTOU open-first fd verification via `os.pread`
    - O(N) chunk-list streaming line reassembly
    - Old-FD complete tail drain BEFORE switching to a rotated inode
    - Fixed-length head + rolling pre-cursor anchor digest verified before every drain
    - Per-event busy/idle transition tracking and checkpoint persistence callback
    """

    def __init__(
        self,
        rollout_path: Path,
        start_offset: int,
        codex_home: Path,
        thread_id: str,
        expected_fingerprint: Optional[dict[str, Any]] = None,
        *,
        require_header: bool = False,
        survey_question_prefix: bool = False,
    ):
        self.rollout_path = rollout_path
        self.live_path = _plaintext_rollout_path(rollout_path)
        self.require_header = require_header or rollout_path != self.live_path
        self.offset = start_offset
        self.parsed_offset = start_offset
        self.codex_home = codex_home
        self.thread_id = thread_id
        self.expected_fingerprint = expected_fingerprint
        self.splitter = ChunkLineSplitter()
        self.fd: Optional[int] = None
        self.strict_records = False
        self.session_verified = False
        self.survey_question_prefix = survey_question_prefix
        self.skipped_question_prefix: tuple[int, Optional[set[str]]] = (0, set())
        self.dev: Optional[int] = None
        self.ino: Optional[int] = None
        self.head_len: int = 0
        self.head_sha256: str = ""
        self.anchor_start: int = 0
        self.anchor_len: int = 0
        self.anchor_sha256: str = ""
        self.pending_reopen: bool = False
        self.boundary_verified = False
        self.guard_checkpoint_verified = False
        self.replay_initial_archives = False
        self.seen_inodes: set[tuple[int, int]] = set()
        self.recovery_successors: set[tuple[int, int]] = set()
        self.explicit_terminal_only: Optional[str] = None
        self.copied_cursor_proof: Optional[_CopiedCursorProof] = None
        self.repeated_live_prefix: Optional[dict[str, Any]] = None
        self.directory_mtime_ns: Optional[int] = None
        self.watcher: Optional[FileWatcher] = None
        self.replay_opening: Optional[_OpenRolloutTurn] = None
        self.observation_window: Optional[_TerminalWindow] = None
        self.terminal_checkpoint: Optional[dict[str, Any]] = None
        self.wait_deadline: Optional[float] = None

    def open(self, *, snapshot_fd: Optional[int] = None, storage: _PlaintextStorage = _PlaintextStorage()) -> None:
        self.watcher = KqueueWatcher()
        self.directory_mtime_ns = self._live_directory_mtime()
        if snapshot_fd is not None:
            if not verify_fd_fingerprint(snapshot_fd, self.expected_fingerprint):
                raise RuntimeError("The rollout changed during attachment. Retry watch --attach-active.")
            self._attach_open_fd(os.dup(snapshot_fd), self.live_path, storage)
            self.boundary_verified = True
            return
        if self.expected_fingerprint:
            matched = self._open_matching_cursor(
                [self.live_path], self.offset, self.expected_fingerprint, allow_copy=False,
            ) or self._open_matching_start(self._initial_candidates(), self.offset, self.expected_fingerprint)
            if matched:
                self.boundary_verified = True
                return
            self.offset = 0
            self.parsed_offset = 0
        try:
            fd, storage = self._open_segment_fd(self.live_path)
        except FileNotFoundError:
            self.offset = 0
            self.parsed_offset = 0
            self.splitter.clear()
            self.pending_reopen = True
            return
        if self.expected_fingerprint and storage.compressed_twin:
            os.close(fd)
            raise _RolloutFormatError("mixed_history")
        self._attach_open_fd(fd, self.live_path, storage)

    def _open_segment_fd(self, path: Path) -> tuple[int, _PlaintextStorage]:
        with _open_plaintext_rollout(
            path, self.codex_home, self.thread_id, require_header=self.require_header and path == self.live_path,
        ) as (fd, _, storage):
            return os.dup(fd), storage

    def _initial_candidates(self) -> list[Path]:
        paths = find_all_rollout_segments_chronological(self.codex_home, self.thread_id, self.live_path)
        return [self.live_path, *(path for path in paths if path != self.live_path)]

    def _archive_candidates(self, paths: list[Path]) -> list[Path]:
        return [
            path for path in paths
            if path != self.live_path and (not path.name.endswith(".jsonl") or "archived_sessions" in path.parts)
        ]

    def _open_matching_start(
        self, paths: list[Path], offset: int, fingerprint: dict[str, Any],
        evidence: Optional[tuple[Optional[str], Optional[str]]] = None,
    ) -> bool:
        # A live replacement can repeat the first session_meta line while earlier work lives in archives.
        # Content alone therefore identifies an initial dispatch boundary only in an archived segment.
        if self._open_matching_cursor(paths, offset, fingerprint, allow_copy=False, evidence=evidence):
            if self.rollout_path == self.live_path and evidence is not None:
                self._recover_copied_fd(evidence)
            return True
        archived = self._archive_candidates(paths)
        if evidence is not None:
            if self._open_matching_cursor(archived, offset, fingerprint, evidence=evidence):
                return True
            if evidence[1] is not None:
                return False
        return self._open_matching_cursor(archived, offset, fingerprint)

    def _open_matching_cursor(
        self, paths: list[Path], offset: int, fingerprint: dict[str, Any], *, allow_copy: bool = True,
        evidence: Optional[tuple[Optional[str], Optional[str]]] = None,
    ) -> bool:
        """Attach the exact FD whose original identity or copied prefix matches the cursor."""
        if fingerprint.get("offset") != offset:
            return False
        content_fingerprint = _fingerprint_content(fingerprint)
        fingerprints = [fingerprint]
        if allow_copy and offset > 0 and content_fingerprint.get("head_sha256") and content_fingerprint.get("anchor_sha256"):
            fingerprints.append(content_fingerprint)
        for expected in fingerprints:
            original = expected.get("dev") is not None and expected.get("ino") is not None
            for path in paths:
                try:
                    fd, storage = self._open_segment_fd(path)
                except (OSError, ValueError, _RolloutFormatError):
                    continue
                try:
                    if not verify_fd_fingerprint(fd, expected):
                        continue
                    proof = None
                    if not original and evidence is not None:
                        proof = _fd_recovery_evidence(fd, offset, *evidence)
                        if proof is None:
                            continue
                    if storage.compressed_twin:
                        _check_rollout_turns(fd, offset, storage)
                    self.offset = self.parsed_offset = offset
                    attached_fd, fd = fd, None
                    self._attach_open_fd(attached_fd, path, storage)
                    self.offset = self.parsed_offset = offset
                    self.head_len = expected.get("head_len", min(ANCHOR_WINDOW_BYTES, offset))
                    self.head_sha256 = expected.get("head_sha256", "")
                    self.anchor_start = expected.get("anchor_start", 0)
                    self.anchor_len = expected.get("anchor_len", 0)
                    self.anchor_sha256 = expected.get("anchor_sha256", "")
                    if evidence is not None and evidence[1] is not None:
                        self.copied_cursor_proof = proof
                    if path != self.live_path:
                        self.repeated_live_prefix = content_fingerprint
                    return True
                finally:
                    if fd is not None:
                        os.close(fd)
        return False

    def open_for_resume(
        self, inflight: dict[str, Any], *, snapshot: Optional[list[_ReconcileSegment]] = None,
        deadline: Optional[float] = None, observe_questions: bool = True,
    ) -> TurnWatchState:
        """Recover a live cursor or drain an already validated, fixed-size snapshot."""
        if snapshot is not None:
            return self._resume_snapshot(inflight, snapshot, deadline)
        self.watcher = KqueueWatcher()
        self.directory_mtime_ns = self._live_directory_mtime()
        checkpoint = inflight.get("checkpoint")
        if not isinstance(checkpoint, dict):
            checkpoint = {}
        target = checkpoint.get("target_turn_id") or inflight.get("target_turn_id")
        stored_starts = checkpoint.get("turn_start_times")
        current_checkpoint = isinstance(stored_starts, dict)
        requires_explicit_abort = checkpoint.get("requires_explicit_abort") is True
        turn_start_times = {
            turn_id: timestamp for turn_id, timestamp in stored_starts.items()
            if isinstance(turn_id, str) and _parse_timing_timestamp(timestamp) is not None
        } if current_checkpoint else {}
        turn_client_ids = _stored_client_turn_ids(checkpoint.get("turn_client_ids"))
        stored_roots = checkpoint.get("turn_root_ids")
        turn_root_ids = {
            target: stored_roots[target]
        } if isinstance(target, str) and isinstance(stored_roots, dict) and (
            stored_roots.get(target) == "" or _question_wire().identity_text(stored_roots.get(target))
        ) else {}
        event = checkpoint.get("terminal_event")
        terminal = _checkpoint_terminal_status(checkpoint, inflight.get("target_turn_id"))
        if terminal:
            self.rollout_path = Path(checkpoint.get("rollout_path") or self.live_path)
            if checkpoint.get("question_entries_v1"):
                cp_offset, cp_fp = checkpoint.get("offset"), checkpoint.get("fingerprint")
                paths = [self.rollout_path, *self._initial_candidates()]
                if not isinstance(cp_offset, int) or not isinstance(cp_fp, dict) or not self._open_matching_cursor(
                    list(dict.fromkeys(paths)), cp_offset, cp_fp, evidence=(inflight.get("run_token"), target),
                ):
                    raise _RolloutFormatError("unavailable")
                self._validate_unread_sessions()
            resolved_terminal_id = None
            if "terminal_client_turn_id" in checkpoint:
                raw_terminal_id = checkpoint["terminal_client_turn_id"]
                if raw_terminal_id is None:
                    resolved_terminal_id = (None,)
                else:
                    validated = _consistent_client_turn_id((raw_terminal_id,))
                    resolved_terminal_id = (
                        _merge_client_turn_ids((validated,), event["payload"])[0]
                        if (validated is not None and isinstance(event, dict)
                            and isinstance(event.get("payload"), dict)
                            and _question_event_identity_agrees(event, self.thread_id))
                        else None,
                    )
            return TurnWatchState(
                run_token=inflight.get("run_token"), target_turn_id=target, saw_target_marker=True,
                terminal_status=terminal, terminal_event=event, turn_start_times=turn_start_times, turn_root_ids=turn_root_ids,
                turn_client_ids=turn_client_ids,
                resolved_terminal_client_turn_id=resolved_terminal_id,
                terminal_observation=_validated_terminal_observation(inflight, checkpoint, self.thread_id),
                compactions=checkpoint.get("compactions", 0),
                non_object_lines_skipped=checkpoint.get("non_object_lines_skipped", 0),
            )

        candidate = self._live_candidate()
        storage = _PlaintextStorage()
        if candidate is not None:
            try:
                with _open_plaintext_rollout(
                    candidate, self.codex_home, self.thread_id, require_header=self.require_header,
                ) as (_, _, storage):
                    pass
            except FileNotFoundError:
                pass  # Continue consulting already-recorded rotations during a rename gap.
        paths = self._initial_candidates()
        cp_fp = checkpoint.get("fingerprint")
        cp_offset = checkpoint.get("offset")
        cp_path = Path(checkpoint.get("rollout_path") or self.live_path)
        cp_paths = [cp_path, *(path for path in paths if path != cp_path)]
        active = checkpoint.get("active_turns")
        entries = checkpoint.get("question_entries_v1")
        recover_questions = observe_questions and not entries
        self.survey_question_prefix = recover_questions
        # Replay old checkpoints to recover start evidence and competing turns.
        # Older cursors could also skip the terminal that confirmed an inactive target.
        if (
            current_checkpoint and target and (active is None or target in active)
            and isinstance(cp_fp, dict) and isinstance(cp_offset, int)
            and self._open_matching_cursor(cp_paths, cp_offset, cp_fp, evidence=(inflight.get("run_token"), target))
        ):
            if self.rollout_path == self.live_path:
                self._recover_copied_fd((inflight.get("run_token"), target))
            self._allow_newer_unstamped_segments(cp_fp, paths)
            self.guard_checkpoint_verified = (
                not requires_explicit_abort and self.fd is not None
                and self.copied_cursor_proof is None and verify_fd_fingerprint(self.fd, cp_fp)
            )
            saved_history = checkpoint.get("question_history_v1")
            restored = None
            if isinstance(saved_history, dict) or isinstance(entries, dict):
                history = (_OpenRolloutHistory.from_question_checkpoint(saved_history) if isinstance(saved_history, dict)
                           else _question_watch_history(active or [target],
                                                        deserialize_pending_null_aborts(checkpoint.get("pending_null_aborts"))))
                restored = _QuestionTracker(history)
                restored.entries = entries if isinstance(entries, dict) else {}
                ended_turns = dict.fromkeys(checkpoint.get("question_ended_turns_v1") or ())
                restored.ended_turns = {turn: index for index, turn in enumerate(ended_turns, 1)}
                restored.history.uncertain_terminals.update(checkpoint.get("question_uncertain_terminals_v1") or ())
            restored_telemetry = _restore_rollout_history(checkpoint.get("telemetry_history_v1"))
            if restored_telemetry is None and restored is not None and isinstance(saved_history, dict):
                restored_telemetry = deepcopy(restored.history)
            if restored_telemetry is not None and not self.guard_checkpoint_verified:
                restored_telemetry.prefix_complete = False
            state = TurnWatchState(
                run_token=inflight.get("run_token"), target_turn_id=target, saw_target_marker=True,
                active_turns=set(active or [target]), question_tracker=restored,
                telemetry_history=restored_telemetry,
                active_queue_turns=list(checkpoint.get("active_queue_turns") or []),
                turn_start_times=turn_start_times, turn_root_ids=turn_root_ids, turn_client_ids=turn_client_ids,
                foreign_turn_ids=set(checkpoint.get("foreign_turn_ids") or []),
                pending_null_aborts=deserialize_pending_null_aborts(checkpoint.get("pending_null_aborts")),
                requires_explicit_abort=requires_explicit_abort,
                compactions=checkpoint.get("compactions", 0),
                non_object_lines_skipped=checkpoint.get("non_object_lines_skipped", 0),
            )
            if (recover_questions and self.fd is not None and self.copied_cursor_proof is None
                    and verify_fd_fingerprint(self.fd, cp_fp)):
                _seed_watch_question_prefix(self, state, cp_fp)
            return state

        # A lost cursor can still supply the start of an already confirmed turn.
        # The replay must establish that same ID before using its timing.
        state = TurnWatchState(
            run_token=inflight.get("run_token"), remembered_turn_id=target, saw_target_marker=bool(target),
            turn_start_times={target: turn_start_times[target]}
            if isinstance(target, str) and target in turn_start_times else {},
        )
        start_fp = inflight.get("start_fingerprint")
        start_offset = int(inflight["start_offset"])
        if isinstance(start_fp, dict):
            evidence = (state.run_token, target) if state.run_token or target else None
            self.boundary_verified = self._open_matching_start(paths, start_offset, start_fp, evidence)
        elif self.live_path.is_file() and not storage.compressed_twin:
            self._open_segment_from_start(self.live_path, start_offset)
            self.boundary_verified = self.offset == start_offset
        # A verified dispatch prefix can survive a rewrite that erased the checkpoint's
        # active turns. Only infer anonymous aborts when the same replay FD proves both cursors.
        checkpoint_verified = not checkpoint or (
            self.fd is not None and isinstance(cp_fp, dict) and isinstance(cp_offset, int)
            and cp_fp.get("dev") is not None and cp_fp.get("ino") is not None
            and cp_fp.get("offset") == cp_offset and verify_fd_fingerprint(self.fd, cp_fp)
        )
        state.requires_explicit_abort = (
            requires_explicit_abort or not self.boundary_verified
            or not isinstance(start_fp, dict) or not checkpoint_verified
        )
        if self.boundary_verified:
            open_history = _OpenRolloutHistory()
            state.active_turns, state.pending_null_aborts = scan_history_state_before_offset(
                self.rollout_path, start_offset, fd=self.fd, open_history=open_history, identity_thread=self.thread_id,
            )
            state.observation_prefix_idle = open_history.idle
            state.question_history = open_history
            state.turn_client_ids = open_history.client_turn_ids()
            if checkpoint_verified and isinstance(start_fp, dict):
                self.expected_fingerprint = start_fp
            self._allow_newer_unstamped_segments(start_fp, paths)
        else:
            if storage.compressed_twin:
                raise _RolloutFormatError("mixed_history")
            self.pending_reopen = True
            self.replay_initial_archives = True
        return state

    def _resume_snapshot(
        self, inflight: dict[str, Any], segments: list[_ReconcileSegment], deadline: float,
    ) -> TurnWatchState:
        state = TurnWatchState(run_token=inflight["run_token"], thread_id=self.thread_id)
        if not segments:
            return state
        floor = inflight.get("start_offset")
        start = _reconcile_cursor(segments, floor, inflight.get("start_fingerprint"))
        decoded_audit = len(segments) == 1 and segments[start].decoded_audit
        checkpoint = inflight.get("checkpoint")
        target = inflight.get("target_turn_id")
        if checkpoint is not None:
            cp_index = _reconcile_cursor(segments, checkpoint.get("offset"), checkpoint.get("fingerprint"))
            if decoded_audit and any(
                checkpoint["fingerprint"][key] != inflight["start_fingerprint"][key] for key in ("dev", "ino")
            ):
                raise ValueError("Compressed audit cursors identify different original rollouts.")
            if (cp_index, checkpoint["offset"]) < (start, floor):
                raise ValueError("Checkpoint precedes the verified dispatch cursor.")
            target = checkpoint.get("target_turn_id") or target

        self.expected_fingerprint = compute_fd_fingerprint(segments[start].fd, floor, require_complete=True)
        self.boundary_verified = True
        # Anonymous aborts require a single continuous verified prefix and suffix.
        state.requires_explicit_abort = len(segments) > 1 or (
            checkpoint is not None and checkpoint.get("requires_explicit_abort") is True
        )
        history = _scan_open_rollout_turns(
            segments[start].fd, floor, deadline=deadline, expected_thread=self.thread_id,
            record_limit=_RECONCILE_RECORDS,
        )
        state.active_turns = {key for key in history.active if isinstance(key, str)}
        state.turn_client_ids = history.client_turn_ids()
        question_round = bool(checkpoint and checkpoint.get("question_entries_v1"))
        if question_round:
            state.question_tracker = _QuestionTracker(history)
        else:
            state.requires_explicit_abort |= bool(history.pending) or len(state.active_turns) != len(history.active)
        state.observation_prefix_idle = history.idle
        state.telemetry_history = deepcopy(history)
        if state.requires_explicit_abort:
            state.telemetry_history.prefix_complete = False

        terminal = terminal_path = terminal_position = None
        own_marker_ids: set[str] = set()
        earlier_terminals: set[str] = set()
        explicit_terminals: dict[str, dict[str, Any]] = {}
        conflicts: set[str] = set()
        try:
            for index, segment in enumerate(segments):
                self.fd = segment.fd  # Borrow the verified descriptor from the snapshot.
                self.dev, self.ino = _file_identity(os.fstat(segment.fd))[:2]
                self.rollout_path = segment.path
                self.offset = self.parsed_offset = floor if index == start else 0
                if index == start:
                    self._begin_observation(state)
                else:
                    self.observation_window = None
                for offset, end, obj, line in _snapshot_rollout_records(
                    segment.fd, segment.size, strict=True, deadline=deadline, expected_thread=self.thread_id,
                    record_limit=_RECONCILE_RECORDS,
                ):
                    payload = obj["payload"]
                    event = _rollout_event_type(payload.get("type")) if obj["type"] == "event_msg" else None
                    turn = _question_wire().lifecycle_turn_id(payload) if event else None
                    if question_round and line is None:
                        _verify_question_skeleton(obj, self.thread_id, state.question_tracker)
                    if index < start or index == start and offset < floor:
                        if event in _ROLLOUT_TERMINAL_EVENTS and isinstance(turn, str):
                            earlier_terminals.add(turn)
                        if question_round and obj["type"] == "response_item" and payload.get("type") == "function_call":
                            wire = _question_wire()
                            valid, owner = wire.question_record_owner(obj, self.thread_id)
                            if valid:
                                wire.record_tool_call(payload, owner, state.question_tracker.tool_calls)
                        continue

                    if question_round and (event == "task_started" or event in _ROLLOUT_TERMINAL_EVENTS):
                        if not _question_event_identity_agrees(obj, self.thread_id):
                            state.question_tracker.observe(obj, thread=self.thread_id)
                            continue
                    if isinstance(turn, str):
                        if event in _ROLLOUT_TERMINAL_EVENTS:
                            if turn in explicit_terminals and obj != explicit_terminals[turn]:
                                conflicts.add(turn)
                            explicit_terminals[turn] = obj
                        elif event == "task_started" and turn in explicit_terminals:
                            conflicts.add(turn)
                        elif event == "task_started" and terminal is not None and turn == state.target_turn_id:
                            conflicts.add(turn)
                    message = _rollout_user_message(obj["type"], payload)
                    if question_round and message and not _question_wire().question_record_owner(obj, self.thread_id)[0]:
                        continue
                    if message and message[1]:
                        token = extract_bridge_header_token(message[0], state.run_token)
                        if token == state.run_token:
                            _reconcile_terminal_identity(obj, self.thread_id)
                            own_marker_ids.add(message[1])
                        elif terminal is not None and token is not None:
                            conflicts.add(message[1])
                    # Match watch's terminal state while still validating every suffix record.
                    if terminal is not None:
                        continue
                    if event == "task_started" and not turn and not question_round:
                        state.requires_explicit_abort = True
                    self.parsed_offset = end
                    window = self.observation_window
                    # A skeleton has no original bytes to include in an observation digest.
                    if window is not None and (line is None or not window.add(line, offset, end)
                                               or not window.track_opening(obj, offset, self.thread_id)):
                        self.observation_window = None
                    done = (_process_question_watch_record(obj, state, self.thread_id) if question_round
                            else process_rollout_object(obj, state))
                    if state.telemetry_history is not None:
                        if state.requires_explicit_abort:
                            state.telemetry_history.prefix_complete = False
                        else:
                            matched_terminal = state.terminal_event if done else None
                            if state.telemetry_history.prefix_complete:
                                opening_ids = _observe_lifecycle_client_ids(
                                    state.telemetry_history, obj, matched_terminal, self.thread_id, state.target_turn_id,
                                )
                                if opening_ids is not None:
                                    state.observed_opening_client_ids = opening_ids
                            elif (matched_terminal is not None and isinstance(matched_terminal.get("payload"), dict)
                                  and _question_wire().lifecycle_turn_id(matched_terminal["payload"]) is None):
                                state.observed_opening_client_ids = ()
                    if done:
                        terminal = state.terminal_event
                        _reconcile_terminal_identity(terminal, self.thread_id)
                        terminal_path, terminal_position = segment.path, (index, end)
                        self._finish_observation(obj, state, inflight["dispatch_seq"], deadline, checkpoint=True)
        finally:
            self.fd = None
            self.observation_window = None

        observed_turn = state.target_turn_id
        if (len(own_marker_ids) > 1 or target is not None and target != observed_turn
                or observed_turn is not None and (
                    observed_turn in state.foreign_turn_ids or own_marker_ids and observed_turn not in own_marker_ids
                )):
            raise ValueError("Conflicting rollout evidence for the dispatch turn.")
        if terminal is not None:
            if (observed_turn is None or observed_turn in state.active_turns
                    or observed_turn in earlier_terminals or observed_turn in conflicts
                    or explicit_terminals.get(observed_turn, terminal) != terminal):
                raise ValueError("Conflicting terminal evidence for the dispatch turn.")
            self.rollout_path = terminal_path
        if checkpoint is not None and "terminal_event" in checkpoint and checkpoint["terminal_event"] is not None:
            saved = _checkpoint_terminal_status(checkpoint, inflight.get("target_turn_id"))
            if (saved is None or saved != state.terminal_status or checkpoint["terminal_event"] != terminal
                    or (cp_index, checkpoint["offset"]) != terminal_position):
                raise ValueError("Terminal checkpoint disagrees with the verified rollout.")
            if "terminal_observation_v1" in checkpoint:
                saved_observation = _validated_terminal_observation(inflight, checkpoint, self.thread_id)
                replay = state.terminal_observation
                if decoded_audit and saved_observation is not None and replay is not None:
                    # The saved identity has been checked against both original cursors.
                    # Compare every replay field using the verified temporary FD's identity.
                    info = os.fstat(segments[start].fd)
                    expected = {**saved_observation, "dev": info.st_dev, "ino": info.st_ino}
                else:
                    expected = saved_observation
                if expected is None or expected != replay:
                    raise ValueError("Terminal checkpoint observation disagrees with the verified rollout.")
                if decoded_audit:
                    state.terminal_observation = saved_observation
            else:
                state.terminal_observation = None
        return state

    def _allow_newer_unstamped_segments(
        self, fingerprint: Optional[dict[str, Any]], paths: list[Path],
    ) -> None:
        """Recognize forward-numbered legacy rotations after an original dispatch inode."""
        if not fingerprint or (fingerprint.get("dev"), fingerprint.get("ino")) != (self.dev, self.ino):
            return
        match = re.fullmatch(r"(.+\.jsonl)\.[0-9]+", self.rollout_path.name)
        if not match or _segment_timestamp_ns(self.rollout_path) is not None:
            return
        assert self.fd is not None
        written_at = os.fstat(self.fd).st_mtime_ns
        for path in paths:
            if path.parent != self.rollout_path.parent or not re.fullmatch(re.escape(match[1]) + r"\.[0-9]+", path.name):
                continue
            try:
                st = path.stat()
            except OSError:
                continue
            if _file_birth_ns(st) > written_at and _segment_timestamp_ns(path) is None:
                self.recovery_successors.add((st.st_dev, st.st_ino))

    def _open_segment_from_start(self, path: Path, offset: int) -> None:
        try:
            fd, storage = self._open_segment_fd(path)
        except (OSError, ValueError):
            return
        self.offset = self.parsed_offset = offset
        self._attach_open_fd(fd, path, storage)

    def _refresh_digests_from_fd(self) -> None:
        if self.fd is None:
            return
        eff = self.offset
        if eff <= 0:
            self.head_len = 0
            self.head_sha256 = ""
            self.anchor_start = 0
            self.anchor_len = 0
            self.anchor_sha256 = ""
            return
        new_head_len = min(ANCHOR_WINDOW_BYTES, eff)
        if new_head_len > self.head_len:
            hdata = os.pread(self.fd, new_head_len, 0)
            self.head_len = len(hdata)
            self.head_sha256 = hashlib.sha256(hdata).hexdigest() if hdata else ""
        a_start = max(0, eff - ANCHOR_WINDOW_BYTES)
        a_len = eff - a_start
        adata = os.pread(self.fd, a_len, a_start)
        self.anchor_start = a_start
        self.anchor_len = len(adata)
        self.anchor_sha256 = hashlib.sha256(adata).hexdigest() if adata else ""

    def current_checkpoint_cursor(self) -> tuple[int, dict[str, Any]]:
        """Return exact line-aligned `(parsed_offset, fingerprint)` right after the last yielded line."""
        off = self.parsed_offset
        if self.fd is None:
            return off, {
                "dev": self.dev,
                "ino": self.ino,
                "offset": off,
                "head_len": 0,
                "head_sha256": "",
                "anchor_start": 0,
                "anchor_len": 0,
                "anchor_sha256": "",
            }
        return off, compute_fd_fingerprint(self.fd, off)

    def _verify_fd_continuity(self) -> bool:
        if self.fd is None:
            return False
        try:
            st = os.fstat(self.fd)
            if st.st_size < self.offset:
                return False
            if self.head_len > 0:
                hdata = os.pread(self.fd, self.head_len, 0)
                if len(hdata) != self.head_len or hashlib.sha256(hdata).hexdigest() != self.head_sha256:
                    return False
            if self.anchor_len > 0:
                adata = os.pread(self.fd, self.anchor_len, self.anchor_start)
                if len(adata) != self.anchor_len or hashlib.sha256(adata).hexdigest() != self.anchor_sha256:
                    return False
        except OSError:
            return False
        return True

    def _attach_open_fd(self, fd: int, path: Path, storage: _PlaintextStorage) -> None:
        self.observation_window = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        self.fd = fd
        self.strict_records = storage.compressed_twin
        self.explicit_terminal_only = None
        self.copied_cursor_proof = None
        st = os.fstat(self.fd)
        self.dev = st.st_dev
        self.ino = st.st_ino
        self.seen_inodes.add((st.st_dev, st.st_ino))
        self.rollout_path = path
        self.head_len = 0
        self.head_sha256 = ""
        self.anchor_start = 0
        self.anchor_len = 0
        self.anchor_sha256 = ""
        if self.offset > st.st_size:
            self.offset = 0
            self.parsed_offset = 0
            self.splitter.clear()
        self.skipped_question_prefix = _validate_rollout_session_range(
            self.fd, 0, self.parsed_offset, self.thread_id, survey_questions=self.survey_question_prefix,
        )
        header = _rollout_header(self.fd)
        self.session_verified = header is not None and _question_wire().session_header_matches(
            {"payload": header}, self.thread_id,
        )
        self._refresh_digests_from_fd()
        assert self.watcher is not None
        self.watcher.watch_fd(self.fd)
        self.pending_reopen = False

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.watcher is not None:
            try:
                self.watcher.close()
            except OSError:
                pass
            self.watcher = None

    def _revalidate_attached_twin(self) -> None:
        if self.fd is None or _compressed_twin(self.rollout_path) is None:
            return
        try:
            current = _rollout_lstat(self.rollout_path)
        except FileNotFoundError:
            return  # The open inode can still supply its tail after a rename.
        if (current.st_dev, current.st_ino) != (self.dev, self.ino):
            return
        storage = _verify_plaintext_rollout(self.codex_home, self.thread_id, self.rollout_path, self.fd)
        if storage.compressed_twin and not self.strict_records:
            _check_rollout_turns(self.fd, self.parsed_offset, storage)
            self.strict_records = True

    def _iter_current_fd_objects(self) -> Iterator[Any]:
        """Stream all unread lines from the CURRENTLY OPEN `self.fd` without switching inodes."""
        if self.fd is None:
            return
        st = os.fstat(self.fd)
        if self.copied_cursor_proof is not None and st.st_size < self.copied_cursor_proof.end_offset:
            raise RuntimeError("The copied rollout lost the record that proved its turn.")
        if st.st_size <= self.offset:
            return
        self._revalidate_attached_twin()
        remaining = st.st_size - self.offset
        advanced = False
        try:
            while remaining > 0:
                data = os.pread(self.fd, min(remaining, 131072), self.offset)
                if not data:
                    break
                self.offset += len(data)
                remaining -= len(data)
                advanced = True
                for raw_line, consumed_bytes in self.splitter.feed_with_lengths(data):
                    line_start = self.parsed_offset
                    if self.replay_opening is not None:
                        opening = self.replay_opening
                        if (
                            self.parsed_offset != opening.start_offset
                            or hashlib.sha256(raw_line).hexdigest() != opening.opening_sha256
                        ):
                            raise RuntimeError("The selected turn opening changed. Retry watch --attach-active.")
                        self.replay_opening = None
                    self.parsed_offset += consumed_bytes
                    proof = self.copied_cursor_proof
                    if proof is not None and self.parsed_offset >= proof.end_offset:
                        if self.parsed_offset != proof.end_offset or hashlib.sha256(raw_line).digest() != proof.digest:
                            raise RuntimeError("The copied rollout record that proved its turn changed.")
                        self.copied_cursor_proof = None
                    obj = _followed_rollout_object(raw_line, strict=self.strict_records)
                    _require_rollout_session(obj, self.thread_id, raw_line)
                    if line_start == 0 and isinstance(obj, dict) and obj.get("type") == "session_meta":
                        self.session_verified = True
                    window = self.observation_window
                    if window is not None and (
                        not window.add(raw_line, line_start, self.parsed_offset)
                        or not window.track_opening(obj, line_start, self.thread_id)
                    ):
                        self.observation_window = None
                    if obj is _UNREADABLE_ROLLOUT_RECORD:
                        continue
                    if self.explicit_terminal_only is None or _is_explicit_terminal(obj, self.explicit_terminal_only):
                        yield obj
            if self.copied_cursor_proof is not None:
                raise RuntimeError("The copied rollout lost the record that proved its turn.")
        finally:
            if advanced:
                self._refresh_digests_from_fd()

    def _live_candidate(self) -> Optional[Path]:
        try:
            return _resolve_rollout_path(self.codex_home, self.thread_id, str(self.live_path),
                                         require_header=self.require_header)
        except FileNotFoundError:
            return None

    def _live_directory_mtime(self) -> Optional[int]:
        try:
            return self.live_path.parent.stat().st_mtime_ns
        except OSError:
            return None

    def _live_inode_is_attached(self) -> bool:
        try:
            st = self.live_path.stat()
        except OSError:
            return False
        return (st.st_dev, st.st_ino) == (self.dev, self.ino)

    def _replacement_segments(self, live: Optional[Path]) -> list[tuple[Path, os.stat_result]]:
        paths = find_all_rollout_segments_chronological(self.codex_home, self.thread_id, self.live_path)
        if live in paths:
            paths.remove(live)
            paths.append(live)
        candidates = []
        for path in paths:
            try:
                candidates.append((path, _rollout_lstat(path)))
            except OSError:
                continue
        return candidates

    def _recover_copied_fd(self, evidence: Optional[tuple[Optional[str], Optional[str]]] = None) -> bool:
        """Recover the unread tail from a copy before reading the replaced live content."""
        old_inode = (self.dev, self.ino)
        parsed_offset = self.parsed_offset
        fp = {
            "dev": self.dev, "ino": self.ino, "offset": self.offset,
            "head_len": self.head_len, "head_sha256": self.head_sha256,
            "anchor_start": self.anchor_start, "anchor_len": self.anchor_len, "anchor_sha256": self.anchor_sha256,
        }
        # A successor's format cannot disqualify the unread tail of the open FD.
        archived = [
            path for path, st in self._replacement_segments(self.live_path)
            if (st.st_dev, st.st_ino) not in self.seen_inodes
        ]
        if self._open_matching_cursor(archived, self.offset, fp, evidence=evidence):
            self.parsed_offset = parsed_offset
            self.seen_inodes.discard(old_inode)
            assert self.fd is not None
            self.repeated_live_prefix = _fingerprint_content(compute_fd_fingerprint(self.fd, parsed_offset))
            return True
        return False

    def iter_new_objects(self, watch_state: Optional[TurnWatchState] = None) -> Iterator[Any]:
        """
        Verify continuity, drain current fd tail completely BEFORE switching to any rotated inode,
        and stream newly appended JSONL objects in O(N).
        """
        if self.fd is not None:
            directory_mtime = self._live_directory_mtime()
            directory_changed = directory_mtime != self.directory_mtime_ns
            self.directory_mtime_ns = directory_mtime
            token = watch_state.run_token if watch_state is not None else None
            target = (watch_state.target_turn_id or watch_state.remembered_turn_id) if watch_state is not None else None
            if not self._verify_fd_continuity():
                self.observation_window = None
                evidence = (token, target) if target is not None else None
                if not self._recover_copied_fd(evidence):
                    if self.strict_records:
                        raise _RolloutFormatError("mixed_history")
                    _reject_compressed_bytes(self.rollout_path, self.fd)
                    if self._live_inode_is_attached() and _verify_plaintext_rollout(
                        self.codex_home, self.thread_id, self.live_path, self.fd,
                    ).compressed_twin:
                        raise _RolloutFormatError("mixed_history")
                    self.offset = self.parsed_offset = 0
                    self.session_verified = False
                    self.splitter.clear()
                    self.copied_cursor_proof = None
                    self._refresh_digests_from_fd()
                    if watch_state is not None:
                        watch_state.lose_cursor()
            elif (
                directory_changed and token
                and self.rollout_path == self.live_path and self._live_inode_is_attached()
            ):
                # A replacement may have restored the same prefix at the same inode.
                self._recover_copied_fd((token, target))
            if self.head_len == 0:
                if self.rollout_path == self.live_path and self._live_inode_is_attached():
                    _verify_plaintext_rollout(self.codex_home, self.thread_id, self.live_path, self.fd)
                else:
                    _reject_compressed_bytes(self.rollout_path, self.fd)
        if self.fd is not None:
            yield from self._iter_current_fd_objects()

        live = self._live_candidate()
        current_inode = (self.dev, self.ino)
        if live is not None:
            try:
                st = _rollout_lstat(live)
            except OSError:
                live = None
            else:
                if (st.st_dev, st.st_ino) == current_inode:
                    _verify_plaintext_rollout(self.codex_home, self.thread_id, live, self.fd)
                    self.pending_reopen = live != self.live_path
                    return

        self.pending_reopen = True
        candidates = self._replacement_segments(live)
        inferred_successors: set[tuple[int, int]] = set()
        if self.fd is None and not self.replay_initial_archives:
            candidates = [(path, st) for path, st in candidates if path == live]
        elif self.fd is not None:
            for index, (_, st) in enumerate(candidates):
                if (st.st_dev, st.st_ino) == current_inode:
                    successors = [
                        (path, earlier) for path, earlier in candidates[:index]
                        if (earlier.st_dev, earlier.st_ino) in self.recovery_successors
                    ]
                    successors.sort(key=lambda item: _file_birth_ns(item[1]))
                    inferred_successors = {(earlier.st_dev, earlier.st_ino) for _, earlier in successors}
                    candidates = successors + candidates[index + 1:]
                    break
            else:
                # An unlinked FD still provides its tail and creation time.
                birth_ns = _file_birth_ns(os.fstat(self.fd))
                candidates = [(path, st) for path, st in candidates if path == live or _file_birth_ns(st) > birth_ns]
        for path, snapshot in candidates:
            identity = (snapshot.st_dev, snapshot.st_ino)
            if identity in self.seen_inodes:
                continue
            inferred = identity in inferred_successors
            inferred_target = watch_state.target_turn_id if watch_state is not None else None
            if inferred and inferred_target is None:
                continue
            try:
                new_fd, storage = self._open_segment_fd(path)
            except OSError:
                return
            try:
                st = os.fstat(new_fd)
                if (st.st_dev, st.st_ino) != identity:
                    return  # A concurrent rotation changed the candidate; rediscover on the next wakeup.
                yield from self._iter_current_fd_objects()
                if watch_state is not None and watch_state.expected_queue_reply is not None:
                    raise RuntimeError("The fallback watch cannot verify continuity across a changed rollout.")
                offset = 0
                if storage.compressed_twin:
                    if self.fd is not None:
                        cursor, fingerprint = self.current_checkpoint_cursor()
                        if not cursor or not verify_fd_fingerprint(new_fd, _fingerprint_content(fingerprint)):
                            raise _RolloutFormatError("mixed_history")
                        offset = cursor
                    elif watch_state is not None and watch_state.run_token is not None:
                        raise _RolloutFormatError("mixed_history")
                if path == live and self.repeated_live_prefix:
                    latest_offset, latest_fp = self.current_checkpoint_cursor()
                    if latest_offset >= self.repeated_live_prefix["offset"] and verify_fd_fingerprint(
                        new_fd, _fingerprint_content(latest_fp)
                    ):
                        offset = latest_offset
                    elif verify_fd_fingerprint(new_fd, self.repeated_live_prefix):
                        offset = self.repeated_live_prefix["offset"]
                    self.repeated_live_prefix = None
                self.offset = self.parsed_offset = offset
                self.splitter.clear()
                attached_fd, new_fd = new_fd, None
                self._attach_open_fd(attached_fd, path, storage)
                if inferred and watch_state is not None:
                    self.explicit_terminal_only = inferred_target
                    watch_state.requires_explicit_abort = True
                self.recovery_successors.clear()
            finally:
                if new_fd is not None:
                    os.close(new_fd)
            self.pending_reopen = path != self.live_path
            yield from self._iter_current_fd_objects()

    def _validate_unread_sessions(self) -> None:
        if self.fd is not None:
            end = _line_boundary_on_fd(self.fd, os.fstat(self.fd).st_size)
            _validate_rollout_session_range(self.fd, self.parsed_offset, end, self.thread_id)

    def _begin_observation(self, state: TurnWatchState) -> None:
        self.observation_window = None
        fp, floor = self.expected_fingerprint, self.parsed_offset
        if (self.fd is None or not self.boundary_verified or state.requires_explicit_abort
                or self.offset != floor or not _valid_observation_cursor(fp, floor, self.dev, self.ino)):
            return
        exclusive = floor == 0 or state.observation_prefix_idle is True
        window = _TerminalWindow(fp, exclusive=exclusive)
        aligned = floor == 0

        def capture_baseline(anchor: bytes, offset: int) -> None:
            nonlocal aligned
            aligned = anchor.endswith(b"\n")
            if aligned and exclusive:
                window.baseline = _anchor_token_baseline(anchor, offset, self.thread_id)

        if verify_fd_fingerprint(self.fd, fp, on_anchor=capture_baseline) and aligned:
            self.observation_window = window

    def _finish_observation(
        self, obj: Any, state: TurnWatchState, dispatch_seq: Optional[int], deadline: float, *, checkpoint: bool,
    ) -> None:
        window, self.observation_window = self.observation_window, None
        if window is None or self.fd is None or state.terminal_event is not obj:
            return  # An earlier anonymous terminal can settle here without a proven end cursor.
        if state.run_token is not None and (type(dispatch_seq) is not int or dispatch_seq <= 0):
            return
        payload = obj["payload"]
        explicit = _consensus_text(payload, _TURN_KEYS)
        turn = explicit or state.target_turn_id or state.standalone_abort_turn_id
        if (not turn or (explicit is None and any(payload.get(key) is not None for key in _TURN_KEYS))
                or (any(key in payload for key in _THREAD_KEYS) and _consensus_text(payload, _THREAD_KEYS) != self.thread_id)):
            return
        observed = window.finish(self.fd, self.parsed_offset, self.thread_id, turn, state, dispatch_seq, deadline)
        if observed is not None:
            state.terminal_observation, fingerprint = observed
            if checkpoint and state.target_turn_id is not None:
                self.terminal_checkpoint = state.snapshot_for_checkpoint(self.rollout_path, self.parsed_offset, fingerprint)

    def wait_for_terminal(
        self,
        watch_state: TurnWatchState,
        timeout_sec: float,
        start_timeout_sec: float,
        queued_msg_id: Optional[str] = None,
        correlation_grace_sec: float = 30.0,
        dispatch_phase: str = "queued",
        on_checkpoint: Optional[Callable[[dict[str, Any]], Optional[bool]]] = None,
        queue_probe: Optional[Callable[[], tuple[str, Optional[str]]]] = None,
        on_wait: Optional[Callable[[], None]] = None,
        dispatch_seq: Optional[int] = None,
        question_probe: Optional[Callable[[_QuestionTracker, Optional[str]], list[dict[str, Any]]]] = None,
        max_reviewers: Optional[int] = None,
        sample_subagents: Optional[Callable[[str, str, Optional[str], float], Optional[dict[str, Any]]]] = None,
    ) -> str:
        """
        Block via macOS kqueue until terminal event, watchdog failure, or timeout.
        Returns one of:
          'task_complete', 'task_error', 'turn_aborted', 'queue_not_consumed',
          'queue_consumed_uncorrelated', 'dispatch_outcome_unknown', 'timeout'.
        """
        assert self.watcher is not None
        watch_state.thread_id = watch_state.thread_id or self.thread_id
        started_monotonic = time.monotonic()
        deadline = self.wait_deadline = started_monotonic + timeout_sec
        if watch_state.terminal_status in TERMINAL_STATUSES:
            return watch_state.terminal_status
        self._begin_observation(watch_state)
        was_busy = bool(watch_state.active_turns)
        idle_since: Optional[float] = None if was_busy else started_monotonic
        consumed_seen_at: Optional[float] = None
        last_queue_check: float = 0.0
        next_sample = started_monotonic
        guard_enabled = max_reviewers is not None and timeout_sec > 0
        checkpoint_owned = self.guard_checkpoint_verified
        if guard_enabled and sample_subagents is None:
            def sample_subagents(turn: str, opening: str, root: Optional[str], end: float) -> Optional[dict[str, Any]]:
                return _subagent_telemetry(self.codex_home, self.thread_id, scope="active_turn", turn=turn,
                                           opening=opening, root_turn=root, deadline=end)

        def _probe_queue() -> str:
            nonlocal queued_msg_id, dispatch_phase
            if queue_probe is None:
                qstate, discovered_id = check_target_queue_state(
                    self.codex_home, self.thread_id, queued_msg_id, watch_state.run_token,
                )
            else:
                qstate, discovered_id = queue_probe()
            if discovered_id:
                queued_msg_id = discovered_id
                watch_state.queued_message_id = discovered_id
                if dispatch_phase in ("intent", "unknown"):
                    dispatch_phase = "queued"
            return qstate

        def _persist_checkpoint_with_retry() -> bool:
            if on_checkpoint is None:
                return True
            if watch_state.target_turn_id is None:
                return False
            cp = self.terminal_checkpoint
            if cp is None:
                cp_off, cp_fp = self.current_checkpoint_cursor()
                cp = watch_state.snapshot_for_checkpoint(self.rollout_path, cp_off, cp_fp)
            last_err: Optional[Exception] = None
            for attempt in range(3):
                try:
                    return on_checkpoint(cp) is not False
                except (ArchivedRoundError, _DirectoryDurabilityError):
                    raise
                except Exception as exc:
                    if isinstance(exc, DesktopTaskError) and exc.reason == "timeout" and _RELAY_LOCK_DEADLINE.get() is not None:
                        raise
                    last_err = exc
                    delay = 0.05 * (attempt + 1)
                    time.sleep(min(delay, _relay_wait_budget(_RELAY_LOCK_DEADLINE.get(), delay)))
            warn = f"Checkpoint persistence failed after 3 attempts: {last_err}"
            watch_state.checkpoint_warning = warn
            print(f"WARNING: {warn}", file=sys.stderr)
            return False

        # Track full lifecycle history (including anonymous openings) for passive client_turn_id
        # attribution across both standalone watches and correlated dispatches.
        if watch_state.attached_turn is None and watch_state.telemetry_history is None:
            prefix = (watch_state.question_tracker.history if watch_state.question_tracker is not None
                      else watch_state.question_history)
            watch_state.telemetry_history = deepcopy(prefix) if prefix is not None else _question_watch_history(
                watch_state.active_turns, watch_state.pending_null_aborts,
                prefix_complete=self.boundary_verified if watch_state.run_token is None else watch_state.observation_prefix_idle is True,
            )

        def _drain_and_process() -> Optional[str]:
            nonlocal was_busy, idle_since, consumed_seen_at, checkpoint_owned
            for obj in self.iter_new_objects(watch_state):
                prev_tid = watch_state.target_turn_id
                had_start = prev_tid in watch_state.turn_start_times
                proof_pending = self.copied_cursor_proof is not None
                requires_explicit_abort = watch_state.requires_explicit_abort
                watch_state.requires_explicit_abort = requires_explicit_abort or proof_pending
                try:
                    if (question_probe is not None or guard_enabled or watch_state.expected_queue_reply is not None
                            or watch_state.question_tracker is not None):
                        if watch_state.question_tracker is None and (
                            guard_enabled or watch_state.question_observation_enabled or watch_state.expected_queue_reply is not None
                        ):
                            prefix = watch_state.attached_history or watch_state.question_history
                            history = deepcopy(prefix) if prefix is not None else _question_watch_history(
                                watch_state.active_turns, watch_state.pending_null_aborts,
                                prefix_complete=watch_state.observation_prefix_idle is True,
                            )
                            watch_state.question_tracker = _QuestionTracker(history)
                        done_flag = _process_question_watch_record(obj, watch_state, self.thread_id)
                    else:
                        done_flag = process_rollout_object(obj, watch_state)
                finally:
                    watch_state.requires_explicit_abort = requires_explicit_abort
                if done_flag and proof_pending:
                    raise RuntimeError("The copied rollout reached a terminal before its verified turn record.")
                telemetry_history = watch_state.telemetry_history
                if telemetry_history is not None:
                    if requires_explicit_abort or proof_pending:
                        telemetry_history.prefix_complete = False
                    else:
                        terminal = watch_state.terminal_event if done_flag else None
                        if telemetry_history.prefix_complete:
                            opening_ids = _observe_lifecycle_client_ids(
                                telemetry_history, obj, terminal, self.thread_id, watch_state.target_turn_id,
                            )
                            if opening_ids is not None:
                                watch_state.observed_opening_client_ids = opening_ids
                        elif (terminal is not None and isinstance(terminal.get("payload"), dict)
                              and _question_wire().lifecycle_turn_id(terminal["payload"]) is None):
                            watch_state.observed_opening_client_ids = ()

                # Update busy <-> idle transitions PER EVENT so same-batch start+complete refreshes idle_since!
                is_busy = bool(watch_state.active_turns)
                if is_busy:
                    was_busy = True
                    idle_since = None
                    consumed_seen_at = None
                elif was_busy:
                    was_busy = False
                    idle_since = time.monotonic()
                    consumed_seen_at = None

                # Checkpoint correlation and a start timestamp first seen after the marker.
                target = watch_state.target_turn_id
                checkpoint_ready = target is not None and (
                    prev_tid != target or (not had_start and target in watch_state.turn_start_times)
                )
                if done_flag or checkpoint_ready:
                    self._revalidate_attached_twin()
                if done_flag:
                    self._validate_unread_sessions()
                    self._finish_observation(obj, watch_state, dispatch_seq, deadline, checkpoint=on_checkpoint is not None)
                if checkpoint_ready and not proof_pending:
                    checkpoint_owned = _persist_checkpoint_with_retry()

                if done_flag:
                    return watch_state.terminal_status or "task_complete"
            tracker = watch_state.question_tracker
            if (question_probe is not None and tracker is not None and self.session_verified
                    and watch_state.question_observation_enabled and not self.copied_cursor_proof):
                target = watch_state.target_turn_id
                if target is None and not (watch_state.run_token or watch_state.attached_turn
                                           or watch_state.expected_queue_reply) and tracker.history.count == 1:
                    latest = tracker.history.latest()
                    target = latest.turn_id if latest else None
                pending = question_probe(tracker, target)
                if pending:
                    self._revalidate_attached_twin()
                    watch_state.pending_questions = pending
                    if on_wait is not None:
                        on_wait()
                    if not _persist_checkpoint_with_retry():
                        raise RuntimeError("Cannot pause safely because the in-flight question checkpoint was not saved.")
                    return "question_pending"
            return None

        def _guard_target() -> Optional[tuple[str, str, Optional[str]]]:
            if (not guard_enabled or not self.session_verified
                    or not (self.boundary_verified or self.guard_checkpoint_verified)
                    or self.copied_cursor_proof is not None or self.pending_reopen or self.explicit_terminal_only
                    or watch_state.requires_explicit_abort or watch_state.pending_correlation):
                return None
            tracker = watch_state.question_tracker
            history = watch_state.attached_history or (tracker.history if tracker is not None else None)
            if history is None or not history.prefix_complete or len(history.active) != 1 or history.pending:
                return None
            turn = watch_state.target_turn_id
            if watch_state.run_token:
                if not (watch_state.saw_target_marker and type(dispatch_seq) is int and dispatch_seq > 0
                        and on_checkpoint is not None and checkpoint_owned and turn not in watch_state.foreign_turn_ids):
                    return None
            elif (turn is None and watch_state.attached_turn is None and watch_state.expected_queue_reply is None):
                latest = history.latest()
                turn = latest.turn_id if latest is not None else None
            if (not turn or turn in history.uncertain_terminals or history.open_turn(turn) is None
                    or watch_state.active_turns != {turn} or watch_state.checkpoint_warning):
                return None
            started = watch_state.turn_start_times.get(turn)
            if started is None or watch_state.turn_root_ids.get(turn) == "":
                return None
            return turn, started, watch_state.turn_root_ids.get(turn)

        def _drain_and_check_guard() -> Optional[str]:
            nonlocal next_sample
            done = _drain_and_process()
            if done is not None:
                return done
            now = time.monotonic()
            if not next_sample <= now < deadline:
                return None
            target = _guard_target()
            if target is None:
                return None
            assert sample_subagents is not None and max_reviewers is not None
            next_sample = now + _REVIEWER_POLL_SEC
            sampled = sample_subagents(*target, deadline)
            if (sampled is None or sampled["scope"] != "active_turn"
                    or sampled["role_counts"]["reviewer"] <= max_reviewers):
                return None
            # The advisory can take time. Reduce anything that arrived while it ran
            # before considering a pause, without ever reusing this sample for another turn.
            done = _drain_and_process()
            if done is not None:
                return done
            if time.monotonic() >= deadline or _guard_target() != target:
                return None
            self._revalidate_attached_twin()
            if not _persist_checkpoint_with_retry():
                raise RuntimeError("Cannot pause safely because the in-flight reviewer checkpoint was not saved.")
            watch_state.loop_limit_observation = target[0], sampled
            if on_wait is not None:
                on_wait()
            return "loop_limit_exceeded"

        # Always drain first before blocking (EV_CLEAR safety).
        done = _drain_and_check_guard()
        if done:
            return done

        while True:
            now = time.monotonic()
            if now >= deadline:
                if watch_state.unresolved_question_terminal():
                    _persist_checkpoint_with_retry()
                return "timeout"

            if self.pending_reopen:
                done = _drain_and_check_guard()
                if done:
                    return done

            wait_slice = min(30.0, deadline - now)

            # Deadline for unresolved pending_correlation (only when NO active tentative queue turn is running)
            if (
                watch_state.run_token is not None
                and watch_state.pending_correlation
                and watch_state.target_turn_id is None
                and watch_state.pending_since is not None
                and (watch_state.tentative_turn_id is None or watch_state.tentative_turn_id not in watch_state.active_turns)
            ):
                rem_pend = correlation_grace_sec - (now - watch_state.pending_since)
                if rem_pend <= 0:
                    done = _drain_and_check_guard()
                    if done:
                        return done
                    if watch_state.target_turn_id is None and (
                        watch_state.tentative_turn_id is None
                        or watch_state.tentative_turn_id not in watch_state.active_turns
                    ):
                        return "queue_consumed_uncorrelated"
                else:
                    wait_slice = min(wait_slice, rem_pend)

            # Busy-aware pre-correlation watchdog
            if watch_state.run_token is not None and not watch_state.is_correlated and start_timeout_sec > 0:
                if watch_state.active_turns:
                    was_busy = True
                    idle_since = None
                    consumed_seen_at = None
                else:
                    if idle_since is None:
                        idle_since = now
                    idle_elapsed = now - idle_since
                    if idle_elapsed >= start_timeout_sec:
                        if consumed_seen_at is not None:
                            if (now - consumed_seen_at) >= correlation_grace_sec:
                                done = _drain_and_check_guard()
                                if done:
                                    return done
                                if not watch_state.is_correlated:
                                    qstate_final = _probe_queue()
                                    if qstate_final == "present":
                                        return "queue_not_consumed"
                                    if qstate_final == "unavailable":
                                        consumed_seen_at = None
                                        wait_slice = min(wait_slice, 5.0)
                                    else:
                                        if dispatch_phase in ("intent", "unknown") and not watch_state.saw_target_marker:
                                            return "dispatch_outcome_unknown"
                                        return "queue_consumed_uncorrelated"
                            else:
                                rem_grace = correlation_grace_sec - (now - consumed_seen_at)
                                wait_slice = min(wait_slice, rem_grace)
                        else:
                            if (now - last_queue_check) >= 5.0 or last_queue_check == 0.0:
                                last_queue_check = now
                                qstate = _probe_queue()
                                if qstate == "present":
                                    return "queue_not_consumed"
                                if qstate == "absent":
                                    consumed_seen_at = now
                                    wait_slice = min(wait_slice, correlation_grace_sec)
                                else:
                                    wait_slice = min(wait_slice, 10.0)
                            else:
                                wait_slice = min(wait_slice, max(1.0, 5.0 - (now - last_queue_check)))
                    else:
                        rem_start = start_timeout_sec - idle_elapsed
                        wait_slice = min(wait_slice, rem_start)

            if _guard_target() is not None:
                wait_slice = min(wait_slice, max(0.0, next_sample - time.monotonic()))
            if self.pending_reopen:
                wait_slice = min(wait_slice, 0.5)

            if on_wait is not None:
                on_wait()
                on_wait = None
            try:
                events = self.watcher.wait(wait_slice)
            except InterruptedError:
                continue
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                raise

            if any(event.invalidated for event in events):
                self.pending_reopen = True

            done = _drain_and_check_guard()
            if done:
                return done


# ---- Output Formatting, Single-Read Report Evaluation & Atomic Commit ----


def evaluate_report_freshness(
    report_path: Optional[Path],
    report_before_meta: Optional[dict[str, Any]],
    *,
    relay: Optional[dict[str, Any]] = None,
    require_valid_relay_report: bool = True,
    report_root: Optional[Path] = None,
) -> tuple[bool, Optional[bool], Optional[str], dict[str, Any]]:
    """
    Single-read atomic report evaluation: hash, non_empty (Unicode/BOM aware), and text preview
    are ALL computed from the exact same `read_bytes()` snapshot!
    """
    if report_root is not None and report_path is not None:
        try:
            raw = _read_bounded_regular_file(report_root, report_path, _RECONCILE_REPORT_BYTES, "round report")
        except FileNotFoundError:
            after, report_text = read_report_snapshot(None)
        else:
            after, report_text = _report_snapshot_from_bytes(raw)
    elif relay is None:
        after, report_text = read_report_snapshot(report_path)
    else:
        after, report_text = _relay_report_snapshot(report_path, relay, require_valid=require_valid_relay_report)
    exists = bool(after["exists"])

    if report_path is None:
        return False, None, None, after

    if not exists or not after["non_empty"]:
        return exists, False, report_text, after

    if not report_before_meta or "sha256" not in report_before_meta:
        return exists, None, report_text, after

    if not report_before_meta.get("exists"):
        return exists, True, report_text, after

    updated = after["sha256"] != report_before_meta.get("sha256")
    return exists, updated, report_text, after


def build_result_summary(
    *,
    project: str,
    round_id: Optional[str],
    mode: Optional[str],
    dispatch_seq: Optional[int],
    thread_id: str,
    rollout_path: Path,
    status: str,
    watch_state: TurnWatchState,
    task_path: Optional[Path],
    report_path: Optional[Path],
    report_before_meta: Optional[dict[str, Any]],
    git_snapshot: dict[str, Any],
    watch_elapsed_sec: float,
    dispatched_at: Optional[str] = None,
    queued_msg_id: Optional[str] = None,
    note: Optional[str] = None,
    relay: Optional[dict[str, Any]] = None,
    report_root: Optional[Path] = None,
    telemetry_home: Optional[Path] = None,
    telemetry_deadline: Optional[float] = None,
) -> dict[str, Any]:
    terminal_event = watch_state.terminal_event or {}
    term_payload = terminal_event.get("payload", {})
    error = _decode_turn_error(None)
    observation = watch_state.terminal_observation or {}
    if status in ("task_complete", "task_error") and _rollout_event_type(term_payload.get("type")) == "task_complete":
        error = _decode_turn_error(term_payload.get("error"))
        if error["error_code"] is not None or error["error_message"] is not None:
            status = "task_error"
    if status == "turn_aborted":
        embedded = term_payload.get("error")
        error = _decode_turn_error(embedded) if embedded is not None else observation.get("abort_error") or error
    if status in ("task_error", "turn_aborted"):
        note = _interpret_status_note(status=status, project=project, **{key: error[key] for key in _ERROR_SUMMARY_KEYS})
        message = error["error_message"]
        if message:
            summary = _redact_error_text(message, 200, one_line=True)
            if summary:
                note = f"{note} {summary}"
    attached = watch_state.attached_turn
    turn_id = term_payload.get("turn_id") or watch_state.target_turn_id or (attached.turn_id if attached else None)
    timing_turn_id = turn_id or watch_state.standalone_abort_turn_id
    turn_started_at = watch_state.turn_start_times.get(timing_turn_id) if isinstance(timing_turn_id, str) else None
    if turn_started_at is None:
        turn_started_at = (attached.started_at if attached else None) or _rollout_timestamp(None, term_payload.get("started_at"))
    turn_completed_at = _rollout_timestamp(terminal_event.get("timestamp"), term_payload.get("completed_at"))
    telemetry = None
    if (telemetry_home is not None and status in TERMINAL_STATUSES and timing_turn_id and terminal_event
            and _question_event_identity_agrees(terminal_event, thread_id)):
        telemetry = _subagent_telemetry(
            telemetry_home, thread_id, scope="turn", turn=timing_turn_id,
            opening=watch_state.turn_start_times.get(timing_turn_id), terminal=turn_completed_at,
            root_turn=watch_state.turn_root_ids.get(timing_turn_id), deadline=telemetry_deadline,
        )

    report_exists, report_updated, report_text, report_after_meta = evaluate_report_freshness(
        report_path, report_before_meta, relay=relay, require_valid_relay_report=status != "task_error",
        report_root=report_root,
    )

    note = _with_checkpoint_warning(note, watch_state.checkpoint_warning)

    delivery_status = "not_applicable"
    if status == "task_complete" and report_path is not None:
        if report_updated is True:
            delivery_status = "verified"
        elif mode in ("design", "review"):
            delivery_status = "missing_or_stale_report"
            warn = (
                f"WARNING: `{mode}` mode completed without creating/updating visible non-empty "
                f"`{report_path}` (report_updated={report_updated})."
            )
            note = f"{note} | {warn}" if note else warn
        elif report_updated is False:
            delivery_status = "missing_or_stale_report"
        else:
            delivery_status = "unverified_legacy_baseline"

    completed_at = now_iso()
    watch_elapsed_sec = round(max(0.0, watch_elapsed_sec), 2) if math.isfinite(watch_elapsed_sec) else 0.0
    elapsed_sec = watch_elapsed_sec
    dispatched = _parse_timing_timestamp(dispatched_at)
    start = dispatched or _parse_timing_timestamp(turn_started_at)
    if start is not None:
        for timestamp in (turn_completed_at, completed_at):
            end = _parse_timing_timestamp(timestamp)
            if end is not None and end >= start:
                elapsed_sec = round((end - start).total_seconds(), 2)
                break

    return {
        "project": project,
        "round_id": round_id,
        "mode": mode,
        "dispatch_seq": dispatch_seq,
        "thread_id": thread_id,
        "rollout_path": str(rollout_path),
        "status": status,
        "delivery_status": delivery_status,
        "initial_delivery_status": delivery_status,
        "dispatched_at": dispatched_at if dispatched is not None else None,
        "turn_started_at": turn_started_at,
        "turn_completed_at": turn_completed_at,
        "completed_at": completed_at,
        "elapsed_sec": elapsed_sec,
        "watch_elapsed_sec": watch_elapsed_sec,
        "queued_message_id": queued_msg_id,
        "run_token": watch_state.run_token,
        "turn_id": turn_id,
        **({"client_turn_id": (
            watch_state.client_turn_id
            if terminal_event and _question_event_identity_agrees(terminal_event, thread_id)
            else None
        )} if status in TERMINAL_STATUSES else {}),
        "duration_ms": term_payload.get("duration_ms"),
        "subagent_telemetry": telemetry,
        "abort_reason": term_payload.get("reason") if status == "turn_aborted" else None,
        **error,
        "token_usage": observation.get("token_usage") if status in TERMINAL_STATUSES else None,
        "compactions_during_turn": watch_state.compactions,
        "non_object_lines_skipped": watch_state.non_object_lines_skipped,
        "task_path": str(task_path) if task_path else None,
        "report_path": str(report_path) if report_path else None,
        "report_exists": report_exists,
        "report_updated": report_updated,
        "report_digest": report_after_meta,
        "last_agent_message": term_payload.get("last_agent_message"),
        "report_preview": report_text[:6000] if report_text else None,
        "report_truncated": bool(report_text and len(report_text) > 6000),
        "git": git_snapshot,
        "note": note,
    }


def _with_checkpoint_warning(note: Optional[str], warning: Optional[str]) -> Optional[str]:
    if not warning:
        return note
    return f"{note} | {warning}" if note else warning


def _exit_code_for_result(result: dict[str, Any]) -> int:
    status = result.get("status")
    if status == "task_complete":
        if result.get("mode") in ("design", "review"):
            dstat = result.get("delivery_status")
            if dstat not in (None, "verified") or result.get("report_updated") is not True:
                return 7
        return 0
    if status == "queue_not_consumed":
        return 2
    if status == "timeout":
        return 3
    if status == "turn_aborted":
        return 4
    if status == "queue_consumed_uncorrelated":
        return 5
    if status == "dispatch_outcome_unknown":
        return 6
    if status == "task_error":
        return 8
    return 1


def _delivery_rank(dstat: Optional[str]) -> int:
    return {
        "verified": 3,
        "unverified_legacy_baseline": 2,
        "missing_or_stale_report": 1,
        "not_applicable": 0,
    }.get(dstat or "", 0)


def commit_round_result(
    *,
    bridges_dir: Path,
    project: str,
    round_id: Optional[str],
    rdir: Optional[Path],
    run_token: Optional[str],
    dispatch_seq: Optional[int],
    result: dict[str, Any],
    queue_status_note: Optional[Callable[[str], Optional[str]]] = None,
    terminal_checkpoint: Optional[dict[str, Any]] = None,
    watch_state: Optional[TurnWatchState] = None,
    locked_state: Optional[dict[str, Any]] = None,
) -> tuple[dict[str, Any], Optional[Path]]:
    """
    Atomically commit result.json, dispatch.json, and state.json under the SAME exclusive project lock.
    Enforces:
    1. Ownership check: stale run_token / lower dispatch_seq can NEVER overwrite a newer retry's result.json!
    2. Terminal-wins rule: non-terminal result can NEVER overwrite a terminal result.json.
    3. Delivery monotonicity: for the same terminal run_token, `verified` can NEVER be downgraded to
       `missing_or_stale_report` by a slower watcher!
    """
    if rdir is None or round_id is None:
        return result, None
    if result.get("status") == "timeout" and watch_state and watch_state.unresolved_question_terminal():
        # The watcher checkpoint retains the unresolved owners for the next
        # resume. No result sidecar belongs to this terminal yet.
        return result, None

    # Reconcile arrives with the exclusive lock already held from evidence to commit.
    with (state_lock(bridges_dir, project) if locked_state is None else contextlib.nullcontext()):
        state = _read_state_unlocked(bridges_dir, project) if locked_state is None else locked_state
        rdir = _active_round_path(project_dir(bridges_dir, project), round_id, state, rdir)
        _require_binding(state)
        result_path = rdir / "result.json"
        dpath = rdir / "dispatch.json"
        dmeta = _read_runtime_json(dpath)
        existing = _read_runtime_json(result_path)
        if locked_state is not None and existing is not None:
            raise RuntimeError(f"A result already exists for {round_id!r}.")
        _check_round_identity(dmeta, project, round_id, dpath)
        _check_round_identity(existing, project, round_id, result_path)
        _check_round_identity(result, project, round_id, result_path)
        indexed = state["in_flight_rounds"].get(round_id)
        _assert_round_scope(rdir, state, dmeta, indexed)
        owner = _merge_dispatch_records(indexed, dmeta) or {}
        inc_seq = int(dispatch_seq or 0)

        # 1. Check the owning attempt after recovering a possible sidecar-first write.
        if owner and run_token is not None:
            cur_tok = owner.get("run_token")
            cur_seq = int(owner.get("dispatch_seq") or 0)
            if cur_tok and cur_tok != run_token:
                # Another newer retry owns this round directory! Refuse stale write!
                if existing is not None:
                    return existing, result_path
                return result, None
            if cur_seq and inc_seq and cur_seq != inc_seq:
                if existing is not None:
                    return existing, result_path
                return result, None
            if owner.get("phase") == "rejected":
                raise RuntimeError(f"Cannot commit a result for rejected dispatch {round_id!r}.")

        queue_id = None
        if run_token is not None:
            for record in (dmeta, indexed):
                if not record or record.get("run_token") != run_token:
                    continue
                record_seq = int(record.get("dispatch_seq") or 0)
                if inc_seq and record_seq and record_seq != inc_seq:
                    continue
                queue_id = record.get("queued_message_id")
                if queue_id:
                    break
        if queue_id and queue_id != result.get("queued_message_id"):
            result["queued_message_id"] = queue_id
            if queue_status_note and result.get("status") in ("queue_not_consumed", "queue_consumed_uncorrelated"):
                result["note"] = queue_status_note(queue_id)

        # 2. Verify against existing result.json (terminal-wins & delivery monotonicity)
        incoming_terminal = result.get("status") in TERMINAL_STATUSES
        if incoming_terminal and (_conflicting_run_ownership(owner, result) or _conflicting_result_target(owner, result)):
            raise ValueError(f"Terminal result has a different dispatch owner or target for round {round_id!r}.")
        if existing:
            ex_tok = existing.get("run_token")
            ex_seq = int(existing.get("dispatch_seq") or 0)
            if ex_tok and run_token and ex_tok != run_token:
                # Different token already wrote a result: never overwrite if existing is terminal or newer!
                if existing.get("status") in TERMINAL_STATUSES or ex_seq >= inc_seq:
                    return existing, result_path
            elif existing.get("status") in TERMINAL_STATUSES:
                delivery_upgrade = (
                    existing.get("status") == result.get("status") == "task_complete"
                    and existing.get("turn_id") == result.get("turn_id")
                    and existing.get("thread_id") == result.get("thread_id")
                    and existing.get("report_path") == result.get("report_path")
                    and not _conflicting_run_ownership(existing, result) and not existing.get("reverified_at")
                    and _delivery_rank(existing.get("delivery_status")) < _delivery_rank(result.get("delivery_status"))
                )
                if not delivery_upgrade:
                    if queue_id and ex_tok == run_token and ex_seq in (0, inc_seq) and queue_id != existing.get("queued_message_id"):
                        existing["queued_message_id"] = queue_id
                        _write_json_atomic(result_path, existing)
                    reconcile_project_state_unlocked(bridges_dir, project, state)
                    return existing, result_path
                # The first terminal receipt owns both the terminal and its observation.
                upgraded = {**existing, "initial_delivery_status": existing.get(
                    "initial_delivery_status", existing.get("delivery_status"),
                )}
                for key in ("delivery_status", "report_exists", "report_updated", "report_digest", "report_preview",
                            "report_truncated", "note", "queued_message_id"):
                    if key in result:
                        upgraded[key] = result[key]
                result = upgraded
                terminal_checkpoint = None
                watch_state = None

        checkpoint = owner.get("checkpoint")
        target = owner.get("target_turn_id")
        if incoming_terminal:
            saved_status = _checkpoint_terminal_status(checkpoint, target) if isinstance(checkpoint, dict) else None
            if saved_status and not (existing and _terminal_receipt(existing)):
                saved_observation = _validated_terminal_observation(owner, checkpoint, result.get("thread_id"))
                if saved_status != result["status"] or (watch_state is not None and (
                    checkpoint.get("terminal_event") != watch_state.terminal_event
                    or saved_observation != watch_state.terminal_observation
                )):
                    raise RuntimeError(f"Conflicting terminal evidence for {round_id!r}. Resume the original checkpoint.")
            if terminal_checkpoint is not None and _validated_terminal_observation(
                owner, terminal_checkpoint, result.get("thread_id"),
            ) is not None:
                checkpoint = _choose_checkpoint(checkpoint, terminal_checkpoint, target, result.get("turn_id"))
        _write_json_atomic(result_path, result)

        if incoming_terminal:
            cur = state["in_flight_rounds"].get(round_id)
            if cur and (run_token is None or cur.get("run_token") == run_token):
                state["in_flight_rounds"].pop(round_id, None)
            if dmeta and (run_token is None or dmeta.get("run_token") == run_token):
                dmeta["phase"] = "finalized"
                if checkpoint is not None:
                    dmeta["checkpoint"] = checkpoint
                if result.get("turn_id"):
                    dmeta["target_turn_id"] = result["turn_id"]
                _write_json_atomic(dpath, dmeta)
            state["last_round"] = _last_round_summary(round_id, result_path, result)
            _write_state_unlocked(bridges_dir, project, state)

    return result, result_path


def _egress_result(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("status") not in TERMINAL_STATUSES:
        return result
    return {**result, "client_turn_id": _extract_client_turn_id(result)}


def print_result_for_agent(result: dict[str, Any], result_json_path: Optional[Path]) -> None:
    print("=" * 72)
    print(
        f"CODEX BRIDGE RESULT | project={result['project']} | round={result['round_id'] or 'watch'} "
        f"| mode={result.get('mode') or '-'} | status={result['status']} | delivery={result.get('delivery_status') or '-'}"
    )
    print("=" * 72)
    print(f"- thread_id:      {result['thread_id']}")
    print(f"- turn_id:        {result['turn_id'] or '-'}")
    client_turn_id = _consistent_client_turn_id((result.get("client_turn_id"),))
    if client_turn_id is not None:
        print(f"- client_turn_id: {json.dumps(client_turn_id)}")
    print(f"- elapsed_sec:    {result['elapsed_sec']}s (codex duration_ms={result['duration_ms']})")
    watch_elapsed = result.get("watch_elapsed_sec")
    if watch_elapsed is not None and watch_elapsed != result["elapsed_sec"]:
        print(f"- watch_elapsed_sec: {watch_elapsed}s")
    print(f"- compactions:    {result['compactions_during_turn']}")
    if result.get("abort_reason"):
        print(f"- abort_reason:   {result['abort_reason']}")
    if result.get("error_code"):
        print(f"- error_code:     {_redact_error_text(result['error_code'], 128, one_line=True) or '-'}")
    if result.get("error_limit_kind"):
        print(f"- error_limit_kind: {result['error_limit_kind']}")
    if _valid_http_status(result.get("error_http_status")):
        print(f"- error_http_status: {result['error_http_status']}")
    if result.get("error_message"):
        message = _redact_error_text(result["error_message"], 200, one_line=True)
        if message:
            print(f"- error_message:  {message}")
    usage = result.get("token_usage")
    if usage is not None:
        totals = usage["totals"]
        cached, reasoning = totals["cached_input_tokens"], totals["reasoning_output_tokens"]
        print(f"Tokens observed: {totals['total_tokens']} total · {totals['input_tokens']} input "
              f"({cached if cached is not None else 'unknown'} cached) · {totals['output_tokens']} output "
              f"({reasoning if reasoning is not None else 'unknown'} reasoning) · {len(usage['by_model'])} model buckets")
    if result.get("note"):
        print(f"- note:           {result['note']}")
    if result.get("task_path"):
        print(f"- task_path:      {result['task_path']}")
    if result.get("report_path"):
        print(
            f"- report_path:    {result['report_path']} "
            f"(exists={result['report_exists']}, updated={result['report_updated']})"
        )
    if result_json_path:
        print(f"- result_json:    {result_json_path}")

    git_info = result.get("git") or {}
    if git_info.get("is_git_repo"):
        print("\n--- GIT SNAPSHOT ---")
        print(
            f"branch: {git_info.get('branch')} | pre_head: {(git_info.get('pre_head') or '-')[:12]} "
            f"-> post_head: {(git_info.get('post_head') or '-')[:12]}"
        )
        if git_info.get("commits_added"):
            print("commits_added:\n" + git_info["commits_added"])
        if git_info.get("commit_diff_stat"):
            print("commit_diff_stat:\n" + git_info["commit_diff_stat"])
        if git_info.get("status_short"):
            print("git_status:\n" + git_info["status_short"])
        if git_info.get("staged_diff_stat"):
            print("staged_diff_stat:\n" + git_info["staged_diff_stat"])
        if git_info.get("unstaged_diff_stat"):
            print("unstaged_diff_stat:\n" + git_info["unstaged_diff_stat"])

    if result.get("last_agent_message"):
        print("\n--- CODEX LAST AGENT MESSAGE ---")
        msg = result["last_agent_message"]
        if len(msg) > 4000:
            print(msg[:4000] + "\n...[truncated, see result.json]...")
        else:
            print(msg)

    if result.get("report_preview"):
        print("\n--- CODEX REPORT.MD ---")
        print(result["report_preview"])
        if result.get("report_truncated"):
            print(f"\n...[truncated, read full file at {result['report_path']}]...")


# ---- CLI Command Handlers ----


def _resolve_effective_codex_home(arg_val: Optional[str]) -> Path:
    raw = arg_val if arg_val is not None else str(DEFAULT_CODEX_HOME)
    return Path(raw).expanduser().resolve()


@dataclass(frozen=True, order=True)
class CodexVersion:
    numbers: tuple[int, int, int]
    stable: bool
    prerelease_key: tuple[tuple[bool, int | str], ...]
    text: str = field(compare=False)


@dataclass(frozen=True)
class CodexCapabilities:
    version: Optional[CodexVersion]
    queue: bool
    app: bool
    app_server: bool
    process_cleanup: Optional[str] = None


class _UnverifiedProbeCleanup(RuntimeError):
    def __init__(self, detail: str):
        super().__init__(detail)
        self.fields = {"process_cleanup": "unverified", "process_cleanup_detail": detail}


def _signal_cli_process(child: subprocess.Popen, next_signal: int) -> None:
    try:
        os.killpg(child.pid, next_signal)
    except ProcessLookupError:
        pass
    except PermissionError:
        child.send_signal(next_signal)


def _force_reap_cli_process(child: subprocess.Popen) -> None:
    # Allow a short teardown window even when the operation deadline expired.
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        if child.poll() is None:
            _signal_cli_process(child, signal.SIGKILL)
            child.wait(timeout=0.15)


def _close_cli_pipes(child: subprocess.Popen) -> None:
    for stream in (child.stdin, child.stdout, child.stderr):
        if stream is not None:
            with contextlib.suppress(OSError):
                stream.close()


def _cli_process_cleanup_detail(child: subprocess.Popen) -> Optional[str]:
    try:
        reaped = child.poll() is not None
    except OSError:
        reaped = False
    if not reaped:
        return "The CLI process could not be reaped within the cleanup wait."
    # The reaped PID may be reused. Probe the original group without signaling it.
    try:
        os.killpg(child.pid, 0)
    except ProcessLookupError:
        return None
    except OSError:
        return "The CLI process group could not be checked after the cleanup attempt."
    return "The CLI process group is still present after the cleanup attempt."


def _bounded_probe_stdout(
    argv: list[str], timeout: float, limit: int, *, cwd: Optional[str] = None, env: Optional[dict[str, str]] = None,
) -> Optional[bytes]:
    """Read a complete bounded diagnostic response and reap the probe."""
    deadline = time.monotonic() + timeout
    try:
        child = subprocess.Popen(
            argv, cwd=cwd, env=env, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    output = None
    pending_error = None
    try:
        descriptor = child.stdout.fileno()
        data = bytearray()
        while len(data) <= limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([descriptor], [], [], remaining)[0]:
                break
            block = os.read(descriptor, min(4096, limit + 1 - len(data)))
            if not block:
                if child.wait(timeout=max(0, deadline - time.monotonic())) == 0:
                    output = bytes(data)
                break
            data.extend(block)
    except (OSError, subprocess.TimeoutExpired):
        pass
    except BaseException as exc:
        pending_error = exc
        raise
    finally:
        _force_reap_cli_process(child)
        _close_cli_pipes(child)
        cleanup_detail = _cli_process_cleanup_detail(child)
        cleanup_error = _UnverifiedProbeCleanup(cleanup_detail) if cleanup_detail is not None else None
        if pending_error is not None and cleanup_error is not None:
            pending_error.fields = {**getattr(pending_error, "fields", {}), **cleanup_error.fields}
    if cleanup_error is not None:
        raise cleanup_error
    return output


def _probe_cli_output(
    binary: Path, args: tuple[str, ...], scratch: str, *, timeout: float = 2.0,
) -> Optional[str]:
    data = _bounded_probe_stdout([str(binary), *args], timeout, 64 * 1024, cwd=scratch, env=_probe_cli_env(scratch))
    return data.decode("utf-8", errors="replace") if data is not None else None


def _probe_cli_env(scratch: str) -> dict[str, str]:
    return {"HOME": scratch, "CODEX_HOME": scratch, "TMPDIR": scratch,
            "PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"}


def _probe_codex_cli(binary: Path) -> CodexCapabilities:
    cleanup_detail = None
    version, queue, app, app_server = "", "", None, False
    try:
        with tempfile.TemporaryDirectory(prefix="codex-bridge-cli-") as scratch:
            version = _probe_cli_output(binary, ("--version",), scratch) or ""
            queue = _probe_cli_output(binary, ("queue", "--help"), scratch) or ""
            app = _probe_cli_output(binary, ("app", "--help"), scratch)
            app_server = _probe_app_server(binary, scratch)
    except _UnverifiedProbeCleanup as exc:
        cleanup_detail = str(exc)
    except OSError:
        return CodexCapabilities(None, False, False, False)
    match = re.search(r"(?m)^codex(?:-cli)?[ \t]+v?([0-9]{1,6})\.([0-9]{1,6})\.([0-9]{1,6})(?:-([A-Za-z0-9.-]{1,64}))?\b", version)
    parsed = None
    if match is not None:
        suffix = match[4]
        numbers = (int(match[1]), int(match[2]), int(match[3]))
        prerelease = tuple((False, int(item)) if item.isdecimal() else (True, item) for item in suffix.split(".")) if suffix else ()
        parsed = CodexVersion(numbers, not suffix, prerelease, ".".join(map(str, numbers)) + (f"-{suffix}" if suffix else ""))
    queue_supported = all(re.search(r"(?<![\w-])" + flag + r"(?![\w-])", queue) for flag in ("--thread", "--message"))
    app_supported = bool(re.search(r"(?mi)^[ \t]*usage:[ \t]+codex(?:-cli)?[ \t]+app(?:[ \t]|$)", app or ""))
    return CodexCapabilities(parsed, queue_supported, app_supported, app_server, cleanup_detail)


def _probe_app_server(binary: Path, scratch: str, *, timeout: float = 2.0) -> bool:
    help_text = _probe_cli_output(binary, ("app-server", "--help"), scratch, timeout=timeout)
    return bool(re.search(r"(?<![\w-])--stdio(?![\w-])", help_text or ""))


def _doctor_cli_checks(add: Callable[..., None]) -> tuple[Optional[Path], Optional[str], Optional[str]]:
    desktop = _desktop_binaries()
    add("desktop_bundle", "ok" if desktop else "warning", "codex",
        "A Desktop bundle contains an executable Codex CLI." if desktop else "No eligible Desktop CLI bundle was found.",
        "Install Codex Desktop if you intend to use live Desktop chats.")
    probes: dict[Path, CodexCapabilities] = {}

    def probe(binary: Path) -> CodexCapabilities:
        if binary not in probes:
            probes[binary] = _probe_codex_cli(binary)
        return probes[binary]

    selected = selected_source = selected_version = None
    try:
        selected, source = _discover_codex_binary()
    except FileNotFoundError as exc:
        add("codex_cli", "error", "codex", str(exc), "Set CODEX_BIN to a verified executable.")
        add("codex_version", "warning", "codex", "No CLI was available to probe.")
        add("queue_capability", "error", "codex", "No CLI was available to probe.")
        add("app_capability", "warning", "codex", "No CLI was available to probe.")
        add("app_server_capability", "warning", "codex", "No CLI was available to probe.")
    else:
        legacy = source == "CODEX_BRIDGE_BIN"
        add("codex_cli", "warning" if legacy else "ok", "codex", f"Selected the executable from {source}.",
            "CODEX_BRIDGE_BIN is deprecated. Set CODEX_BIN instead." if legacy else "")
        capabilities = probe(selected)
        selected_source = {"desktop": "desktop_bundle", "PATH": "path"}.get(source, "env")
        selected_version = capabilities.version.text if capabilities.version else None
        add("codex_version", "ok" if capabilities.version else "warning", "codex",
            capabilities.version.text if capabilities.version else "No recognizable version was returned.")
        add("queue_capability", "ok" if capabilities.queue else "error", "codex",
            "Queue help exposes --thread and --message." if capabilities.queue else "The CLI lacks the required queue options.",
            "Use CODEX_BIN to select a CLI with queue support." if not capabilities.queue else "")
        add("app_capability", "ok" if capabilities.app else "warning", "codex",
            "App help is available." if capabilities.app else "The CLI did not return app help.")
        add("app_server_capability", "ok" if capabilities.app_server else "warning", "codex",
            "App-server help exposes --stdio." if capabilities.app_server else "App-server help does not expose --stdio.",
            "Use CODEX_BIN to select a CLI with app-server --stdio support." if not capabilities.app_server else "")

    on_path = _path_codex_binary()
    if on_path is None:
        add("path_cli", "ok", "codex", "No competing executable Codex CLI was found on PATH.")
    else:
        path_caps = probe(on_path)
        desktop_path = desktop[0] if desktop else None
        desktop_caps = probe(desktop_path) if desktop_path is not None else None
        stale = desktop_caps and desktop_caps.version and path_caps.version and path_caps.version < desktop_caps.version
        if not path_caps.queue or stale:
            hint = (f"Use export CODEX_BIN={shlex.quote(str(desktop_path))}." if desktop_caps and desktop_caps.queue
                    else "Install a queue-capable Codex CLI and set CODEX_BIN to its executable.")
            detail = "The PATH CLI lacks queue support." if not path_caps.queue else "The PATH CLI is older than the verified Desktop CLI."
            add("path_cli", "warning", "codex", detail, hint)
        else:
            add("path_cli", "ok", "codex", "The PATH CLI exposes the required queue options.")
    cleanup = next((capability.process_cleanup for capability in probes.values() if capability.process_cleanup is not None), None)
    if cleanup is not None:
        add("process_cleanup", "warning", "codex", cleanup)
    return selected, selected_source, selected_version


def _table_columns(connection: sqlite3.Connection, name: str) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM pragma_table_info(?) "
        "WHERE EXISTS (SELECT 1 FROM sqlite_schema WHERE name = ? AND type = 'table')", (name, name),
    )
    return {row[0] for row in rows}


_REVIEWER_POLL_SEC = 15
_SUBAGENT_ROLE = re.compile(r"^\s*\[ROLE:\s*(PLANNER|CODER|REVIEWER)\]", re.ASCII | re.IGNORECASE)
_SUBAGENT_MAX_NODES = 1024
_SUBAGENT_PREFIX_BYTES = 128 * 1024
_SUBAGENT_TREE_PREFIX_BYTES = 2 * 1024 * 1024


def _subagent_opening_root(payload: dict[str, Any], turn: Optional[str]) -> Optional[str]:
    if not turn:
        return None
    attr = payload.get("turn_attribution")
    root = payload.get("root_turn_id")
    if attr is not None:
        if not isinstance(attr, dict) or attr.get("turn_id") not in (None, turn):
            return ""  # An explicit conflict must never use the legacy fallback.
        attributed_root = attr.get("root_turn_id")
        if attributed_root is not None:
            if root is not None and root != attributed_root:
                return ""
            root = attributed_root
    if root is not None and not _question_wire().identity_text(root):
        return ""
    return root


def _subagent_clock(seconds: Any, millis: Any) -> tuple[int, int]:
    """Return the start and width of the observed creation/update bucket in milliseconds."""
    if seconds is not None and type(seconds) is not int:
        raise ValueError("Invalid child clock.")
    if millis is None and seconds is not None:
        return seconds * 1000, 1000
    if type(millis) is not int or (seconds is not None and millis // 1000 != seconds):
        raise ValueError("Invalid child clock.")
    return millis, 1


def _subagent_clock_iso(millis: int) -> str:
    stamp = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(milliseconds=millis)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _subagent_first_attribution(
    home: Path, path_value: Any, child: str, budget: int, deadline: float,
) -> tuple[tuple[str, str, str], int]:
    if budget <= 4 or not _absolute_text_path(path_value):
        raise ValueError("Missing child rollout.")
    path = (_rollout_in_sessions(home, path_value) or _rollout_in_sessions(home, path_value, archived=True))
    if path is None or not path_value.endswith(".jsonl"):
        raise ValueError("Child rollout is outside the verified home.")
    with _open_plaintext_rollout(path) as (fd, size, _):
        initial = os.fstat(fd)
        if initial.st_nlink != 1 or _compressed_twin(path) is not None:
            raise ValueError("Child rollout is not an independent plaintext file.")
        limit = min(size, budget - 4, _SUBAGENT_PREFIX_BYTES - 4)
        prefix = bytearray()
        offset = 0

        def next_record() -> tuple[str, dict[str, Any], Any]:
            nonlocal offset
            _relay_wait_budget(deadline, 0.0)
            end = prefix.find(b"\n", offset)
            start = len(prefix)
            while end < 0 and len(prefix) < limit:
                _relay_wait_budget(deadline, 0.0)
                block = os.pread(fd, min(4096, limit - len(prefix)), len(prefix))
                if not block:
                    break
                prefix.extend(block)
                end = prefix.find(b"\n", start)
                start = len(prefix)
            if end < 0:
                raise ValueError("Incomplete child rollout prefix.")
            line = bytes(prefix[offset:end + 1])
            offset = end + 1
            return _direct_rollout_record(line)

        kind, header, _ = next_record()
        if (kind != "session_meta" or header.get("id") != child or header.get("history_base") is not None
                or header.get("history_mode") not in (None, "legacy", "paginated")):
            raise ValueError("Unverified child rollout header.")
        while offset < limit:
            kind, payload, _ = next_record()
            event = _rollout_event_type(payload.get("type")) if kind == "event_msg" else None
            if kind in ("session_meta", "compacted") or event in _ROLLOUT_TERMINAL_EVENTS:
                break
            if event != "task_started":
                continue
            attr = payload.get("turn_attribution")
            turn = _question_wire().lifecycle_turn_id(payload)
            if not isinstance(attr, dict) or attr.get("turn_id") != turn:
                break
            parent, root = attr.get("parent_turn_id"), attr.get("root_turn_id")
            if (not all(_question_wire().identity_text(value) for value in (turn, parent, root))
                    or not _question_wire().rollout_identity_agrees(payload, child)
                    or payload.get("root_turn_id", root) != root):
                break
            after = os.fstat(fd)
            consumed = len(prefix) + 4
            if _file_identity(after) != _file_identity(initial):
                # A child may write more output while we sample. Prove the opening
                # bytes still agree before accepting a descriptor that has grown.
                if (after.st_size <= initial.st_size or consumed + offset > min(budget, _SUBAGENT_PREFIX_BYTES)
                        or os.pread(fd, offset, 0) != prefix[:offset]):
                    break
                consumed += offset
            current = _rollout_lstat(path)
            if (current.st_nlink != 1 or after.st_nlink != 1
                    or _file_identity(current) != _file_identity(after)
                    or _file_identity(os.fstat(fd)) != _file_identity(after)
                    or _compressed_twin(path) is not None):
                break
            _relay_wait_budget(deadline, 0.0)
            return (turn, parent, root), consumed
    raise ValueError("No verified first child opening.")


_AGENT_PATH_ROLES = {
    role: re.compile(rf"(?:^|[^A-Za-z0-9]){role}(?:[0-9]+)?(?:$|[^A-Za-z0-9])", re.ASCII | re.IGNORECASE)
    for role in ("reviewer", "planner", "coder")
}
_AGENT_SOURCE_BYTES = 16 * 1024
_AGENT_PATH_CHARS = 512


def _subagent_role(message, title, source, agent_path) -> str:
    text = message if message and message.strip() else title or ""
    match = _SUBAGENT_ROLE.match(text.split("\n", 1)[0].split("\r", 1)[0])
    if match:
        return match[1].lower()
    if isinstance(source, str) and 0 < len(source) <= _AGENT_SOURCE_BYTES:
        try:
            if len(source.encode("utf-8")) <= _AGENT_SOURCE_BYTES:
                node = _strict_json(source)
                for key in ("subagent", "thread_spawn", "agent_path"):
                    node = node.get(key) if isinstance(node, dict) else None
                if isinstance(node, str) and 0 < len(node) <= _AGENT_PATH_CHARS:
                    agent_path = node
        except (ValueError, RecursionError, TypeError):
            pass
    if not isinstance(agent_path, str) or not 0 < len(agent_path) <= _AGENT_PATH_CHARS:
        return "other"
    leaf = agent_path.rstrip("/").rsplit("/", 1)[-1]
    return next((role for role, pattern in _AGENT_PATH_ROLES.items() if pattern.search(leaf)), "other")


def _optional_agent_text(raw: Optional[bytes]) -> Optional[str]:
    try:
        return raw.decode("utf-8") if raw is not None else None
    except UnicodeDecodeError:
        return None


def _subagent_rows(snapshot: sqlite3.Connection, thread: str, deadline: float):
    columns = _table_columns(snapshot, "threads")
    required = {"id", "rollout_path", "first_user_message", "title"}
    edge_columns = {"parent_thread_id", "child_thread_id", "status"}
    if not required <= columns or not edge_columns <= _table_columns(snapshot, "thread_spawn_edges"):
        raise ValueError("Subagent schema unavailable.")
    root_tokens = "tokens_used" if "tokens_used" in columns else "NULL"
    root_query = f"SELECT {root_tokens} FROM threads WHERE id = ? LIMIT 2"
    plan = snapshot.execute("EXPLAIN QUERY PLAN " + root_query, (thread,))
    if not any(detail.startswith("SEARCH threads USING ") and "(id=?)" in detail for *_, detail in plan):
        raise ValueError("Subagent thread index unavailable.")
    roots = snapshot.execute(root_query, (thread,)).fetchall()
    if len(roots) != 1:
        raise ValueError("Missing or ambiguous root thread.")
    fields = ("created_at", "created_at_ms", "updated_at", "updated_at_ms", "tokens_used")
    if any(not columns.intersection(pair) for pair in (fields[:2], fields[2:4])):
        raise ValueError("Subagent clock columns unavailable.")
    projection = ", ".join(f"t.{name}" if name in columns else "NULL" for name in fields)
    # Fetch only bounded TEXT as bytes. SQLite's default decoder aborts the entire
    # cursor on a single malformed TEXT value, and a real BLOB is not metadata.
    for name, limit in (("source", _AGENT_SOURCE_BYTES), ("agent_path", 4 * _AGENT_PATH_CHARS)):
        projection += (f", CASE WHEN typeof(t.{name}) = 'text' AND length(CAST(t.{name} AS BLOB)) <= {limit} "
                       f"THEN CAST(t.{name} AS BLOB) END" if name in columns else ", NULL")
    query = (
        "SELECT e.child_thread_id, e.status, t.id, t.rollout_path, t.first_user_message, t.title, "
        f"{projection} FROM thread_spawn_edges AS e LEFT JOIN threads AS t ON t.id = e.child_thread_id "
        "WHERE e.parent_thread_id = ? LIMIT ?"
    )
    plan = snapshot.execute("EXPLAIN QUERY PLAN " + query, (thread, 1))
    searches = [detail for *_, detail in plan]
    if not (any(detail.startswith("SEARCH e USING ") and "(parent_thread_id=?)" in detail for detail in searches)
            and any(detail.startswith("SEARCH t USING ") and "(id=?)" in detail for detail in searches)):
        raise ValueError("Subagent parent or thread index unavailable.")
    reverse_query = "SELECT parent_thread_id FROM thread_spawn_edges WHERE child_thread_id = ? LIMIT 2"
    plan = snapshot.execute("EXPLAIN QUERY PLAN " + reverse_query, (thread,))
    if not any(detail.startswith("SEARCH thread_spawn_edges USING ") and "(child_thread_id=?)" in detail
               for *_, detail in plan):
        raise ValueError("Subagent child index unavailable.")
    visited = {thread}
    parents = [(thread, 0)]
    rows = []
    for parent, depth in parents:
        _relay_wait_budget(deadline, 0.0)
        for row in snapshot.execute(query, (parent, _SUBAGENT_MAX_NODES + 2 - len(visited))):
            child, status, joined = row[:3]
            if (not _is_uuid(child) or joined != child or child in visited or status not in ("open", "closed")
                    or len(visited) > _SUBAGENT_MAX_NODES or depth >= 32
                    or snapshot.execute(reverse_query, (child,)).fetchall() != [(parent,)]):
                raise ValueError("Unverified subagent edge.")
            visited.add(child)
            parents.append((child, depth + 1))
            rows.append((parent, (*row[:-2], _optional_agent_text(row[-2]), _optional_agent_text(row[-1]))))
    return roots[0][0], rows, snapshot.execute(reverse_query, (thread,)).fetchone() is not None


@dataclass(frozen=True)
class _SubagentSample:
    sampled_at: dt.datetime
    deadline: float
    root_tokens: Any
    rows: list[tuple[str, tuple[Any, ...]]]
    has_parent: bool


def _read_subagent_sample(
    snapshot: sqlite3.Connection, thread: str, sampled_at: dt.datetime, deadline: float,
) -> _SubagentSample:
    _relay_wait_budget(deadline, 0.0)
    # A catalog read on this connection may have installed its own progress handler.
    snapshot.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
    try:
        root_tokens, rows, has_parent = _subagent_rows(snapshot, thread, deadline)
        return _SubagentSample(sampled_at, deadline, root_tokens, rows, has_parent)
    finally:
        snapshot.set_progress_handler(None, 0)


def _subagent_telemetry(
    home: Path, thread: str, *, scope: str, turn: Optional[str] = None,
    opening: Optional[str] = None, terminal: Optional[str] = None, root_turn: Optional[str] = None,
    deadline: Optional[float] = None, sample: Optional[_SubagentSample] = None,
) -> Optional[dict[str, Any]]:
    now = dt.datetime.now(dt.timezone.utc) if sample is None else sample.sampled_at
    end = time.monotonic() + 0.25 if sample is None else sample.deadline
    end = min(bound for bound in (end, deadline, _RELAY_LOCK_DEADLINE.get()) if bound is not None)
    if not _is_uuid(thread) or time.monotonic() >= end:
        return None
    lower, upper = None, None
    if scope != "thread_total":
        lower = _parse_timing_timestamp(opening)
        upper = now if scope == "active_turn" else _parse_timing_timestamp(terminal)
        if not turn or root_turn == "" or lower is None or upper is None or upper <= lower:
            return None
    context = _RELAY_LOCK_DEADLINE.set(end)
    try:
        if sample is None:
            if not _sqlite_home_is_local(home, _root_codex_config(home)):
                return None
            with open_ro_sqlite_snapshot(
                home / "state_5.sqlite", byte_limit=32 * 1024 * 1024, query_deadline=end,
            ) as snapshot:
                sample = _read_subagent_sample(snapshot, thread, now, end)
        if lower is not None and root_turn is None:
            if sample.has_parent:
                return None
            root_turn = turn
        root_tokens, rows = sample.root_tokens, sample.rows
        counts = dict.fromkeys(("planner", "coder", "reviewer", "other"), 0)
        active = 0
        latest = None
        latest_key = None
        tokens = root_tokens if type(root_tokens) is int and root_tokens >= 0 else None
        first_turns = {thread: turn}
        budget = _SUBAGENT_TREE_PREFIX_BYTES
        for parent, row in rows:
            _relay_wait_budget(end, 0.0)
            (child, status, _, path, message, title, seconds, millis, updated_s, updated_ms,
             used, source, agent_path) = row
            created, width = _subagent_clock(seconds, millis)
            updated, updated_width = _subagent_clock(updated_s, updated_ms)
            if updated + updated_width <= created:
                raise ValueError("Subagent clocks moved backwards.")
            created_iso = _subagent_clock_iso(created)
            updated_iso = _subagent_clock_iso(updated)
            if lower is not None:
                if parent not in first_turns:
                    continue
                assert upper is not None
                left = _parse_timing_timestamp(created_iso)
                right = _parse_timing_timestamp(_subagent_clock_iso(created + width))
                assert left is not None and right is not None
                if right <= lower or left >= upper:
                    continue
                (first, parent_turn, child_root), consumed = _subagent_first_attribution(home, path, child, budget, end)
                budget -= consumed
                if parent_turn != first_turns[parent]:
                    if parent == thread and root_turn == turn and child_root == root_turn:
                        raise ValueError("Contradictory direct-child ancestry.")
                    continue
                if child_root != root_turn or left < lower or right > upper:
                    raise ValueError("Unverified child turn window.")
                first_turns[child] = first
            if message is not None and not isinstance(message, str) or title is not None and not isinstance(title, str):
                raise ValueError("Invalid child role metadata.")
            role = _subagent_role(message, title, source, agent_path)
            counts[role] += 1
            active += status == "open"
            used = used if type(used) is int and used >= 0 else None
            tokens = tokens + used if tokens is not None and used is not None else None
            key = (-created, child)
            if role == "reviewer" and (latest_key is None or key < latest_key):
                latest_key = key
                latest = {"thread_id": child, "created_at": created_iso, "updated_at": updated_iso,
                          "status": status, "tokens_used": used}
        _relay_wait_budget(end, 0.0)
        return {
            "scope": scope, "spawned_total": sum(counts.values()), "thread_spawned_total": len(rows),
            "active_children": active, "role_counts": counts, "latest_reviewer": latest,
            "active_turn_elapsed_sec": (now - lower).total_seconds() if scope == "active_turn" else None,
            "observed_tree_tokens": tokens,
        }
    except (DesktopTaskError, SQLiteSnapshotError, sqlite3.Error, OSError, ValueError, OverflowError, RecursionError):
        return None
    finally:
        _RELAY_LOCK_DEADLINE.reset(context)


class DesktopTaskError(RuntimeError):
    def __init__(self, reason: str, detail: str, **fields: Any):
        super().__init__(detail)
        self.reason = reason
        self.fields = fields


class _RolloutFormatError(DesktopTaskError):
    def __init__(self, state: str):
        reason, detail, hint = _ROLLOUT_OBSERVATIONS[state]
        super().__init__(reason, detail, hint=hint)
        self.state = state


@dataclass(frozen=True)
class _CatalogHistory:
    mode: Optional[str]
    path: Optional[Path]
    archived: bool = False


@dataclass
class _RolloutCatalog:
    """One optional lookup shared by resolution and admission of the same observed thread."""
    home: Path
    thread: str
    checked: bool = False
    history: Optional[_CatalogHistory] = None
    include_subagents: bool = False
    subagent_sample: Optional[_SubagentSample] = None

    def read(self, *, strict: bool = False) -> Optional[_CatalogHistory]:
        if not self.checked:
            self.checked = True
            if self.include_subagents or strict:
                self.history, self.subagent_sample = _bounded_thread_catalog(
                    self.home, self.thread, include_subagents=self.include_subagents, strict=strict,
                )
            else:
                self.history = _bounded_thread_history(self.home, self.thread)
        return self.history


def _thread_history_from_snapshot(
    connection: sqlite3.Connection, thread: str, *, require_archive_status: bool = False, strict: bool = False,
) -> Optional[_CatalogHistory]:
    # Bound each lookup, including the advisory's probe of smaller legacy tables.
    deadline = time.monotonic() + 0.02
    callbacks = iter(range(40))
    connection.set_progress_handler(lambda: int(next(callbacks, None) is None or time.monotonic() >= deadline), 100)
    try:
        columns = _table_columns(connection, "threads")
        fields = ("history_mode", "rollout_path")
        if require_archive_status:
            if not {"id", "archived"} <= columns:
                raise ValueError("The catalog cannot verify sibling archive status.")
            fields += ("archived",)
        elif "id" not in columns or not columns.intersection(fields):
            return None
        projection = ", ".join(name if name in columns else "NULL" for name in fields)
        collation = "NOCASE" if require_archive_status else "BINARY"
        query = f"SELECT {projection} FROM threads WHERE id COLLATE {collation} = ? LIMIT 2"
        if not (require_archive_status or strict):
            plan = connection.execute("EXPLAIN QUERY PLAN " + query, (thread,)).fetchall()
            if not any(detail.startswith("SEARCH threads USING ") and "(id=?)" in detail for *_, detail in plan):
                return None
        rows = connection.execute(query, (thread,)).fetchall()
        if len(rows) > 1 and (require_archive_status or strict):
            raise ValueError("The catalog contains duplicate thread rows.")
        if len(rows) == 1:
            mode, path = rows[0][:2]
            archived = rows[0][2] if require_archive_status else 0
            if archived not in (0, 1):
                raise ValueError("The catalog has an invalid sibling archive status.")
            if strict and path not in (None, "") and not _absolute_text_path(path):
                raise ValueError("The catalog contains an invalid rollout path.")
            known_mode = mode if mode in (None, "legacy", "paginated") else "unknown"
            return _CatalogHistory(known_mode, Path(path) if _absolute_text_path(path) else None, archived == 1)
    except sqlite3.Error:
        if require_archive_status or strict:
            raise
    finally:
        connection.set_progress_handler(None, 0)
    return None


def _bounded_thread_catalog(
    home: Path, thread: str, *, include_subagents: bool = False, strict: bool = False,
) -> tuple[Optional[_CatalogHistory], Optional[_SubagentSample]]:
    sampled_at = dt.datetime.now(dt.timezone.utc)
    deadline = time.monotonic() + 0.25
    enclosing = _RELAY_LOCK_DEADLINE.get()
    if enclosing is not None:
        deadline = min(deadline, enclosing)
    scope = _RELAY_LOCK_DEADLINE.set(deadline)
    try:
        if _sqlite_home_is_local(home, _root_codex_config(home)):
            with open_ro_sqlite_snapshot(home / "state_5.sqlite", byte_limit=32 * 1024 * 1024) as snapshot:
                _relay_wait_budget(deadline, 0.0)
                try:
                    history = _thread_history_from_snapshot(snapshot, thread, strict=strict)
                except ValueError as exc:
                    raise _RolloutFormatError("unavailable") from exc
                sample = None
                if include_subagents and _is_uuid(thread):
                    # Missing telemetry schema or a telemetry timeout leaves the catalog usable.
                    with contextlib.suppress(DesktopTaskError, sqlite3.Error, OSError, ValueError):
                        sample = _read_subagent_sample(snapshot, thread, sampled_at, deadline)
                return history, sample
    except _RolloutFormatError:
        raise
    except (SQLiteSnapshotError, DesktopTaskError, OSError, sqlite3.Error, ValueError):
        pass
    finally:
        _RELAY_LOCK_DEADLINE.reset(scope)
    return None, None


def _bounded_thread_history(home: Path, thread: str) -> Optional[_CatalogHistory]:
    history, _ = _bounded_thread_catalog(home, thread)
    return history


def _catalog_uses_pagination(history: Optional[_CatalogHistory]) -> bool:
    if history is None:
        return False
    if history.mode == "unknown":
        raise _RolloutFormatError("unavailable")
    return history.mode == "paginated"


class _RelayPendingError(DesktopTaskError):
    def __init__(self, claim: dict[str, Any]):
        super().__init__("relay_pending", "This bridge project has an unsettled Desktop relay.")
        self.claim = claim


PROJECT_COLUMNS = {"id", "name", "position"}
PROJECT_ROOT_COLUMNS = {"project_id", "path", "position"}
UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE | re.ASCII)
NEW_REQUEST_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)
RELAY_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*", re.ASCII)
RELAY_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"})
RELAY_REPORT_LIMIT = 4096


def _relay_create_options(options: dict[str, Any]) -> None:
    model, effort, title = (options.get(key) for key in ("model", "thinking", "title"))
    if "model" in options and (not isinstance(model, str) or not RELAY_MODEL_RE.fullmatch(model)):
        raise DesktopTaskError("invalid_options", "--model must be a model ID.")
    if "thinking" in options and (not isinstance(effort, str) or effort not in RELAY_EFFORTS):
        raise DesktopTaskError("invalid_options", "--thinking is not an accepted effort.")
    if "title" in options and (not isinstance(title, str) or not title.strip() or any(
        unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for character in title
    )):
        raise DesktopTaskError("invalid_options", "--title must be a nonempty line without control characters.")


def _validate_relay_claim(claim: Any, project: Any) -> None:
    if not isinstance(claim, dict) or claim.keys() != {
        "action", "request_id", "requested_at_ms", "launcher_project", "launcher_thread_id",
        "codex_home", "launcher_round_id", "project", "target",
    } or claim["project"] != project:
        raise ValueError("Invalid Desktop relay claim identity.")
    _validate_identifier(project, "relay target project")
    _validate_identifier(claim["launcher_project"], "relay launcher project")
    _validate_identifier(claim["launcher_round_id"], "relay launcher round")
    if (_identifier_key(project) == _identifier_key(claim["launcher_project"])
            or not _is_uuid(claim["launcher_thread_id"])
            or not ROUND_NUM_RE.fullmatch(claim["launcher_round_id"])
            or not isinstance(claim["request_id"], str) or not NEW_REQUEST_RE.fullmatch(claim["request_id"])
            or type(claim["requested_at_ms"]) is not int or claim["requested_at_ms"] < 0
            or not _absolute_text_path(claim["codex_home"])):
        raise ValueError("Invalid Desktop relay claim coordinates.")
    target = claim["target"]
    if claim["action"] == "create" and isinstance(target, dict):
        if (not {"root", "project_id"} <= target.keys() <= {"root", "project_id", "model", "thinking", "title"}
                or not _absolute_text_path(target["root"])
                or not isinstance(target["project_id"], str) or not target["project_id"]):
            raise ValueError("Invalid Desktop relay creation target.")
        _relay_create_options(target)
    elif claim["action"] == "archive" and isinstance(target, dict):
        if (target.keys() != {"thread_id"} or not _is_uuid(target["thread_id"])
                or target["thread_id"].lower() == claim["launcher_thread_id"].lower()):
            raise ValueError("Invalid Desktop relay archive target.")
    else:
        raise ValueError("Invalid Desktop relay action.")


def _is_uuid(value: Any) -> bool:
    return isinstance(value, str) and UUID_RE.fullmatch(value) is not None


def _absolute_text_path(value: Any) -> bool:
    return isinstance(value, str) and os.path.isabs(value) and "\x00" not in value


def _relay_wait_budget(deadline: Optional[float], default: float) -> float:
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DesktopTaskError("timeout", "The Desktop relay deadline expired.")
    return remaining


def _strict_json(raw: str) -> Any:
    def single_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key.")
            result[key] = value
        return result

    def parse_constant(_token: str) -> Any:
        raise ValueError("Invalid JSON constant.")

    return json.loads(raw, object_pairs_hook=single_keys, parse_constant=parse_constant)


def _parse_relay_report(text: str, claim: dict[str, Any]) -> dict[str, Any]:
    report = _strict_json(text)
    keys = {"status", "request_id", "thread_id", "host_id"}
    if (not isinstance(report, dict) or not keys <= report.keys() <= keys | {"reason"}
            or report["request_id"] != claim["request_id"] or report["host_id"] != "local"):
        raise ValueError("Relay report has invalid keys or owner.")
    success = "created" if claim["action"] == "create" else "archived"
    if report["status"] == success:
        if not _is_uuid(report["thread_id"]) or "reason" in report:
            raise ValueError("Relay success report has invalid fields.")
    elif report["status"] in ("not_invoked", "uncertain"):
        if (report["thread_id"] is not None or "reason" in report and report["reason"] not in (
            "catalog_unavailable", "catalog_mismatch", "permission_denied", "tool_unavailable", "native_unconfirmed",
        )):
            raise ValueError("Relay failure report has invalid fields.")
    else:
        raise ValueError("Unknown relay report status.")
    return report


def _read_bounded_regular_file(anchor: Path, path: Path, byte_limit: int, label: str) -> bytes:
    with _desktop_parent_fd(anchor, path) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > byte_limit:
                raise ValueError(f"Unsafe or oversized {label}.")
            raw = stream.read(byte_limit + 1)
            after = os.fstat(fd)
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if (len(raw) != before.st_size or len(raw) > byte_limit or after.st_nlink != 1 or current.st_nlink != 1
                    or not (_file_identity(before) == _file_identity(after) == _file_identity(current))):
                raise ValueError(f"{label} changed while reading.")
    return raw


def _read_relay_report_bytes(path: Path, claim: dict[str, Any]) -> bytes:
    parents = path.parent, path.parent.parent, path.parent.parent.parent
    if (len(path.parents) > 4 and parents[0].name == claim.get("launcher_round_id")
            and parents[1].name in ("rounds", "archive") and parents[2].name == claim.get("launcher_project")
            and path.parents[3].name == "projects"):
        anchor = path.parents[4]
    else:
        anchor = path.parent
    return _read_bounded_regular_file(anchor, path, RELAY_REPORT_LIMIT, "Desktop relay report")


def _read_relay_report(path: Path, claim: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
    raw = _read_relay_report_bytes(path, claim)
    content = raw.decode("utf-8", errors="strict")
    report = _parse_relay_report(content, claim)
    return report, {"exists": True, "size": len(raw), "non_empty": True, "sha256": hashlib.sha256(raw).hexdigest()}, content


def _relay_report_snapshot(
    path: Optional[Path], claim: dict[str, Any], *, require_valid: bool,
) -> tuple[dict[str, Any], Optional[str]]:
    if path is not None:
        try:
            if not require_valid:
                return _report_snapshot_from_bytes(_read_relay_report_bytes(path, claim))
            _, digest, content = _read_relay_report(path, claim)
            return digest, content
        except (OSError, ValueError, RecursionError):
            pass
    return {"exists": False, "size": 0, "non_empty": False, "sha256": None}, None


_RELAY_WRAPPER_RESULT = r"""
function nativeResult(result) {
  if (result?.isError !== false || !Array.isArray(result.content) || result.content.length !== 1 ||
      result.content[0].type !== "text" || typeof result.content[0].text !== "string") return null;
  return JSON.parse(result.content[0].text);
}
function report(status, thread_id = null, reason = null) {
  const result = {status, request_id: request.id, thread_id, host_id: "local"};
  if (reason !== null) result.reason = reason;
  return result;
}
"""

_RELAY_ROOT_CHECK = """from pathlib import Path
from types import SimpleNamespace
import json
root_text, paths = json.loads(bytes.fromhex(encoded))
root = Path(root_text).resolve(strict=True)
if str(root) != root_text or not root.is_dir():
    raise ValueError("Invalid approved root")
matches = []
for index, raw in enumerate(paths):
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError("Invalid catalog root")
    try:
        if path.samefile(root):
            matches.append(index)
    except (FileNotFoundError, NotADirectoryError):
        pass
print(json.dumps(matches))
"""

_RELAY_CREATE_PROGRAM = r"""
async function run() {
  let selected;
  try {
    const catalog = nativeResult(await tools.mcp__codex_app__list_projects({}));
    if (catalog?.schemaVersion !== 2 || !Array.isArray(catalog.projects))
      return report("not_invoked", null, "catalog_unavailable");
    if (catalog.projects.some(row => row === null || typeof row !== "object" ||
        typeof row.projectKind !== "string" || (row.projectKind === "local" && typeof row.hostId !== "string")))
      return report("not_invoked", null, "catalog_unavailable");
    const local = catalog.projects.filter(row => row.projectKind === "local" && row.hostId === "local");
    if (local.some(row => typeof row.projectId !== "string" || !row.projectId ||
        typeof row.path !== "string" || !row.path.startsWith("/") || row.path.includes("\0")) ||
        new Set(local.map(row => row.projectId)).size !== local.length)
      return report("not_invoked", null, "catalog_unavailable");

    // Pass only hexadecimal JSON data to a fixed, quoted shell script. Paths are data in Python.
    const ascii = JSON.stringify([request.root, local.map(row => row.path)])
        .replace(/[^\x20-\x7e]/g, char => "\\u" + char.charCodeAt(0).toString(16).padStart(4, "0"));
    const encoded = Array.from(ascii, char => char.charCodeAt(0).toString(16).padStart(2, "0")).join("");
    const command = "python3 -B -I - <<'CODEX_BRIDGE_PY'\nencoded = '" + encoded + "'\n" +
        rootCheck + "CODEX_BRIDGE_PY\n";
    const checked = await tools.exec_command({cmd: command, max_output_tokens: 1024});
    if (checked.exit_code !== 0) return report("not_invoked", null, "catalog_unavailable");
    const matches = JSON.parse(checked.output);
    if (!Array.isArray(matches) || matches.length !== 1 || !Number.isInteger(matches[0]) || !local[matches[0]])
      return report("not_invoked", null, "catalog_mismatch");
    selected = local[matches[0]].projectId;
  } catch {
    return report("not_invoked", null, "catalog_unavailable");
  }
  try {
    const created = nativeResult(await tools.mcp__codex_app__create_thread({
      target: {type: "project", projectId: selected, environment: {type: "local"}},
      prompt: request.prompt, ...request.options
    }));
    if (created?.hostId === "local" && typeof created.threadId === "string" && uuid.test(created.threadId) &&
        Object.keys(created).length === 2)
      return report("created", created.threadId);
  } catch {}
  return report("uncertain", null, "native_unconfirmed");
}
text(JSON.stringify(await run()));
"""

_RELAY_ARCHIVE_PROGRAM = r"""
async function run() {
  try {
    const result = nativeResult(await tools.mcp__codex_app__set_thread_archived({
      threadId: request.thread, hostId: "local", source: "codex", archived: true
    }));
    if (result?.threadId === request.thread && result.archived === true && Object.keys(result).length === 2)
      return report("archived", result.threadId);
  } catch {}
  return report("uncertain", null, "native_unconfirmed");
}
text(JSON.stringify(await run()));
"""


def _relay_child_prompt(claim: dict[str, Any]) -> str:
    return (f"[CODEX-BRIDGE-NEW:{claim['request_id']}]\n"
            "Please confirm that this new Desktop chat is open for Codex Desktop Bridge.")


def _desktop_relay_program(claim: dict[str, Any]) -> str:
    target = claim["target"]
    if claim["action"] == "create":
        data = {"id": claim["request_id"], "root": target["root"], "prompt": _relay_child_prompt(claim),
                "options": {key: target[key] for key in ("model", "thinking", "title") if key in target}}
        setup = f"const rootCheck = {json.dumps(_RELAY_ROOT_CHECK)};\nconst uuid = /^{UUID_RE.pattern}$/i;\n"
        operation = _RELAY_CREATE_PROGRAM
    else:
        data = {"id": claim["request_id"], "thread": target["thread_id"]}
        setup, operation = "", _RELAY_ARCHIVE_PROGRAM
    return f"const request = {json.dumps(data, ensure_ascii=True)};\n" + setup + _RELAY_WRAPPER_RESULT + operation


def _desktop_relay_task(claim: dict[str, Any], report: Path) -> str:
    return (
        "# Desktop relay\n\n"
        "This task authorizes only the single Desktop operation in the fixed program below. "
        "Run only the exact fixed program below, including its trailing newline, in one `functions.exec` call. "
        "Do not run preflight `exec` checks, including inspecting `ALL_TOOLS` or probing tool availability. "
        "Do not reference `mcp__codex_app__create_thread` or `mcp__codex_app__set_thread_archived` in any "
        "other `exec` call during this turn because any extra `exec` script referencing either name "
        "invalidates the launcher proof. "
        "Do not replay it, call the native operation directly, or perform other Desktop mutations. "
        "Write the single emitted JSON object from the runtime result verbatim to the report path. "
        "If the runtime result is missing, leave the report absent. End the turn after recording the result.\n\n"
        f"Report path (JSON string): {json.dumps(str(report), ensure_ascii=True)}\n\n"
        "```javascript\n" + _desktop_relay_program(claim) + "```\n"
    )


def _canonical_desktop_path(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
        return None
    try:
        return str(Path(value).resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def _is_directory(value: Optional[str]) -> bool:
    try:
        return value is not None and Path(value).is_dir()
    except OSError:
        return False


def _desktop_projects(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    if (not PROJECT_COLUMNS <= _table_columns(connection, "projects")
            or not PROJECT_ROOT_COLUMNS <= _table_columns(connection, "project_roots")):
        raise DesktopTaskError("schema_unavailable", "Codex Desktop project catalog schema is unavailable.")
    roots: dict[str, list[dict[str, Any]]] = {}
    for project_id, position, path in connection.execute(
        "SELECT project_id, position, path FROM project_roots ORDER BY position, path",
    ):
        if not isinstance(project_id, str) or not project_id:
            continue
        canonical = _canonical_desktop_path(path)
        roots.setdefault(project_id, []).append({"position": position if type(position) is int else None,
                                                "path": path if isinstance(path, str) else None,
                                                "canonical_path": canonical, "exists": _is_directory(canonical)})
    projects = []
    seen: set[str] = set()
    for project_id, name, position in connection.execute("SELECT id, name, position FROM projects ORDER BY position, id"):
        if (not isinstance(project_id, str) or not project_id or project_id in seen or not isinstance(name, str)
                or (position is not None and type(position) is not int)):
            raise DesktopTaskError("schema_unavailable", "Codex Desktop project catalog contains an invalid project identity.")
        seen.add(project_id)
        projects.append({"id": project_id, "name": name, "position": position, "roots": roots.get(project_id, [])})
    return projects


def _count_desktop_project_threads(connection: sqlite3.Connection, projects: list[dict[str, Any]]) -> None:
    columns = _table_columns(connection, "threads")
    if not {"id", "archived", "source", "cwd"} <= columns:
        raise DesktopTaskError("schema_unavailable", "Codex Desktop thread membership schema is unavailable.")
    project_expr = "project_id" if "project_id" in columns else "NULL"
    parent_clause = " AND attached_thread_parent_id IS NULL" if "attached_thread_parent_id" in columns else ""
    root_projects: dict[str, set[str]] = {}
    members: dict[str, set[str]] = {project["id"]: set() for project in projects}
    for project in projects:
        for root in project["roots"]:
            if root["canonical_path"] is not None:
                root_projects.setdefault(root["canonical_path"], set()).add(project["id"])
    rows = connection.execute(
        f"SELECT id, {project_expr}, cwd FROM threads WHERE archived = 0 "
        "AND source IN ('vscode', 'chatgpt', 'atlas', 'cli')" + parent_clause,
    )
    for thread_id, project_id, cwd in rows:
        if not isinstance(thread_id, str) or not thread_id:
            continue
        if project_id is not None:
            if project_id in members:
                members[project_id].add(thread_id)
        else:
            for match in root_projects.get(_canonical_desktop_path(cwd), ()):
                members[match].add(thread_id)
    for project in projects:
        project["active_thread_count"] = len(members[project["id"]])


def cmd_projects(args: argparse.Namespace) -> int:
    try:
        codex_home = _resolve_effective_codex_home(args.codex_home)
        with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as connection:
            projects = _desktop_projects(connection)
            _count_desktop_project_threads(connection, projects)
    except (DesktopTaskError, SQLiteSnapshotError, sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, DesktopTaskError):
            reason, detail = exc.reason, str(exc)
        else:
            reason = exc.code if isinstance(exc, SQLiteSnapshotError) else "corrupt" if isinstance(exc, sqlite3.Error) else "unreadable"
            detail = f"Codex Desktop state snapshot: {reason}."
        if args.json:
            print(json.dumps({"status": "error", "reason": reason, "detail": detail}))
        else:
            print(f"{reason}: {detail}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(projects, ensure_ascii=False, indent=2))
    elif not projects:
        print("No Codex Desktop projects found.")
    else:
        for project in projects:
            print(f"{project['name']} ({project['id']}), {project['active_thread_count']} active threads")
            for root in project["roots"]:
                print(f"  {root['path']}" + (" (unavailable)" if not root["exists"] else ""))
    return 0


_COLD_ROLLOUT_AGE = 7 * 86400


@dataclass
class _DoctorThreads:
    sampled: int = 0
    plaintext: int = 0
    cold_compressed: int = 0
    hot_compressed: int = 0
    missing: int = 0
    incomplete: bool = True


def _doctor_rollout_info(parent: int, name: str, *, check_magic: bool = True) -> Optional[os.stat_result]:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or check_magic and _has_zstd_magic(fd) != name.endswith(".zst"):
            return None
        return info
    finally:
        os.close(fd)


def _doctor_thread_storage(home: Path, value: Any, updated: Any, now: float) -> str:
    if not _absolute_text_path(value) or Path(value).suffix != ".jsonl":
        return "missing"
    path = Path(value)
    try:
        with _desktop_parent_fd(home, path) as parent:
            try:
                return "plaintext" if _doctor_rollout_info(parent, path.name) else "missing"
            except FileNotFoundError:
                info = _doctor_rollout_info(parent, path.name + ".zst")
                if info is None:
                    return "missing"
                # Milliseconds and other non-epoch values cannot establish activity age.
                if not isinstance(updated, (int, float)) or not 0 < updated < 253402300800:
                    updated = info.st_mtime
                return "cold_compressed" if 0 < updated <= now - _COLD_ROLLOUT_AGE else "hot_compressed"
    except (OSError, ValueError):
        return "missing"


def _doctor_thread_sample(snapshot: sqlite3.Connection, home: Path) -> _DoctorThreads:
    now = time.time()
    rows = snapshot.execute(
        "SELECT rollout_path, updated_at FROM threads WHERE archived = 0 ORDER BY updated_at DESC LIMIT 32"
    ).fetchall()
    kinds = [_doctor_thread_storage(home, value, updated, now) for value, updated in rows]
    return _DoctorThreads(sampled=len(rows), plaintext=kinds.count("plaintext"), missing=kinds.count("missing"),
                          cold_compressed=kinds.count("cold_compressed"), hot_compressed=kinds.count("hot_compressed"),
                          incomplete=False)


def _doctor_sqlite_checks(codex_home: Optional[Path], add: Callable[..., None]) -> tuple[bool, _DoctorThreads]:
    threads = _DoctorThreads()
    required_threads = {"id", "name", "title", "rollout_path", "updated_at", "originator", "source", "cwd",
                        "first_user_message", "archived"}
    with_state = {}
    try:
        if codex_home is None:
            raise SQLiteSnapshotError("unreadable")
        with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as snapshot:
            with_state = {name: _table_columns(snapshot, name) for name in ("threads", "projects", "project_roots", "thread_spawn_edges")}
            if {"id", "rollout_path", "archived", "updated_at"} <= with_state["threads"]:
                threads = _doctor_thread_sample(snapshot, codex_home)
    except SQLiteSnapshotError as exc:
        # A missing catalog has its own diagnostic and contributes no active rows.
        threads.incomplete = exc.code != "missing"
        add("state_db", "error", "sqlite", f"State snapshot: {exc.code}.", "Check the selected CODEX_HOME and retry.")
    except sqlite3.Error:
        add("state_db", "error", "sqlite", "State snapshot: corrupt.", "Check the selected CODEX_HOME and retry.")
    else:
        add("state_db", "ok", "sqlite", "A private read-only state snapshot is readable.")
    columns = with_state.get("threads", set())
    missing = required_threads - columns
    add("state_threads", "error" if missing else "ok", "sqlite",
        "Missing threads schema: " + ", ".join(sorted(missing)) + "." if missing else "The threads schema is readable.")
    for check_id, present, label in (
        ("state_projects", PROJECT_COLUMNS <= with_state.get("projects", set()), "projects catalog columns"),
        ("state_project_roots", PROJECT_ROOT_COLUMNS <= with_state.get("project_roots", set()), "project_roots catalog columns"),
        ("state_threads_project_id", "project_id" in columns, "threads.project_id column"),
        ("state_threads_cwd", "cwd" in columns, "threads.cwd column"),
        ("state_threads_attached_parent", "attached_thread_parent_id" in columns, "threads.attached_thread_parent_id column"),
    ):
        add(check_id, "ok" if present else "warning", "sqlite", f"{label} {'present' if present else 'unavailable'}.")

    add("state_threads_archive_timestamp", "ok" if "archived_at" in columns else "warning", "sqlite",
        "The archive timestamp column is required for direct self-archive.")
    lineage = _SELF_ARCHIVE_LINEAGE_COLUMNS <= with_state.get("thread_spawn_edges", set())
    add("state_thread_spawn_edges", "ok" if lineage else "warning", "sqlite",
        "The spawn lineage columns are required for direct self-archive.")

    try:
        if codex_home is None:
            raise SQLiteSnapshotError("unreadable")
        with open_ro_sqlite_snapshot(codex_home / "queue_1.sqlite") as snapshot:
            queue_columns = _table_columns(snapshot, "queued_items")
    except SQLiteSnapshotError as exc:
        absent = exc.code == "missing" and codex_home is not None and codex_home.is_dir()
        add("queue_db", "warning" if absent else "error", "sqlite", f"Queue snapshot: {exc.code}.",
            "The live queue is empty until its database is created." if absent else "Check the selected CODEX_HOME and retry.")
        return absent, threads
    except sqlite3.Error:
        add("queue_db", "error", "sqlite", "Queue snapshot: corrupt.")
        return False, threads
    queue_ok = {"id", "thread_id", "queue_order", "created_at_ms", "payload_json"} <= queue_columns
    add("queue_db", "ok" if queue_ok else "error", "sqlite",
        "The queue is observable through a private snapshot." if queue_ok else "Missing queued_items schema or columns.")
    return queue_ok, threads


def _doctor_runtime_checks(args: argparse.Namespace, add: Callable[..., None]) -> bool:
    root = None
    try:
        root = _resolve_runtime_root(args.bridges_dir, args.codex_home, migration=True)
        existing = next(path for path in (root, *root.parents) if path.is_dir())
        if not os.access(existing, os.R_OK | os.W_OK | os.X_OK):
            raise PermissionError("runtime directory is inaccessible")
        info = existing.stat()
        if existing == root and info.st_uid != os.geteuid():
            raise PermissionError("runtime directory belongs to another user")
        _check_migration_staging(root)
    except (OSError, ValueError, RuntimeError):
        add("runtime_root", "error", "storage", "Runtime root does not pass containment or permissions preflight.",
            "Choose a private writable directory outside Git, plugin, and Codex homes and resolve any incomplete migration.")
    else:
        private = existing != root or not (info.st_mode & 0o077)
        add("runtime_root", "ok" if private else "warning", "storage", "Runtime root preflight passed.",
            "Set owner-only permissions on the runtime directory." if not private else "")

    try:
        legacy = _checkout_legacy_dir()
        migration_required = legacy is not None and args.bridges_dir is None and root is not None and not _has_project_state(root / "projects")
    except (OSError, ValueError, RuntimeError):
        migration_required = True
        add("legacy_state", "error", "storage", "Legacy state or migration progress could not be checked.",
            "Check read permissions on the source checkout and runtime directory.")
    else:
        add("legacy_state", "error" if migration_required else "warning" if legacy is not None else "ok", "storage",
            "A legacy state directory exists in the source checkout." if legacy is not None else "No checkout legacy state detected.",
            f"Preview with codex-desktop-bridge migrate --from {shlex.quote(str(legacy))}." if legacy is not None else "")
    legacy_skill = Path("~/.gemini/config/skills/codex-bridge").expanduser()
    collision = os.path.lexists(legacy_skill) or any(os.path.lexists(root / "codex-bridge") for root in _antigravity_plugin_roots())
    add("plugin_collision", "warning" if collision else "ok", "antigravity",
        "A legacy codex-bridge installation may conflict." if collision else "No legacy bridge installation detected.",
        "Review and retire the legacy installation manually when safe." if collision else "")
    return not migration_required


_CONFIG_TOKEN = re.compile(
    r"""(?P<comment>\#[^\r\n]*)|(?P<newline>\r?\n)|(?P<space>[ \t]+)"""
    r"""|(?P<string>"{3}(?:\\[\s\S]|(?!"{3})[^\\])*"{3,5}|'{3}(?:(?!'{3})[\s\S])*'{3,5}"""
    r"""|"(?:\\[^\n]|[^"\\\n])*"|'[^'\n]*')"""
    r"""|(?P<bare>[A-Za-z0-9_+:-]+)|(?P<punct>[.={},\[\]])|(?P<invalid>.)"""
)


_TOML_DIGITS = r"[0-9](?:_?[0-9])*"
_TOML_DECIMAL = r"[+-]?(?:0|[1-9](?:_?[0-9])*)"
_TOML_NUMBER = re.compile(
    rf"(?:{_TOML_DECIMAL}(?:[.]{_TOML_DIGITS})?(?:[eE][+-]?{_TOML_DIGITS})?"
    r"|[+-]?(?:inf|nan)|0x[0-9a-fA-F](?:_?[0-9a-fA-F])*"
    r"|0o[0-7](?:_?[0-7])*|0b[01](?:_?[01])*)"
)
_TOML_DATETIME = re.compile(
    r"(?:(?P<date>\d{4}-\d\d-\d\d)(?:[Tt ](?P<datetime>\d\d:\d\d:\d\d(?:[.]\d+)?(?:[Zz]|[+-]\d\d:[0-5]\d)?))?"
    r"|(?P<time>\d\d:\d\d:\d\d(?:[.]\d+)?))"
)


def _toml_scalar(raw: str) -> Any:
    if raw.startswith(('"', "'")):
        width = 3 if raw.startswith(('"""', "'''")) else 1
        body = raw[width:-width]
        if width == 3:
            body = body.removeprefix("\n")
        if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", body) or (width == 1 and "\n" in body):
            raise ValueError("Invalid TOML string")
        return _toml_basic_string(body, multiline=width == 3) if raw[0] == '"' else body
    if raw in ("true", "false"):
        return raw == "true"
    if _TOML_NUMBER.fullmatch(raw):
        return None
    match = _TOML_DATETIME.fullmatch(raw)
    if match:
        date, timestamp, clock = match.groups()
        # Python 3.10's ISO parser accepts three or six fractional digits.
        if timestamp:
            timestamp = re.sub(r"[.](\d+)", lambda part: "." + part[1][:6].ljust(6, "0"), timestamp)
            dt.datetime.fromisoformat(date + "T" + timestamp.replace("z", "+00:00").replace("Z", "+00:00"))
        elif date:
            dt.date.fromisoformat(date)
        else:
            dt.time.fromisoformat(re.sub(r"[.](\d+)", lambda part: "." + part[1][:6].ljust(6, "0"), clock))
        return None
    raise ValueError("Invalid TOML value")


def _fallback_root_settings(
    content: str, *, root_spans: Optional[dict[str, tuple[int, int]]] = None,
    first_header: Optional[list[int]] = None,
) -> dict[str, Any]:
    """Validate ordinary TOML and retain only the root settings needed by Bridge on Python 3.10."""
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|\r(?!\n)", content):
        raise ValueError("Invalid TOML control character")
    result: dict[str, Any] = {}
    all_keys = set()
    declared_tables = set()
    implicit_tables = set()
    dotted_tables = set()
    array_entries = {}
    table = ()
    stack = []
    statement = []
    offsets = []

    def resolved_table(path: tuple[str, ...]) -> tuple:
        resolved = ()
        for part in path:
            resolved += (part,)
            if resolved in array_entries:
                resolved += (array_entries[resolved],)
        return resolved

    def key_path(tokens: list[str]) -> tuple[str, ...]:
        if not tokens or len(tokens) % 2 == 0 or any(dot != "." for dot in tokens[1::2]):
            raise ValueError("Invalid TOML key")
        if len(tokens) > 255:
            raise ValueError("TOML key nesting exceeds the supported limit.")
        keys = []
        for key in tokens[::2]:
            if key.startswith('"') and not key.startswith('"""'):
                keys.append(_toml_basic_string(key[1:-1]))
            elif key.startswith("'") and not key.startswith(chr(39) * 3):
                keys.append(key[1:-1])
            elif re.fullmatch(r"[A-Za-z0-9_-]+", key):
                keys.append(key)
            else:
                raise ValueError("Invalid TOML key")
        return tuple(keys)

    def parse_value(tokens: list[str], start: int) -> tuple[int, Any]:
        if start >= len(tokens):
            raise ValueError("Missing TOML value")
        token = tokens[start]
        if token not in ("[", "{"):
            end = start + 1
            if not token.startswith(('"', "'")):
                while end < len(tokens) and tokens[end] not in (",", "]", "}"):
                    end += 1
            raw = content[offsets[start][0]:offsets[end - 1][1]]
            return end, _toml_scalar(raw.replace("\r\n", "\n"))
        close = "]" if token == "[" else "}"
        pos = start + 1
        keys, prefixes = set(), set()
        members = {}
        while tokens[pos] != close:
            if token == "{":
                previous = offsets[pos - 1][1]
                if "\n" in content[previous:offsets[pos][0]]:
                    raise ValueError("Unexpected TOML inline table newline")
                eq = tokens.index("=", pos)
                key = key_path(tokens[pos:eq])
                if "\n" in content[offsets[pos][0]:offsets[eq + 1][0]]:
                    raise ValueError("Unexpected TOML inline table newline")
                if key in prefixes or any(key[:size] in keys for size in range(1, len(key) + 1)):
                    raise ValueError("Conflicting TOML inline keys")
                keys.add(key)
                prefixes.update(key[:size] for size in range(1, len(key)))
                pos = eq + 1
            pos, value = parse_value(tokens, pos)
            if token == "{":
                members[key[0]] = value if len(key) == 1 else None
            if token == "{" and "\n" in content[offsets[pos - 1][1]:offsets[pos][0]]:
                raise ValueError("Unexpected TOML inline table newline")
            if tokens[pos] == close:
                break
            if tokens[pos] != "," or (token == "{" and tokens[pos + 1] == close):
                raise ValueError("Invalid TOML collection")
            pos += 1
        if token == "{" and "\n" in content[offsets[pos - 1][1]:offsets[pos][0]]:
            raise ValueError("Unexpected TOML inline table newline")
        return pos + 1, members if token == "{" else None

    def finish() -> None:
        nonlocal table
        if not statement:
            return
        if statement[0] == "[":
            if first_header is not None and not first_header:
                first_header.append(content.rfind("\n", 0, offsets[0][0]) + 1)
            array_table = statement[:2] == ["[", "["]
            width = 2 if array_table else 1
            if (statement[-width:] != ["]"] * width
                    or "\n" in content[offsets[0][0]:offsets[-1][1]]
                    or (array_table and (offsets[0][1] != offsets[1][0] or offsets[-2][1] != offsets[-1][0]))):
                raise ValueError("Invalid TOML table")
            path = key_path(statement[width:-width])
            parent = resolved_table(path[:-1])
            name = parent + path[-1:]
            if any(name[:size] in all_keys for size in range(1, len(name) + 1)):
                raise ValueError("Conflicting TOML table")
            if (name in declared_tables or name in dotted_tables or (not array_table and name in array_entries)
                    or (array_table and name in implicit_tables and name not in array_entries)):
                raise ValueError("Duplicate TOML table")
            implicit_tables.update(name[:size] for size in range(1, len(name)))
            if name == ("features",):
                result["features"] = None if array_table else result.get("features", {})
            elif name[:1] == ("sqlite_home",):
                result["sqlite_home"] = None
            elif name[:1] == ("features",) and isinstance(name[1], str):
                features = result.setdefault("features", {})
                if isinstance(features, dict):
                    features.setdefault(name[1], None)
            if array_table:
                array_entries[name] = object()
                table = name + (array_entries[name],)
            else:
                declared_tables.add(name)
                table = name
            return
        split = statement.index("=")
        key = table + key_path(statement[:split])
        if (key in declared_tables or key in dotted_tables or key in implicit_tables or key in array_entries
                or any(key[:size] in all_keys for size in range(1, len(key) + 1))
                or any(key[:size] in declared_tables or key[:size] in array_entries
                       for size in range(len(table) + 1, len(key)))):
            raise ValueError("Conflicting TOML assignment")
        all_keys.add(key)
        dotted_tables.update(key[:size] for size in range(len(table) + 1, len(key)))
        end, value = parse_value(statement, split + 1)
        if end != len(statement):
            raise ValueError("Invalid TOML assignment")
        if len(key) == 1 and key[0] in ("model", "model_reasoning_effort", "sqlite_home", "features"):
            result[key[0]] = value
            if root_spans is not None:
                root_spans[key[0]] = (offsets[split + 1][0], offsets[-1][1])
        elif key[:1] == ("features",) and isinstance(key[1], str):
            features = result.setdefault("features", {})
            if isinstance(features, dict):
                features[key[1]] = value if len(key) == 2 else None
        elif key[:1] == ("sqlite_home",):
            result["sqlite_home"] = None

    for match in _CONFIG_TOKEN.finditer(content):
        kind = match.lastgroup
        token = match.group()
        if kind == "invalid":
            raise ValueError("Invalid TOML token")
        if kind == "newline" and not stack:
            finish()
            statement.clear()
            offsets.clear()
        elif kind not in ("comment", "space", "newline"):
            if token in ("[", "{"):
                if len(stack) >= 128:
                    raise ValueError("TOML collection nesting exceeds the supported limit.")
                stack.append("]" if token == "[" else "}")
            elif token in ("]", "}") and (not stack or stack.pop() != token):
                raise ValueError("Invalid TOML delimiter")
            statement.append(token)
            offsets.append(match.span())
    if stack:
        raise ValueError("Unclosed TOML delimiter")
    finish()
    return result


def _toml_basic_string(raw: str, *, multiline: bool = False) -> str:
    escapes = {'"': '"', "\\": "\\", "b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r"}

    def decode(match: re.Match) -> str:
        token = match.group()[1:]
        if multiline and "\n" in token:
            return ""
        if token in escapes:
            return escapes[token]
        if re.fullmatch(r"u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}", token):
            char = chr(int(token[1:], 16))
            char.encode("utf-8")
            return char
        raise ValueError("Invalid TOML escape")

    continuation = r"[ \t]*\n[ \t\n]*|" if multiline else ""
    return re.sub(r"\\" + r"(?:" + continuation + r"u.{0,4}|U.{0,8}|.|$)", decode, raw)


_MONITOR_BOUNDS = {"watch_timeout_sec": (60, 86400), "notify_interval_sec": (60, 14400)}
_MONITOR_FLAGS = {"watch_timeout_sec": "--watch-timeout", "notify_interval_sec": "--notify-interval"}
_WATCH_TIMEOUT_DEFAULT = 14400
_UI_LOCALES = ("auto", "zh-CN", "en")
ROLE_MODEL_ROLES = ("planner", "coder", "reviewer")
ROLE_MODEL_FIELDS = ("model", "thinking")
_ROLE_LEAVES = tuple((role, key) for role in ROLE_MODEL_ROLES for key in ROLE_MODEL_FIELDS)
_PERSISTENT_EFFORT = "persistent"


def _normalized_roles(roles: dict[str, Any]) -> dict[str, Any]:
    return {role: {key: roles.get(role, {}).get(key) for key in ROLE_MODEL_FIELDS} for role in ROLE_MODEL_ROLES}


_SCALAR_CONFIG_FIELDS = ("model", "thinking", "default_profile", *_MONITOR_BOUNDS, "max_reviewers_per_round", "ui_locale")
_BRIDGE_CONFIG_FIELDS = (*_SCALAR_CONFIG_FIELDS, "role_models")
_BRIDGE_ONLY_DEFAULTS = {
    "role_models": _normalized_roles({}),
    "default_profile": DEFAULT_PROFILE,
    "watch_timeout_sec": _WATCH_TIMEOUT_DEFAULT,
    "notify_interval_sec": None,
    "max_reviewers_per_round": None,
    "ui_locale": "auto",
}
_BRIDGE_CONFIG_LIMIT = 16 * 1024
_CODEX_CONFIG_LIMIT = 1024 * 1024
_EFFORT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
_CODEX_CONFIG_KEYS = {"model": "model", "thinking": "model_reasoning_effort"}


def _validate_launch_overrides(settings: dict[str, Any]) -> None:
    if "model" in settings:
        model = settings["model"]
        if not isinstance(model, str) or len(model) > 128 or RELAY_MODEL_RE.fullmatch(model) is None:
            raise ValueError("model must be an ASCII model ID of at most 128 characters.")
    if "thinking" in settings:
        thinking = settings["thinking"]
        if not isinstance(thinking, str) or _EFFORT_ID.fullmatch(thinking) is None:
            raise ValueError("thinking must be an ASCII effort ID of at most 64 characters.")


def _validate_roles(roles: Any, *, pinned: bool = False) -> None:
    if (not isinstance(roles, dict) or not roles or roles.keys() - set(ROLE_MODEL_ROLES)
            or pinned and roles.keys() != set(ROLE_MODEL_ROLES)):
        raise ValueError("Invalid role_models: expected planner, coder or reviewer settings.")
    for role, fields in roles.items():
        if (not isinstance(fields, dict) or not fields or fields.keys() - set(ROLE_MODEL_FIELDS)
                or pinned and fields.keys() != set(ROLE_MODEL_FIELDS)):
            raise ValueError(f"Invalid role_models.{role}: expected model or thinking settings.")
        _validate_launch_overrides({k: v for k, v in fields.items() if not pinned or v is not None})


def _role_summary(roles: dict[str, Any]) -> str:
    descriptions = []
    for role in ROLE_MODEL_ROLES:
        model, effort = roles[role]["model"], roles[role]["thinking"]
        if model or effort:
            value = f"{model} ({effort})" if model and effort else model or f"effort:{effort}"
            descriptions.append(f"{role.title()}={value}")
    return ", ".join(descriptions)


def _persistent_warnings(main: Optional[str], roles: dict[str, Any]) -> list[dict[str, Any]]:
    scopes = ["main"] if main == _PERSISTENT_EFFORT else []
    scopes.extend(role for role in ROLE_MODEL_ROLES if roles.get(role, {}).get("thinking") == _PERSISTENT_EFFORT)
    if not scopes:
        return []
    detail = (f"Reasoning effort 'persistent' ({', '.join(scopes)}) enables persistent/sleeping mode; "
              "turns may not emit a normal task_complete and bridge watch may wait until watch_timeout_sec.")
    return [{"code": "persistent_reasoning_effort", "scopes": scopes, "detail": detail}]


def _print_effort_warnings(warnings: list[dict[str, Any]]) -> None:
    for warning in warnings:
        print(f"Warning: {warning['detail']}", file=sys.stderr)


def _role_options(args: argparse.Namespace) -> dict[str, Any]:
    roles: dict[str, Any] = {}
    for role, key in _ROLE_LEAVES:
        value = getattr(args, f"{role}_{key}", None)
        if value is not None:
            roles.setdefault(role, {})[key] = value
    return roles


def _pinned_roles(metadata: dict[str, Any]) -> tuple[dict[str, Any], str]:
    if "role_models" not in metadata and "role_models_source" not in metadata:
        return _normalized_roles({}), "default"
    roles, source = metadata.get("role_models"), metadata.get("role_models_source")
    _validate_roles(roles, pinned=True)
    allowed = ("bridge_config", "cli", "merged") if _role_summary(roles) else ("default", "disabled")
    if source not in allowed:
        raise ValueError("Invalid pinned role_models_source.")
    return roles, source


def _round_roles(
    args: argparse.Namespace, config: dict[str, Any], metadata: Optional[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    explicit = _role_options(args)
    disabled = args.no_role_model_overrides
    if getattr(args, "raw_message", None) is not None:
        if explicit or disabled:
            raise RuntimeError("--raw-message is incompatible with explicit role override flags.")
        return _normalized_roles({}), "disabled"
    if disabled and explicit:
        raise RuntimeError("--no-role-model-overrides conflicts with explicit role overrides.")
    if explicit:
        _validate_roles(explicit)
    if metadata is not None:
        roles, source = _pinned_roles(metadata)
        if (disabled and _role_summary(roles)
                or any(roles[r][k] != value for r, fields in explicit.items() for k, value in fields.items())):
            raise RuntimeError("This round has locked role_models; refusing conflicting role overrides.")
        return roles, source
    if disabled:
        return _normalized_roles({}), "disabled"
    roles = _normalized_roles(config.get("role_models", {}))
    inherited = any(roles[r][k] and k not in explicit.get(r, {}) for r, k in _ROLE_LEAVES)
    for role, fields in explicit.items():
        roles[role].update(fields)
    if explicit:
        return roles, "merged" if inherited else "cli"
    return roles, "bridge_config" if inherited else "default"


def _validate_bridge_config(root: Path, config: Any, *, resolve_profile: bool = True) -> None:
    if not isinstance(config, dict) or config.keys() - set(_BRIDGE_CONFIG_FIELDS):
        raise ValueError("Bridge config.json must be an object containing only " + ", ".join(_BRIDGE_CONFIG_FIELDS) + ".")
    _validate_launch_overrides(config)
    if "role_models" in config:
        _validate_roles(config["role_models"])
    for key, (minimum, maximum) in _MONITOR_BOUNDS.items():
        if key in config and (type(config[key]) is not int or not minimum <= config[key] <= maximum):
            raise ValueError(f"{key} must be an integer between {minimum} and {maximum}.")
    limit = config.get("max_reviewers_per_round")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 20):
        raise ValueError("max_reviewers_per_round must be null or an integer between 1 and 20.")
    if "ui_locale" in config and config["ui_locale"] not in _UI_LOCALES:
        raise ValueError("ui_locale must be auto, zh-CN or en.")
    if "default_profile" in config:
        if resolve_profile:
            _load_profile(root, config["default_profile"])
        else:
            _validate_profile_name(config["default_profile"])


@contextlib.contextmanager
def _config_directory(path: Path, *, directory_chain: Optional[list[int]] = None) -> Iterator[int]:
    # Traverse the original absolute path without following any link components.
    with _desktop_parent_fd(Path(path.anchor), path, directory_chain=directory_chain) as directory:
        yield directory


def _check_config_directory(
    path: Path, directory: int, *, directory_chain: Optional[list[int]] = None,
) -> None:
    current_chain: Optional[list[int]] = [] if directory_chain is not None else None
    with _config_directory(path, directory_chain=current_chain) as current:
        for old_fd, new_fd in zip(directory_chain or [directory], current_chain or [current], strict=True):
            if not os.path.samestat(os.fstat(old_fd), os.fstat(new_fd)):
                raise OSError(f"Config directory changed: {path.parent}")


def _config_stat(directory: int, name: str) -> Optional[os.stat_result]:
    try:
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _check_config_file(
    directory: int, name: str, original: Optional[os.stat_result],
) -> None:
    current = _config_stat(directory, name)
    if current is None and original is None:
        return
    if (current is None or original is None or current.st_nlink != 1
            or _file_identity(current) != _file_identity(original)):
        raise ValueError(f"{name} changed during the config operation.")


def _read_config_file(
    directory: int, name: str, limit: int, *, mode: Optional[int] = None,
) -> tuple[bytes, Optional[os.stat_result]]:
    original = _config_stat(directory, name)
    if original is None:
        return b"", None
    if (not stat.S_ISREG(original.st_mode) or original.st_nlink != 1 or original.st_size > limit
            or (mode is not None and stat.S_IMODE(original.st_mode) != mode)):
        required_mode = f", mode {mode:04o}" if mode is not None else ""
        raise ValueError(f"{name} must be a single-link regular file of at most {limit} bytes{required_mode}.")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        if _file_identity(os.fstat(fd)) != _file_identity(original):
            raise ValueError(f"{name} changed while opening it.")
        raw = stream.read(limit + 1)
        if len(raw) != original.st_size or _file_identity(os.fstat(fd)) != _file_identity(original):
            raise ValueError(f"{name} changed while reading it.")
        _check_config_file(directory, name, original)
    return raw, original


def _read_bridge_config_at(
    root: Path, directory: int, *, resolve_profile: bool = True, ignore_watch_timeout: bool = False,
) -> tuple[dict[str, Any], Optional[os.stat_result]]:
    raw, info = _read_config_file(directory, "config.json", _BRIDGE_CONFIG_LIMIT, mode=0o600)
    if info is None:
        _check_config_directory(root / "config.json", directory)
        return {}, None
    try:
        config = _strict_json(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("Bridge config.json contains invalid JSON.") from exc
    if ignore_watch_timeout and isinstance(config, dict):
        config.pop("watch_timeout_sec", None)
    _validate_bridge_config(root, config, resolve_profile=resolve_profile)
    _check_config_directory(root / "config.json", directory)
    return config, info


def _read_bridge_config(
    root: Path, *, resolve_profile: bool = True, ignore_watch_timeout: bool = False,
) -> Optional[dict[str, Any]]:
    with contextlib.ExitStack() as closer:
        try:
            directory = closer.enter_context(_config_directory(root / "config.json"))
        except FileNotFoundError:
            return None
        config, info = _read_bridge_config_at(root, directory, resolve_profile=resolve_profile,
                                              ignore_watch_timeout=ignore_watch_timeout)
        return config if info is not None else None


def _profile_entry(
    name: str, source: str, load: Callable[[], tuple[dict[str, str], Optional[str]]],
    *, file: Optional[Path] = None,
) -> dict[str, Any]:
    row = {"name": name, "source": source, "valid": False, "inline_directive": None, "error": None,
           "file_uri": None}
    try:
        _, directive = load()
        if file is not None:
            profiles_dir = file.parent.resolve(strict=True)
            resolved_file = file.resolve(strict=True)
            if resolved_file.parent != profiles_dir or file.is_symlink() or not resolved_file.is_file():
                raise ValueError("Profile file could not be resolved within the profiles directory.")
            row["file_uri"] = resolved_file.as_uri()
        row["inline_directive"] = directive
    except OSError as exc:
        row["error"] = f"Could not read profile safely: {exc.strerror or 'unavailable'}."
    except (ValueError, RuntimeError) as exc:
        row["error"] = str(exc)
    else:
        row["valid"] = True
    return row


class _ProfileDiscoveryLimit(ValueError):
    pass


def _discover_custom_profiles(root: Path) -> list[dict[str, Any]]:
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with _config_directory(root / "profiles") as parent:
        directory = os.open("profiles", directory_flags, dir_fd=parent)
        try:
            filenames = []
            keys: dict[str, int] = {}
            with os.scandir(directory) as entries:
                for inspected, entry in enumerate(entries, 1):
                    if inspected > PROFILE_DISCOVERY_ENTRY_LIMIT:
                        raise _ProfileDiscoveryLimit(f"more than {PROFILE_DISCOVERY_ENTRY_LIMIT} directory entries")
                    filename = entry.name
                    if not filename.casefold().endswith(".md"):
                        continue
                    if len(filenames) == PROFILE_DISCOVERY_CANDIDATE_LIMIT:
                        raise _ProfileDiscoveryLimit(f"more than {PROFILE_DISCOVERY_CANDIDATE_LIMIT} Markdown candidates")
                    filenames.append(filename)
                    key = _identifier_key(filename)
                    keys[key] = keys.get(key, 0) + 1

            def load(filename: str, name: str) -> tuple[dict[str, str], Optional[str]]:
                _validate_profile_name(name)
                if name in BUILTIN_PROFILES:
                    raise ValueError("Custom profile shadows a built-in name.")
                if keys[_identifier_key(filename)] > 1:
                    raise ValueError("Profile has a case or Unicode alias collision.")
                if not filename.endswith(".md"):
                    raise ValueError("Profile extension must be spelled .md.")
                return _read_profile_at(directory, filename, name)

            profiles = []
            remaining = PROFILE_DISCOVERY_JSON_LIMIT
            for filename in sorted(filenames):
                name = filename[:-3]
                row = _profile_entry(name, "custom", lambda: load(filename, name), file=root / "profiles" / filename)
                encoded = json.dumps(row, indent=2)
                # Account for nesting inside the receipt's profiles array, the comma and the newline.
                remaining -= len(encoded) + 4 * (encoded.count("\n") + 1) + 2
                if remaining < 0:
                    raise _ProfileDiscoveryLimit(f"custom rows exceed {PROFILE_DISCOVERY_JSON_LIMIT // 1024} KiB of JSON")
                profiles.append(row)
            return profiles
        finally:
            os.close(directory)


def cmd_profiles(args: argparse.Namespace) -> int:
    root = _resolve_runtime_root(args.bridges_dir, args.codex_home, migration=False, discover_profiles=True)
    config = root / "config.json"
    warnings = []
    profiles = [_profile_entry(name, "builtin", lambda: _load_profile(root, name)) for name in sorted(BUILTIN_PROFILES)]
    try:
        profiles.extend(_discover_custom_profiles(root))
    except _ProfileDiscoveryLimit as exc:
        warnings.append(f"Custom profiles omitted because {exc}.")
    except FileNotFoundError:
        pass
    except OSError as exc:
        warnings.append(f"Could not list profiles safely: {exc.strerror or 'unavailable'}.")
    try:
        # Presence needs a safe file and valid schema, not a second profile directory scan.
        exists = _read_bridge_config(root, resolve_profile=False) is not None
    except (OSError, RuntimeError, ValueError) as exc:
        exists = os.path.lexists(config)
        warnings.append(f"Could not read Bridge defaults: {exc}")
    receipt = {"profiles_dir": str(root / "profiles"), "config_path": str(config),
               "config_exists": exists, "profiles": profiles, "warnings": warnings}
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        for profile in profiles:
            detail = profile["error"] or profile["source"]
            print(f"{profile['name']!r}  [{detail}]")
        for warning in warnings:
            print(f"Warning: {warning}", file=sys.stderr)
    return 0


@contextlib.contextmanager
def _stage_config_file(directory: int, name: str, raw: bytes, mode: int) -> Iterator[str]:
    if name == "config.json" and len(raw) > _BRIDGE_CONFIG_LIMIT:
        raise ValueError("Bridge config.json exceeds the size limit.")
    staged = f".{name}.{secrets.token_hex(12)}.tmp"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
        yield staged
    finally:
        with contextlib.suppress(OSError):
            os.unlink(staged, dir_fd=directory)


def _publish_config_file(
    directory: int, path: Path, staged: str, before_publish: Optional[Callable[[], None]],
    *, directory_chain: Optional[list[int]] = None,
) -> None:
    if before_publish is not None:
        before_publish()
    os.replace(staged, path.name, src_dir_fd=directory, dst_dir_fd=directory)
    _confirm_config_durability(path, directory, directory_chain=directory_chain)


def _confirm_config_durability(
    path: Path, directory: int, *, directory_chain: Optional[list[int]] = None,
) -> None:
    with _confirm_directory_durability(path):
        _check_config_directory(path, directory, directory_chain=directory_chain)
        if directory_chain is None:
            os.fsync(directory)
        else:
            _sync_directory_chain(path.parent, directory_chain=directory_chain)
        _check_config_directory(path, directory, directory_chain=directory_chain)


def _edit_codex_config(raw: bytes, settings: dict[str, str]) -> bytes:
    content = raw.decode("utf-8")
    spans: dict[str, tuple[int, int]] = {}
    headers: list[int] = []
    original = _fallback_root_settings(content, root_spans=spans, first_header=headers)
    if tomllib is not None:
        tomllib.loads(content)
    edits = []
    additions = []
    for key, value in settings.items():
        literal = json.dumps(value)
        if key in spans:
            start, end = spans[key]
            if not isinstance(original[key], str) or "\n" in content[start:end]:
                raise ValueError(f"Cannot safely replace the existing TOML value for {key}.")
            if original[key] != value:
                edits.append((start, end, literal))
        else:
            additions.append(f"{key} = {literal}")
    if additions:
        first_newline = re.search(r"\r?\n", content)
        newline = first_newline.group() if first_newline else "\n"
        insertion = headers[0] if headers else len(content)
        prefix = newline if insertion and content[insertion - 1] != "\n" else ""
        suffix = newline if headers or not content or content.endswith("\n") else ""
        edits.append((insertion, insertion, prefix + newline.join(additions) + suffix))
    for start, end, replacement in sorted(edits, reverse=True):
        content = content[:start] + replacement + content[end:]
    checked = _fallback_root_settings(content)
    if tomllib is not None:
        checked = tomllib.loads(content)
    if any(checked.get(key) != value for key, value in settings.items()):
        raise ValueError("The updated TOML did not verify the requested root defaults.")
    updated = content.encode("utf-8")
    if len(updated) > _CODEX_CONFIG_LIMIT:
        raise ValueError("Updated config.toml exceeds 1 MiB.")
    return updated


def _bridge_defaults(config: dict[str, Any]) -> dict[str, Any]:
    return {**{key: config.get(key) for key in _SCALAR_CONFIG_FIELDS},
            "role_models": _normalized_roles(config.get("role_models", {}))}


def _effective_config_defaults(
    bridge: dict[str, Any], codex: dict[str, Optional[str]],
) -> tuple[dict[str, Any], dict[str, str]]:
    effective = {key: bridge[key] or codex[key] for key in _CODEX_CONFIG_KEYS}
    sources = {key: "bridge_config" if bridge[key] is not None else "codex_config" if codex[key] is not None else "none"
               for key in _CODEX_CONFIG_KEYS}
    for key, default in _BRIDGE_ONLY_DEFAULTS.items():
        effective[key] = bridge[key] if bridge[key] is not None else default
        sources[key] = "bridge_config" if bridge[key] is not None else "default"
    if bridge["role_models"] == _BRIDGE_ONLY_DEFAULTS["role_models"]:
        sources["role_models"] = "default"
    return effective, sources


def _raw_codex_config_path(raw_home: Optional[str]) -> Path:
    raw = raw_home if raw_home is not None else os.environ.get("CODEX_HOME", str(DEFAULT_CODEX_HOME))
    if not raw.strip():
        raise ValueError("CODEX_HOME must name a directory.")
    return _platform_path(Path(raw).expanduser().absolute()) / "config.toml"


def _update_bridge_config(args: argparse.Namespace, receipt: dict[str, Any]) -> None:
    root = args.bridges_dir
    path = root / "config.json"
    setting = args.config_action == "set"
    options = {key: getattr(args, key) for key in _SCALAR_CONFIG_FIELDS}
    changes = {key: value for key, value in options.items() if value is not None} if setting else {}
    removals = set(args.unset or ()) if setting else {key for key, value in options.items() if value}
    roles = _role_options(args) if setting else {}
    if not setting:
        removals.update(f"{r}.{k}" for r, k in _ROLE_LEAVES if getattr(args, f"{r}_{k}"))
        if args.role_models:
            removals.add("role_models")
        if args.all:
            if removals:
                raise ValueError("--all cannot be combined with individual unset flags.")
            removals.update(_BRIDGE_CONFIG_FIELDS)
    if roles:
        if any({role, f"{role}.{key}"} & removals for role, fields in roles.items() for key in fields):
            raise ValueError("Cannot set and unset the same role override.")
        changes["role_models"] = roles
    sync = setting and args.sync_codex_config
    if not changes and not removals and not sync:
        raise ValueError("Specify a Bridge setting, an unset field, or --sync-codex-config.")
    if removals.intersection(changes):
        raise ValueError("Cannot set and unset the same Bridge override.")
    if setting:
        _validate_bridge_config(root, changes)
    if not root.exists() and not (setting and (changes or sync)):
        receipt.update(bridge_config_observed=True, exists=False, bridge_defaults=_bridge_defaults({}))
        return
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory_chain: list[int] = []
    with (
        _config_directory(path, directory_chain=directory_chain) as directory,
        _file_lock(root / ".config.lock", create=True, dir_fd=directory),
        contextlib.ExitStack() as closer,
    ):
        _check_config_directory(path, directory, directory_chain=directory_chain)
        current, info = _read_bridge_config_at(root, directory)
        receipt.update(bridge_config_observed=True, exists=info is not None, bridge_defaults=_bridge_defaults(current))
        updated = {key: value for key, value in current.items()
                   if key != "role_models" and key not in removals and value is not None}
        updated.update({key: value for key, value in changes.items() if key != "role_models"})
        if "role_models" not in removals:
            for role in ROLE_MODEL_ROLES:
                if role in removals:
                    continue
                fields = current.get("role_models", {}).get(role, {}) | roles.get(role, {})
                fields = {k: v for k, v in fields.items() if f"{role}.{k}" not in removals}
                if fields:
                    updated.setdefault("role_models", {})[role] = fields
        if setting:
            _validate_bridge_config(root, updated)
        codex_path = None
        if sync:
            codex_settings = {toml_key: updated[key] for key, toml_key in _CODEX_CONFIG_KEYS.items() if key in updated}
            if not codex_settings:
                raise ValueError("Sync requires at least one stored model or thinking override.")
            codex_path = _raw_codex_config_path(args.codex_home)
            receipt["codex_config_path"] = str(codex_path)
            codex_dir = closer.enter_context(_config_directory(codex_path))
            # A directory lock also serializes Bridge instances with different runtime roots.
            fcntl.flock(codex_dir, fcntl.LOCK_EX)
            _check_config_directory(codex_path, codex_dir)
            original, codex_info = _read_config_file(codex_dir, codex_path.name, _CODEX_CONFIG_LIMIT)
            edited = _edit_codex_config(original, codex_settings)
            staged = None
            if edited != original:
                mode = stat.S_IMODE(codex_info.st_mode) if codex_info is not None else 0o600
                staged = closer.enter_context(_stage_config_file(codex_dir, codex_path.name, edited, mode))

        def check_codex() -> None:
            _check_config_directory(codex_path, codex_dir)
            _check_config_file(codex_dir, codex_path.name, codex_info)

        def check_bridge() -> None:
            if codex_path is not None:
                check_codex()
            _check_config_directory(path, directory, directory_chain=directory_chain)
            _check_config_file(directory, path.name, info)

        if not updated and info is not None:
            check_bridge()
            os.unlink(path.name, dir_fd=directory)
            receipt.update(exists=False, bridge_defaults=_bridge_defaults({}), bridge_config_published=True)
            _confirm_config_durability(path, directory, directory_chain=directory_chain)
            _check_config_file(directory, path.name, None)
        elif current != updated:
            try:
                _write_json_atomic(path, updated, check_bridge, directory_chain=directory_chain)
            except _DirectoryDurabilityError:
                receipt.update(exists=True, bridge_defaults=_bridge_defaults(updated), bridge_config_published=True)
                raise
            receipt.update(exists=True, bridge_defaults=_bridge_defaults(updated), bridge_config_published=True)
        else:
            # Identical bytes or an absent file may follow a publication with a failed directory sync.
            check_bridge()
            _confirm_config_durability(path, directory, directory_chain=directory_chain)
            _check_config_file(directory, path.name, info)
        if codex_path is not None:
            if staged is None:
                check_codex()
                _confirm_config_durability(codex_path, codex_dir)
                _check_config_file(codex_dir, codex_path.name, codex_info)
            else:
                try:
                    _publish_config_file(codex_dir, codex_path, staged, check_codex)
                except _DirectoryDurabilityError:
                    receipt["codex_config_published"] = True
                    raise
            receipt["codex_config_synced"] = True


def cmd_config(args: argparse.Namespace) -> int:
    if args.config_action == "show":
        current = _read_bridge_config(args.bridges_dir)
        bridge = _bridge_defaults(current or {})
        probe = _probe_codex_catalog(args.codex_home, 3.0)
        codex = probe["codex_defaults"]
        effective, sources = _effective_config_defaults(bridge, codex)
        receipt = {
            "config_path": str(args.bridges_dir / "config.json"), "exists": current is not None,
            "bridge_defaults": bridge, "codex_defaults": codex,
            "codex_probe": {"status": probe["status"], "reason": probe["reason"]},
            "effective_defaults": effective, "sources": sources,
            "recommended_notification_timeout_sec": effective["notify_interval_sec"],
            "warnings": _persistent_warnings(effective["thinking"], effective["role_models"]),
        }
        if args.json:
            print(json.dumps(receipt, indent=2))
        else:
            print(f"Bridge config: {receipt['config_path']}" + ("" if receipt["exists"] else " (absent)"))
            _print_effort_warnings(receipt["warnings"])
            for key, value in effective.items():
                if key == "role_models":
                    value = _role_summary(value) or "(profile default)"
                print(f"{key}: {value if value is not None else '(unset)'} [{sources[key]}]")
            if probe["status"] != "ok":
                print(f"Codex defaults unavailable ({probe['reason']}).")
        return 0

    receipt = {"status": "ok", "config_path": str(args.bridges_dir / "config.json"),
               "bridge_config_observed": False, "exists": None, "bridge_defaults": None}
    if args.config_action == "set":
        receipt.update(codex_config_synced=False, codex_config_path=None)
    code = 0
    try:
        _update_bridge_config(args, receipt)
    except (OSError, ValueError, RuntimeError, IndexError, KeyboardInterrupt) as exc:
        if isinstance(exc, KeyboardInterrupt) and not receipt.get("bridge_config_published"):
            raise
        code = 130 if isinstance(exc, KeyboardInterrupt) else 1
        receipt.update(status="partial" if receipt.get("bridge_config_published") else "error",
                       detail=str(exc) or "The config update was interrupted.")
    else:
        receipt.pop("bridge_config_published", None)
    if args.config_action == "set" and receipt["status"] in ("ok", "partial"):
        defaults = receipt["bridge_defaults"]
        receipt["warnings"] = _persistent_warnings(defaults["thinking"], defaults["role_models"])
        if not args.json:
            _print_effort_warnings(receipt["warnings"])
    if args.json:
        print(json.dumps(receipt, indent=2))
    elif code:
        print(receipt["detail"], file=sys.stderr)
        if receipt["status"] == "partial":
            retry = ("To retry the sync, use config set --sync-codex-config."
                     if args.config_action == "set" and args.sync_codex_config
                     else "Repeat the same command to confirm durability.")
            print(f"Bridge defaults were published. {retry}", file=sys.stderr)
    else:
        print(f"Bridge config: {receipt['config_path']}" + ("" if receipt["exists"] else " (absent)"))
        if receipt.get("codex_config_synced"):
            print(f"Synced Codex defaults to {receipt['codex_config_path']}.")
    return code


def _root_codex_config(home: Path) -> Optional[dict[str, Any]]:
    path = home / "config.toml"
    try:
        with _desktop_parent_fd(home, path) as parent:
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except FileNotFoundError:
                return {}
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            limit = 1024 * 1024
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                return None
            raw = stream.read(limit + 1)
            with _desktop_parent_fd(home, path) as parent:
                current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if (len(raw) != info.st_size or current.st_nlink != 1
                    or _file_identity(info) != _file_identity(current) or _file_identity(info) != _file_identity(os.fstat(fd))):
                return None
        content = raw.decode("utf-8").replace("\r\n", "\n")
        return tomllib.loads(content) if tomllib is not None else _fallback_root_settings(content)
    except (OSError, ValueError, RuntimeError, IndexError):
        return None


def _default_codex_model(raw_home: Optional[str]) -> Optional[str]:
    try:
        config = _root_codex_config(_resolve_effective_codex_home(raw_home))
    except (OSError, ValueError, RuntimeError):
        return None
    model = (config or {}).get("model")
    return model if isinstance(model, str) else None


def _parse_rollout_features(data: bytes) -> dict[str, bool]:
    stages = {"under development", "experimental", "stable", "deprecated", "removed"}
    flags = (*ROLLOUT_STORAGE_FLAGS, "multi_agent_v2")
    seen, values = set(), {}
    for raw in data.decode("utf-8", errors="replace").splitlines():
        fields = raw.split()
        if not fields or fields[0] not in flags:
            continue
        flag = fields[0]
        if flag in seen:
            values.pop(flag, None)
        elif len(fields) >= 3 and " ".join(fields[1:-1]) in stages and fields[-1] in ("true", "false"):
            values[flag] = fields[-1] == "true"
        seen.add(flag)
    return values


def _probe_rollout_features(binary: Optional[Path]) -> dict[str, bool]:
    sandbox = "/usr/bin/sandbox-exec"
    if binary is None or sys.platform != "darwin" or not os.access(sandbox, os.X_OK):
        return {}
    policy = "(version 1) (allow default) (deny file-write*) (deny network*)"
    try:
        with tempfile.TemporaryDirectory(prefix="codex-bridge-features-") as scratch:
            data = _bounded_probe_stdout([sandbox, "-p", policy, str(binary), "features", "list"],
                                         2.0, 64 * 1024, cwd=scratch, env=_probe_cli_env(scratch))
    except OSError:
        return {}
    return _parse_rollout_features(data) if data is not None else {}


def _readable_rollout_file(parent: int, name: str) -> bool:
    try:
        return _doctor_rollout_info(parent, name, check_magic=name.endswith(".jsonl")) is not None
    except OSError:
        return False


@dataclass
class _CompressedSample:
    incomplete: bool = False
    compressed_only: bool = False
    cold: bool = False
    twins: bool = False
    archived: bool = False


def _compressed_rollout_sample(home: Path) -> _CompressedSample:
    deadline = time.monotonic() + 0.25
    today = _watch_dates()
    # Include the partial eighth date in both local time and UTC.
    cutoff = time.time() - _COLD_ROLLOUT_AGE
    dates = dict.fromkeys(day - dt.timedelta(days=age) for age in range(8) for day in today)
    sample = _CompressedSample()
    total = 0
    for day in dates:
        if time.monotonic() >= deadline:
            return _CompressedSample(incomplete=True)
        directory = home / "sessions" / day.strftime("%Y/%m/%d")
        try:
            with _desktop_parent_fd(home, directory / "rollout") as parent, os.scandir(parent) as entries:
                for count, entry in enumerate(entries, 1):
                    total += 1
                    if time.monotonic() >= deadline or total >= 512 or count >= 128:
                        return _CompressedSample(incomplete=True)
                    if entry.name.startswith("rollout-") and entry.name.endswith(".jsonl.zst"):
                        try:
                            info = _doctor_rollout_info(parent, entry.name, check_magic=False)
                        except OSError:
                            return _CompressedSample(incomplete=True)
                        if info is None:
                            return _CompressedSample(incomplete=True)
                        if _readable_rollout_file(parent, entry.name[:-4]):
                            sample.twins = True
                        elif 0 < info.st_mtime <= cutoff:
                            sample.cold = True
                        else:
                            sample.compressed_only = True
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return _CompressedSample(incomplete=True)
    if time.monotonic() >= deadline:
        return _CompressedSample(incomplete=True)

    # Archive evidence is informational. Its size or availability cannot turn a
    # complete active scan into an incomplete one.
    if not (sample.twins or sample.compressed_only):
        with contextlib.suppress(OSError, ValueError):
            with _desktop_parent_fd(home, home / "archived_sessions" / "rollout") as parent, os.scandir(parent) as entries:
                for entry in itertools.islice(entries, 128):
                    if time.monotonic() >= deadline:
                        break
                    if (entry.name.startswith("rollout-") and entry.name.endswith(".jsonl.zst")
                            and _readable_rollout_file(parent, entry.name)):
                        sample.archived = True
                        break
    return sample


def _sqlite_home_is_local(home: Path, config: Optional[dict[str, Any]]) -> bool:
    if config is None:
        return False
    for value in (os.environ.get("CODEX_SQLITE_HOME", str(home)), config.get("sqlite_home", str(home))):
        if not _absolute_text_path(value) or _canonical_desktop_path(value) != str(home):
            return False
    return True


def _paginated_artifact_sample(home: Path) -> tuple[bool, bool]:
    incomplete = False
    for suffix, signatures in (
        ("", (b"SQLite format 3\x00",)),
        ("-wal", (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")),
        ("-shm", ()),
    ):
        path = home / (THREAD_HISTORY_DB + suffix)
        try:
            with _desktop_parent_fd(home, path) as parent:
                fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
                try:
                    if stat.S_ISREG(os.fstat(fd).st_mode) and signatures and os.read(fd, len(signatures[0])) in signatures:
                        return True, incomplete
                finally:
                    os.close(fd)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            pass
        incomplete = True
    return False, incomplete


def _doctor_rollout_checks(
    home: Optional[Path], config: Optional[dict[str, Any]], binary: Optional[Path], add: Callable[..., None],
    history: tuple[bool, bool], threads: _DoctorThreads,
) -> dict[str, bool]:
    try:
        defaults = _probe_rollout_features(binary)
        cleanup_unverified = False
    except _UnverifiedProbeCleanup:
        defaults, cleanup_unverified = {}, True
    features = config.get("features", {}) if config is not None else None
    enabled = [flag for flag in ROLLOUT_STORAGE_FLAGS if defaults.get(flag) is True
               or isinstance(features, dict) and features.get(flag) is True]
    storage_ok = (not enabled and not cleanup_unverified and isinstance(features, dict)
                  and all(features.get(flag, defaults.get(flag)) is False for flag in ROLLOUT_STORAGE_FLAGS))
    if enabled:
        add("rollout_storage_features", "warning", "rollout",
            "Rollout storage feature enabled in checked evidence: " + ", ".join(enabled) + ".",
            "Check the effective Desktop settings and the bound thread's observed history format.")
    elif storage_ok:
        add("rollout_storage_features", "ok", "rollout",
            "No rollout storage feature enabled in the checked CLI defaults or root config.")
    else:
        add("rollout_storage_features", "warning", "rollout", "Rollout storage feature settings could not be fully checked.",
            "Review the selected Codex home's root config and the bound thread in status --json.")

    sample = _compressed_rollout_sample(home) if home is not None else _CompressedSample(incomplete=True)
    if sample.incomplete or threads.incomplete:
        add("compressed_rollout_artifacts", "warning", "rollout", "Compressed rollout sampling was incomplete.",
            "Check the bound thread directly with status --project PROJECT --json.")
    elif sample.compressed_only or threads.hot_compressed:
        add("compressed_rollout_artifacts", "warning", "rollout", "Hot or age-unverified compressed_only rollout found.",
            "Use status --project PROJECT --json to check the bound thread.")
    else:
        detail = "No compressed rollouts found in the bounded sample."
        if sample.cold or threads.cold_compressed:
            detail = "Only cold-compressed (>=7d) rollouts" + (" and archived_sessions/ artifacts" if sample.archived else "")
            if sample.twins:
                detail += " and plaintext twins (plain_with_compressed_twin)"
            detail += " found in the bounded sample."
        elif sample.twins:
            detail = "All sampled active compressed rollouts have readable plaintext twins (plain_with_compressed_twin)."
        elif sample.archived:
            detail = "Compressed rollouts found only in archived_sessions/ in the bounded sample."
        add("compressed_rollout_artifacts", "ok", "rollout", detail)

    paginated, incomplete = history
    if (paginated and not incomplete and storage_ok and all(defaults.get(flag) is False for flag in ROLLOUT_STORAGE_FLAGS)
            and home is not None and _sqlite_home_is_local(home, config) and not threads.incomplete
            and threads.sampled and threads.plaintext and not threads.missing and not threads.hot_compressed):
        detail = (f"all {threads.sampled} sampled active threads have readable plaintext rollouts."
                  if not threads.cold_compressed else
                  f"{threads.plaintext}/{threads.sampled} sampled active threads have readable plaintext rollouts "
                  f"({threads.cold_compressed} cold-compressed >=7d, 0 paginated-only).")
        add("paginated_thread_history", "ok", "rollout", "paginated_with_plaintext: " + detail)
    elif paginated:
        add("paginated_thread_history", "warning", "rollout",
            "Paginated history database artifacts were found at the checked Codex home paths." +
            (f" Sampled {threads.sampled} active threads ({threads.plaintext} plaintext, "
             f"{threads.cold_compressed} cold-compressed, {threads.hot_compressed} hot-compressed, "
             f"{threads.missing} missing)." if threads.sampled else ""),
            "Check storage features, SQLite home and active plaintext rollouts with status --project PROJECT --json.")
    elif incomplete or not _sqlite_home_is_local(home, config):
        add("paginated_thread_history", "warning", "rollout", "Paginated history database artifact checks were incomplete.",
            "Check the effective SQLite home and the bound thread in Desktop.")
    else:
        add("paginated_thread_history", "ok", "rollout",
            "No paginated history database artifacts found at the checked Codex home paths.")
    return defaults


def _doctor_hook_checks(home: Optional[Path], add: Callable[..., None]) -> list[dict[str, Any]]:
    if home is None:
        return []
    try:
        raw = _read_bounded_regular_file(home, home / "hooks.json", 256 * 1024, "hooks.json")
        config = _strict_json(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    hooks = config.get("hooks") if isinstance(config, dict) else None
    if not isinstance(hooks, dict):
        return []
    templates = Path(__file__).resolve().parent / "templates" / "hooks"
    paths: dict[Path, None] = {}
    for event in ("PreToolUse", "PostToolUse"):
        groups = hooks.get(event)
        for group in groups if isinstance(groups, list) else ():
            handlers = group.get("hooks") if isinstance(group, dict) else None
            for handler in handlers if isinstance(handlers, list) else ():
                command = handler.get("command") if isinstance(handler, dict) else None
                if not isinstance(command, str):
                    continue
                try:
                    words = shlex.split(command)
                except ValueError:
                    continue
                for word in words:
                    target = Path(word)
                    if target.is_absolute() and target.name in {"guard.py", "question_reply.py"}:
                        paths[_platform_path(target)] = None

    outdated = []
    hints = []
    for target in paths:
        template = templates / target.name
        template_sha = installed_sha = None
        try:
            bundled = _read_bounded_regular_file(templates, template, 512 * 1024, "bundled hook")
            template_sha = hashlib.sha256(bundled).hexdigest()
        except (OSError, ValueError):
            status = "template_unreadable"
        try:
            installed = _read_bounded_regular_file(Path(target.anchor), target, 512 * 1024, "installed hook")
            installed_sha = hashlib.sha256(installed).hexdigest()
        except FileNotFoundError:
            status = "missing"
        except (OSError, ValueError):
            status = "unreadable"
        else:
            if template_sha is not None:
                if installed_sha == template_sha:
                    continue
                status = "outdated"
        outdated.append({"name": target.name, "installed_path": str(target), "template_path": str(template),
                         "status": status, "installed_sha256": installed_sha, "template_sha256": template_sha})
        hints.append(shlex.join(["cp", str(template), str(target)]) + " && "
                     + shlex.join(["chmod", "600", str(target)]))
    if outdated:
        detail = ", ".join(f"{row['installed_path']} ({row['status']})" for row in outdated)
        add("hooks_outdated", "warning", "hooks", f"Configured hook copies need attention: {detail}.", "\n".join(hints))
    return outdated


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = []

    def add(check_id: str, status: str, component: str, detail: str, hint: str = "") -> None:
        checks.append({"id": check_id, "status": status, "component": component, "detail": detail, "hint": hint})

    mac = sys.platform == "darwin"
    add("platform", "ok" if mac else "error", "runtime", "macOS is available." if mac else "Live watching requires macOS.")
    try:
        with contextlib.closing(select.kqueue()):
            pass
        kqueue = True
    except (AttributeError, OSError):
        kqueue = False
    add("kqueue", "ok" if kqueue else "error", "runtime", "kqueue opened and closed." if kqueue else "kqueue is unavailable.")
    python_ok = sys.version_info >= (3, 10)
    add("python", "ok" if python_ok else "error", "runtime", "Python 3.10 or newer is required.")
    selected, selected_source, selected_version = _doctor_cli_checks(add)
    try:
        home = _resolve_effective_codex_home(args.codex_home)
    except (OSError, ValueError, RuntimeError):
        home = None
    config = _root_codex_config(home) if home is not None else None
    history = _paginated_artifact_sample(home) if home is not None else (False, True)
    queue_ok, threads = _doctor_sqlite_checks(home, add)
    cli_defaults = _doctor_rollout_checks(home, config, selected, add, history, threads)
    try:
        _local_desktop_home(args.codex_home)
        local_home = True
    except (OSError, ValueError, RuntimeError):
        local_home = False
    add("direct_codex_home", "ok" if local_home else "warning", "codex",
        "The selected CODEX_HOME is local to Desktop." if local_home else "Direct mode requires the default local CODEX_HOME.")
    lsof = shutil.which("lsof") is not None
    add("lsof", "ok" if lsof else "warning", "runtime", "lsof is available." if lsof else "Writer locks cannot be probed without lsof.")
    migration_clear = _doctor_runtime_checks(args, add)
    hooks_outdated = _doctor_hook_checks(home, add)
    try:
        root = _resolve_runtime_root(args.bridges_dir, args.codex_home, migration=True)
    except (OSError, ValueError, RuntimeError):
        pass
    else:
        stale = _sidebar_lease_checks(root)
        if stale:
            hint = shlex.join(["codex-desktop-bridge", "--bridges-dir", str(root), "reconcile", "--all", "--apply"])
            add("sidebar_badges", "warning", "storage", f"Found {len(stale)} stale sidebar badge lease file(s).", hint)
    status = {check["id"]: check["status"] for check in checks}
    runtime = status["runtime_root"] != "error" and migration_clear
    listing = status["state_db"] == "ok" and status["state_threads"] == "ok"
    binding = listing and runtime and status["codex_cli"] != "error"
    watching = mac and kqueue and python_ok and runtime
    readiness = {"list": listing, "bind": binding, "dispatch": binding and watching and queue_ok and status["queue_capability"] == "ok",
                 "watch": watching,
                 "projects": all(status[key] == "ok" for key in ("state_db", "state_projects", "state_project_roots")),
                 "new_task": watching and binding and status["desktop_bundle"] == "ok" and status["state_threads_cwd"] == "ok",
                 "direct_new_task": mac and python_ok and lsof and binding and local_home
                 and status.get("process_cleanup", "ok") == "ok" and all(
                     status[key] == "ok" for key in ("desktop_bundle", "app_server_capability", "state_threads_attached_parent")
                 )}
    readiness["direct_self_archive"] = mac and python_ok and lsof and binding and local_home and all(
        status[key] == "ok" for key in ("queue_db", "queue_capability", "state_threads_attached_parent",
                                       "state_threads_archive_timestamp", "state_thread_spawn_edges")
    )
    exit_code = int(not readiness["dispatch"])
    if readiness["direct_new_task"] and "multi_agent_v2" in cli_defaults:
        features = config.get("features") if isinstance(config, dict) else None
        setting = features.get("multi_agent_v2") if isinstance(features, dict) else None
        if setting is True or (config is not None and cli_defaults["multi_agent_v2"] and setting is not False):
            add("direct_multi_agent_v2", "ok", "codex", "Native Multi-Agent v2 is enabled for direct Desktop chats.")
        else:
            add("direct_multi_agent_v2", "warning", "codex",
                "Zero-turn chats (new-task --direct) may fall back to deprecated multi_agent_v1.",
                "Set multi_agent_v2 = true under [features] in ~/.codex/config.toml.")
    if args.json:
        model = (config or {}).get("model")
        print(json.dumps({"checks": checks, "ready_for": readiness, "exit_code": exit_code,
                          "plugin_version": BRIDGE_VERSION, "hooks_outdated": hooks_outdated,
                          "default_model": model if isinstance(model, str) else None,
                          "selected_cli_source": selected_source, "selected_cli_version": selected_version},
                         ensure_ascii=False, indent=2))
    else:
        for check in checks:
            hint = f" {check['hint']}" if check["hint"] else ""
            print(f"[{check['status']}] {check['id']} — {check['detail']}{hint}")
        print("Ready for " + (", ".join(name for name, ready in readiness.items() if ready) or "none"))
    return exit_code


def cmd_list(args: argparse.Namespace) -> int:
    codex_home = _resolve_effective_codex_home(args.codex_home)
    threads = query_threads(
        codex_home,
        cwd_filter=args.cwd,
        include_archived=args.include_archived,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps(threads, ensure_ascii=False, indent=2))
        return 0
    if not threads:
        print("No matching Codex threads found.")
        return 0
    print(f"Found {len(threads)} Codex threads (codex_bin={find_codex_binary()}):")
    for t in threads:
        live = (
            "LIVE_DESKTOP"
            if t["desktop_lock_state"] == "active"
            else ("LOCK_PROBE_FAILED" if t["desktop_lock_state"] == "probe_failed" else "idle/unloaded")
        )
        name_part = f" name={t['name']!r}" if t.get("name") else ""
        print(f"- {t['id']} [{live}] updated={t['updated_str']} orig={t['originator']}{name_part}")
        print(f"  cwd={t['cwd']} | title={t['title']!r}")
        print(f"  rollout={t['rollout_path']} (exists={t['rollout_exists']})")
    return 0


@contextlib.contextmanager
def _binding_command_lock(root: Path, project: str, *, create: bool = False, shared: bool = False) -> Iterator[None]:
    with contextlib.ExitStack() as locks:
        try:
            locks.enter_context(state_lock(root, project, create=create, nonblocking=True, shared=shared))
        except BlockingIOError as exc:
            raise DesktopTaskError("binding_busy", "binding_busy: retry after the bridge binding lock is released.") from exc
        yield


def cmd_bind(args: argparse.Namespace) -> int:
    codex_home = _resolve_effective_codex_home(args.codex_home)
    bridges_dir = args.bridges_dir
    pdir = project_dir(bridges_dir, args.project)
    repo_path = normalize_path_str(args.repo)
    _assert_external_root(bridges_dir, repo=repo_path, codex_home=str(codex_home))
    if args.default_profile is not None:
        _load_profile(bridges_dir, args.default_profile)
    cwd_hint = args.cwd or repo_path

    with contextlib.ExitStack() as locks:
        existing_lock = _check_path_type(pdir / ".state.lock", directory=False)
        if existing_lock:
            # A self-archive may already have moved the rollout while holding this lock.
            locks.enter_context(_binding_command_lock(bridges_dir, args.project))
        info = resolve_thread_info(codex_home, thread_ref=args.thread, cwd_filter=cwd_hint)
        if not info.get("rollout_path") or not os.path.exists(info["rollout_path"]):
            raise FileNotFoundError(f"Rollout file not found for thread {info['id']}")

        resolved_repo = repo_path or normalize_path_str(info.get("cwd"))
        _assert_external_root(pdir, repo=resolved_repo, codex_home=str(codex_home))
        with _namespace_lock(bridges_dir):
            if not existing_lock:
                locks.enter_context(_binding_command_lock(bridges_dir, args.project, create=True))
            _assert_no_relay_activity(bridges_dir, args.project)
            sfile = pdir / "state.json"
            existing: dict[str, Any] = {}
            if _check_path_type(sfile, directory=False):
                existing = _read_state_unlocked(bridges_dir, args.project)
                reconcile_project_state_unlocked(bridges_dir, args.project, existing)
            saved, state = _save_binding(bridges_dir, args.project, codex_home, resolved_repo, info, existing,
                                         args.max_auto_loops, default_profile=args.default_profile)
    print(json.dumps({"bound": True, "state_file": str(saved), "state": state}, ensure_ascii=False, indent=2))
    return 0


def _save_binding(
    root: Path, project: str, codex_home: Path, repo_path: Optional[str],
    info: dict[str, Any], existing: dict[str, Any], max_auto_loops: Optional[int] = None,
    *, deadline: Optional[float] = None, default_profile: Optional[str] = None,
    direct_binary: Optional[Path] = None,
) -> tuple[Path, dict[str, Any]]:
    _assert_unique_thread_binding(root, project, str(codex_home), info["id"])
    state = {
        "project": project,
        "bound": True,
        "thread_id": info["id"],
        "thread_name": info.get("name"),
        "thread_title": info.get("title"),
        "rollout_path": info["rollout_path"],
        "repo_path": repo_path,
        "codex_home": str(codex_home),
        "codex_bin": str(direct_binary) if direct_binary is not None else find_codex_binary(),
        "bound_at": now_iso(),
        "round_seq": existing.get("round_seq", 0),
        "dispatch_seq": existing.get("dispatch_seq", 0),
        "max_auto_loops": max_auto_loops if max_auto_loops is not None else int(existing.get("max_auto_loops", 3)),
        "batch_loops": existing.get("batch_loops", {}),
        "batch_rework_tokens": existing.get("batch_rework_tokens", {}),
        "in_flight_rounds": existing.get("in_flight_rounds", {}),
        "last_round": existing.get("last_round"),
    }
    if default_profile is not None:
        state["default_profile"] = default_profile
    elif "default_profile" in existing:
        state["default_profile"] = existing["default_profile"]
    if direct_binary is not None:
        return _write_direct_state(root, project, state, deadline), state
    if deadline is None:
        return _write_state_unlocked(root, project, state), state
    return _write_state_unlocked(root, project, state, lambda: _ensure_desktop_deadline(deadline)), state


@dataclass(frozen=True)
class DesktopTarget:
    root: str
    project_id: Optional[str] = None
    project_name: Optional[str] = None
    shared_root: bool = False
    warnings: tuple[str, ...] = ()

    def json_target(self) -> dict[str, Any]:
        return {"root": self.root, "codex_project_id": self.project_id,
                "codex_project_name": self.project_name, "shared_root": self.shared_root}


def _requested_directory(raw: str) -> str:
    root = _canonical_desktop_path(str(Path(raw).expanduser().absolute())) if raw and raw.strip() else None
    if not _is_directory(root):
        raise DesktopTaskError("root_unavailable", "Select an existing directory for the Desktop chat.")
    return root


def _catalog_root_owners(projects: list[dict[str, Any]], root: str) -> set[str]:
    def matches(path: Optional[str]) -> bool:
        if path is None:
            return False
        if path == root:
            return True
        try:
            return Path(path).samefile(root)
        except OSError:
            return False

    return {project["id"] for project in projects if any(matches(item["canonical_path"]) for item in project["roots"])}


def _resolve_desktop_target(args: argparse.Namespace, codex_home: Path) -> DesktopTarget:
    if args.cwd is not None:
        if args.root is not None:
            raise DesktopTaskError("invalid_options", "--root may only be used with a named or identified Codex Project.")
        root = _requested_directory(args.cwd)
        warning = ()
        try:
            with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as conn:
                registered = bool(_catalog_root_owners(_desktop_projects(conn), root))
        except (DesktopTaskError, SQLiteSnapshotError, sqlite3.Error):
            warning = ("Codex Desktop project registration could not be checked for this explicit working directory.",)
        else:
            if not registered:
                warning = ("This working directory is not registered; Codex Desktop may prompt to create a project.",)
        return DesktopTarget(root, warnings=warning)

    with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as conn:
        projects = _desktop_projects(conn)
    if args.codex_project_id is not None:
        matches = [project for project in projects if project["id"] == args.codex_project_id]
    else:
        matches = [project for project in projects if project["name"] == args.codex_project]
    if not matches:
        raise DesktopTaskError("project_not_found", "No Codex Desktop project matches the supplied name or ID.")
    if len(matches) != 1:
        candidates = [{key: project[key] for key in ("id", "name", "roots")} for project in matches]
        raise DesktopTaskError("ambiguous_project", "The name matches multiple projects; use --codex-project-id.",
                               candidates=candidates)
    project = matches[0]
    roots = project["roots"]
    if not roots:
        raise DesktopTaskError("root_unavailable", "This Codex Desktop project has no registered roots.")
    if args.root is None:
        if len(roots) != 1:
            raise DesktopTaskError("root_required", "This project has multiple registered roots; select one with --root.", roots=roots)
        root = roots[0]["canonical_path"]
        if not roots[0]["exists"]:
            raise DesktopTaskError("root_unavailable", "The project's registered directory is unavailable.")
    else:
        root = _requested_directory(args.root)
        if not any(entry["canonical_path"] == root for entry in roots):
            raise DesktopTaskError("root_mismatch", "--root does not match a directory registered to this Codex Desktop project.")
    shared = len(_catalog_root_owners(projects, root)) > 1
    warning = ("This root is shared by multiple projects; a thread without project_id will require manual binding.",) if shared else ()
    return DesktopTarget(root, project["id"], project["name"], shared, warning)


def _epoch_ms() -> int:
    return time.time_ns() // 1_000_000


def _watch_dates() -> tuple[dt.date, ...]:
    now = dt.datetime.now().astimezone()
    return tuple(dict.fromkeys((now.date(), now.astimezone(dt.timezone.utc).date())))


def _until_date_boundary() -> float:
    now = time.time()
    tomorrow = dt.date.fromtimestamp(now) + dt.timedelta(days=1)
    local_midnight = dt.datetime.combine(tomorrow, dt.time()).timestamp()
    utc_midnight = (int(now // 86400) + 1) * 86400
    return max(0.001, min(local_midnight, utc_midnight) - now)


def _ensure_desktop_deadline(deadline: Optional[float]) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise DesktopTaskError("timeout", "No unique Desktop chat was proven within the wait deadline.")


def _first_line(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    head, separator, _ = value.partition("\n")
    return head.removesuffix("\r") if separator else head


_ENV_VALUES = {"cwd", "status", "error", "shell", "network", "filesystem"}
_ENV_CHILDREN = {
    "environment_context": _ENV_VALUES | {"environments", "shell_version", "current_date", "current_date_utc", "timezone"},
    "environments": {"environment"},
    "environment": _ENV_VALUES,
    "network": {"allowed", "denied"},
    "filesystem": {"workspace_roots", "permission_profile"},
    "workspace_roots": {"root"},
    "permission_profile": {"file_system"},
    "file_system": {"entry"},
    "entry": {"path", "glob", "special"},
}
_ENV_ATTRIBUTES = {
    "environment": {"id", "primary", "status"}, "network": {"enabled", "access"},
    "permission_profile": {"type"}, "file_system": {"type", "glob_scan_max_depth"},
    "entry": {"access", "escalatable"}, "shell_version": {"status"},
    "current_date": {"status"}, "current_date_utc": {"status"},
}


def _environment_preamble(text: str, cwd: str) -> bool:
    """Match the native wrapper and its known XML fields for this working directory."""
    text = text.strip()
    if not text.startswith("<environment_context>") or "<!" in text or "<?" in text or "[CODEX-BRIDGE-NEW:" in text:
        return False
    try:
        wrapper = ET.fromstring(text)
    except (ET.ParseError, UnicodeError):
        return False
    for node in wrapper.iter():
        if (node.tail or "").strip() or not node.attrib.keys() <= _ENV_ATTRIBUTES.get(node.tag, set()):
            return False
        expected = _ENV_CHILDREN.get(node.tag)
        value = node.text or ""
        if expected is None:
            if len(node):
                return False
            if node.tag == "status" and value not in ("starting", "failed"):
                return False
            if node.tag in ("shell", "shell_version", "timezone") and value and not re.fullmatch(r"[A-Za-z0-9_+/.:\-]+", value):
                return False
            if node.tag in ("current_date", "current_date_utc") and value and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                return False
        elif value.strip() or any(child.tag not in expected for child in node):
            return False
        if node.tag in ("environment", "environment_context") and node.find("error") is not None and node.findtext("status") != "failed":
            return False
    direct = wrapper.findall("cwd")
    nested = wrapper.findall("environments")
    if direct:
        return len(direct) == 1 and not nested and _canonical_desktop_path(direct[0].text) == cwd
    if len(nested) != 1:
        return False
    environments = nested[0].findall("environment")
    if any(not env.get("id") or env.get("primary") not in (None, "true", "false") for env in environments):
        return False
    primary = [env for env in environments if env.get("primary") == "true"]
    selected = primary or [env for env in environments if env.get("status") != "unavailable"]
    if len(selected) != 1:
        return False
    locations = selected[0].findall("cwd")
    return len(locations) == 1 and _canonical_desktop_path(locations[0].text) == cwd


def _rollout_in_sessions(codex_home: Path, value: Any, *, archived: bool = False) -> Optional[Path]:
    if not isinstance(value, str) or not os.path.isabs(value) or "\x00" in value:
        return None
    path = _platform_path(_plaintext_rollout_path(Path(value)))
    sessions = codex_home / ("archived_sessions" if archived else "sessions")
    if ".." in path.parts or sessions not in path.parents or path.suffix != ".jsonl":
        return None
    for part in (path, *path.parents):
        if part == codex_home:
            return path
        if part.is_symlink():
            return None
    return None


def _relay_delegation(payload: dict[str, Any], claim: dict[str, Any]) -> bool:
    item_id = payload.get("id")
    output = payload.get("output")
    if (payload.get("type") != "function_call_output" or payload.get("name") != "create_thread"
            or payload.get("namespace") != "codex_app" or not isinstance(item_id, str)
            or not item_id.startswith("fco_") or not _is_uuid(item_id[4:])
            or not isinstance(output, str) or "<!" in output or "<?" in output):
        return False
    try:
        node = ET.fromstring(output)
    except (ET.ParseError, UnicodeError):
        return False
    return (node.tag == "codex_delegation" and not node.attrib and not (node.text or "").strip()
            and [child.tag for child in node] == ["source_thread_id", "input"]
            and all(not child.attrib and len(child) == 0 and not (child.tail or "").strip() for child in node)
            and node[0].text == claim["launcher_thread_id"] and node[1].text == _relay_child_prompt(claim))


def _relay_event_matches(
    payload: dict[str, Any], item: dict[str, Any], thread_id: str, turn_id: str, requested_at: int,
) -> bool:
    started, completed = payload.get("started_at_ms"), payload.get("completed_at_ms")
    return (payload.get("type") == "item_completed" and payload.get("thread_id") == thread_id
            and payload.get("turn_id") == turn_id and type(started) is int and type(completed) is int
            and requested_at <= started <= completed and payload.get("item") == {
                "type": "FunctionCallOutput", "id": item["id"], "name": "create_thread",
                "namespace": "codex_app", "output": item["output"],
            })


def _relay_time(value: Any, requested_at: int) -> bool:
    return type(value) in (float, int) and requested_at <= value * 1000 <= 10**15


_DESKTOP_ENVIRONMENT_KIND = "environments.environment_context"


def _desktop_user_text_items(content: Any) -> bool:
    return isinstance(content, list) and bool(content) and all(
        isinstance(item, dict) and item.get("type") == "input_text" and isinstance(item.get("text"), str)
        for item in content
    )


def _desktop_user_provenance(metadata: Any, count: int) -> Optional[list[Any]]:
    if not isinstance(metadata, dict) or "content_item_metadata" not in metadata:
        return None
    entries = metadata["content_item_metadata"]
    if not isinstance(entries, list) or len(entries) != count or any(
        not isinstance(entry, dict) or not isinstance(entry.get("provenance"), dict)
        for entry in entries
    ):
        raise ValueError("Invalid Desktop user item provenance.")
    return [entry["provenance"].get("type") for entry in entries]


def _desktop_startup_user_items(
    content: list[dict[str, Any]], kinds: Any, provenance: Optional[list[Any]], cwd: str, marker: str,
) -> bool:
    if not isinstance(kinds, list) or len(kinds) != len(content):
        return False
    for index, (item, kind) in enumerate(zip(content, kinds)):
        owner = provenance[index] if provenance is not None else None
        if item.get("kind") not in (None, kind):
            return False
        if kind == _DESKTOP_ENVIRONMENT_KIND:
            if (provenance is not None and owner != "harness") or not _environment_preamble(item["text"], cwd):
                return False
        elif kind == "agents_md.instructions":
            if owner != "agents_md" or "[CODEX-BRIDGE-NEW:" in item["text"] or marker in item["text"]:
                return False
        else:
            return False
    return True


def _desktop_real_user_items(content: list[dict[str, Any]], kinds: Any, provenance: Optional[list[Any]]) -> bool:
    return ((kinds in (None, []) or kinds == ["user.text"] * len(content))
            and all(item.get("kind") is None for item in content)
            and (provenance is None or provenance == ["user"] * len(content)))


def _rollout_first_nonce(
    stream: BinaryIO, thread_id: str, marker: str, cwd: str, *, relay: Optional[dict[str, Any]] = None,
) -> str:
    """Read complete initial JSONL records and never search past the first real input."""
    limit = 4 * 1024 * 1024
    remaining = 16 * 1024 * 1024
    seen_meta = False
    first_turn = None
    unidentified_start = False
    identified_start = False
    delegation = None
    while remaining > 0:
        line = stream.readline(min(limit, remaining) + 1)
        if len(line) > min(limit, remaining):
            return "rejected"
        if not line.endswith(b"\n"):
            return "pending"
        remaining -= len(line)
        try:
            record = _strict_json(line.decode("utf-8")) if relay is not None else json.loads(line)
        except (UnicodeError, ValueError, RecursionError):
            return "rejected"
        if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
            return "rejected"
        kind, payload = record.get("type"), record["payload"]
        if not seen_meta:
            if kind != "session_meta" or payload.get("id") != thread_id:
                return "rejected"
            if relay is not None and (
                payload.get("source") != "vscode" or payload.get("originator") != "Codex Desktop"
                or payload.get("thread_source") != "agent_created_thread"
                or _canonical_desktop_path(payload.get("cwd")) != cwd
            ):
                return "rejected"
            seen_meta = True
            continue
        if delegation is not None:
            return ("proven" if kind == "event_msg" and _relay_event_matches(
                payload, delegation, thread_id, first_turn, relay["requested_at_ms"],
            ) else "rejected")
        member = payload.get("type")
        observed_turn = None
        content_kinds = None
        if kind in ("turn_context", "event_msg"):
            observed_turn = payload.get("turn_id")
        elif kind == "response_item":
            metadata = payload.get("internal_chat_message_metadata_passthrough")
            if metadata is not None and not isinstance(metadata, dict):
                return "rejected"
            if isinstance(metadata, dict):
                observed_turn = metadata.get("turn_id")
                content_kinds = metadata.get("content_item_kinds")
        if observed_turn is not None:
            if not isinstance(observed_turn, str) or not observed_turn or (first_turn is not None and first_turn != observed_turn):
                return "rejected"
            first_turn = observed_turn
        if kind == "event_msg":
            # A fresh rollout may contain startup metadata before its first durable user input.
            if member not in ("task_started", "turn_started", "thread_settings_applied", "token_count", "user_message"):
                return "rejected"
            if member in ("task_started", "turn_started"):
                if unidentified_start or (observed_turn is None and first_turn is not None):
                    return "rejected"
                unidentified_start = observed_turn is None
                identified_start = identified_start or observed_turn is not None
            if member == "user_message":
                return "proven" if relay is None and _first_line(payload.get("message")) == marker else "rejected"
            continue
        if kind == "response_item":
            if relay is not None and member == "function_call_output":
                if (not identified_start or observed_turn is None or not _relay_delegation(payload, relay)
                        or not _relay_time(metadata.get("create_time"), relay["requested_at_ms"])):
                    return "rejected"
                delegation = payload
                continue
            if member == "additional_tools":
                if payload.get("role") != "developer" or not isinstance(payload.get("tools"), list):
                    return "rejected"
                continue
            if member != "message" or payload.get("role") not in ("developer", "system", "user"):
                return "rejected"
            if payload["role"] == "user":
                content = payload.get("content")
                if not _desktop_user_text_items(content):
                    return "rejected"
                try:
                    provenance_types = _desktop_user_provenance(metadata, len(content))
                except ValueError:
                    return "rejected"
                startup_kinds = content_kinds
                if content_kinds in (None, []):
                    # Legacy messages can only imply a singleton XML environment.
                    startup_kinds = [_DESKTOP_ENVIRONMENT_KIND] if len(content) == 1 else []
                if _desktop_startup_user_items(content, startup_kinds, provenance_types, cwd, marker):
                    continue

                if relay is not None or not _desktop_real_user_items(content, content_kinds, provenance_types):
                    return "rejected"
                return "proven" if _first_line(content[0]["text"]) == marker else "rejected"
        elif kind not in ("turn_context", "world_state"):
            return "rejected"
    return "rejected"


@contextlib.contextmanager
def _desktop_parent_fd(
    codex_home: Path, path: Path, *, directory_chain: Optional[list[int]] = None,
) -> Iterator[int]:
    relative = path.relative_to(codex_home)
    if not relative.parts or ".." in relative.parts:
        raise ValueError("Desktop descriptor path must be beneath CODEX_HOME.")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as closer:
        fd = os.open(codex_home, flags)
        closer.callback(os.close, fd)
        if directory_chain is not None:
            directory_chain.append(fd)
        for component in relative.parts[:-1]:
            fd = os.open(component, flags, dir_fd=fd)
            closer.callback(os.close, fd)
            if directory_chain is not None:
                directory_chain.append(fd)
        yield fd


def _prove_rollout_nonce(
    codex_home: Path, path: Path, thread_id: str, marker: str, cwd: str, *, relay: Optional[dict[str, Any]] = None,
) -> str:
    try:
        with _open_plaintext_rollout(path, codex_home, thread_id) as (fd, _, _):
            with os.fdopen(os.dup(fd), "rb") as stream:
                before = os.fstat(fd)
                observed = _rollout_first_nonce(stream, thread_id, marker, cwd, relay=relay)
                if _file_identity(before) != _file_identity(os.fstat(fd)):
                    return "pending"
                if _file_identity(before) != _file_identity(_rollout_lstat(path)):
                    return "pending"
                return observed
    except FileNotFoundError:
        return "pending"
    except (OSError, ValueError, _RolloutFormatError):
        return "rejected"


def _prove_relay_child(codex_home: Path, path: Path, thread_id: str, claim: dict[str, Any]) -> str:
    return _prove_rollout_nonce(codex_home, path, thread_id, _first_line(_relay_child_prompt(claim)),
                               claim["target"]["root"], relay=claim)


@dataclass
class DesktopCandidates:
    proven: list[dict[str, Any]] = field(default_factory=list)
    rollouts: set[Path] = field(default_factory=set)
    pending: bool = False
    shared: bool = False


def _desktop_candidate_columns(connection: sqlite3.Connection, target: DesktopTarget, attach: bool) -> set[str]:
    columns = _table_columns(connection, "threads")
    required = {"id", "cwd", "source", "originator", "archived", "rollout_path", "first_user_message"}
    if attach:
        required.add("created_at_ms")
    if target.project_id is not None:
        required.add("project_id")
    if not required <= columns:
        hint = " Try explicit --cwd if threads.project_id is missing." if target.project_id is not None else ""
        raise DesktopTaskError("schema_unavailable", "The state schema cannot establish Desktop chat ownership." + hint)
    return columns


def _recheck_desktop_target(connection: sqlite3.Connection, target: DesktopTarget) -> set[str]:
    if not _is_directory(target.root):
        raise DesktopTaskError("root_unavailable", "The selected Desktop directory is no longer available.")
    if target.project_id is None:
        return set()
    owners = _catalog_root_owners(_desktop_projects(connection), target.root)
    if target.project_id not in owners:
        raise DesktopTaskError("root_mismatch", "The selected root is no longer registered to the requested Codex Desktop project.")
    return owners


def _desktop_baseline(codex_home: Path, target: DesktopTarget) -> set[str]:
    with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as connection:
        _desktop_candidate_columns(connection, target, attach=False)
        _recheck_desktop_target(connection, target)
        return {row[0] for row in connection.execute("SELECT id FROM threads")
                if isinstance(row[0], str) and UUID_RE.fullmatch(row[0])}


def _scan_desktop_candidates(
    codex_home: Path, target: DesktopTarget, marker: str, baseline: set[str],
    attach_thread: Optional[str], created_after: int,
) -> DesktopCandidates:
    scan = DesktopCandidates()
    rows = []
    with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as connection:
        columns = _desktop_candidate_columns(connection, target, attach=attach_thread is not None)
        owners = _recheck_desktop_target(connection, target)
        names = ("id", "name", "title", "rollout_path", "cwd", "first_user_message", "project_id", "created_at_ms")
        projection = ", ".join(name if name in columns else f"NULL AS {name}" for name in names)
        where = ("archived = 0 AND typeof(archived) = 'integer' "
                 "AND source COLLATE BINARY = 'vscode' AND originator COLLATE BINARY = 'Codex Desktop'")
        params: tuple = ()
        if "attached_thread_parent_id" in columns:
            where += " AND attached_thread_parent_id IS NULL"
        if attach_thread is not None:
            where += " AND id COLLATE BINARY = ?"
            params = (attach_thread,)
        for row in connection.execute(f"SELECT {projection} FROM threads WHERE {where} ORDER BY id", params):
            thread = dict(zip(names, row))
            thread_id = thread["id"]
            if not isinstance(thread_id, str) or not UUID_RE.fullmatch(thread_id) or thread_id in baseline:
                continue
            if attach_thread is not None and (thread_id != attach_thread or type(thread["created_at_ms"]) is not int
                                              or thread["created_at_ms"] < created_after):
                continue
            if _canonical_desktop_path(thread["cwd"]) != target.root or _first_line(thread["first_user_message"]) != marker:
                continue
            membership = thread["project_id"]
            if target.project_id is not None and membership is not None and membership != target.project_id:
                continue
            rows.append((thread, membership is None and len(owners) > 1))

    for thread, shared in rows:
        raw = thread["rollout_path"]
        if raw is None or raw == "":
            scan.pending = True
            continue
        rollout = _rollout_in_sessions(codex_home, raw)
        if rollout is None:
            continue
        scan.rollouts.add(rollout)
        proof = _prove_rollout_nonce(codex_home, rollout, thread["id"], marker, target.root)
        if proof == "pending":
            scan.pending = True
        elif proof == "proven":
            if shared:
                scan.shared = True
            else:
                thread["rollout_path"] = str(rollout)
                for field_name in ("name", "title"):
                    if not isinstance(thread[field_name], str):
                        thread[field_name] = None
                scan.proven.append(thread)
    return scan


def _relay_target_owner(connection: sqlite3.Connection, target: DesktopTarget) -> None:
    projects = _desktop_projects(connection)
    selected = next((entry for entry in projects if entry["id"] == target.project_id), None)
    if (selected is None or len(selected["roots"]) != 1 or not _is_directory(target.root)
            or selected["roots"][0]["canonical_path"] != target.root
            or _catalog_root_owners(projects, target.root) != {target.project_id}):
        raise DesktopTaskError("relay_root_mismatch", "Relay requires a saved Desktop project with one uniquely owned local root.")


def _relay_candidate_projection(connection: sqlite3.Connection, settings: dict[str, Any]) -> tuple[tuple[str, ...], str]:
    required = {"id", "cwd", "rollout_path", "source", "originator", "archived", "created_at_ms", "project_id",
                "attached_thread_parent_id", "thread_source", "name"}
    names = ("id", "name", "title", "rollout_path", "cwd", "project_id", "created_at_ms", "model", "reasoning_effort")
    required.update(column for option, column in (("model", "model"), ("thinking", "reasoning_effort"))
                    if option in settings)
    columns = _table_columns(connection, "threads")
    if not required <= columns:
        raise DesktopTaskError("schema_unavailable", "The state schema cannot establish native relay chat ownership.")
    return names, ", ".join(name if name in columns else f"NULL AS {name}" for name in names)


def _scan_relay_candidates(codex_home: Path, target: DesktopTarget, claim: dict[str, Any]) -> DesktopCandidates:
    scan = DesktopCandidates()
    with open_ro_sqlite_snapshot(codex_home / "state_5.sqlite") as connection:
        _relay_target_owner(connection, target)
        names, projection = _relay_candidate_projection(connection, claim["target"])
        rows = connection.execute(
            f"SELECT {projection} FROM threads WHERE archived = 0 AND typeof(archived) = 'integer' "
            "AND source COLLATE BINARY = 'vscode' AND originator COLLATE BINARY = 'Codex Desktop' "
            "AND thread_source COLLATE BINARY = 'agent_created_thread' AND attached_thread_parent_id IS NULL "
            "AND created_at_ms >= ? AND typeof(created_at_ms) = 'integer' ORDER BY id",
            (claim["requested_at_ms"],),
        ).fetchall()
    for row in rows:
        thread = dict(zip(names, row))
        if (not _is_uuid(thread["id"]) or _canonical_desktop_path(thread["cwd"]) != target.root
                or thread["project_id"] not in (None, target.project_id)):
            continue
        if thread["rollout_path"] in (None, ""):
            scan.pending = True
            continue
        rollout = _rollout_in_sessions(codex_home, thread["rollout_path"])
        if rollout is None:
            continue
        scan.rollouts.add(rollout)
        proof = _prove_relay_child(codex_home, rollout, thread["id"], claim)
        if proof == "pending":
            scan.pending = True
        elif proof == "proven":
            thread["rollout_path"] = str(rollout)
            for name in ("name", "title"):
                if not isinstance(thread[name], str):
                    thread[name] = None
            scan.proven.append(thread)
    return scan


def _verify_relay_settings(thread: dict[str, Any], claim: dict[str, Any]) -> None:
    for option, column in (("model", "model"), ("thinking", "reasoning_effort"), ("title", "name")):
        target = claim["target"]
        if option in target and thread[column] != target[option]:
            title_fields = {"requested_title": target[option], "effective_title": thread[column]} if option == "title" else {}
            raise DesktopTaskError("settings_mismatch", f"The selected Desktop chat did not verify the requested {option}.",
                                   **title_fields)


_EXEC_COMPLETE_HEADER = re.compile(r"Script completed\nWall time [0-9]{1,9}(?:\.[0-9]{1,9})? seconds\nOutput:\n")


def _relay_machine_projection(payload: dict[str, Any], claim: dict[str, Any]) -> Optional[dict[str, Any]]:
    blocks = payload.get("output")
    if not isinstance(blocks, list) or len(blocks) != 2 or any(
        not isinstance(block, dict) or block.keys() != {"type", "text"} or block["type"] != "input_text"
        or not isinstance(block["text"], str) for block in blocks
    ):
        return None
    header, output = (block["text"] for block in blocks)
    if not _EXEC_COMPLETE_HEADER.fullmatch(header):
        return None
    try:
        if len(output.encode("utf-8")) <= RELAY_REPORT_LIMIT:
            return _parse_relay_report(output, claim)
    except (ValueError, RecursionError):
        pass
    return None


def _relay_rollout_result(stream: BinaryIO, dispatch: dict[str, Any], claim: dict[str, Any]) -> Optional[dict[str, Any]]:
    expected_turn = dispatch.get("target_turn_id")
    if not isinstance(expected_turn, str) or not expected_turn:
        return None
    remaining = 64 * 1024 * 1024
    marker_seen = False
    marker_sources: set[str] = set()
    call_id, call_time, projection = None, None, None
    program = _desktop_relay_program(claim)
    while remaining > 0:
        limit = min(4 * 1024 * 1024, remaining)
        line = stream.readline(limit + 1)
        if len(line) > limit or not line.endswith(b"\n"):
            return None
        remaining -= len(line)
        try:
            record = _strict_json(line.decode("utf-8"))
        except (ValueError, RecursionError):
            return None
        if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
            return None
        kind, payload = record.get("type"), record["payload"]
        member = payload.get("type")
        message = _rollout_user_message(kind, payload)
        if message is not None:
            text, turn = message
            if extract_bridge_header_token(text, dispatch["run_token"]) == dispatch["run_token"]:
                if (kind in marker_sources or turn not in (None, expected_turn)
                        or kind == "event_msg" and payload.get("thread_id") not in (None, claim["launcher_thread_id"])):
                    return None
                marker_sources.add(kind)
                marker_seen = marker_seen or turn == expected_turn
            continue
        if kind == "event_msg" and payload.get("turn_id") == expected_turn:
            terminal = _rollout_event_type(member)
            if terminal in _ROLLOUT_TERMINAL_EVENTS:
                if marker_seen and terminal == "task_complete" and _task_completion_status(payload) == "task_complete":
                    return projection
                return None
        if kind != "response_item":
            continue
        metadata = payload.get("internal_chat_message_metadata_passthrough")
        turn = metadata.get("turn_id") if isinstance(metadata, dict) else None
        if turn != expected_turn:
            if call_id is not None and payload.get("call_id") == call_id:
                return None
            continue
        if member in ("function_call", "custom_tool_call"):
            if payload.get("name") in ("create_thread", "set_thread_archived",
                                       "mcp__codex_app__create_thread", "mcp__codex_app__set_thread_archived"):
                return None
            script = payload.get("input")
            if not isinstance(script, str) or not any(
                name in script for name in ("mcp__codex_app__create_thread", "mcp__codex_app__set_thread_archived")
            ):
                continue
            identifier, created = payload.get("call_id"), metadata.get("create_time")
            if (not marker_seen or call_id is not None or member != "custom_tool_call" or payload.get("name") != "exec"
                    or payload.get("status") != "completed" or "namespace" in payload or script != program
                    or not _runtime_item_id(payload.get("id"), "ctc_") or not _runtime_item_id(identifier, "call_")
                    or not _relay_time(created, claim["requested_at_ms"])):
                return None
            call_id, call_time = identifier, created
        elif call_id is not None and payload.get("call_id") == call_id:
            created = metadata.get("create_time")
            if (projection is not None or member != "custom_tool_call_output" or "namespace" in payload
                    or not _runtime_item_id(payload.get("id"), "ctco_")
                    or not _relay_time(created, claim["requested_at_ms"]) or created < call_time):
                return None
            projection = _relay_machine_projection(payload, claim)
            if projection is None:
                return None
    return None


def _runtime_item_id(value: Any, prefix: str) -> bool:
    return isinstance(value, str) and value.startswith(prefix) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value[len(prefix):]) is not None


def _prove_relay_launch(codex_home: Path, dispatch: dict[str, Any], claim: dict[str, Any]) -> Optional[dict[str, Any]]:
    path = _rollout_in_sessions(codex_home, dispatch.get("rollout_path"))
    fingerprint = dispatch.get("start_fingerprint")
    offset = dispatch.get("start_offset")
    if (path is None or not isinstance(fingerprint, dict) or type(offset) is not int or offset <= 0
            or fingerprint.get("offset") != offset):
        return None
    try:
        with _open_direct_rollout(codex_home, path, claim["launcher_thread_id"]) as stream:
            fd = stream.fileno()
            before = os.fstat(fd)
            if not verify_fd_fingerprint(fd, fingerprint):
                return None
            _direct_session_meta(stream, claim["launcher_thread_id"])
            if os.pread(fd, 1, offset - 1) != b"\n":
                return None
            stream.seek(offset)
            result = _relay_rollout_result(stream, dispatch, claim)
            current = _rollout_lstat(path)
            if current.st_nlink == 1 and _file_identity(before) == _file_identity(os.fstat(fd)) == _file_identity(current):
                return result
    except (OSError, KeyError, ValueError, RecursionError):
        pass
    return None


def _desktop_candidate(scan: DesktopCandidates) -> Optional[dict[str, Any]]:
    if len(scan.proven) > 1:
        raise DesktopTaskError("ambiguous_candidates", "Multiple new Desktop chats proved the same request.",
                               candidates=[thread["id"] for thread in scan.proven])
    if scan.shared:
        raise DesktopTaskError("shared_project_root", "A chat with NULL project_id could belong to more than one project.")
    return scan.proven[0] if scan.proven and not scan.pending else None


def _binding_slot(
    root: Path, project: str, codex_home: Path, target: DesktopTarget, thread_id: Optional[str],
    *, allow: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    _assert_no_relay_activity(root, project, allow=allow)
    pdir = project_dir(root, project)
    if not _check_path_type(pdir / "state.json", directory=False):
        if any(os.path.lexists(pdir / name) for name in ("rounds", "archive")):
            raise DesktopTaskError("binding_conflict", "Round history exists without a valid bridge project state.")
        return {}
    state = _read_state_unlocked(root, project)
    if state["in_flight_rounds"]:
        raise DesktopTaskError("in_flight", "This bridge project has an in-flight round.")
    if state["bound"] and (
        thread_id is None or state["thread_id"] != thread_id
        or _canonical_desktop_path(state.get("codex_home")) != str(codex_home)
        or _canonical_desktop_path(state.get("repo_path")) != target.root
    ):
        raise DesktopTaskError("binding_conflict", "This bridge project is already bound to a different chat or location.")
    try:
        _validate_round_snapshot(pdir, state, settled=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise DesktopTaskError("binding_conflict", "The existing bridge project has unresolved or inconsistent round history.") from exc
    return state


def _preflight_binding(root: Path, project: str, codex_home: Path, target: DesktopTarget, thread_id: Optional[str]) -> None:
    pdir = project_dir(root, project)
    _assert_external_root(root, repo=target.root, codex_home=str(codex_home))
    _assert_external_root(pdir, repo=target.root, codex_home=str(codex_home))
    _check_migration_staging(root)
    if _check_path_type(pdir / ".state.lock", directory=False):
        try:
            with _file_lock(pdir / ".state.lock", shared=True, nonblocking=True):
                _binding_slot(root, project, codex_home, target, thread_id)
        except BlockingIOError as exc:
            _assert_no_relay_activity(root, project)
            raise DesktopTaskError("binding_busy", "Retry after the bridge binding lock is released.") from exc
    elif os.path.lexists(pdir / "state.json"):
        raise DesktopTaskError("binding_conflict", "The existing bridge project has no safe state lock.")
    else:
        _binding_slot(root, project, codex_home, target, thread_id)


def _commit_new_desktop_binding(
    root: Path, project: str, codex_home: Path, target: DesktopTarget, thread_id: str,
    rescan: Callable[[], DesktopCandidates], *, deadline: Optional[float] = None,
) -> Optional[Path]:
    try:
        with _namespace_lock(root, nonblocking=True):
            _ensure_desktop_deadline(deadline)
            with state_lock(root, project, create=True, nonblocking=True):
                _assert_external_root(project_dir(root, project), repo=target.root, codex_home=str(codex_home))
                existing = _binding_slot(root, project, codex_home, target, thread_id)
                scan = rescan()
                _ensure_desktop_deadline(deadline)
                thread = _desktop_candidate(scan)
                if thread is None or thread["id"] != thread_id:
                    return None
                if existing.get("bound"):
                    _assert_unique_thread_binding(root, project, str(codex_home), thread_id)
                    state_path = project_dir(root, project) / "state.json"
                    with _confirm_directory_durability(state_path):
                        _sync_directory_chain(state_path.parent)
                    return state_path
                saved, _ = _save_binding(root, project, codex_home, target.root, thread, existing, deadline=deadline)
                return saved
    except BlockingIOError as exc:
        _ensure_desktop_deadline(deadline)
        _assert_no_relay_activity(root, project)
        raise DesktopTaskError("binding_busy", "Retry after the bridge binding lock is released.") from exc


def _desktop_watch_paths(codex_home: Path, rollouts: set[Path]) -> set[Path]:
    db = codex_home / "state_5.sqlite"
    sessions = codex_home / "sessions"
    paths = {codex_home, sessions, db, db.with_name(db.name + "-wal"), *rollouts}
    leaves = {*rollouts, *(sessions / day.strftime("%Y/%m/%d") for day in _watch_dates())}
    for leaf in leaves:
        paths.add(leaf)
        for parent in leaf.parents:
            if parent == codex_home:
                break
            paths.add(parent)
    if not codex_home.is_dir():
        for parent in codex_home.parents:
            paths.add(parent)
            if parent.is_dir():
                break
    return paths


def _refresh_desktop_watches(
    watcher: FileWatcher, watched: dict[Path, tuple[int, int, int]], paths: set[Path],
    invalidated: set[int], codex_home: Path,
) -> bool:
    changed = False
    for path, (fd, device, inode) in list(watched.items()):
        try:
            st = path.lstat()
            current = (st.st_dev, st.st_ino)
        except (FileNotFoundError, NotADirectoryError):
            current = None
        if path not in paths or fd in invalidated or current != (device, inode):
            watcher.unwatch_fd(fd)
            os.close(fd)
            del watched[path]
            changed = True
    for path in sorted(paths - watched.keys()):
        try:
            st = path.lstat()
            if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if codex_home in path.parents:
                with _desktop_parent_fd(codex_home, path) as parent:
                    fd = os.open(path.name, flags, dir_fd=parent)
            else:
                fd = os.open(path, flags)
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                raise
            continue
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
                os.close(fd)
                continue
            watcher.watch_fd(fd)
        except BaseException:
            os.close(fd)
            raise
        watched[path] = (fd, opened.st_dev, opened.st_ino)
        changed = True
    return changed


def _wait_for_new_desktop_thread(
    args: argparse.Namespace, root: Path, codex_home: Path, target: DesktopTarget, marker: str,
    timeout: float, launch: Callable[[], None],
) -> tuple[str, Path]:
    watcher = KqueueWatcher()
    watched: dict[Path, tuple[int, int, int]] = {}
    deadline = time.monotonic() + timeout
    retries = 0
    rollouts: set[Path] = set()
    baseline: Optional[set[str]] = None

    def rescan() -> DesktopCandidates:
        assert baseline is not None
        return _scan_desktop_candidates(codex_home, target, marker, baseline, None, 0)

    try:
        _refresh_desktop_watches(watcher, watched, _desktop_watch_paths(codex_home, rollouts), set(), codex_home)
        while True:
            try:
                baseline = _desktop_baseline(codex_home, target)
                break
            except SQLiteSnapshotError as exc:
                remaining = deadline - time.monotonic()
                _ensure_desktop_deadline(deadline)
                if exc.code != "snapshot_busy" or retries >= 3:
                    raise
                retries += 1
                events = watcher.wait(min(remaining, 0.05))
                _refresh_desktop_watches(watcher, watched, _desktop_watch_paths(codex_home, rollouts),
                                         {event.fd for event in events if event.invalidated}, codex_home)
        _preflight_binding(root, args.project, codex_home, target, None)
        _ensure_desktop_deadline(deadline)
        launch()
        retries = 0
        invalidated: set[int] = set()
        while True:
            _ensure_desktop_deadline(deadline)
            _refresh_desktop_watches(watcher, watched, _desktop_watch_paths(codex_home, rollouts), invalidated, codex_home)
            busy = False
            try:
                while True:
                    scan = rescan()
                    rollouts = scan.rollouts
                    changed = _refresh_desktop_watches(watcher, watched, _desktop_watch_paths(codex_home, rollouts), set(), codex_home)
                    _ensure_desktop_deadline(deadline)
                    if not changed:
                        break
                    # New descriptors may already contain the bytes that triggered registration.
                thread = _desktop_candidate(scan)
                if thread is not None:
                    saved = _commit_new_desktop_binding(root, args.project, codex_home, target, thread["id"],
                                                       rescan, deadline=deadline)
                    if saved is not None:
                        return thread["id"], saved
            except SQLiteSnapshotError as exc:
                if exc.code != "snapshot_busy":
                    raise
                busy = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _ensure_desktop_deadline(deadline)
            wait = min(remaining, _until_date_boundary())
            if busy and retries < 3:
                retries += 1
                wait = min(wait, 0.05)
            elif not busy:
                retries = 0
            try:
                events = watcher.wait(wait)
            except InterruptedError:
                continue
            invalidated = {event.fd for event in events if event.invalidated}
            if events:
                retries = 0
    except DesktopTaskError as exc:
        if exc.reason == "timeout" and baseline is not None:
            with contextlib.suppress(DesktopTaskError, SQLiteSnapshotError, sqlite3.Error, OSError, ValueError):
                scan = rescan()
                exc.fields["observed_candidates"] = [thread["id"] for thread in scan.proven]
        raise
    finally:
        for fd, _, _ in watched.values():
            with contextlib.suppress(OSError):
                os.close(fd)
        watcher.close()


def _new_task_options(args: argparse.Namespace) -> tuple[str, int, float]:
    if args.attach_thread is not None:
        if (not UUID_RE.fullmatch(args.attach_thread) or not args.request_id
                or not NEW_REQUEST_RE.fullmatch(args.request_id) or args.created_after is None
                or args.wait or args.open or args.timeout is not None):
            raise DesktopTaskError("invalid_options", "Attach with a UUID, a lowercase 32-hex request ID and --created-after only.")
        try:
            requested_at = int(args.created_after)
        except ValueError as exc:
            raise DesktopTaskError("invalid_options", "--created-after requires epoch milliseconds.") from exc
        if requested_at < 0:
            raise DesktopTaskError("invalid_options", "--created-after must be nonnegative epoch milliseconds.")
        return args.request_id, requested_at, 0
    if args.request_id is not None or args.created_after is not None or (args.timeout is not None and not args.wait):
        raise DesktopTaskError("invalid_options", "--timeout requires --wait; request proof options require --attach-thread.")
    try:
        timeout = float(args.timeout) if args.timeout is not None else 180.0
    except ValueError as exc:
        raise DesktopTaskError("invalid_options", "--timeout must be a finite positive duration.") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise DesktopTaskError("invalid_options", "--timeout must be a finite positive duration.")
    return secrets.token_hex(16), _epoch_ms(), timeout


def _new_task_recovery(
    root: Path, project: str, codex_home: Path, target: DesktopTarget, request_id: str, requested_at: int,
) -> dict[str, str]:
    base = [sys.executable, "-B", str(SOURCE_FILE), "--codex-home", str(codex_home), "--bridges-dir", str(root)]
    selector = (["--codex-project-id", target.project_id, "--root", target.root]
                if target.project_id is not None else ["--cwd", target.root])
    attach = [*base, "new-task", *selector, "--project", project, "--attach-thread", "THREAD_UUID",
              "--request-id", request_id, "--created-after", str(requested_at)]
    bind = [*base, "bind", "--project", project, "--thread", "THREAD_UUID", "--repo", target.root]
    return {"attach_thread": shlex.join(attach), "manual_bind": shlex.join(bind)}


def _verified_desktop_launcher(codex_home: Path) -> Path:
    if codex_home != (Path.home() / ".codex").resolve():
        raise DesktopTaskError("codex_home_mismatch", "Open the URL manually in Desktop with the selected CODEX_HOME.")
    bundles = _desktop_bundle_clis()
    if not bundles:
        raise DesktopTaskError("desktop_unavailable", "No verified Desktop app bundle was found. Open the URL manually.")
    return bundles[0][0]


def _launch_desktop(bundle: Path, url: str) -> None:
    try:
        result = subprocess.run(["/usr/bin/open", "-a", str(bundle), url], timeout=5, check=False,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DesktopTaskError("launch_failed", "Desktop could not be opened. Open the URL manually.") from exc
    if result.returncode != 0:
        raise DesktopTaskError("launch_failed", "Desktop rejected the launch. Open the URL manually.")


def _empty_binding(project: str) -> dict[str, Any]:
    return _normalize_state({"project": project, "bound": False, "round_seq": 0})


_UNBOUND_FIELDS = dict(bound=False, thread_id=None, thread_name=None, thread_title=None, rollout_path=None)


@contextlib.contextmanager
def _relay_locks(root: Path, project: str, launcher: str) -> Iterator[None]:
    if _identifier_key(project) == _identifier_key(launcher):
        raise DesktopTaskError("self_relay", "The target and launcher must be distinct bridge projects.")
    with _namespace_lock(root, nonblocking=True), contextlib.ExitStack() as locks:
        for key in sorted((project, launcher), key=_identifier_key):
            locks.enter_context(state_lock(root, key, create=key == project, nonblocking=True))
        yield


def _relay_home(args: argparse.Namespace) -> Path:
    home = _resolve_effective_codex_home(args.codex_home)
    if home != (Path.home() / ".codex").resolve():
        raise DesktopTaskError("codex_home_mismatch", "Desktop relay requires the default local Desktop CODEX_HOME.")
    return home


def _local_desktop_home(raw_home: Optional[str]) -> Path:
    home = _resolve_effective_codex_home(raw_home)
    if home != (Path.home() / ".codex").resolve():
        raise DesktopTaskError("codex_home_mismatch", "Direct mode requires the default local Desktop CODEX_HOME.")
    return home


def _relay_options(args: argparse.Namespace, action: str, attach: bool) -> tuple[float, dict[str, Any]]:
    settings = {}
    if action == "create":
        settings = {key: getattr(args, key) for key in ("model", "thinking", "title") if getattr(args, key) is not None}
        if args.cwd is not None or args.open or args.wait:
            raise DesktopTaskError("invalid_options", "Desktop relay requires a saved project and excludes --cwd, --open and --wait.")
        if attach:
            _new_task_options(args)
        elif args.attach_thread is not None or args.request_id is not None or args.created_after is not None:
            raise DesktopTaskError("invalid_options", "Relay does not accept attach proof options with --via.")
        if (args.resume_relay or attach) and settings:
            raise DesktopTaskError("invalid_options", "Relay recovery uses the originally reserved create options.")
        _relay_create_options(settings)
    try:
        timeout = float(args.timeout) if args.timeout is not None else 180.0
    except ValueError as exc:
        raise DesktopTaskError("invalid_options", "--timeout must be a finite positive duration.") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise DesktopTaskError("invalid_options", "--timeout must be a finite positive duration.")
    return timeout, settings


def _pending_relay(root: Path, project: str) -> Optional[dict[str, Any]]:
    if _check_path_type(project_dir(root, project) / "state.json", directory=False):
        return _read_state_unlocked(root, project).get("desktop_relay")
    return None


@dataclass(frozen=True)
class _DesktopThreadRollout:
    archived: int
    path: str
    catalog: _RolloutCatalog


def _relay_thread_row(
    home: Path, state: dict[str, Any], *, exact: bool = False, require_archive_timestamp: bool = False,
    verify_history: bool = False,
) -> _DesktopThreadRollout:
    thread = state.get("thread_id")
    if not _is_uuid(thread) or _canonical_desktop_path(state.get("codex_home")) != str(home):
        raise DesktopTaskError("binding_mismatch", "Relay requires an exact local Desktop UUID binding.")
    with open_ro_sqlite_snapshot(home / "state_5.sqlite") as connection:
        columns = _table_columns(connection, "threads")
        required = {"id", "archived", "source", "originator", "cwd", "rollout_path", "attached_thread_parent_id"}
        if not required <= columns:
            raise DesktopTaskError("schema_unavailable", "The state schema cannot verify the bound Desktop chat.")
        if exact and connection.execute("SELECT COUNT(*) FROM threads WHERE id COLLATE BINARY = ?", (thread,)).fetchone()[0] != 1:
            raise DesktopTaskError("binding_mismatch", "The bound UUID does not identify one local Desktop chat.")
        if require_archive_timestamp and "archived_at" not in columns:
            raise DesktopTaskError("schema_unavailable", "The state schema cannot verify a self-archive timestamp.")
        timestamp = "archived_at" if require_archive_timestamp else "NULL"
        rows = connection.execute(
            f"SELECT archived, cwd, rollout_path, {timestamp} FROM threads WHERE id COLLATE BINARY = ? "
            "AND typeof(archived) = 'integer' AND archived IN (0, 1) AND source COLLATE BINARY = 'vscode' "
            "AND originator COLLATE BINARY IN (?, ?) AND attached_thread_parent_id IS NULL",
            (thread, *sorted(DESKTOP_ORIGINATORS)),
        ).fetchall()
        history = (_thread_history_from_snapshot(connection, thread)
                   if verify_history and len(rows) == 1 and "history_mode" in columns else None)
    if len(rows) != 1 or not _absolute_text_path(rows[0][1]):
        raise DesktopTaskError("binding_mismatch", "The bound UUID does not identify one local Desktop chat.")
    archived, cwd, rollout, archived_at = rows[0]
    if require_archive_timestamp and archived == 1 and archived_at is None:
        raise DesktopTaskError("archive_unconfirmed", "Desktop has not recorded an archive timestamp.")
    if _canonical_desktop_path(cwd) != _canonical_desktop_path(state.get("repo_path")):
        raise DesktopTaskError("binding_mismatch", "The bound Desktop chat moved to another workspace.")
    catalog = _RolloutCatalog(home, thread, checked=True, history=history)
    paginated = _catalog_uses_pagination(history)
    if not _absolute_text_path(rollout):
        if paginated and rollout in (None, ""):
            _resolve_rollout_path(home, thread, state.get("rollout_path"), catalog=catalog)
        raise DesktopTaskError("binding_mismatch", "The bound UUID does not identify one local Desktop rollout.")
    if archived == 0:
        bound = state.get("rollout_path")
        if paginated and bound in (None, ""):
            _resolve_rollout_path(home, thread, rollout, catalog=catalog)
        if not _absolute_text_path(bound) or _canonical_desktop_path(str(_plaintext_rollout_path(Path(rollout)))) != (
            _canonical_desktop_path(str(_plaintext_rollout_path(Path(bound))))
        ):
            raise DesktopTaskError("binding_mismatch", "The bound Desktop rollout no longer matches the binding.")
    return _DesktopThreadRollout(archived, rollout, catalog)


def _require_empty_relay_queue(home: Path, thread: str) -> None:
    queue_path = home / "queue_1.sqlite"
    if not _check_path_type(queue_path, directory=False):
        raise DesktopTaskError("queue_unavailable", "A readable Desktop queue is required for relay.")
    readable, items = get_queued_items_for_thread(home, thread)
    if not readable or not _check_path_type(queue_path, directory=False):
        raise DesktopTaskError("queue_unavailable", "The Desktop queue could not be verified.")
    if items:
        raise DesktopTaskError("queue_busy", "The Desktop chat already has queued work.")


def _relay_archive_readback(
    root: Path, home: Path, state: dict[str, Any], victim: str, *, verify_history: bool = True,
) -> int:
    _assert_unique_thread_binding(root, state["project"], str(home), victim)
    row = _relay_thread_row(home, state, verify_history=verify_history)
    if verify_history:
        _direct_archive_rollout(home, {**state, "rollout_path": state.get("rollout_path") or row.path}, row)
    if writer_lock_state(home, victim) != "idle":
        raise DesktopTaskError("target_busy", "The archive target must have an idle writer.")
    _require_empty_relay_queue(home, victim)
    return row.archived


def _relay_target_state(root: Path, project: str) -> dict[str, Any]:
    pdir = project_dir(root, project)
    if _check_path_type(pdir / "state.json", directory=False):
        return _read_state_unlocked(root, project)
    if any(os.path.lexists(pdir / name) for name in ("rounds", "archive")):
        raise DesktopTaskError("binding_conflict", "The target has round history without a valid bridge state.")
    return _empty_binding(project)


def _verify_relay_queue_scope(root: Path, home: Path, claim: dict[str, Any], rollout_path: Path) -> _RolloutCatalog:
    with _relay_locks(root, claim["project"], claim["launcher_project"]):
        target = _relay_target_state(root, claim["project"])
        if target.get("desktop_relay") != claim:
            raise DesktopTaskError("relay_changed", "The original relay claim is no longer current.")
        launcher = _read_state_unlocked(root, claim["launcher_project"])
        row = _relay_thread_row(home, launcher, verify_history=True)
        if (row.archived or launcher.get("thread_id") != claim["launcher_thread_id"]
                or _rollout_in_sessions(home, row.path) != rollout_path):
            raise DesktopTaskError("launcher_unavailable", "The launcher rollout changed before queueing.")
        if claim["action"] == "archive":
            victim = claim["target"]["thread_id"]
            if target.get("thread_id") != victim or _relay_archive_readback(root, home, target, victim) != 0:
                raise DesktopTaskError("binding_mismatch", "The bound archive target changed before queueing.")
        return row.catalog


def _relay_dispatch_args(root: Path, claim: dict[str, Any], task: str, timeout: float) -> argparse.Namespace:
    return argparse.Namespace(
        bridges_dir=root, project=claim["launcher_project"], round_id=claim["launcher_round_id"],
        codex_home=claim["codex_home"], task_text=task, task_file=None, report_file=None,
        mode="custom", batch_id=None, profile=None, raw_message=None, allow_repo_mismatch=False,
        rework=False, allow_resume=False, no_wait=False, timeout=timeout, start_timeout=120.0,
        correlation_grace=30.0, json=True,
    )


def _relay_release_claim(root: Path, state: dict[str, Any], *, deadline: Optional[float] = None) -> Path:
    state.pop("desktop_relay", None)
    before_publish = None if deadline is None else lambda: _relay_wait_budget(deadline, 0.0)
    return _write_state_unlocked(root, state["project"], state, before_publish)


def _relay_target_state_digest(state: dict[str, Any]) -> str:
    predecessor = {key: value for key, value in state.items() if key != "desktop_relay"}
    encoded = json.dumps(predecessor, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _reserve_desktop_relay(
    root: Path, home: Path, project: str, launcher: str, target: Optional[DesktopTarget], settings: dict[str, Any],
    deadline: float, receipt: dict[str, Any],
) -> Optional[tuple[argparse.Namespace, DispatchPlan, dict[str, Any], str]]:
    pdir, launcher_dir = project_dir(root, project), project_dir(root, launcher)
    _relay_wait_budget(deadline, 0.0)
    with _relay_locks(root, project, launcher):
        _assert_no_relay_activity(root, project)
        _assert_no_relay_activity(root, launcher)
        target_state = _relay_target_state(root, project)
        launcher_state = _read_state_unlocked(root, launcher)
        _require_binding(launcher_state)
        _assert_unique_thread_binding(root, launcher, str(home), launcher_state.get("thread_id"))
        launcher_row = _relay_thread_row(home, launcher_state, verify_history=True)
        launcher_archived, rollout = launcher_row.archived, launcher_row.path
        for directory, state in ((pdir, target_state), (launcher_dir, launcher_state)):
            _validate_round_snapshot(directory, state, settled=True)

        direct_archive = False
        if target is None:
            _require_binding(target_state)
            victim = target_state["thread_id"]
            if _is_uuid(victim) and victim.lower() == launcher_state["thread_id"].lower():
                raise DesktopTaskError("self_archive", "The launcher cannot archive its own Desktop chat.")
            direct_archive = _relay_archive_readback(root, home, target_state, victim) == 1
            action, parameters = "archive", {"thread_id": victim}
        else:
            _assert_external_root(root, repo=target.root, codex_home=str(home))
            if target_state["bound"]:
                raise DesktopTaskError("binding_conflict", "The target project already has a Desktop chat binding.")
            with open_ro_sqlite_snapshot(home / "state_5.sqlite") as connection:
                _relay_target_owner(connection, target)
                _relay_candidate_projection(connection, settings)
            action, parameters = "create", {"root": target.root, "project_id": target.project_id, **settings}

        if not direct_archive:
            if launcher_archived or writer_lock_state(home, launcher_state["thread_id"]) != "active":
                raise DesktopTaskError("launcher_unavailable", "The launcher must be a live, unarchived Desktop chat.")
            if _rollout_in_sessions(home, rollout) is None:
                raise DesktopTaskError("launcher_unavailable", "The launcher lacks a safe Desktop rollout.")
            _require_empty_relay_queue(home, launcher_state["thread_id"])
        launcher_path = _rollout_in_sessions(home, rollout, archived=bool(launcher_archived))
        if launcher_path is None:
            raise DesktopTaskError("launcher_unavailable", "The launcher lacks a safe Desktop rollout.")
        _direct_session_file(home, launcher_path, launcher_state["thread_id"], catalog=launcher_row.catalog)
        round_id = _allocate_free_round_id_unlocked(launcher_dir, launcher_state)
        rdir = _active_round_path(launcher_dir, round_id, launcher_state)
        claim = {
            "action": action, "request_id": secrets.token_hex(16), "requested_at_ms": _epoch_ms(),
            "project": project, "launcher_project": launcher, "launcher_thread_id": launcher_state["thread_id"],
            "launcher_round_id": round_id, "codex_home": str(home), "target": parameters,
        }
        _validate_relay_claim(claim, project)
        profile = _profile_pin(DEFAULT_PROFILE, b"")
        metadata = {"project": launcher, "round_id": round_id, "mode": "custom", "batch_id": None,
                    "repo_path": launcher_state.get("repo_path"), "thread_id": launcher_state["thread_id"],
                    "task_path": str(rdir / "task.md"), "report_path": str(rdir / "report.md"),
                    "dispatch_pinned": True, "profile": profile, "desktop_relay": claim,
                    "desktop_relay_target_state_sha256": _relay_target_state_digest(target_state)}
        if direct_archive:
            metadata["desktop_relay_direct_archive"] = True
        else:
            task = _desktop_relay_task(claim, rdir / "report.md")
            dispatch_args = _relay_dispatch_args(root, claim, task, _relay_wait_budget(deadline, 0.0))
            plan = _plan_dispatch(dispatch_args, launcher_dir, launcher_state, rdir, metadata, profile, None)
            if plan.rollout_path != _rollout_in_sessions(home, rollout):
                raise DesktopTaskError("launcher_unavailable", "The launcher rollout changed before reservation.")
        _relay_wait_budget(deadline, 0.0)
        receipt["claim"] = claim
        _write_json_atomic(rdir / "round_meta.json", metadata)
        target_state["desktop_relay"] = claim
        _write_state_unlocked(root, project, target_state)
        if direct_archive:
            _complete_direct_archive(root, home, target_state, claim, deadline, receipt)
            return None
        dispatch, binary = _reserve_dispatch(dispatch_args, plan, launcher_state, metadata, deadline=deadline)
        return dispatch_args, plan, dispatch, binary


def _relay_round_receipts(
    root: Path, launcher_state: dict[str, Any], claim: dict[str, Any],
) -> tuple[Path, Optional[dict[str, Any]], Optional[dict[str, Any]], bool, Optional[str]]:
    launcher, rid = claim["launcher_project"], claim["launcher_round_id"]
    pdir = project_dir(root, launcher)
    active_path = _round_parent(pdir, "rounds") / rid
    archived_path = _round_parent(pdir, "archive") / rid
    for path in (active_path, archived_path):
        _reject_identifier_alias(path.parent, rid)
    paths = [path for path in (active_path, archived_path) if _check_path_type(path, directory=True)]
    if len(paths) != 1:
        raise DesktopTaskError("relay_round_missing", "The reserved launcher round does not have one exact location.")
    rdir = paths[0]
    meta, dispatch, result = _read_round_sidecars(rdir, launcher)
    if (launcher_state.get("thread_id") != claim["launcher_thread_id"]
            or _canonical_desktop_path(launcher_state.get("codex_home")) != claim["codex_home"]
            or not meta or meta.get("desktop_relay") != claim or meta.get("dispatch_pinned") is not True
            or meta.get("profile") != _profile_pin(DEFAULT_PROFILE, b"") or meta.get("batch_id") is not None):
        raise DesktopTaskError("relay_owner_mismatch", "The reserved launcher identity or metadata has changed.")
    _assert_round_scope(rdir, launcher_state, meta, dispatch, result, {"codex_home": claim["codex_home"]})
    for record in (meta, dispatch, result):
        if record is None:
            continue
        if (record.get("project") != launcher or record.get("round_id") != rid or record.get("mode") != "custom"
                or record.get("thread_id") != claim["launcher_thread_id"]
                or record.get("report_path") not in (str(active_path / "report.md"), str(rdir / "report.md"))
                or record.get("task_path") not in (str(active_path / "task.md"), str(rdir / "task.md"))):
            raise DesktopTaskError("relay_owner_mismatch", "Relay receipts do not match the exact reserved round.")
    indexed = launcher_state["in_flight_rounds"].get(rid)
    direct_archive = "desktop_relay_direct_archive" in meta
    if direct_archive and (meta["desktop_relay_direct_archive"] is not True or claim["action"] != "archive"
                           or any(record is not None for record in (dispatch, result, indexed))):
        raise DesktopTaskError("relay_owner_mismatch", "Direct archive metadata cannot own a dispatch.")
    if (dispatch is None and (result is not None or indexed is not None)
            or dispatch is not None and (
                _receipt_owner(dispatch, rid) is None or dispatch.get("codex_home") != claim["codex_home"]
                or indexed is not None and _receipt_owner(indexed, rid) != _receipt_owner(dispatch, rid)
            )):
        raise DesktopTaskError("relay_owner_mismatch", "Relay dispatch sidecars do not match the reservation.")
    predecessor_digest = meta.get("desktop_relay_target_state_sha256")
    return rdir, dispatch, result, direct_archive, predecessor_digest if isinstance(predecessor_digest, str) else None


def _relay_report_matches(
    rdir: Path, dispatch: dict[str, Any], result: Optional[dict[str, Any]],
    claim: dict[str, Any], projection: dict[str, Any],
) -> bool:
    if (not _relay_terminal_owned(rdir, dispatch, result) or result.get("status") != "task_complete"
            or result.get("delivery_status") != "verified" or result.get("initial_delivery_status") != "verified"
            or result.get("report_updated") is not True or result.get("reverified_at") is not None):
        return False
    try:
        report, digest, _ = _read_relay_report(rdir / "report.md", claim)
    except (OSError, ValueError, RecursionError):
        return False
    return report == projection and digest == result.get("report_digest")


def _require_dispatched_archive_proof(
    home: Path, rdir: Path, dispatch: dict[str, Any], result: Optional[dict[str, Any]], claim: dict[str, Any],
) -> None:
    projection = _prove_relay_launch(home, dispatch, claim)
    if (not projection or projection["status"] != "archived"
            or projection["thread_id"] != claim["target"]["thread_id"]):
        raise DesktopTaskError("native_result_unproven", "The reserved launcher turn did not prove the exact native archive.")
    if not _relay_report_matches(rdir, dispatch, result, claim, projection):
        raise DesktopTaskError("relay_report_unverified", "The original launcher report did not verify the native archive.")


def _relay_terminal_owned(rdir: Path, dispatch: dict[str, Any], result: Optional[dict[str, Any]]) -> bool:
    return (result is not None and _settlement_issue(rdir, dispatch, result, require_sequence=True) is None
            and isinstance(result.get("turn_id"), str) and bool(result["turn_id"])
            and result["turn_id"] == dispatch.get("target_turn_id"))


def _relay_not_dispatched(
    rdir: Path, launcher_state: dict[str, Any], dispatch: Optional[dict[str, Any]], result: Optional[dict[str, Any]],
) -> bool:
    return (result is None and rdir.name not in launcher_state["in_flight_rounds"] and (
        dispatch is None or (dispatch.get("phase") == "rejected" and dispatch.get("queued_message_id") is None
                             and dispatch.get("target_turn_id") is None)
    ))


def _relay_catalog_refusal_reason(
    rdir: Path, dispatch: dict[str, Any], result: Optional[dict[str, Any]], claim: dict[str, Any],
    projection: Optional[dict[str, Any]], scan: DesktopCandidates,
) -> Optional[str]:
    if (claim["action"] == "create" and projection and projection["status"] == "not_invoked"
            and projection.get("reason") in ("catalog_mismatch", "catalog_unavailable")
            and not scan.proven and not scan.pending and _relay_report_matches(rdir, dispatch, result, claim, projection)):
        return projection["reason"]
    return None


def _relay_record_refusal(receipt: dict[str, Any], reason: str) -> None:
    detail = ("The reserved launcher round was never queued. Start a new request explicitly." if reason == "not_dispatched"
              else "The launcher catalog check declined the request before native creation.")
    receipt.update(status="rejected", reason=reason, detail=detail)


def _discard_unstarted_relay(root: Path, claim: dict[str, Any]) -> bool:
    project, launcher, rid = claim["project"], claim["launcher_project"], claim["launcher_round_id"]
    with _relay_locks(root, project, launcher):
        state = _relay_target_state(root, project)
        launcher_state = _read_state_unlocked(root, launcher)
        pending = state.get("desktop_relay")
        if pending is not None and pending != claim:
            return False
        pdir = project_dir(root, launcher)
        if pending is None and rid not in launcher_state["in_flight_rounds"] and not any(
            os.path.lexists(_round_parent(pdir, tree) / rid) for tree in ("rounds", "archive")
        ):
            return True
        _, dispatch, _, direct_archive, _ = _relay_round_receipts(root, launcher_state, claim)
        if direct_archive:
            # A retained claim or a visible unbound state can both require direct archive recovery.
            return pending is None and state["bound"]
        if dispatch is not None:
            return False
        if pending is not None:
            _relay_release_claim(root, state)
        return True


def _relay_resume_dispatch(
    root: Path, home: Path, claim: dict[str, Any], deadline: float,
) -> Optional[int]:
    launcher, rid = claim["launcher_project"], claim["launcher_round_id"]
    with _relay_locks(root, claim["project"], launcher):
        launcher_state = _read_state_unlocked(root, launcher)
        if _pending_relay(root, claim["project"]) != claim:
            return None
        rdir, dispatch, _, _, _ = _relay_round_receipts(root, launcher_state, claim)
        if (rdir.parent.name != "rounds" or not dispatch or dispatch.get("phase") not in (
            "intent", "unknown", "queued", "queued_after_nonzero_exit",
        )):
            return None
    watch_args = argparse.Namespace(bridges_dir=root, project=launcher, resume_inflight=True, round_id=rid,
                                    reverify_report=False, from_offset=None, report_file=None, codex_home=str(home),
                                    timeout=_relay_wait_budget(deadline, 0.0), start_timeout=120.0,
                                    correlation_grace=30.0, json=True)
    return cmd_watch(watch_args, deadline=deadline)


def _wait_for_relay_child(
    root: Path, home: Path, claim: dict[str, Any], target: DesktopTarget, deadline: float,
    receipt: dict[str, Any],
) -> None:
    with _relay_locks(root, claim["project"], claim["launcher_project"]):
        launcher_state = _read_state_unlocked(root, claim["launcher_project"])
        if _pending_relay(root, claim["project"]) != claim:
            return
        rdir, dispatch, result, _, _ = _relay_round_receipts(root, launcher_state, claim)
        if not dispatch or dispatch.get("phase") != "finalized":
            return
        projection = _prove_relay_launch(home, dispatch, claim)
        if not projection or projection["status"] != "created":
            return
        receipt["thread_id"] = projection["thread_id"]
        if not _relay_report_matches(rdir, dispatch, result, claim, projection):
            return

    watcher: Optional[KqueueWatcher] = None
    watched: dict[Path, tuple[int, int, int]] = {}
    invalidated: set[int] = set()
    try:
        while True:
            _relay_wait_budget(deadline, 0.0)
            busy = False
            rollouts: set[Path] = set()
            try:
                scan = _scan_relay_candidates(home, target, claim)
                rollouts = scan.rollouts
                receipt["observed_candidates"] = [child["id"] for child in scan.proven]
                if _desktop_candidate(scan) is not None:
                    return
            except SQLiteSnapshotError as exc:
                if exc.code != "snapshot_busy":
                    raise
                busy = True
            if watcher is None:
                watcher = KqueueWatcher()
            changed = _refresh_desktop_watches(watcher, watched, _desktop_watch_paths(home, rollouts), invalidated, home)
            invalidated.clear()
            if changed:
                continue  # A file may already have changed before its descriptor was registered.
            wait = min(_relay_wait_budget(deadline, 0.0), _until_date_boundary())
            if busy:
                wait = min(wait, 0.05)
            try:
                invalidated = {event.fd for event in watcher.wait(wait) if event.invalidated}
            except InterruptedError:
                continue
    finally:
        if watcher is not None:
            watcher.close()
        for fd, _, _ in watched.values():
            with contextlib.suppress(OSError):
                os.close(fd)


def _complete_direct_archive(
    root: Path, home: Path, state: dict[str, Any], claim: dict[str, Any], deadline: float, receipt: dict[str, Any],
) -> None:
    victim = claim["target"]["thread_id"]
    if state.get("thread_id") != victim:
        raise DesktopTaskError("binding_mismatch", "The direct archive target binding changed.")
    _validate_round_snapshot(project_dir(root, claim["project"]), state, settled=True)
    if _relay_archive_readback(root, home, state, victim) != 1:
        raise DesktopTaskError("archive_unconfirmed", "Desktop has not confirmed archived=1 for the exact victim.")
    state.update(_UNBOUND_FIELDS)
    saved = _relay_release_claim(root, state, deadline=deadline)
    receipt.update(status="archived", thread_id=victim, state_file=str(saved))


def _finish_desktop_relay(
    root: Path, home: Path, claim: dict[str, Any], target: Optional[DesktopTarget], deadline: float,
    receipt: dict[str, Any], *, attach_thread: Optional[str] = None,
) -> None:
    project, launcher = claim["project"], claim["launcher_project"]
    with _relay_locks(root, project, launcher):
        target_state = _relay_target_state(root, project)
        if target_state.get("desktop_relay") != claim:
            raise DesktopTaskError("relay_changed", "The original relay claim is no longer current.")
        launcher_state = _read_state_unlocked(root, launcher)
        _assert_no_relay_activity(root, project, allow=claim)
        _assert_no_relay_activity(root, launcher, allow=claim)
        _assert_unique_thread_binding(root, launcher, str(home), claim["launcher_thread_id"])
        rdir, dispatch, result, direct_archive, _ = _relay_round_receipts(root, launcher_state, claim)
        if direct_archive:
            _complete_direct_archive(root, home, target_state, claim, deadline, receipt)
            return
        if _relay_not_dispatched(rdir, launcher_state, dispatch, result):
            _relay_release_claim(root, target_state)
            _relay_record_refusal(receipt, "not_dispatched")
            return
        _relay_wait_budget(deadline, 0.0)
        if dispatch is None or dispatch.get("phase") != "finalized":
            raise DesktopTaskError("launcher_pending", "The original launcher round has no finalized outcome.")
        if result and result.get("status") == "task_error":
            raise DesktopTaskError("native_result_unproven", "The reserved launcher turn ended with an error.")
        _validate_round_snapshot(project_dir(root, project), target_state, settled=True)

        if target is None:
            victim = claim["target"]["thread_id"]
            if target_state.get("thread_id") != victim:
                raise DesktopTaskError("binding_mismatch", "The archive target binding changed.")
            if _relay_archive_readback(root, home, target_state, victim) != 1:
                raise DesktopTaskError("archive_unconfirmed", "Desktop has not confirmed archived=1 for the exact victim.")
            receipt["thread_id"] = victim
            _require_dispatched_archive_proof(home, rdir, dispatch, result, claim)
            target_state.update(_UNBOUND_FIELDS)
            saved = _relay_release_claim(root, target_state, deadline=deadline)
            receipt.update(status="archived", state_file=str(saved))
            return

        if target_state["bound"]:
            raise DesktopTaskError("binding_mismatch", "The creation target acquired a different binding.")
        scan = _scan_relay_candidates(home, target, claim)
        receipt["observed_candidates"] = [thread["id"] for thread in scan.proven]
        child = _desktop_candidate(scan)
        projection = _prove_relay_launch(home, dispatch, claim)
        refusal = _relay_catalog_refusal_reason(rdir, dispatch, result, claim, projection, scan)
        if refusal is not None:
            _relay_release_claim(root, target_state, deadline=deadline)
            _relay_record_refusal(receipt, refusal)
            return
        if (not projection or projection["status"] != "created"
                or (attach_thread is not None and projection["thread_id"] != attach_thread)):
            raise DesktopTaskError("native_result_unproven", "The reserved launcher turn did not prove the expected native operation.")
        thread_id = projection["thread_id"]
        receipt["thread_id"] = thread_id
        if attach_thread is None and not _relay_report_matches(rdir, dispatch, result, claim, projection):
            raise DesktopTaskError("relay_report_unverified", "The original launcher report did not verify the native result.")
        if child is None or child["id"] != thread_id:
            raise DesktopTaskError("child_unproven", "No unique native child proves the original relay request.")
        _verify_relay_settings(child, claim)
        saved, _ = _save_binding(root, project, home, target.root, child, target_state, deadline=deadline)
        if "title" in claim["target"]:
            receipt.update(requested_title=claim["target"]["title"], effective_title=child["name"])
        receipt.update(status="bound", state_file=str(saved))


def _relay_recovery_commands(root: Path, claim: dict[str, Any], child: Optional[str]) -> dict[str, str]:
    base = [sys.executable, "-B", str(SOURCE_FILE), "--bridges-dir", str(root), "--codex-home", claim["codex_home"]]
    project = ["--project", claim["project"]]
    via = ["--via", claim["launcher_project"], "--resume-relay", "--json"]
    if claim["action"] == "archive":
        return {"resume_relay": shlex.join([*base, "archive", *project, *via])}
    target = claim["target"]
    selector = ["--codex-project-id", target["project_id"], "--root", target["root"]]
    new_task = [*base, "new-task", *selector, *project]
    commands = {"resume_relay": shlex.join([*new_task, *via])}
    if _is_uuid(child):
        commands["attach_thread"] = shlex.join([
            *new_task, "--attach-thread", child, "--request-id", claim["request_id"],
            "--created-after", str(claim["requested_at_ms"]), "--json",
        ])
    return commands


def _confirm_relay_state_directory(state_path: Path, deadline: float) -> None:
    _relay_wait_budget(deadline, 0.0)
    with _confirm_directory_durability(state_path):
        _sync_directory_chain(state_path.parent)


def _recover_published_relay(
    root: Path, home: Path, project: str, launcher: str, action: str, target: Optional[DesktopTarget],
    deadline: float, receipt: dict[str, Any],
) -> None:
    """Read back a visible atomic publish even when the caller lost its success reply."""
    with _relay_locks(root, project, launcher):
        target_state = _relay_target_state(root, project)
        launcher_state = _read_state_unlocked(root, launcher)
        _assert_no_relay_activity(root, project)
        _assert_no_relay_activity(root, launcher)
        _assert_unique_thread_binding(root, launcher, str(home), launcher_state.get("thread_id"))
        launcher_dir = project_dir(root, launcher)
        candidates = []
        for tree in ("rounds", "archive"):
            for rdir in _round_tree(launcher_dir, tree):
                meta = _read_runtime_json(rdir / "round_meta.json") or {}
                claim = meta.get("desktop_relay")
                if isinstance(claim, dict) and claim.get("project") == project:
                    _validate_relay_claim(claim, project)
                    candidates.append(claim)
        if not candidates:
            raise DesktopTaskError("no_relay_claim", "No reserved relay exists for this project.")
        claim = max(candidates, key=lambda entry: int(ROUND_NUM_RE.fullmatch(entry["launcher_round_id"])[1]))
        if (claim["action"] != action or claim["codex_home"] != str(home)
                or claim["launcher_project"] != launcher or target is not None and (
                    target.root != claim["target"]["root"] or target.project_id != claim["target"]["project_id"]
                )):
            raise DesktopTaskError("relay_request_mismatch", "Recovery must match the last reserved relay.")
        rdir, dispatch, result, direct_archive, predecessor_digest = _relay_round_receipts(root, launcher_state, claim)
        state_path = project_dir(root, project) / "state.json"
        refusal = None
        if not direct_archive:
            if _relay_not_dispatched(rdir, launcher_state, dispatch, result):
                refusal = "not_dispatched"
            elif not dispatch or dispatch.get("phase") != "finalized":
                raise DesktopTaskError("no_relay_claim", "The last reserved relay has no published result.")
            elif target is not None:
                scan = _scan_relay_candidates(home, target, claim)
                projection = _prove_relay_launch(home, dispatch, claim)
                refusal = _relay_catalog_refusal_reason(rdir, dispatch, result, claim, projection, scan)
        if refusal is not None:
            if (not _check_path_type(state_path, directory=False)
                    or predecessor_digest != _relay_target_state_digest(target_state)):
                raise DesktopTaskError("binding_mismatch", "The current target state does not match the reserved relay predecessor.")
            _validate_round_snapshot(state_path.parent, target_state, settled=True)
            if target is None:
                victim = claim["target"]["thread_id"]
                if target_state.get("thread_id") != victim or _relay_archive_readback(
                    root, home, target_state, victim, verify_history=False,
                ) != 0:
                    raise DesktopTaskError("binding_mismatch", "The refused archive target is not the same bound, unarchived chat.")
            elif any(target_state.get(key) != value for key, value in _UNBOUND_FIELDS.items()):
                raise DesktopTaskError("binding_mismatch", "The refused creation target is no longer unbound.")
            receipt["claim"] = claim
            _confirm_relay_state_directory(state_path, deadline)
            _relay_record_refusal(receipt, refusal)
            return
        if target is None:
            if (not _check_path_type(state_path, directory=False)
                    or any(target_state.get(key) != value for key, value in _UNBOUND_FIELDS.items())):
                raise DesktopTaskError("binding_mismatch", "The archive target is not already unbound.")
            thread_id = claim["target"]["thread_id"]
            receipt.update(claim=claim, thread_id=thread_id)
            _validate_round_snapshot(state_path.parent, target_state, settled=True)
            restored = {**target_state, "thread_id": thread_id}
            if _relay_archive_readback(root, home, restored, thread_id) != 1:
                raise DesktopTaskError("archive_unconfirmed", "Desktop has not confirmed archived=1 for the exact victim.")
            if not direct_archive:
                _require_dispatched_archive_proof(home, rdir, dispatch, result, claim)
        else:
            thread_id = target_state.get("thread_id")
            child = _desktop_candidate(scan)
            if (not child or not projection or projection["status"] != "created" or child["id"] != thread_id
                    or projection["thread_id"] != thread_id
                    or _canonical_desktop_path(target_state.get("repo_path")) != target.root
                    or _canonical_desktop_path(target_state.get("codex_home")) != str(home)
                    or child["rollout_path"] != target_state.get("rollout_path")):
                raise DesktopTaskError("binding_mismatch", "The published binding does not prove the last relay.")
            _verify_relay_settings(child, claim)
            _assert_unique_thread_binding(root, project, str(home), thread_id)
        receipt.update(claim=claim, thread_id=thread_id)
        _confirm_relay_state_directory(state_path, deadline)
        receipt.update(status="archived" if target is None else "bound", state_file=str(state_path))


def _cmd_desktop_relay(args: argparse.Namespace, action: str, *, attach: bool = False) -> int:
    receipt: dict[str, Any] = {"status": "rejected", "project": args.project}
    root = None
    lock_scope = None
    try:
        timeout, options = _relay_options(args, action, attach)
        deadline = time.monotonic() + timeout
        lock_scope = _RELAY_LOCK_DEADLINE.set(deadline)
        home = _relay_home(args)
        root = _resolve_runtime_root(args.bridges_dir, args.codex_home, migration=False)
        _validate_identifier(args.project, "project name")
        target = _resolve_desktop_target(args, home) if action == "create" else None
        if target is not None:
            receipt["target"] = target.json_target()
        if attach or args.resume_relay:
            claim = _pending_relay(root, args.project)
            if claim is None:
                if attach:
                    raise DesktopTaskError("no_relay_claim", "No reserved relay exists for this project.")
                _recover_published_relay(root, home, args.project, args.via, action, target, deadline, receipt)
            else:
                if (claim["action"] != action or claim["codex_home"] != str(home)
                        or not attach and args.via != claim["launcher_project"] or target is not None and (
                            target.project_id != claim["target"]["project_id"] or target.root != claim["target"]["root"]
                        ) or attach and (args.request_id != claim["request_id"]
                                         or int(args.created_after) != claim["requested_at_ms"])):
                    raise DesktopTaskError("relay_request_mismatch", "Recovery must match the originally reserved relay.")
                receipt["claim"] = claim
                if args.resume_relay:
                    _relay_resume_dispatch(root, home, claim, deadline)
                if target is not None and not attach:
                    _wait_for_relay_child(root, home, claim, target, deadline, receipt)
                _finish_desktop_relay(root, home, claim, target, deadline, receipt,
                                      attach_thread=args.attach_thread if attach else None)
        else:
            _validate_identifier(args.via, "launcher project")
            reservation = _reserve_desktop_relay(root, home, args.project, args.via, target, options, deadline, receipt)
            if reservation is not None:
                dispatch_args, plan, dispatch, binary = reservation
                claim = receipt["claim"]
                format_error = None
                try:
                    _run_dispatch(dispatch_args, plan, dispatch, binary, deadline=deadline, relay=claim)
                except _RolloutFormatError as exc:
                    format_error = exc
                except RuntimeError:
                    # A persisted strong transport rejection can release the claim. Other phases remain fenced.
                    pass
                if target is not None:
                    _wait_for_relay_child(root, home, claim, target, deadline, receipt)
                _finish_desktop_relay(root, home, claim, target, deadline, receipt)
                if format_error is not None and receipt["status"] == "rejected":
                    receipt.update(reason=format_error.reason, detail=str(format_error), **format_error.fields)
    except (DesktopTaskError, SQLiteSnapshotError, sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
        claim = receipt.get("claim")
        reason = getattr(exc, "reason", getattr(exc, "code", "unsafe_or_unavailable"))
        if claim is not None and root is not None and not (attach or args.resume_relay):
            # A reservation failure before any dispatch intent may safely close the exact claim.
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                if _discard_unstarted_relay(root, claim):
                    receipt.pop("claim", None)
                    claim = None
        status = "timeout" if reason == "timeout" else "recovery_required" if claim is not None else "rejected"
        receipt.update(status=status, reason=reason, detail=str(exc), **getattr(exc, "fields", {}))
    finally:
        if lock_scope is not None:
            _RELAY_LOCK_DEADLINE.reset(lock_scope)
    claim = receipt.pop("claim", None)
    if claim is not None:
        receipt.update(request_id=claim["request_id"], requested_at_ms=claim["requested_at_ms"],
                       launcher_round_id=claim["launcher_round_id"])
        if receipt["status"] in ("timeout", "recovery_required"):
            receipt["recovery"] = _relay_recovery_commands(root, claim, receipt.get("thread_id"))
    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        print(receipt.get("detail", f"Desktop relay {receipt['status']}."))
        for command in receipt.get("recovery", {}).values():
            print(command)
    return {"bound": 0, "archived": 0, "rejected": 1, "timeout": 3, "recovery_required": 6}[receipt["status"]]


def _direct_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DesktopTaskError("timeout", "The direct Desktop deadline expired.")
    return remaining


def _direct_state_db_identity(home: Path) -> tuple[int, int]:
    path = home / "state_5.sqlite"
    try:
        info = path.lstat()
    except OSError as exc:
        raise DesktopTaskError("state_store_unverified", "The default Desktop state database could not be verified.") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DesktopTaskError("state_store_unverified", "The default Desktop state database is not a safe regular file.")
    return info.st_dev, info.st_ino


def _assert_direct_state_db(home: Path, expected: tuple[int, int]) -> None:
    if _direct_state_db_identity(home) != expected:
        raise DesktopTaskError("state_store_changed", "The default Desktop state database was replaced during this command.")


def _prove_app_server_state_db(
    child: subprocess.Popen[bytes], home: Path, expected: tuple[int, int], deadline: float, receipt: dict[str, Any],
) -> None:
    """Observe the actual SQLite file open by this process, including managed config overrides."""
    problem = DesktopTaskError("state_store_unverified", "The app server did not confirm exclusive use of the default Desktop state database.")
    _assert_direct_state_db(home, expected)
    try:
        argv = ["/usr/sbin/lsof", "-nP", "-a", "-p", str(child.pid), "-F0pftDin"]
        data = _bounded_probe_stdout(argv, min(2.0, _direct_remaining(deadline)), APP_SERVER_LINE_LIMIT)
        prefix = b"p" + str(child.pid).encode("ascii")
        records = (data or b"").split(b"\0\n")
        if records[0] != prefix or records[-1] != b"" or child.poll() is not None:
            raise problem
        stores = set()
        for record in records[1:-1]:
            fields = {item[:1]: item[1:] for item in record.split(b"\0")}
            if b"f" not in fields:
                raise problem
            name = os.fsdecode(fields.get(b"n", b""))
            if not re.fullmatch(r"state_[0-9]+\.sqlite(?: \(deleted\))?", Path(name).name):
                continue
            if fields.get(b"t") != b"REG":
                raise problem
            stores.add((_canonical_desktop_path(name), int(fields[b"D"], 16), int(fields[b"i"])))
    except _UnverifiedProbeCleanup as exc:
        receipt.update(exc.fields)
        raise problem from exc
    except (OSError, KeyError, ValueError) as exc:
        raise problem from exc
    if stores != {(str(home / "state_5.sqlite"), *expected)}:
        raise problem
    _assert_direct_state_db(home, expected)


class _AppServerRPCError(DesktopTaskError):
    def __init__(self, method: str, code: int):
        super().__init__("app_server_rejected", f"The app server rejected {method} (code {code}).")
        self.code = code


def _app_server_startup_failure() -> DesktopTaskError:
    return DesktopTaskError(
        "app_server_startup_failed",
        "The direct app server could not start or initialize with the plugin suppression override.",
        hint="Check the selected Codex CLI, configuration compatibility, and process cleanup before retrying.",
    )


class _DesktopAppServer:
    """One bounded JSONL connection to the selected local Codex CLI."""

    def __init__(self, child: subprocess.Popen[bytes], selector: selectors.BaseSelector, deadline: float):
        self.child = child
        self.selector = selector
        self.deadline = deadline
        self.output = bytearray()
        self.output_size = 0
        self.next_id = 0
        self.business_sent = False

    def _pump(self, outgoing: Optional[memoryview] = None, on_send: Optional[Callable[[], None]] = None) -> int:
        for key, _ in self.selector.select(min(0.05, _direct_remaining(self.deadline))):
            try:
                if key.fileobj is self.child.stdin:
                    if self.child.stdout not in self.selector.get_map():
                        return 0
                    _direct_remaining(self.deadline)
                    try:
                        written = os.write(key.fd, outgoing)
                        if written and on_send is not None:
                            on_send()
                    except (KeyboardInterrupt, SystemExit):
                        # A signal may interrupt the return from a write that already sent bytes.
                        if on_send is not None:
                            on_send()
                        raise
                    return written
                block = os.read(key.fd, 65536)
            except BlockingIOError:
                continue
            if not block:
                self.selector.unregister(key.fileobj)
            elif key.fileobj is self.child.stdout:
                self.output_size += len(block)
                if self.output_size > APP_SERVER_OUTPUT_LIMIT:
                    raise DesktopTaskError("app_server_protocol", "The app server exceeded its stdout limit.")
                self.output.extend(block)
        return 0

    def _send(self, message: dict[str, Any], on_send: Optional[Callable[[], None]] = None) -> None:
        data = json.dumps(message, separators=(",", ":")).encode("ascii") + b"\n"
        if len(data) > APP_SERVER_LINE_LIMIT:
            raise DesktopTaskError("invalid_options", "The app-server request exceeds its line limit.")
        stdin = self.child.stdin
        self.selector.register(stdin, selectors.EVENT_WRITE)
        try:
            offset = 0
            while offset < len(data):
                if self.child.stdout not in self.selector.get_map():
                    raise DesktopTaskError("app_server_eof", "The app server closed stdout before the request was sent.")
                written = self._pump(memoryview(data)[offset:], on_send if offset == 0 else None)
                if written and message["method"] not in ("initialize", "initialized"):
                    self.business_sent = True
                offset += written
        finally:
            self.selector.unregister(stdin)

    def _read_message(self) -> dict[str, Any]:
        while True:
            _direct_remaining(self.deadline)
            newline = self.output.find(b"\n")
            if newline >= APP_SERVER_LINE_LIMIT or newline < 0 and len(self.output) >= APP_SERVER_LINE_LIMIT:
                raise DesktopTaskError("app_server_protocol", "The app server emitted an oversized JSON line.")
            if newline >= 0:
                raw = self.output[:newline]
                del self.output[:newline + 1]
                try:
                    message = _strict_json(raw.decode("utf-8"))
                except (ValueError, RecursionError) as exc:
                    raise DesktopTaskError("app_server_protocol", "The app server emitted malformed JSON.") from exc
                if not isinstance(message, dict):
                    raise DesktopTaskError("app_server_protocol", "The app server emitted a non-object message.")
                return message
            if self.child.stdout not in self.selector.get_map():
                raise DesktopTaskError("app_server_eof", "The app server closed stdout before replying.")
            self._pump()

    def request(
        self, method: str, params: dict[str, Any], *, on_send: Optional[Callable[[], None]] = None,
    ) -> dict[str, Any]:
        self.next_id += 1
        request_id = self.next_id
        _direct_remaining(self.deadline)
        self._send({"method": method, "id": request_id, "params": params}, on_send)
        while True:
            message = self._read_message()
            version = message.pop("jsonrpc", "2.0")
            if version != "2.0":
                raise DesktopTaskError("app_server_protocol", "The app server used an unsupported JSON-RPC version.")
            if "method" in message:
                if (isinstance(message["method"], str) and message["method"]
                        and {"id", "result", "error"}.isdisjoint(message)):
                    continue
                raise DesktopTaskError("app_server_protocol", "The app server emitted an unexpected method message.")
            if type(message.get("id")) is not int or message["id"] != request_id:
                raise DesktopTaskError("app_server_protocol", "The app server returned a mismatched response ID.")
            if message.keys() == {"id", "result"} and isinstance(message["result"], dict):
                return message["result"]
            error = message.get("error")
            if (message.keys() == {"id", "error"} and isinstance(error, dict)
                    and type(error.get("code")) is int and isinstance(error.get("message"), str)):
                raise _AppServerRPCError(method, error["code"])
            raise DesktopTaskError("app_server_protocol", "The app server response could not be interpreted safely.")

    def initialize(self, home: Path) -> dict[str, Any]:
        initialized = self.request("initialize", {"clientInfo": {
            "name": "codex-desktop-bridge", "title": "Codex Desktop Bridge", "version": DIRECT_CLIENT_VERSION,
        }, "capabilities": {}})
        if _canonical_desktop_path(initialized.get("codexHome")) != str(home):
            raise DesktopTaskError("codex_home_mismatch", "The app server did not confirm the selected Desktop CODEX_HOME.")
        self._send({"method": "initialized", "params": {}})
        return initialized

    def reap(self, *, probe: bool = False) -> bool:
        child = self.child
        if probe:
            # Leave the leader unreaped until the group has been signaled so its
            # PID cannot be recycled while a short-lived probe is being cleaned up.
            try:
                child.stdin.close()
                stop = min(self.deadline, time.monotonic() + 0.1)
                while self.selector.get_map():
                    remaining = stop - time.monotonic()
                    if remaining <= 0:
                        break
                    self._discard_output(remaining)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    _signal_cli_process(child, signal.SIGKILL)
                finally:
                    _force_reap_cli_process(child)
            return child.returncode == 0
        try:
            child.stdin.close()
            for wait, next_signal in ((0.5, signal.SIGTERM), (0.15, signal.SIGKILL)):
                stop = min(self.deadline, time.monotonic() + wait)
                while child.poll() is None:
                    remaining = stop - time.monotonic()
                    if remaining <= 0:
                        break
                    # Drain both pipes while the child handles EOF or SIGTERM.
                    self._discard_output(remaining)
                if child.poll() is not None:
                    return next_signal == signal.SIGTERM and child.returncode == 0
                if next_signal == signal.SIGTERM:
                    _signal_cli_process(child, next_signal)
        except (OSError, ValueError):
            pass
        finally:
            _force_reap_cli_process(child)
        return False

    def _discard_output(self, remaining: float) -> None:
        for key, _ in self.selector.select(min(0.02, remaining)):
            with contextlib.suppress(BlockingIOError):
                if not os.read(key.fd, 65536):
                    self.selector.unregister(key.fileobj)


def _catalog_overrides(scratch: Path) -> list[str]:
    paths = dict.fromkeys((str(scratch), str(scratch.resolve())))
    projects = ",".join(
        json.dumps(path, ensure_ascii=False).replace("\x7f", r"\u007f") + '={trust_level="untrusted"}'
        for path in paths
    )
    return ["approval_policy=never", "project_root_markers=[]", f"projects={{{projects}}}"]


@contextlib.contextmanager
def _direct_app_server(
    binary: Path, home: Path, deadline: float, receipt: dict[str, Any], *, scratch: Optional[Path] = None,
) -> Iterator[_DesktopAppServer]:
    _direct_remaining(deadline)
    env = dict(os.environ, CODEX_HOME=str(home))
    argv = [str(binary), "--disable", "plugins"]
    for override in _catalog_overrides(scratch) if scratch is not None else ():
        argv.extend(["-c", override])
    argv.extend(["app-server", "--stdio"])
    with selectors.DefaultSelector() as selector:
        try:
            child = subprocess.Popen(
                argv, cwd=scratch,
                env=env, start_new_session=True, bufsize=0,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise _app_server_startup_failure() from exc
        server = _DesktopAppServer(child, selector, deadline)
        try:
            try:
                for stream in (child.stdin, child.stdout, child.stderr):
                    os.set_blocking(stream.fileno(), False)
                for stream in (child.stdout, child.stderr):
                    selector.register(stream, selectors.EVENT_READ)
                initialized = server.initialize(home)
                if scratch is not None:
                    agent = initialized.get("userAgent")
                    match = re.match(r"[^/\s]+/([0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?)\b",
                                     agent) if isinstance(agent, str) else None
                    receipt["cli_version"] = match[1] if match else None
            except OSError as exc:
                raise _app_server_startup_failure() from exc
            yield server
        except BrokenPipeError as exc:
            if not server.business_sent:
                raise _app_server_startup_failure() from exc
            raise
        except DesktopTaskError as exc:
            if exc.reason == "app_server_eof" and not server.business_sent:
                raise _app_server_startup_failure() from exc
            raise
        finally:
            clean = False
            try:
                with contextlib.suppress(OSError):
                    clean = server.reap(probe=scratch is not None)
            finally:
                _close_cli_pipes(child)
            cleanup_detail = _cli_process_cleanup_detail(child)
            if scratch is not None and cleanup_detail is not None:
                cleanup_deadline = time.monotonic() + 0.08
                while cleanup_detail is not None and time.monotonic() < cleanup_deadline:
                    time.sleep(0.005)
                    cleanup_detail = _cli_process_cleanup_detail(child)
            if cleanup_detail is not None:
                receipt.update(process_cleanup="unverified", process_cleanup_detail=cleanup_detail)
        if (not clean and scratch is None) or cleanup_detail is not None:
            raise DesktopTaskError("app_server_shutdown", "The app server did not exit cleanly after stdin closed.")


MAX_MODEL_PAGES = 20


def _catalog_text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value.strip() and _is_direct_setting_text(value) else None


def _catalog_models(server: _DesktopAppServer, include_hidden: bool) -> list[dict[str, Any]]:
    models = []
    seen_cursors: set[str] = set()
    params: dict[str, Any] = {"limit": 100}
    if include_hidden:
        params["includeHidden"] = True
    for _ in range(MAX_MODEL_PAGES):
        response = server.request("model/list", params)
        data = response.get("data")
        if not isinstance(data, list):
            raise DesktopTaskError("app_server_protocol", "model/list returned an invalid page.")
        for row in data:
            if not isinstance(row, dict):
                continue
            model = _catalog_text(row.get("model")) or _catalog_text(row.get("id"))
            hidden = row.get("hidden") is True
            if model is None or (hidden and not include_hidden):
                continue
            supported = []
            values = row.get("supportedReasoningEfforts")
            if isinstance(values, list):
                for choice in values:
                    if isinstance(choice, dict) and (effort := _catalog_text(choice.get("reasoningEffort"))):
                        supported.append({"value": effort, "description": _catalog_text(choice.get("description"))})
            models.append({
                "id": model, "display_name": _catalog_text(row.get("displayName")) or model,
                "description": _catalog_text(row.get("description")),
                "is_default": row.get("isDefault") is True, "hidden": hidden,
                "default_reasoning_effort": _catalog_text(row.get("defaultReasoningEffort")),
                "supported_reasoning_efforts": supported,
            })
        cursor = response.get("nextCursor")
        if cursor is None:
            return models
        if _catalog_text(cursor) is None or cursor in seen_cursors:
            raise DesktopTaskError("app_server_protocol", "model/list returned an invalid or repeated cursor.")
        seen_cursors.add(cursor)
        params["cursor"] = cursor
    raise DesktopTaskError("app_server_protocol", "model/list exceeded the page limit.")


def _catalog_codex_defaults(server: _DesktopAppServer) -> dict[str, Optional[str]]:
    overall = server.deadline
    server.deadline = min(overall, time.monotonic() + 3.0)
    try:
        config = server.request("config/read", {"includeLayers": False}).get("config")
        if not isinstance(config, dict) or any(
            config.get(key) is not None and _catalog_text(config[key]) is None for key in _CODEX_CONFIG_KEYS.values()
        ):
            raise DesktopTaskError("app_server_protocol", "config/read returned invalid launch defaults.")
        return {key: config.get(toml_key) for key, toml_key in _CODEX_CONFIG_KEYS.items()}
    finally:
        server.deadline = overall


def _apply_catalog_defaults(models: list[dict[str, Any]], defaults: dict[str, Optional[str]]) -> None:
    model, effort = defaults["model"], defaults["thinking"]
    for row in models:
        if model is not None:
            row["is_default"] = row["id"] == model
        if row["is_default"] and effort is not None and any(
            choice["value"] == effort for choice in row["supported_reasoning_efforts"]
        ):
            row["default_reasoning_effort"] = effort


def _probe_codex_catalog(
    raw_home: Optional[str], timeout: float, *, list_models: bool = False, include_hidden: bool = False,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    receipt: dict[str, Any] = {
        "status": "unavailable", "reason": None, "detail": None, "cli_source": None, "cli_version": None,
        "codex_home": None, "models": [], "codex_defaults": dict.fromkeys(_CODEX_CONFIG_KEYS), "warnings": [],
    }
    try:
        selected = raw_home if raw_home is not None else os.environ.get("CODEX_HOME", str(DEFAULT_CODEX_HOME))
        if not selected.strip():
            raise ValueError("CODEX_HOME must name a directory.")
        home = _resolve_effective_codex_home(selected)
        receipt["codex_home"] = str(home)
        binary, receipt["cli_source"] = _discover_codex_binary()
        # Only the probe cwd is disposable. Native Codex startup uses the selected account home.
        with tempfile.TemporaryDirectory(prefix="bridge-catalog-") as scratch:
            with _direct_app_server(binary, home, deadline, receipt, scratch=Path(scratch).absolute()) as server:
                models = _catalog_models(server, include_hidden) if list_models else []
                defaults = receipt["codex_defaults"]
                try:
                    defaults = _catalog_codex_defaults(server)
                except (DesktopTaskError, OSError) as exc:
                    if not list_models:
                        raise
                    receipt["warnings"].append(f"config_read_unavailable:{getattr(exc, 'reason', 'io_error')}")
        _apply_catalog_defaults(models, defaults)
        receipt.update(status="ok", models=models, codex_defaults=defaults)
    except KeyboardInterrupt as exc:
        if "process_cleanup_detail" in receipt:
            exc.fields = {"process_cleanup_detail": receipt["process_cleanup_detail"]}
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        reason = "cli_unavailable" if isinstance(exc, FileNotFoundError) and receipt["cli_source"] is None else "probe_failed"
        receipt.update(reason=getattr(exc, "reason", reason), detail=str(exc))
    cleanup = receipt.pop("process_cleanup_detail", None)
    receipt.pop("process_cleanup", None)
    if cleanup:
        receipt["warnings"].append(cleanup)
    return receipt


def cmd_models(args: argparse.Namespace) -> int:
    try:
        root = _resolve_runtime_root(args.bridges_dir, args.codex_home, migration=False)
        bridge = _bridge_defaults(_read_bridge_config(root) or {})
    except (OSError, RuntimeError, ValueError) as exc:
        bridge = _bridge_defaults({})
        receipt = {
            "status": "unavailable", "reason": "invalid_bridge_config", "detail": str(exc),
            "cli_source": None, "cli_version": None, "codex_home": None, "models": [],
            "codex_defaults": dict.fromkeys(_CODEX_CONFIG_KEYS), "warnings": [],
        }
    else:
        receipt = _probe_codex_catalog(args.codex_home, args.timeout, list_models=True, include_hidden=args.include_hidden)
    receipt["bridge_defaults"] = bridge
    receipt["effective_defaults"], receipt["sources"] = _effective_config_defaults(bridge, receipt["codex_defaults"])
    if args.json:
        print(json.dumps(receipt, indent=2))
    elif receipt["status"] == "ok":
        for model in receipt["models"]:
            name = model["id"] + (" (default)" if model["is_default"] else "")
            efforts = ", ".join(choice["value"] for choice in model["supported_reasoning_efforts"])
            print(f"{name}  [{efforts}]" if efforts else name)
        for warning in receipt["warnings"]:
            print(f"Warning: {warning}", file=sys.stderr)
    else:
        print(f"Codex models unavailable ({receipt['reason']}). {receipt['detail']}", file=sys.stderr)
        for warning in receipt["warnings"]:
            print(f"Warning: {warning}", file=sys.stderr)
    return 0 if receipt["status"] == "ok" else 1


_DIRECT_THREAD_COLUMNS = {"id", "archived", "source", "originator", "cwd", "rollout_path",
                          "attached_thread_parent_id", "name", "title"}
_DIRECT_SETTING_FIELDS = ("model", "reasoning_effort")


def _direct_catalog(connection: sqlite3.Connection, target: DesktopTarget) -> tuple[set[str], set[str]]:
    columns = _table_columns(connection, "threads")
    if not _DIRECT_THREAD_COLUMNS <= columns:
        raise DesktopTaskError("schema_unavailable", "The state schema cannot verify a direct Desktop chat.")
    if _canonical_desktop_path(target.root) != target.root:
        raise DesktopTaskError("root_mismatch", "The selected Desktop directory changed before verification.")
    return columns, _recheck_desktop_target(connection, target)


@contextlib.contextmanager
def _open_direct_rollout(
    home: Path, path: Path, thread: Optional[str] = None, *,
    catalog: Optional[_RolloutCatalog] = None, require_complete_twin: bool = False,
) -> Iterator[BinaryIO]:
    if home not in path.parents or ".." in path.parts:
        raise ValueError("Desktop rollout must be beneath CODEX_HOME.")
    try:
        with _open_plaintext_rollout(path, home, thread, catalog=catalog) as (fd, size, storage):
            if os.fstat(fd).st_nlink != 1:
                raise ValueError("Expected a regular rollout with one name.")
            if require_complete_twin and storage.compressed_twin:
                _check_rollout_turns(fd, size, storage)
            with os.fdopen(os.dup(fd), "rb") as stream:
                yield stream
    except FileNotFoundError:
        if _compressed_twin(path) is not None:
            raise _RolloutFormatError("compressed_only") from None
        raise


def _direct_rollout_identity(home: Path, path: Path) -> tuple[int, int, int, int, int]:
    with _desktop_parent_fd(home, path) as parent:
        return _file_identity(os.stat(path.name, dir_fd=parent, follow_symlinks=False))


def _direct_rollout_record(line: bytes) -> tuple[str, dict[str, Any], Any]:
    if len(line) > APP_SERVER_LINE_LIMIT or not line.endswith(b"\n"):
        raise ValueError("Expected a bounded, newline-terminated rollout record.")
    item = _strict_json(line.decode("utf-8"))
    if not isinstance(item, dict) or not isinstance(item.get("type"), str) or not isinstance(item.get("payload"), dict):
        raise ValueError("Expected a typed rollout record.")
    return item["type"], item["payload"], item.get("timestamp")


def _direct_session_meta(stream: BinaryIO, thread: str) -> None:
    kind, payload, _ = _direct_rollout_record(stream.readline(APP_SERVER_LINE_LIMIT + 1))
    if kind != "session_meta" or payload.get("id") != thread:
        raise ValueError("The rollout does not start with the exact session UUID.")


def _direct_session_file(
    home: Path, path: Path, thread: str, *, catalog: Optional[_RolloutCatalog] = None,
    compressed_deadline: Optional[float] = None,
) -> None:
    problem = DesktopTaskError("rollout_unverified", "The exact Desktop rollout could not be verified.")
    try:
        if (compressed_deadline is not None and _reconcile_identity(path) is None
                and _compressed_twin(path) is not None):
            with _open_compressed_rollout(home, path, thread, compressed_deadline) as (fd, size):
                history = _compressed_turns(fd, size, thread, compressed_deadline)
                if not history.idle:
                    raise DesktopTaskError("turn_in_progress", "The compressed rollout does not prove an idle chat.",
                                           active_turn_count=history.count)
            return
        with _open_direct_rollout(home, path, thread, catalog=catalog, require_complete_twin=True) as stream:
            identity = _file_identity(os.fstat(stream.fileno()))
            _direct_session_meta(stream, thread)
            if identity != _direct_rollout_identity(home, path):
                raise problem
    except _RolloutFormatError as exc:
        if exc.state != "unavailable":
            raise
        raise problem from exc
    except FileNotFoundError as exc:
        if catalog is not None and _catalog_uses_pagination(catalog.history):
            _resolve_rollout_path(home, thread, str(path), catalog=catalog)
        raise problem from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise problem from exc


def _direct_catalog_settings(home: Path, thread: str, expected_state: tuple[int, int]) -> dict[str, Any]:
    _assert_direct_state_db(home, expected_state)
    rows = []
    with open_ro_sqlite_snapshot(home / "state_5.sqlite") as connection:
        columns = _table_columns(connection, "threads")
        selected = [name for name in _DIRECT_SETTING_FIELDS if name in columns]
        if selected:
            rows = connection.execute(
                f"SELECT {', '.join(selected)} FROM threads WHERE id COLLATE BINARY = ?", (thread,),
            ).fetchmany(2)
    _assert_direct_state_db(home, expected_state)
    return dict(zip(selected, rows[0])) if len(rows) == 1 else {}


@dataclass(frozen=True)
class _DirectSettingsBoundary:
    identity: tuple[int, int, int, int, int]
    digest: bytes


def _direct_settings_boundary(home: Path, path: Path, deadline: float, *, thread: str) -> _DirectSettingsBoundary:
    _direct_remaining(deadline)
    with _open_direct_rollout(home, path, thread) as stream:
        identity = _file_identity(os.fstat(stream.fileno()))
        size = identity[2]
        if size > DIRECT_SETTINGS_ROLLOUT_LIMIT:
            raise ValueError("The new chat rollout exceeds the settings readback limit.")
        prefix = stream.read(size)
        _direct_remaining(deadline)
        if (len(prefix) != size or identity != _file_identity(os.fstat(stream.fileno()))
                or identity != _direct_rollout_identity(home, path)):
            raise ValueError("The rollout changed before activation.")
    return _DirectSettingsBoundary(identity, hashlib.sha256(prefix).digest())


def _direct_rollout_settings(
    home: Path, path: Path, thread: str, before: Optional[_DirectSettingsBoundary], deadline: float,
) -> tuple[dict[str, Any], bool]:
    latest: Optional[dict[str, Any]] = {}
    latest_start = -1
    _direct_remaining(deadline)
    with _open_direct_rollout(home, path, thread) as stream:
        identity = _file_identity(os.fstat(stream.fileno()))
        size = identity[2]
        if size > DIRECT_SETTINGS_ROLLOUT_LIMIT:
            raise ValueError("The new chat rollout exceeds the settings readback limit.")
        if before is not None:
            if identity[:2] != before.identity[:2] or size < before.identity[2]:
                raise ValueError("The rollout was replaced or truncated during activation.")
            if hashlib.sha256(stream.read(before.identity[2])).digest() != before.digest:
                raise ValueError("The rollout prefix changed during activation.")
            _direct_remaining(deadline)
            stream.seek(0)
        _direct_session_meta(stream, thread)
        offset = stream.tell()
        while offset < size:
            _direct_remaining(deadline)
            kind, payload, _ = _direct_rollout_record(stream.readline(min(APP_SERVER_LINE_LIMIT + 1, size - offset)))
            if kind == "event_msg" and payload.get("type") == "thread_settings_applied":
                applied = payload.get("thread_settings")
                latest = applied if isinstance(applied, dict) else None
                latest_start = offset
            offset = stream.tell()
        if (offset != size or identity != _file_identity(os.fstat(stream.fileno()))
                or identity != _direct_rollout_identity(home, path)):
            raise ValueError("The rollout changed during settings readback.")
    if latest is None:
        raise ValueError("The latest rollout settings record has an invalid payload.")
    return latest, before is not None and latest_start >= before.identity[2]


def _direct_default_title(home: Path, target: DesktopTarget, rollout: Path, thread: dict[str, Any]) -> Optional[str]:
    problem = DesktopTaskError("rollout_unverified", "The app server did not establish a safe, unnamed rollout to materialize.")
    try:
        with _desktop_parent_fd(home, rollout) as parent:
            info = os.stat(rollout.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise problem from exc
    if info is not None:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise problem
        return None
    if "name" not in thread or thread["name"] is not None:
        raise problem
    with open_ro_sqlite_snapshot(home / "state_5.sqlite") as connection:
        _direct_catalog(connection, target)
        persisted = connection.execute("SELECT 1 FROM threads WHERE id COLLATE NOCASE = ? LIMIT 1", (thread["id"],)).fetchone()
    if persisted is not None:
        raise problem
    return "New chat"


def _direct_created_row(
    home: Path, target: DesktopTarget, thread: str, rollout: Path, name: Optional[str] = None, *, read_settings: bool = False,
) -> dict[str, Any]:
    with open_ro_sqlite_snapshot(home / "state_5.sqlite") as connection:
        columns, owners = _direct_catalog(connection, target)
        membership = "project_id" if "project_id" in columns else "NULL"
        settings_columns = [key for key in _DIRECT_SETTING_FIELDS if read_settings and key in columns]
        projection = ", ".join([membership, *settings_columns])
        rows = connection.execute(
            f"SELECT archived, source, originator, cwd, rollout_path, attached_thread_parent_id, name, title, {projection} "
            "FROM threads WHERE id COLLATE BINARY = ?", (thread,),
        ).fetchall()
        history = _thread_history_from_snapshot(connection, thread) if "history_mode" in columns else None
    if len(rows) != 1:
        raise DesktopTaskError("thread_unverified", "The app-server UUID does not identify one thread in the Desktop catalog.")
    archived, source, originator, cwd, recorded, parent, stored_name, title, project, *settings_values = rows[0]
    if (type(archived) is not int or archived != 0 or source != "vscode"
            or originator not in DESKTOP_ORIGINATORS or parent is not None or _canonical_desktop_path(cwd) != target.root):
        raise DesktopTaskError("thread_unverified", "The catalog does not confirm a local, unarchived Desktop chat at the selected root.")
    if target.project_id is not None and project != target.project_id and not (project is None and owners == {target.project_id}):
        raise DesktopTaskError("root_mismatch", "The created chat could not be attributed to the selected Desktop project.")
    if _rollout_in_sessions(home, recorded) != rollout:
        raise DesktopTaskError("rollout_unverified", "The catalog rollout differs from the app-server rollout.")
    if name is not None and stored_name != name:
        raise DesktopTaskError("title_unverified", "The Desktop catalog does not confirm the requested chat title.")
    _direct_session_file(home, rollout, thread, catalog=_RolloutCatalog(home, thread, checked=True, history=history))
    return {"id": thread, "rollout_path": str(rollout), "name": stored_name if isinstance(stored_name, str) else None,
            "title": title if isinstance(title, str) else None, **dict(zip(settings_columns, settings_values))}


def _direct_writer_state(home: Path, thread: str) -> str:
    locks = home / "thread-writer-locks"
    try:
        if _check_path_type(locks, directory=True):
            _check_path_type(locks / f"{thread}.lock", directory=False)
        return writer_lock_state(home, thread)
    except (OSError, ValueError):
        return "probe_failed"


def _direct_idle(home: Path, thread: str) -> None:
    if _direct_writer_state(home, thread) != "idle":
        raise DesktopTaskError("target_busy", "Switch away from this chat in Desktop and wait for its writer to become idle.")


def _direct_archived_rollout(
    home: Path, original: Path, row: _DesktopThreadRollout, *, require_relocated: bool = False,
    compressed_deadline: Optional[float] = None,
) -> None:
    value = row.path
    if _rollout_in_sessions(home, value) == original:
        folder = home / "archived_sessions"
        # A catalog can retain its original recording path after the rollout is moved.
        paths = {folder / original.name, folder / original.relative_to(home / "sessions")}
        if not require_relocated:
            paths.add(original)
        candidates = [path for path in paths if _reconcile_identity(path) is not None or _compressed_twin(path) is not None]
    else:
        path = _rollout_in_sessions(home, value, archived=True)
        candidates = [path] if (path is not None and path.name == original.name
                                and _reconcile_identity(original) is None and _compressed_twin(original) is None) else []
    if len(candidates) != 1:
        if not candidates and _catalog_uses_pagination(row.catalog.history):
            _resolve_rollout_path(home, row.catalog.thread, value, catalog=row.catalog)
        raise DesktopTaskError("rollout_unverified", "The archived catalog row does not identify one exact rollout.")
    _direct_session_file(home, candidates[0], row.catalog.thread, catalog=row.catalog,
                         compressed_deadline=compressed_deadline)


def _direct_archive_binding_row(
    root: Path, home: Path, state: dict[str, Any], *, self_archive: bool = False,
) -> _DesktopThreadRollout:
    thread = state.get("thread_id")
    row = _relay_thread_row(home, state, exact=True, require_archive_timestamp=self_archive, verify_history=True)
    _assert_unique_thread_binding(root, state["project"], str(home), thread)
    workspace = _canonical_desktop_path(state.get("repo_path"))
    if workspace is None or _within_existing_path(Path(workspace), root):
        raise DesktopTaskError("binding_mismatch", "The binding does not identify an exact workspace outside the bridge runtime.")
    return row


def _direct_archive_row(
    root: Path, home: Path, state: dict[str, Any], *, require_queue_db: bool = True, check_subtree: bool = False,
    compressed_deadline: Optional[float] = None,
) -> int:
    thread = state["thread_id"]
    row = _direct_archive_binding_row(root, home, state)
    _direct_archive_rollout(home, state, row, compressed_deadline=compressed_deadline)
    if check_subtree and row.archived == 0:
        _assert_direct_archive_subtree(root, state["project"], home, thread)
    if require_queue_db:
        _require_empty_relay_queue(home, thread)
    else:
        readable, items = get_queued_items_for_thread(home, thread)
        if not readable or items:
            raise DesktopTaskError("queue_busy", "The new chat's queue could not be confirmed empty.")
    _direct_idle(home, thread)
    return row.archived


def _direct_archive_rollout(
    home: Path, state: dict[str, Any], row: _DesktopThreadRollout, *, compressed_deadline: Optional[float] = None,
) -> None:
    archived, value = row.archived, row.path
    thread = state["thread_id"]
    original = _rollout_in_sessions(home, state.get("rollout_path"))
    already_relocated = _rollout_in_sessions(home, state.get("rollout_path"), archived=True)
    if archived == 1 and already_relocated is not None and _rollout_in_sessions(home, value, archived=True) == already_relocated:
        _direct_session_file(home, already_relocated, thread, catalog=row.catalog, compressed_deadline=compressed_deadline)
    elif original is None:
        raise DesktopTaskError("rollout_unverified", "The binding has no safe Desktop sessions rollout.")
    elif archived == 1:
        _direct_archived_rollout(home, original, row, compressed_deadline=compressed_deadline)
    elif _rollout_in_sessions(home, value) == original:
        _direct_session_file(home, original, thread, catalog=row.catalog, compressed_deadline=compressed_deadline)
    else:
        raise DesktopTaskError("rollout_unverified", "The catalog rollout differs from the bound Desktop rollout.")


def _assert_direct_archive_subtree(
    root: Path, project: str, home: Path, thread: str, *, require_lineage: bool = False,
) -> None:
    protected = {}
    for state in _namespace_states(root):
        if state["project"] != project:
            identity = _binding_identity(state.get("codex_home"), state.get("thread_id"))
            if identity is not None and identity[0] == str(home):
                protected[identity[1]] = state["project"]
    if not protected and not require_lineage:
        return
    problem = DesktopTaskError("archive_scope_unverified", "Desktop's native archive subtree could not be verified.")
    try:
        with open_ro_sqlite_snapshot(home / "state_5.sqlite") as connection:
            if not _SELF_ARCHIVE_LINEAGE_COLUMNS <= _table_columns(connection, "thread_spawn_edges"):
                raise problem
            rows = connection.execute(
                "WITH RECURSIVE descendants(id) AS ("
                "SELECT child_thread_id FROM thread_spawn_edges WHERE parent_thread_id COLLATE NOCASE = ? "
                "UNION SELECT edge.child_thread_id FROM thread_spawn_edges AS edge "
                "JOIN descendants ON edge.parent_thread_id COLLATE NOCASE = descendants.id) SELECT id FROM descendants",
                (thread.lower(),),
            ).fetchall()
    except (SQLiteSnapshotError, sqlite3.Error) as exc:
        raise problem from exc
    for (descendant,) in rows:
        if not _is_uuid(descendant):
            raise problem
        other = protected.get(descendant.lower())
        if other is not None:
            raise DesktopTaskError("archive_descendant_bound", f"A spawned descendant is separately bound to {other!r}.",
                                   descendant_project=other)


def _write_direct_state(root: Path, project: str, state: dict[str, Any], deadline: Optional[float]) -> Path:
    path = project_dir(root, project) / "state.json"
    before_publish = (lambda: _direct_remaining(deadline)) if deadline is not None else None
    try:
        return _write_state_unlocked(root, project, state, before_publish)
    except _DirectoryDurabilityError as exc:
        if _read_state_unlocked(root, project) != state:
            raise
        try:
            if deadline is not None:
                _direct_remaining(deadline)
            _sync_directory_chain(path.parent)
        except (OSError, DesktopTaskError) as retry:
            raise DesktopTaskError("durability_unconfirmed", str(exc), state_file=str(path), bound=state["bound"],
                                   binding_durable=False) from retry
        return path


def _direct_options(args: argparse.Namespace, action: str) -> tuple[float, dict[str, Any]]:
    if args.resume_relay or (action == "create" and (args.via is not None or args.open or args.wait or any(
        getattr(args, key) is not None for key in ("attach_thread", "request_id", "created_after")
    ))):
        raise DesktopTaskError("invalid_options", "--direct cannot be combined with launcher, interactive, or attach options.")
    settings = {key: getattr(args, key) for key in ("model", "thinking", "title")
                if action == "create" and getattr(args, key) is not None}
    try:
        _validate_launch_overrides(settings)
    except ValueError as exc:
        raise DesktopTaskError("invalid_options", str(exc)) from exc
    _relay_create_options({"title": settings["title"]} if "title" in settings else {})
    title = settings.get("title")
    if title is not None and title != title.strip():
        raise DesktopTaskError("invalid_options", "--title cannot start or end with whitespace in direct mode.")
    try:
        timeout = float(args.timeout) if args.timeout is not None else 30.0
    except ValueError as exc:
        raise DesktopTaskError("invalid_options", "--timeout must be a finite positive duration.") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise DesktopTaskError("invalid_options", "--timeout must be a finite positive duration.")
    return timeout, settings


def _select_direct_binary(home: Path, deadline: float, receipt: dict[str, Any]) -> Path:
    try:
        binary, _ = _discover_codex_binary()
    except FileNotFoundError as exc:
        raise DesktopTaskError("app_server_unavailable", str(exc)) from exc
    scratch_parent = _sqlite_snapshot_parent(home / "state_5.sqlite")
    with tempfile.TemporaryDirectory(prefix="codex-bridge-cli-", dir=scratch_parent) as scratch:
        try:
            supported = _probe_app_server(binary, scratch, timeout=min(2.0, _direct_remaining(deadline)))
        except _UnverifiedProbeCleanup as exc:
            receipt.update(exc.fields)
            supported = False
    _direct_remaining(deadline)
    if not supported:
        raise DesktopTaskError("app_server_unavailable", "The selected Codex CLI does not advertise app-server --stdio.")
    return binary


def _activate_direct_chat(bundle: Path, home: Path, thread: str, url: str, deadline: float) -> None:
    try:
        result = subprocess.run(
            ["/usr/bin/open", "-g", "-a", str(bundle), url], timeout=min(5.0, _direct_remaining(deadline)),
            check=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DesktopTaskError("launch_failed", "Desktop could not be opened in the background.") from exc
    if result.returncode != 0:
        raise DesktopTaskError("launch_failed", "Desktop rejected the background launch.")
    while True:
        _direct_remaining(deadline)
        writer = writer_lock_state(home, thread)
        remaining = _direct_remaining(deadline)
        if writer == "active":
            return
        time.sleep(min(0.05, remaining))


def _warn_direct(receipt: dict[str, Any], warning: str) -> None:
    if warning not in receipt["warnings"]:
        receipt["warnings"].append(warning)


def _is_direct_setting_text(value: Any) -> bool:
    return isinstance(value, str) and re.search(r"[\ud800-\udfff]", value) is None


def _observed_direct_settings(source: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Optional[str]]:
    observed = {}
    for key in _DIRECT_SETTING_FIELDS:
        if key not in source:
            continue
        value = source[key]
        if value is None or (_is_direct_setting_text(value) and (key != "model" or value)):
            observed[key] = value
        else:
            _warn_direct(receipt, "desktop_settings_unverified")
    return observed


def _readback_direct_settings(
    home: Path, expected_state: tuple[int, int], requested: dict[str, Any],
    before: Optional[_DirectSettingsBoundary], deadline: float, receipt: dict[str, Any],
) -> None:
    thread = receipt["thread_id"]
    catalog = {}
    applied = {}
    applied_at_activation = False
    try:
        _direct_remaining(deadline)
        catalog = _direct_catalog_settings(home, thread, expected_state)
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        _warn_direct(receipt, "desktop_settings_unverified")
    try:
        applied, applied_at_activation = _direct_rollout_settings(home, Path(receipt["rollout_path"]), thread, before, deadline)
    except (OSError, RuntimeError, ValueError):
        _warn_direct(receipt, "desktop_settings_unverified")

    catalog = _observed_direct_settings(catalog, receipt)
    applied = _observed_direct_settings(applied, receipt)
    if applied.get("model") is None:
        applied.pop("model", None)
    # A settings event written by Desktop takes precedence. The bridge's own
    # resume event can fill fields absent from the catalog's post-activation view.
    observed = catalog | applied if applied_at_activation else applied | catalog

    expected_effort = receipt["reasoning_effort"]
    if "reasoning_effort" in observed:
        effort = observed["reasoning_effort"]
        receipt["reasoning_effort"] = effort
        if expected_effort is not None and effort != expected_effort:
            receipt["requested_reasoning_effort"] = expected_effort
            _warn_direct(receipt, "desktop_reasoning_effort_mismatch")
    elif expected_effort is not None:
        _warn_direct(receipt, "desktop_settings_unverified")

    model = observed.get("model")
    if model is not None:
        if model != receipt["model"]:
            receipt["requested_model"] = receipt["model"]
            receipt["model"] = model
            _warn_direct(receipt, "desktop_model_mismatch")
    elif "model" in requested:
        _warn_direct(receipt, "desktop_model_unconfirmed")


def _archive_mismatched_chat(
    root: Path, project: str, home: Path, binary: Path, target: DesktopTarget, info: dict[str, Any],
    expected_state: tuple[int, int], deadline: float, receipt: dict[str, Any],
) -> None:
    victim = {"project": project, "thread_id": info["id"], "repo_path": target.root,
              "rollout_path": info["rollout_path"], "codex_home": str(home)}
    with _direct_app_server(binary, home, deadline, receipt) as server:
        _direct_created_row(home, target, info["id"], Path(info["rollout_path"]))
        if _direct_archive_row(root, home, victim, require_queue_db=False, check_subtree=True) != 0:
            raise DesktopTaskError("archive_unconfirmed", "The mismatched chat changed before cleanup.")
        _prove_app_server_state_db(server.child, home, expected_state, deadline, receipt)
        server.request("thread/archive", {"threadId": info["id"]})
    archived = _direct_archive_row(root, home, victim, require_queue_db=False)
    _assert_direct_state_db(home, expected_state)
    if archived != 1:
        raise DesktopTaskError("archive_unconfirmed", "Desktop did not confirm cleanup of the mismatched chat.")


def _direct_settings_mismatch(settings: dict[str, Any], model: Any, effort: Any) -> Optional[DesktopTaskError]:
    for key, observed in (("model", model), ("thinking", effort)):
        if key in settings and settings[key] != observed:
            return DesktopTaskError("settings_mismatch", f"The new chat did not confirm the requested --{key} setting.")
    return None


def _record_direct_effective(receipt: dict[str, Any], model: Any, effort: Any) -> None:
    receipt["settings"]["effective"] = {
        "model": model if _is_direct_setting_text(model) and model else None,
        "thinking": effort if _is_direct_setting_text(effort) else None,
    }


def _validate_direct_settings(model: Any, effort: Any) -> None:
    if not _is_direct_setting_text(model) or not model or effort is not None and not _is_direct_setting_text(effort):
        raise DesktopTaskError("app_server_protocol", "The app server did not return the effective model settings.")


def _persist_direct_settings(
    server: _DesktopAppServer, home: Path, thread: str, model: str, effort: Optional[str],
    expected_state: tuple[int, int], deadline: float, receipt: dict[str, Any],
) -> tuple[str, Optional[str]]:
    # Resume on the same server with overrides to persist settings without a model turn.
    params: dict[str, Any] = {"threadId": thread, "model": model}
    if effort is not None:
        params["config"] = {"model_reasoning_effort": effort}
    try:
        _prove_app_server_state_db(server.child, home, expected_state, deadline, receipt)
        server.request("thread/unsubscribe", {"threadId": thread})
        _prove_app_server_state_db(server.child, home, expected_state, deadline, receipt)
        resumed = server.request("thread/resume", params)
    except _AppServerRPCError as exc:
        if exc.code != -32601:
            raise
        _warn_direct(receipt, "direct_settings_persistence_unsupported")
        return model, effort

    model, effort = resumed.get("model"), resumed.get("reasoningEffort")
    _validate_direct_settings(model, effort)
    return model, effort


def _create_direct_chat(
    root: Path, project: str, home: Path, target: DesktopTarget, settings: dict[str, Any],
    deadline: float, receipt: dict[str, Any],
) -> tuple[int, int]:
    existing = _binding_slot(root, project, home, target, None)
    expected_state = _direct_state_db_identity(home)
    with open_ro_sqlite_snapshot(home / "state_5.sqlite") as connection:
        _direct_catalog(connection, target)
    _assert_direct_state_db(home, expected_state)
    binary = _select_direct_binary(home, deadline, receipt)
    params = {"cwd": target.root, "ephemeral": False}
    if "model" in settings:
        params["model"] = settings["model"]
    if "thinking" in settings:
        params["config"] = {"model_reasoning_effort": settings["thinking"]}
    name = settings.get("title")
    if name is not None:
        receipt["requested_title"] = name
    problem: Optional[DesktopTaskError] = None

    def record_submission() -> None:
        receipt.update(status="recovery_required")
        receipt["settings"]["requested"] = {key: settings.get(key) for key in _CODEX_CONFIG_KEYS}

    try:
        with _direct_app_server(binary, home, deadline, receipt) as server:
            with open_ro_sqlite_snapshot(home / "state_5.sqlite") as connection:
                _direct_catalog(connection, target)
                baseline = {row[0].lower() for row in connection.execute("SELECT id FROM threads") if _is_uuid(row[0])}
            _prove_app_server_state_db(server.child, home, expected_state, deadline, receipt)
            result = server.request("thread/start", params, on_send=record_submission)
            thread = result.get("thread")
            thread_id = thread.get("id") if isinstance(thread, dict) else None
            if not _is_uuid(thread_id) or thread_id.lower() in baseline:
                raise DesktopTaskError("thread_unverified", "The app server did not return a new, exact Desktop UUID.")
            url = f"codex://threads/{thread_id}"
            receipt.update(thread_id=thread_id, thread_url=url)
            rollout = _rollout_in_sessions(home, thread.get("path"))
            if rollout is None:
                raise DesktopTaskError("rollout_unverified", "The app-server rollout is outside the local Desktop sessions.")
            receipt["rollout_path"] = str(rollout)
            if (_canonical_desktop_path(thread.get("cwd")) != target.root
                    or "cwd" in result and _canonical_desktop_path(result["cwd"]) != target.root):
                raise DesktopTaskError("thread_unverified", "The app server did not confirm the selected Desktop workspace.")
            model, effort = result.get("model"), result.get("reasoningEffort")
            _record_direct_effective(receipt, model, effort)
            problem = _direct_settings_mismatch(settings, model, effort)
            if problem is None:
                _validate_direct_settings(model, effort)
                if os.path.lexists(rollout) or _compressed_twin(rollout) is not None:
                    _direct_session_file(home, rollout, thread_id)
                if name is None:
                    name = _direct_default_title(home, target, rollout, thread)
                if name is not None:
                    _prove_app_server_state_db(server.child, home, expected_state, deadline, receipt)
                    server.request("thread/name/set", {"threadId": thread_id, "name": name})
                if effort is not None or "model" in settings:
                    catalog = _direct_created_row(home, target, thread_id, rollout, name, read_settings=True)
                    if catalog.get("model") != model or (effort is not None and catalog.get("reasoning_effort") != effort):
                        model, effort = _persist_direct_settings(
                            server, home, thread_id, model, effort, expected_state, deadline, receipt,
                        )
                        _record_direct_effective(receipt, model, effort)
                        problem = _direct_settings_mismatch(settings, model, effort)
    except DesktopTaskError as exc:
        if problem is None or exc.reason != "app_server_shutdown":
            raise
        receipt.update(cleanup="unconfirmed", cleanup_reason=exc.reason)
        raise problem from exc

    if problem is not None:
        try:
            info = _direct_created_row(home, target, thread_id, rollout)
            _assert_direct_state_db(home, expected_state)
            _archive_mismatched_chat(root, project, home, binary, target, info, expected_state, deadline, receipt)
        except (SQLiteSnapshotError, sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
            receipt.update(cleanup="unconfirmed", cleanup_reason=getattr(exc, "reason", getattr(exc, "code", "unsafe_or_unavailable")))
            raise problem from exc
        receipt.update(status="rejected", cleanup="archived", bound=False)
        raise problem

    info = _direct_created_row(home, target, thread_id, rollout, name)
    _assert_direct_state_db(home, expected_state)
    saved, _ = _save_binding(root, project, home, target.root, info, existing, deadline=deadline, direct_binary=binary)
    receipt.update(status="bound_pending_activation", bound=True, state_file=str(saved), model=model,
                   reasoning_effort=effort, activation="pending", desktop_lock_active=False)
    if name is not None:
        receipt["effective_title"] = info["name"]
    return expected_state


def _close_self_archive_turn(
    open_turns: set[Optional[str]] | dict[Optional[str], tuple[Optional[str], Optional[str]]], event: str, turn: Any,
) -> Optional[str]:
    if turn is None:
        if len(open_turns) != 1:
            raise ValueError("The Desktop terminal has no unique open turn.")
        if event == "turn_aborted":
            turn = next(iter(open_turns))
    elif not isinstance(turn, str) or not turn:
        raise ValueError("Cannot identify the terminal Desktop turn.")
    if turn not in open_turns:
        raise ValueError("The Desktop terminal has no matching open turn.")
    if isinstance(open_turns, set):
        open_turns.remove(turn)
    else:
        del open_turns[turn]
    return turn


def _active_turn_attach_command(project: str) -> str:
    separator = "=" if project.startswith("-") else " "
    return f"bridge.py watch --project{separator}{shlex.quote(project)} --attach-active --json"


def _self_archive_rollout_snapshot(
    home: Path, path: Path, catalog: _RolloutCatalog, deadline: float, *, project: Optional[str] = None,
) -> tuple[int, int, int, int, int]:
    problem = DesktopTaskError("rollout_unverified", "The exact Desktop rollout could not prove a settled turn history.")
    open_turns: dict[Optional[str], tuple[Optional[str], Optional[str]]] = {}
    try:
        with _open_direct_rollout(home, path, catalog.thread, catalog=catalog) as stream:
            identity = _file_identity(os.fstat(stream.fileno()))
            _direct_session_meta(stream, catalog.thread)
            while stream.tell() < identity[2]:
                _direct_remaining(deadline)
                kind, payload, timestamp = _direct_rollout_record(stream.readline(APP_SERVER_LINE_LIMIT + 1))
                if kind == "session_meta" and payload.get("id") != catalog.thread:
                    raise problem
                if kind != "event_msg":
                    continue
                event = payload.get("type")
                if not isinstance(event, str):
                    raise problem
                event = _ROLLOUT_EVENT_ALIASES.get(event, event)
                if event not in ("task_started", "task_complete", "turn_aborted"):
                    continue
                turn = payload.get("turn_id")
                if event == "task_started":
                    if (turn is not None and (not _is_direct_setting_text(turn) or not turn)) or turn in open_turns:
                        raise problem
                    started_at = _rollout_timestamp(timestamp, payload.get("started_at"))
                    open_turns[turn] = started_at, _rollout_turn_trigger(payload)
                else:
                    _close_self_archive_turn(open_turns, event, turn)
            if (stream.tell() != identity[2] or identity != _file_identity(os.fstat(stream.fileno()))
                    or identity != _direct_rollout_identity(home, path)):
                raise problem
    except (OSError, ValueError, RecursionError) as exc:
        raise problem from exc
    if open_turns:
        turn = next(reversed(open_turns))
        started_at, trigger = open_turns[turn]
        facts = [f"count={len(open_turns)}"]
        for key, value in (("id", turn), ("started_at", started_at), ("trigger", trigger)):
            if value is not None:
                facts.append(f"{key}={value!r}")
        detail = f"The Desktop rollout has an open turn ({', '.join(facts)})."
        fields = {}
        if project is not None:
            attach = _active_turn_attach_command(project)
            detail += f" Use `{attach}` to follow the existing turn."
            fields["attach_command"] = attach
        raise DesktopTaskError("turn_in_progress", detail, active_turn_count=len(open_turns), active_turn_id=turn,
                               active_turn_started_at=started_at, active_turn_trigger=trigger, **fields)
    return identity


def _assert_self_archive_snapshot(
    home: Path, rollout: Path, identity: tuple[int, int, int, int, int], catalog: _RolloutCatalog,
) -> None:
    try:
        with _open_direct_rollout(home, rollout, catalog.thread, catalog=catalog) as stream:
            if _file_identity(os.fstat(stream.fileno())) == identity == _direct_rollout_identity(home, rollout):
                return
    except (OSError, ValueError):
        pass
    raise DesktopTaskError("rollout_unverified", "The Desktop rollout changed before self-archive.")


def _self_archive_marker(request_id: str) -> str:
    return f"[CODEX-BRIDGE-ARCHIVE:{request_id}] Archive this Codex Desktop chat."


def _self_archive_prompt(thread: str, request_id: str) -> str:
    program = _desktop_relay_program({"action": "archive", "request_id": request_id, "target": {"thread_id": thread}})
    return (
        _self_archive_marker(request_id) + "\n"
        "Run only the exact program below in a single `functions.exec` call. Do not inspect files, edit code, "
        "run shell commands, run preflight exec probes, call other tools, or repeat the call. "
        "If the call returns, end the turn after the structured result.\n\n"
        "```javascript\n" + program + "```\n"
    )


@dataclass(frozen=True)
class _SelfArchiveSnapshot:
    identity: tuple[int, int, int, int, int]
    digest: bytes
    completion: Optional[tuple[str, int]]


@dataclass
class _SelfArchiveTail:
    identity: tuple[int, int, int, int, int]
    marker: str
    offset: int
    cwd: str
    snapshot: Optional[_SelfArchiveSnapshot] = None
    usable: bool = True

    def completed(self, home: Path, path: Path, deadline: float, catalog: _RolloutCatalog) -> Optional[tuple[str, int]]:
        if not self.usable:
            return None
        try:
            with _open_direct_rollout(home, path, catalog.thread, catalog=catalog) as stream:
                fd = stream.fileno()
                observed = _file_identity(os.fstat(fd))
                previous_end = self.snapshot.identity[2] if self.snapshot is not None else self.offset
                if observed[:2] != self.identity[:2] or observed[2] < previous_end:
                    raise ValueError("The rollout changed identity or was truncated.")
                snapshot = self.snapshot
                if snapshot is None or snapshot.identity != observed:
                    snapshot = self._read_snapshot(stream, observed, previous_end, deadline)
                if (snapshot is not None and observed == _file_identity(os.fstat(fd))
                        and observed == _direct_rollout_identity(home, path)):
                    self.snapshot = snapshot
                    return snapshot.completion
        except FileNotFoundError:
            pass  # Desktop may be moving the rollout.
        except (OSError, ValueError, RecursionError):
            self.usable = False  # Only the authoritative storage readback can decide now.
        return None

    def _read_snapshot(
        self, stream: BinaryIO, identity: tuple[int, int, int, int, int], previous_end: int, deadline: float,
    ) -> Optional[_SelfArchiveSnapshot]:
        evidence = _SelfArchiveEvidence(self.marker, self.cwd)
        digest = hashlib.sha256()
        stream.seek(self.offset)
        offset = self.offset
        while offset < identity[2]:
            _direct_remaining(deadline)
            line = stream.readline(min(APP_SERVER_LINE_LIMIT + 1, identity[2] - offset))
            if len(line) <= APP_SERVER_LINE_LIMIT and not line.endswith(b"\n"):
                return None  # A writer can still finish this record.
            end = offset + len(line)
            kind, payload, _ = _direct_rollout_record(line)
            digest.update(line)
            if self.snapshot is not None and offset < previous_end <= end:
                if end != previous_end or digest.digest() != self.snapshot.digest:
                    raise ValueError("The previously observed rollout prefix changed.")
            evidence.observe(kind, payload, end)
            offset = end
        completion = evidence.completion
        if (evidence.open_turns or not evidence.request_closed
                or (completion is not None and evidence.queue_eligibility.get(completion[0]) is False)):
            completion = None
        return _SelfArchiveSnapshot(identity, digest.digest(), completion)


@dataclass
class _SelfArchiveEvidence:
    marker: str
    cwd: str
    open_turns: set[Optional[str]] = field(default_factory=set)
    queue_eligibility: dict[str, bool] = field(default_factory=dict)
    request_turn: Optional[str] = None
    request_marker: Optional[Literal["keyed", "inferred"]] = None
    request_closed: bool = False
    completion: Optional[tuple[str, int]] = None

    def _claim_request_turn(self, turn: str, marker: Optional[Literal["keyed", "inferred"]]) -> None:
        if self.request_closed or (self.request_turn is not None and self.request_turn != turn):
            raise ValueError("The self-archive request has a conflicting or closed turn claim.")
        self.request_turn = turn
        if self.request_marker != "keyed":
            self.request_marker = marker

    def _observe_user(self, message: Any, turn: Any) -> None:
        keyed = isinstance(turn, str) and bool(turn)
        if _first_line(message) == self.marker:
            if keyed:
                self._claim_request_turn(turn, "keyed")
            elif turn is not None:
                raise ValueError("The self-archive request has an invalid turn ID.")
            else:
                if len(self.open_turns) != 1 or None in self.open_turns:
                    raise ValueError("The unkeyed self-archive request has no unique keyed open turn.")
                sole = next(iter(self.open_turns))
                self._claim_request_turn(sole, "inferred" if self.queue_eligibility.get(sole) is True else None)
        elif keyed:
            self.queue_eligibility[turn] = False
        else:
            # A competing message may belong to the keyed owner before its start is recorded.
            pending = None if self.request_closed else self.request_turn
            for active in self.open_turns | {pending}:
                if active is not None:
                    self.queue_eligibility[active] = False

    def _observe_response_user(self, payload: dict[str, Any]) -> None:
        metadata = payload.get("internal_chat_message_metadata_passthrough")
        turn = metadata.get("turn_id") if isinstance(metadata, dict) else None
        kinds = metadata.get("content_item_kinds") if isinstance(metadata, dict) else None
        content = payload.get("content")
        message = None
        if metadata is None or isinstance(metadata, dict):
            if isinstance(content, str) and kinds in (None, []) and "content_item_metadata" not in (metadata or {}):
                message = content
            elif _desktop_user_text_items(content):
                try:
                    provenance = _desktop_user_provenance(metadata, len(content))
                except ValueError:
                    pass  # Malformed metadata remains competing input.
                else:
                    if (isinstance(turn, str) and turn in self.open_turns and provenance is not None
                            and not any("[CODEX-BRIDGE-ARCHIVE:" in item["text"] for item in content)
                            and _desktop_startup_user_items(content, kinds, provenance, self.cwd, self.marker)):
                        return
                    if _desktop_real_user_items(content, kinds, provenance):
                        message = content[0]["text"]
        keyed = isinstance(turn, str) and bool(turn)
        if message is None and keyed and turn not in self.open_turns:
            # An unattached malformed record can also belong to a currently open turn.
            self._observe_user(None, None)
        self._observe_user(message, turn)

    def observe(self, kind: str, payload: dict[str, Any], offset: int) -> None:
        event = payload.get("type")
        turn = payload.get("turn_id")
        if kind == "response_item" and event == "message" and payload.get("role") == "user":
            self._observe_response_user(payload)
        if kind != "event_msg":
            return
        if not isinstance(event, str):
            raise ValueError("Expected a typed Desktop event.")
        event = _ROLLOUT_EVENT_ALIASES.get(event, event)
        if event == "user_message":
            self._observe_user(payload.get("message"), turn)
        elif event == "item_completed":
            message = _completed_user_message(payload)
            if message is not None:
                self._observe_user(*message)
        elif event == "task_started":
            if (turn is not None and (not isinstance(turn, str) or not turn)) or turn in self.open_turns:
                raise ValueError("Cannot identify the open Desktop turns.")
            if self.request_closed and self.request_turn == turn:
                raise ValueError("The claimed self-archive turn was reopened.")
            # Keep the ownership claim when a new start invalidates sole-turn proof.
            if self.request_marker == "inferred":
                self.request_marker = None
            self.open_turns.add(turn)
            if turn is not None and "turn_attribution" in payload:
                attribution = payload["turn_attribution"]
                is_queue = isinstance(attribution, dict) and attribution.get("turn_trigger") == "queue"
                self.queue_eligibility.setdefault(turn, is_queue)
        elif event in ("task_complete", "turn_aborted"):
            turn = _close_self_archive_turn(self.open_turns, event, turn)
            if turn is not None:
                eligible = self.queue_eligibility.pop(turn, None)
                if turn == self.request_turn:
                    matched = eligible is not False and (
                        self.request_marker == "keyed" or (eligible is True and self.request_marker == "inferred")
                    )
                    self.request_closed = True
                    self.request_marker = None
                    if matched and event == "task_complete":
                        self.completion = (turn, offset)


def _confirm_self_archive(home: Path, original: Path, row: _DesktopThreadRollout) -> None:
    _direct_idle(home, row.catalog.thread)
    _direct_archived_rollout(home, original, row, require_relocated=True)
    problem = DesktopTaskError("rollout_unverified", "The self-archived rollout must leave the active sessions directory.")
    try:
        _direct_rollout_identity(home, original)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise problem from exc
    else:
        raise problem


def _wait_self_archive(
    child: subprocess.Popen, home: Path, state: dict[str, Any], expected_state: tuple[int, int],
    original: Path, tail: _SelfArchiveTail, deadline: float,
) -> None:
    try:
        result = child.wait(timeout=_direct_remaining(deadline))
    except subprocess.TimeoutExpired as exc:
        raise DesktopTaskError("timeout", "The self-archive queue command timed out.") from exc
    if result != 0:
        raise DesktopTaskError("queue_failed", f"The self-archive queue command exited with status {result}.")
    settling: Optional[tuple[tuple[str, int], float]] = None
    while True:
        _direct_remaining(deadline)
        _assert_direct_state_db(home, expected_state)
        try:
            row = _relay_thread_row(home, state, exact=True, require_archive_timestamp=True, verify_history=True)
            if row.archived == 1:
                _confirm_self_archive(home, original, row)
                _assert_direct_state_db(home, expected_state)
                return
            completion = tail.completed(home, original, deadline, row.catalog)
            now = time.monotonic()
            if completion is None:
                settling = None
            elif settling is None or completion != settling[0]:
                settling = (completion, now)
            elif now - settling[1] >= 0.2:
                _assert_direct_state_db(home, expected_state)
                current = _relay_thread_row(home, state, exact=True, require_archive_timestamp=True, verify_history=True)
                if current.archived == 0 and tail.completed(home, original, deadline, current.catalog) == completion:
                    break
                settling = None
        except SQLiteSnapshotError as exc:
            if exc.code != "snapshot_busy":
                raise
            settling = None
        except DesktopTaskError as exc:
            if exc.reason not in ("archive_unconfirmed", "rollout_unverified", "target_busy"):
                raise
            settling = None
        time.sleep(min(0.05, _direct_remaining(deadline)))
    raise DesktopTaskError("archive_unconfirmed", "The self-archive turn completed without archiving the bound chat.")


def _direct_archive_preflight(
    root: Path, home: Path, state: dict[str, Any], deadline: float,
) -> tuple[tuple[int, int], _DesktopThreadRollout]:
    expected_state = _direct_state_db_identity(home)
    row = _direct_archive_binding_row(root, home, state)
    _direct_archive_rollout(home, state, row, compressed_deadline=deadline)
    _require_empty_relay_queue(home, state["thread_id"])
    _assert_direct_state_db(home, expected_state)
    return expected_state, row


def _verify_self_archive_scope(root: Path, home: Path, state: dict[str, Any], original: Path) -> _RolloutCatalog:
    row = _direct_archive_binding_row(root, home, state, self_archive=True)
    if row.archived != 0 or _rollout_in_sessions(home, row.path) != original:
        raise DesktopTaskError("binding_mismatch", "The catalog row changed before self-archive.")
    _require_empty_relay_queue(home, state["thread_id"])
    _assert_direct_archive_subtree(root, state["project"], home, state["thread_id"], require_lineage=True)
    return row.catalog


def _archive_direct_chat(root: Path, project: str, home: Path, deadline: float, receipt: dict[str, Any]) -> None:
    with contextlib.ExitStack() as project_lock:
        with _namespace_lock(root, nonblocking=True):
            project_lock.enter_context(_binding_command_lock(root, project))
            _direct_remaining(deadline)
            state = _relay_target_state(root, project)
            if not state["bound"]:
                raise DesktopTaskError("unbound", "This bridge project has no Desktop chat binding.")
            thread = state["thread_id"]
            target = DesktopTarget(_canonical_desktop_path(state.get("repo_path")) or "")
            state = _binding_slot(root, project, home, target, thread)
            expected_state, row = _direct_archive_preflight(root, home, state, deadline)
            receipt.update(bound=True, thread_id=thread, thread_url=f"codex://threads/{thread}",
                           state_file=str(project_dir(root, project) / "state.json"))

            def recheck_binding() -> None:
                if _binding_slot(root, project, home, target, thread) != state:
                    raise DesktopTaskError("binding_mismatch", "The bound Desktop chat changed during direct archive.")

            def unbind() -> None:
                _assert_direct_state_db(home, expected_state)
                receipt.update(status="recovery_required", desktop_archived=True)
                saved = _write_direct_state(root, project, {**state, **_UNBOUND_FIELDS}, deadline)
                receipt.update(status="archived", bound=False, state_file=str(saved))

            if row.archived == 1:
                receipt.update(archive_path="already_archived")
                _direct_idle(home, thread)
                unbind()
                return

            writer = _direct_writer_state(home, thread)
            if writer == "active":
                original = _rollout_in_sessions(home, row.path)
                if original is None:
                    raise DesktopTaskError("rollout_unverified", "The catalog rollout is outside the active Desktop sessions.")
                identity = _self_archive_rollout_snapshot(home, original, row.catalog, deadline, project=project)
                try:
                    queue_binary, _ = _discover_codex_binary()
                except FileNotFoundError as exc:
                    raise DesktopTaskError("queue_unavailable", str(exc)) from exc
                request_id = secrets.token_hex(16)
                prompt = _self_archive_prompt(thread, request_id)
                queue_argv = [str(queue_binary), "queue", "--thread", thread, "--message", prompt]
                queue_env = dict(os.environ, CODEX_HOME=str(home))
                recheck_binding()
                catalog = _verify_self_archive_scope(root, home, state, original)
                writer = _direct_writer_state(home, thread)
                _assert_direct_state_db(home, expected_state)
                _assert_self_archive_snapshot(home, original, identity, catalog)
            if writer == "idle":
                receipt.update(archive_path="app_server")
                binary = _select_direct_binary(home, deadline, receipt)
                with _direct_app_server(binary, home, deadline, receipt) as server:
                    recheck_binding()
                    if _direct_archive_row(root, home, state, check_subtree=True, compressed_deadline=deadline) == 0:
                        _prove_app_server_state_db(server.child, home, expected_state, deadline, receipt)
                        server.request("thread/archive", {"threadId": thread},
                                       on_send=lambda: receipt.update(status="recovery_required"))
                recheck_binding()
                if _direct_archive_row(root, home, state, compressed_deadline=deadline) != 1:
                    raise DesktopTaskError("archive_unconfirmed", "Desktop did not confirm archived=1 for the exact bound UUID.")
                unbind()
                return
            if writer != "active":
                raise DesktopTaskError("target_busy", "Switch away from this chat in Desktop and wait for its writer to become idle.")
            _direct_remaining(deadline)
            # An interruption inside Popen may occur after the CLI can enqueue the request.
            receipt.update(status="recovery_required", archive_path="self_archive", request_id=request_id)
            child = subprocess.Popen(queue_argv, env=queue_env, start_new_session=True, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            project_lock.callback(_force_reap_cli_process, child)

        # The project remains locked, allowing other projects to use the namespace.
        tail = _SelfArchiveTail(identity, _self_archive_marker(receipt["request_id"]), identity[2], target.root)
        _wait_self_archive(child, home, state, expected_state, original, tail, deadline)
        while True:
            _direct_remaining(deadline)
            with _namespace_lock(root):
                recheck_binding()
                _assert_direct_state_db(home, expected_state)
                try:
                    row = _direct_archive_binding_row(root, home, state, self_archive=True)
                    if row.archived != 1:
                        raise DesktopTaskError("archive_unconfirmed", "Desktop did not confirm archived=1 for the exact bound UUID.")
                    _direct_remaining(deadline)
                    _confirm_self_archive(home, original, row)
                except SQLiteSnapshotError as exc:
                    if exc.code != "snapshot_busy":
                        raise
                else:
                    unbind()
                    return
            time.sleep(min(0.05, _direct_remaining(deadline)))


def _direct_recovery(root: Path, home: Path, receipt: dict[str, Any], action: str) -> dict[str, str]:
    status = shlex.join([sys.executable, "-B", str(SOURCE_FILE), "--bridges-dir", str(root), "--codex-home", str(home),
                         "status", "--project", receipt["project"], "--json"])
    recovery = {"status": status}
    if receipt["status"] == "bound_pending_activation":
        recovery.update(open_chat=shlex.join(["/usr/bin/open", receipt["thread_url"]]),
                        instruction="Open this existing chat and check its writer state. Do not rerun new-task --direct.")
    elif action == "create":
        recovery["instruction"] = "Inspect the exact available evidence in Desktop. Do not rerun new-task --direct."
    elif receipt.get("bound") is False:
        recovery["instruction"] = "Check the visible unbound state before taking any further archive action."
    elif receipt.get("archive_path") == "self_archive":
        recovery["instruction"] = ("The queued request can still execute. Do not resend it, send other work to the target, "
                                   "or bind any spawned descendant while the outcome is unknown. "
                                   "Confirm the exact chat is archived and its writer is idle "
                                   "before rerunning archive --direct to clear the binding.")
    else:
        recovery["instruction"] = ("Confirm that the exact chat appears in Desktop's archived chats, then rerun "
                                   "archive --direct to clear its binding. Do not retry while the archive outcome is unknown.")
    return recovery


def _active_workspace_siblings(
    root: Path, project: str, home: Path, target_root: str, exclude_thread_id: str,
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + _WORKSPACE_SIBLING_BUDGET
    excluded = exclude_thread_id.lower()
    siblings = []
    snapshot = None
    snapshot_attempted = False
    with contextlib.ExitStack() as closer:
        for pdir in _project_paths(root, None, limit=_WORKSPACE_SIBLING_SCAN_LIMIT):
            if len(siblings) >= _WORKSPACE_SIBLING_LIMIT or time.monotonic() >= deadline:
                break
            if pdir.name == project:
                continue
            try:
                _validate_identifier(pdir.name, "project name")
                state = _read_project_state(pdir, byte_limit=APP_SERVER_LINE_LIMIT)
                thread = state.get("thread_id")
                if (state.get("bound") is not True or state["project"] == project
                        or not _is_uuid(thread) or thread.lower() == excluded
                        or _resolve_effective_codex_home(state.get("codex_home")) != home
                        or _canonical_desktop_path(state.get("repo_path")) != target_root):
                    continue
                rollout = _rollout_in_sessions(home, state.get("rollout_path"))
                if rollout is None:
                    continue
                if not snapshot_attempted:
                    snapshot_attempted = True
                    scope = _RELAY_LOCK_DEADLINE.set(deadline)
                    try:
                        snapshot = closer.enter_context(
                            open_ro_sqlite_snapshot(home / "state_5.sqlite", byte_limit=32 * 1024 * 1024),
                        )
                    except SQLiteSnapshotError as exc:
                        if exc.code != "missing":
                            break
                    except (DesktopTaskError, OSError, sqlite3.Error, ValueError):
                        break
                    finally:
                        _RELAY_LOCK_DEADLINE.reset(scope)
                catalog_history = None
                if snapshot is not None:
                    catalog_history = _thread_history_from_snapshot(snapshot, thread, require_archive_status=True)
                if catalog_history and (catalog_history.archived or catalog_history.path is not None
                                        and _rollout_in_sessions(home, str(catalog_history.path)) != rollout):
                    continue
                # Reuse the one snapshot even when none of its rows matched this thread.
                catalog = _RolloutCatalog(home, thread, checked=True, history=catalog_history)
                identity = _direct_rollout_identity(home, rollout)
                with _open_plaintext_rollout(
                    rollout, home, thread, require_header=True, require_current_path=True, catalog=catalog,
                ) as (fd, size, storage):
                    info = os.fstat(fd)
                    if size > _WORKSPACE_SIBLING_ROLLOUT_LIMIT or identity != _file_identity(info) or info.st_nlink != 1:
                        continue
                    history = _check_rollout_turns(fd, size, storage, deadline=deadline, expected_thread=thread)
                    if identity != _file_identity(os.fstat(fd)) or identity != _direct_rollout_identity(home, rollout):
                        continue
                pending_aborts = sum(obj["payload"]["type"] == "turn_aborted" for obj, _ in history.pending)
                if not (history.count > 0 or pending_aborts):
                    continue
                latest = history.latest()
                if latest and latest.turn_id is not None and not _is_direct_setting_text(latest.turn_id):
                    continue
                current = _read_project_state(pdir, byte_limit=APP_SERVER_LINE_LIMIT)
                if any(current.get(key) != state.get(key) for key in (
                    "bound", "thread_id", "codex_home", "repo_path", "rollout_path",
                )):
                    continue
                _relay_wait_budget(deadline, 0.0)
                siblings.append({
                    "project": pdir.name,
                    "thread_id": thread,
                    "active_turn_id": latest.turn_id if latest else None,
                    "active_turn_started_at": latest.started_at if latest else None,
                    "active_turn_count": max(history.count, sum(isinstance(key, str) for key in history.active)),
                    "active_turn_trigger": latest.turn_trigger if latest else None,
                    "attach_command": _active_turn_attach_command(pdir.name),
                })
            except Exception:
                continue  # Advisory only. A bad sibling must not hide other observations.
    return siblings


def _cmd_desktop_direct(args: argparse.Namespace, action: str) -> int:
    mode = "creation_mode" if action == "create" else "archive_mode"
    receipt: dict[str, Any] = {"status": "rejected", "project": args.project, mode: "direct"}
    lock_scope = None
    interrupted_before_send = False
    try:
        timeout, settings = _direct_options(args, action)
        deadline = time.monotonic() + timeout
        lock_scope = _RELAY_LOCK_DEADLINE.set(deadline)
        home = _local_desktop_home(args.codex_home)
        root = _resolve_runtime_root(args.bridges_dir, args.codex_home, migration=False)
        _validate_identifier(args.project, "project name")
        if action == "create":
            config = (_read_bridge_config(root) or {}) if _CODEX_CONFIG_KEYS.keys() - settings.keys() else {}
            sources = {}
            for key in _CODEX_CONFIG_KEYS:
                if key in settings:
                    sources[key] = "cli"
                elif key in config:
                    sources[key] = "bridge_config"
                    settings[key] = config[key]
                else:
                    sources[key] = "codex_config"
            receipt["settings"] = {
                "requested": dict.fromkeys(_CODEX_CONFIG_KEYS),
                "effective": dict.fromkeys(_CODEX_CONFIG_KEYS),
                "source": sources,
            }
            target = _resolve_desktop_target(args, home)
            receipt.update(target=target.json_target(), warnings=list(target.warnings))
            _assert_external_root(root, repo=target.root, codex_home=str(home))
            if _within_existing_path(Path(target.root), root):
                raise DesktopTaskError("root_mismatch", "Select a workspace outside the bridge runtime directory.")
            bundle = _verified_desktop_launcher(home)
        else:
            _assert_no_relay_activity(root, args.project)
            if not _relay_target_state(root, args.project)["bound"]:
                raise DesktopTaskError("unbound", "This bridge project has no Desktop chat binding.")
        try:
            if action == "create":
                with contextlib.ExitStack() as project_lock:
                    with _namespace_lock(root, nonblocking=True):
                        project_lock.enter_context(state_lock(root, args.project, create=True, nonblocking=True))
                        _direct_remaining(deadline)
                        expected_state = _create_direct_chat(root, args.project, home, target, settings, deadline, receipt)
                    # Retain the binding lock while Desktop activates this chat.
                    try:
                        before = _direct_settings_boundary(
                            home, Path(receipt["rollout_path"]), deadline, thread=receipt["thread_id"],
                        )
                    except _RolloutFormatError:
                        raise
                    except (OSError, DesktopTaskError, ValueError):
                        before = None
                        _warn_direct(receipt, "desktop_settings_unverified")
                    _activate_direct_chat(bundle, home, receipt["thread_id"], receipt["thread_url"], deadline)
                    receipt.update(status="bound", activation="active", desktop_lock_active=True)
                    _readback_direct_settings(home, expected_state, settings, before, deadline, receipt)
            else:
                _archive_direct_chat(root, args.project, home, deadline, receipt)
        except BlockingIOError as exc:
            if receipt["status"] != "rejected":
                raise
            raise DesktopTaskError("binding_busy", "Retry after the bridge binding lock is released.") from exc
    except (SQLiteSnapshotError, sqlite3.Error, OSError, RuntimeError, ValueError, KeyboardInterrupt) as exc:
        fields = getattr(exc, "fields", {})
        if isinstance(exc, KeyboardInterrupt) and receipt["status"] == "rejected":
            if receipt.get("process_cleanup") != "unverified" and fields.get("process_cleanup") != "unverified":
                raise
            interrupted_before_send = True
        reason = getattr(exc, "reason", getattr(exc, "code", "interrupted" if isinstance(exc, KeyboardInterrupt) else "unsafe_or_unavailable"))
        if receipt["status"] == "rejected" and reason == "timeout":
            receipt["status"] = "timeout"
        receipt.update(reason=reason, detail=str(exc) or "The direct Desktop command was interrupted.", **fields)
    finally:
        if lock_scope is not None:
            _RELAY_LOCK_DEADLINE.reset(lock_scope)
    if action == "create" and receipt["status"] in ("bound", "bound_pending_activation"):
        # Publish the durable binding outcome even if the optional diagnostic is interrupted.
        with contextlib.suppress(Exception, KeyboardInterrupt):
            siblings = _active_workspace_siblings(root, args.project, home, target.root, receipt["thread_id"])
            if siblings:
                receipt["active_sibling_projects"] = siblings
                _warn_direct(receipt, "workspace_has_active_sibling_turn")
    if receipt["status"] in ("bound_pending_activation", "recovery_required"):
        receipt["recovery"] = _direct_recovery(root, home, receipt, action)
    if "settings" in receipt and "model" in receipt:
        _record_direct_effective(receipt, receipt["model"], receipt.get("reasoning_effort"))
    # Recovery can retain effective settings before the top-level binding fields are published.
    if action == "create" and "settings" in receipt and receipt["settings"]["effective"]["thinking"] == _PERSISTENT_EFFORT:
        _warn_direct(receipt, "persistent_reasoning_effort")
        if not args.json:
            _print_effort_warnings(_persistent_warnings(_PERSISTENT_EFFORT, {}))
    if args.json:
        print(json.dumps(receipt, ensure_ascii=False, indent=2))
    else:
        print(receipt.get("detail", f"Direct Desktop chat {receipt['status']}."))
        if "process_cleanup_detail" in receipt:
            print(receipt["process_cleanup_detail"])
        if receipt.get("cleanup_reason") == "app_server_shutdown":
            print("Settings cleanup remains unconfirmed (app_server_shutdown).")
        for warning in receipt.get("warnings", ()):
            print(f"Warning: {warning}")
        for instruction in receipt.get("recovery", {}).values():
            print(instruction)
    if interrupted_before_send:
        return 130
    return {"bound": 0, "archived": 0, "rejected": 1, "timeout": 3,
            "bound_pending_activation": 3, "recovery_required": 6}[receipt["status"]]


def cmd_archive(args: argparse.Namespace) -> int:
    return _cmd_desktop_direct(args, "archive") if args.direct else _cmd_desktop_relay(args, "archive")


def cmd_new_task(args: argparse.Namespace) -> int:
    if args.direct:
        return _cmd_desktop_direct(args, "create")
    if args.via is not None:
        return _cmd_desktop_relay(args, "create")
    response: dict[str, Any] = {"prompt": None, "url": None, "request_id": None, "requested_at_ms": None,
                                "target": None, "recovery": None}
    code = 0
    target = None
    try:
        if args.resume_relay or any(getattr(args, key) is not None for key in ("model", "thinking", "title")):
            raise DesktopTaskError("invalid_options", "Relay options require --via.")
        codex_home = _resolve_effective_codex_home(args.codex_home)
        root = _resolve_runtime_root(args.bridges_dir, args.codex_home, migration=False)
        _validate_identifier(args.project, "project name")
        if args.attach_thread is not None and _pending_relay(root, args.project) is not None:
            return _cmd_desktop_relay(args, "create", attach=True)
        target = _resolve_desktop_target(args, codex_home)
        _assert_no_relay_activity(root, args.project)
        request_id, requested_at, timeout = _new_task_options(args)
        response.update(request_id=request_id, requested_at_ms=requested_at)
        marker = f"[CODEX-BRIDGE-NEW:{request_id}]"
        prompt = marker + "\nPlease confirm that this new Desktop chat is open for Codex Desktop Bridge."
        url = "codex://threads/new?" + urlencode({"path": target.root, "prompt": prompt}, quote_via=quote)
        response.update(prompt=prompt, url=url, target=target.json_target(), warnings=list(target.warnings),
                        recovery=_new_task_recovery(root, args.project, codex_home, target, request_id, requested_at))
        _preflight_binding(root, args.project, codex_home, target, args.attach_thread)
        if args.attach_thread is not None:
            def rescan() -> DesktopCandidates:
                return _scan_desktop_candidates(codex_home, target, marker, set(), args.attach_thread, requested_at)

            thread = _desktop_candidate(rescan())
            if thread is None:
                raise DesktopTaskError("insufficient_evidence", "The supplied UUID did not prove this new Desktop request.")
            saved = _commit_new_desktop_binding(root, args.project, codex_home, target, thread["id"], rescan)
            if saved is None:
                raise DesktopTaskError("insufficient_evidence", "The Desktop chat could not be confirmed again under the binding lock.")
            response.update(status="bound", thread_id=thread["id"], state_file=str(saved))
        else:
            bundle = _verified_desktop_launcher(codex_home) if args.open else None

            def launch() -> None:
                _assert_no_relay_activity(root, args.project)
                if args.wait:
                    print(f"Open or confirm this new Desktop chat: {url}", file=sys.stderr, flush=True)
                if bundle is not None:
                    _launch_desktop(bundle, url)

            if args.wait:
                thread_id, saved = _wait_for_new_desktop_thread(args, root, codex_home, target, marker, timeout, launch)
                response.update(status="bound", thread_id=thread_id, state_file=str(saved))
            else:
                launch()
                response.update(status="awaiting_user")
    except DesktopTaskError as exc:
        code = 3 if exc.reason == "timeout" else 1
        response.update(status="needs_manual_bind", reason=exc.reason, detail=str(exc), **exc.fields)
        if exc.reason in ("relay_pending", "binding_busy"):
            response.update(status="rejected", prompt=None, url=None, request_id=None, requested_at_ms=None,
                            target=None, recovery=None, warnings=[])
            if isinstance(exc, _RelayPendingError):
                claim = exc.claim
                coordinates = claim["target"]
                if (claim["project"] == args.project and claim["codex_home"] == str(codex_home)
                        and (claim["action"] == "archive" or target is not None and (
                            target.root == coordinates["root"] and target.project_id == coordinates["project_id"]
                        ))):
                    response.update(request_id=claim["request_id"], requested_at_ms=claim["requested_at_ms"],
                                    launcher_round_id=claim["launcher_round_id"],
                                    recovery=_relay_recovery_commands(root, claim, None))
                    if claim["action"] == "create":
                        response["target"] = target.json_target()
    except SQLiteSnapshotError as exc:
        code = 1
        response.update(status="needs_manual_bind", reason=exc.code, detail=f"Codex Desktop state snapshot: {exc.code}.")
    except sqlite3.Error:
        code = 1
        response.update(status="needs_manual_bind", reason="corrupt", detail="Codex Desktop state could not be queried safely.")
    except (OSError, RuntimeError, ValueError, AttributeError) as exc:
        code = 1
        response.update(status="needs_manual_bind", reason="unsafe_or_unavailable", detail=str(exc))
    if args.json:
        print(json.dumps(response, ensure_ascii=False, indent=2))
    else:
        print(response["detail"] if code else f"Desktop request {response['status']}.")
        if response["url"] and response["status"] != "bound":
            print(response["url"])
        if response["status"] != "bound":
            for command in (response["recovery"] or {}).values():
                print(command)
        for warning in response.get("warnings", ()):
            print(warning)
    return code


def _require_binding(state: dict[str, Any]) -> None:
    if not state["bound"]:
        raise RuntimeError(f"Project {state['project']!r} is unbound; run `bridge.py bind` first.")


def _status_direct_archive(root: Path, state: dict[str, Any], codex_home_arg: Optional[str]) -> str:
    if not state["bound"]:
        raise DesktopTaskError("unbound", "This bridge project has no Desktop chat binding.")
    try:
        home = _local_desktop_home(codex_home_arg)
    except DesktopTaskError as exc:
        raise DesktopTaskError("non_local_codex_home", str(exc)) from exc

    project, thread = state["project"], state["thread_id"]
    target = DesktopTarget(_canonical_desktop_path(state.get("repo_path")) or "")
    with _binding_command_lock(root, project, shared=True):
        if _binding_slot(root, project, home, target, thread) != state:
            raise DesktopTaskError("binding_mismatch", "The binding changed during status.")
        deadline = time.monotonic() + _RECONCILE_SECONDS
        expected_state, row = _direct_archive_preflight(root, home, state, deadline)
        if row.archived == 1:
            _direct_idle(home, thread)
            path = "already_archived"
        else:
            writer = _direct_writer_state(home, thread)
            if writer == "idle":
                _assert_direct_archive_subtree(root, project, home, thread)
                _direct_idle(home, thread)
                path = "app_server"
            elif writer == "active":
                original = _rollout_in_sessions(home, row.path)
                if original is None:
                    raise DesktopTaskError("rollout_unverified", "The catalog rollout is not an active session.")
                identity = _self_archive_rollout_snapshot(home, original, row.catalog, deadline)
                catalog = _verify_self_archive_scope(root, home, state, original)
                _assert_self_archive_snapshot(home, original, identity, catalog)
                if _direct_writer_state(home, thread) != "active":
                    raise DesktopTaskError("target_busy", "The Desktop writer changed during status.")
                path = "self_archive"
            else:
                raise DesktopTaskError("target_busy", "The Desktop writer could not be verified.")
        _assert_direct_state_db(home, expected_state)
        return path


@contextlib.contextmanager
def _status_rollout(
    path: Path, catalog: _RolloutCatalog, *, require_header: bool,
) -> Iterator[tuple[int, int, str, _OpenRolloutHistory]]:
    plain = _plaintext_rollout_path(path)
    if plain != path:
        deadline = time.monotonic() + _RECONCILE_SECONDS
        with _open_compressed_rollout(catalog.home, plain, catalog.thread, deadline) as (fd, size):
            history = _compressed_turns(fd, size, catalog.thread, deadline)
            yield fd, size, "compressed_readonly", history
        return
    with _open_plaintext_rollout(
        path, catalog.home, catalog.thread, catalog=catalog, require_header=require_header, require_current_path=True,
    ) as (fd, size, storage):
        end = _line_boundary_on_fd(fd, size)
        _validate_rollout_session_range(fd, 0, end, catalog.thread)
        history = _check_rollout_turns(fd, end, storage, identity_thread=catalog.thread)
        yield fd, size, storage.state, history


def _status_summary(state: dict[str, Any], codex_home_arg: Optional[str], *, live: bool, root: Optional[Path] = None) -> dict[str, Any]:
    codex_home = _resolve_effective_codex_home(codex_home_arg or state.get("codex_home"))
    tid = state.get("thread_id")
    raw_rollout = state.get("rollout_path")
    rpath = Path(raw_rollout) if raw_rollout and live else None
    q_ok, q_items = get_queued_items_for_thread(codex_home, tid) if tid and live else (False, [])
    lock_st = None
    if state["bound"]:
        try:
            lock_st = writer_lock_state(codex_home, tid)
        except (OSError, RuntimeError, ValueError):
            lock_st = "probe_failed"
    rollout_size = None
    open_turn_count = None
    latest_turn = None
    telemetry = None
    telemetry_scope = None
    recorded_home = state.get("codex_home")
    pending_questions = None
    observation = _rollout_observation("unavailable") if live and state["bound"] else None
    if live and state["bound"] and tid:
        if rpath is not None:
            with contextlib.suppress(OSError):
                rollout_size = rpath.stat().st_size
        try:
            catalog = _RolloutCatalog(
                codex_home, tid, include_subagents=not recorded_home or normalize_path_str(recorded_home) == str(codex_home),
            )
            rollout = _resolve_rollout_path(codex_home, tid, raw_rollout, catalog=catalog, compressed_status=True)
            with _status_rollout(rollout, catalog, require_header=rollout != rpath) as (fd, size, observed, history):
                header = _rollout_header(fd)
                verified = header is not None and _question_wire().session_header_matches({"payload": header}, tid)
                if root is not None:
                    try:
                        tracker, _ = _scan_questions(fd, size, tid)
                        history = tracker.history
                    except (OSError, ValueError, DesktopTaskError):
                        verified = False
                    else:
                        latest = history.latest()
                        with contextlib.suppress(OSError, ValueError, DesktopTaskError):
                            pending_questions = _pending_questions(
                                root, state["project"], tid, tracker.pending(latest.turn_id if latest else None),
                            )
            open_turn_count = history.count
            latest_turn = history.latest()
            if verified and history.idle:
                telemetry_scope = "thread_total"
            elif (verified and history.prefix_complete and len(history.active) == 1 and not history.pending
                  and latest_turn and latest_turn.turn_id and latest_turn.turn_id not in history.uncertain_terminals):
                telemetry_scope = "active_turn"
            if telemetry_scope is not None and catalog.subagent_sample is not None:
                telemetry = _subagent_telemetry(
                    codex_home, tid, scope=telemetry_scope, turn=latest_turn.turn_id if latest_turn else None,
                    opening=latest_turn.started_at if latest_turn else None,
                    root_turn=latest_turn.root_turn_id if latest_turn else None, sample=catalog.subagent_sample,
                )
            if observation is not None:
                observation = _rollout_observation(observed)
        except _RolloutFormatError as exc:
            pending_questions = None
            if observation is not None:
                observation = _rollout_observation(exc.state)
        except (OSError, ValueError, DesktopTaskError):
            pending_questions = None
    eligible, path, reason = None, None, None
    if live and root is not None:
        try:
            path = _status_direct_archive(root, state, codex_home_arg)
        except _RolloutFormatError as exc:
            reason = exc.reason
            if observation is not None and not (
                observation["state"] == "compressed_readonly" and exc.state == "compressed_only"
            ):
                observation = _rollout_observation(exc.state)
                open_turn_count = latest_turn = pending_questions = telemetry = None
        except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
            reason = getattr(exc, "reason", getattr(exc, "code", "unsafe_or_unavailable"))
        eligible = path is not None
    if reason in ("binding_mismatch", "binding_conflict"):
        telemetry = None
    return {
        "direct_archive_eligible": eligible,
        "direct_archive_path": path,
        "direct_archive_block_reason": reason,
        "project": state["project"],
        "bound": state["bound"],
        "thread_id": tid,
        "repo_path": state.get("repo_path"),
        "codex_home": str(codex_home),
        "rollout_path": raw_rollout,
        "rollout_observation": observation,
        "subagent_telemetry": telemetry,
        "pending_questions": pending_questions,
        "rollout_exists": rollout_size is not None if live else None,
        "rollout_size_bytes": rollout_size,
        "active_turn_id": latest_turn.turn_id if latest_turn else None,
        "active_client_turn_id": latest_turn.client_turn_ids[0] if latest_turn and latest_turn.client_turn_ids else None,
        "active_turn_started_at": latest_turn.started_at if latest_turn else None,
        "active_turn_count": open_turn_count,
        "active_turn_trigger": latest_turn.turn_trigger if latest_turn else None,
        "desktop_lock_state": lock_st,
        "desktop_lock_active": lock_st == "active" if live or lock_st in ("idle", "active") else None,
        "queue_db_available": q_ok if live else None,
        "pending_queue_items": [{"id": x["id"], "queue_order": x["queue_order"]} for x in q_items] if live else None,
        "round_seq": state.get("round_seq", 0),
        "dispatch_seq": state.get("dispatch_seq", 0),
        "max_auto_loops": state.get("max_auto_loops", 3),
        "batch_loops": state.get("batch_loops", {}),
        "in_flight_rounds": state.get("in_flight_rounds", {}),
        "last_round": state.get("last_round"),
        **({"desktop_relay": state["desktop_relay"]} if "desktop_relay" in state else {}),
    }


def cmd_status(args: argparse.Namespace) -> int:
    if args.all:
        return _status_all(args)
    state = _read_state_unlocked(args.bridges_dir, args.project)
    _preview_status_reconciliation(args.bridges_dir, args.project, state)
    out = _status_summary(state, args.codex_home, live=True, root=args.bridges_dir)
    print(json.dumps(_status_egress(out), ensure_ascii=False, indent=2))
    return 0


def _preview_status_reconciliation(root: Path, project: str, state: dict[str, Any]) -> None:
    last = state.get("last_round")
    if isinstance(last, dict):
        state["last_round"] = {**last, **dict.fromkeys(_ERROR_SUMMARY_KEYS), "client_turn_id": None}
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            rdir = _active_round_path(project_dir(root, project), last.get("round_id", ""), state)
            _, dispatch, result = _read_round_sidecars(rdir, project)
            _check_last_round(last, rdir, dispatch, result)
            state["last_round"]["client_turn_id"] = _extract_client_turn_id(result)
    preview = deepcopy(state)
    try:
        reconcile_project_state_unlocked(root, project, preview, write=False, keep_preview=True)
    except (OSError, RuntimeError, ValueError):
        pass
    else:
        state.update(preview)


def _status_egress(summary: dict[str, Any]) -> dict[str, Any]:
    def scrub_event(event: Any) -> Any:
        payload = event.get("payload") if isinstance(event, dict) else None
        if isinstance(payload, dict) and "error" in payload:
            return {**event, "payload": {**payload, "error": None}}
        return event

    def scrub_pending(items: Any) -> Any:
        if not isinstance(items, list):
            return items
        return [{**entry, "event": scrub_event(entry["event"])} if isinstance(entry, dict) and "event" in entry else entry
                for entry in items]

    rounds = {}
    for round_id, entry in summary["in_flight_rounds"].items():
        record = dict(entry)
        record.pop("pre_observation_idle", None)
        record.pop("pre_question_history_v1", None)
        checkpoint = record.get("checkpoint")
        if isinstance(checkpoint, dict):
            checkpoint = dict(checkpoint)
            checkpoint.pop("terminal_observation_v1", None)
            checkpoint.pop("question_entries_v1", None)
            checkpoint.pop("question_ended_turns_v1", None)
            checkpoint.pop("question_history_v1", None)
            checkpoint.pop("telemetry_history_v1", None)
            checkpoint.pop("turn_client_ids", None)
            checkpoint.pop("terminal_client_turn_id", None)
            checkpoint.pop("question_uncertain_terminals_v1", None)
            if "terminal_event" in checkpoint:
                checkpoint["terminal_event"] = scrub_event(checkpoint["terminal_event"])
            if "pending_null_aborts" in checkpoint:
                checkpoint["pending_null_aborts"] = scrub_pending(checkpoint["pending_null_aborts"])
            record["checkpoint"] = checkpoint
        if "pre_pending_null_aborts" in record:
            record["pre_pending_null_aborts"] = scrub_pending(record["pre_pending_null_aborts"])
        rounds[round_id] = record
    last = summary.get("last_round")
    if isinstance(last, dict):
        last = {key: value for key, value in last.items() if key not in (*_ERROR_TEXT_KEYS, "token_usage")}
    return {**summary, "in_flight_rounds": rounds, "last_round": last}


def _project_paths(root: Path, project: Optional[str], *, limit: Optional[int] = None) -> list[Path]:
    if project is not None:
        return [project_dir(root, project)]
    directory = root / "projects"
    if not _check_path_type(directory, directory=True):
        return []
    if limit is None:
        return sorted(directory.iterdir())
    with _desktop_parent_fd(root, directory / "state.json") as parent, os.scandir(parent) as entries:
        return sorted(directory / entry.name for entry in itertools.islice(entries, limit))


def _check_round_identity(record: Optional[dict[str, Any]], project: str, round_id: str, path: Path) -> None:
    if record is not None and (record.get("project", project) != project or record.get("round_id", round_id) != round_id):
        raise ValueError(f"Round project or ID mismatch at {path}")


def _read_round_sidecars(
    rdir: Path, project: str,
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    _validate_identifier(rdir.name, "round ID")
    _check_round_paths(rdir)
    records = []
    for name in ("round_meta.json", "dispatch.json", "result.json"):
        path = rdir / name
        record = _read_runtime_json(path)
        _check_round_identity(record, project, rdir.name, path)
        records.append(record)
    return records[0], records[1], records[2]


def _receipt_owner(
    receipt: dict[str, Any], round_id: str, *, require_sequence: bool = True,
) -> Optional[tuple[str, Optional[int]]]:
    token, sequence = receipt.get("run_token"), receipt.get("dispatch_seq")
    valid_sequence = (sequence is None and not require_sequence) or (type(sequence) is int and sequence > 0)
    if (receipt.get("round_id") == round_id and isinstance(token, str) and token
            and valid_sequence):
        return token, sequence
    return None


def _terminal_receipt(receipt: dict[str, Any]) -> bool:
    status = receipt.get("status")
    return isinstance(status, str) and status in TERMINAL_STATUSES


def _settlement_issue(
    rdir: Path, dispatch: Optional[dict[str, Any]], result: Optional[dict[str, Any]], *, require_sequence: bool = False,
) -> Optional[str]:
    if dispatch is None:
        return "result has no owning dispatch" if result is not None else None
    owner = _receipt_owner(dispatch, rdir.name, require_sequence=require_sequence)
    if owner is None:
        return "dispatch has invalid round, token or sequence"
    phase = dispatch.get("phase")
    if phase == "rejected" and not (dispatch.get("queued_message_id") or dispatch.get("target_turn_id")):
        return "rejected dispatch has a result" if result is not None else None
    if phase != "finalized":
        return f"unsettled dispatch phase {phase!r}"
    result_owner = _receipt_owner(result, rdir.name, require_sequence=require_sequence) if result else None
    if (not result or not _terminal_receipt(result) or result_owner is None or result_owner[0] != owner[0]
            or (None not in (owner[1], result_owner[1]) and owner[1] != result_owner[1])):
        return "finalized dispatch has no matching terminal result"
    return None


def _round_tree(pdir: Path, tree: str) -> list[Path]:
    directory = _round_parent(pdir, tree)
    return sorted(directory.iterdir()) if directory.exists() else []


def _check_last_round(
    last: dict[str, Any], rdir: Path, dispatch: Optional[dict[str, Any]], result: Optional[dict[str, Any]],
) -> None:
    if not dispatch or dispatch.get("phase") != "finalized" or not result or _settlement_issue(rdir, dispatch, result):
        raise ValueError(f"last_round has no matching terminal dispatch and result at {rdir}")
    if "status" in last and last["status"] != result.get("status"):
        raise ValueError(f"last_round status does not match its terminal result at {rdir}")
    if _conflicting_result_target(dispatch, result):
        raise ValueError(f"last_round target does not match its terminal result at {rdir}")
    pointer = last.get("result_path")
    if pointer is not None and (not isinstance(pointer, str) or not Path(pointer).is_absolute()
                                or Path(pointer).resolve() != (rdir / "result.json").resolve()):
        raise ValueError(f"last_round has an invalid result_path at {rdir}")


def _validate_round_snapshot(
    pdir: Path, state: dict[str, Any], *, settled: bool, destination: Optional[Path] = None,
    check_all_targets: bool = False,
) -> None:
    inflight = state["in_flight_rounds"]
    if settled and inflight:
        raise ValueError(f"Project has in-flight rounds: {', '.join(inflight)}")
    occupied: set[str] = set()
    active: set[str] = set()
    last = state.get("last_round") or {}
    for tree in ("rounds", "archive"):
        for rdir in _round_tree(pdir, tree):
            key = _identifier_key(rdir.name)
            if key in occupied:
                raise ValueError(f"Round identifier collision at {rdir}")
            occupied.add(key)
            if tree == "rounds":
                active.add(rdir.name)
            meta, dispatch, result = _read_round_sidecars(rdir, state["project"])
            target = destination / tree / rdir.name if destination is not None else rdir
            locked_repo = {"repo_path": _prepared_repo_path(meta, rdir / "task.md")}
            _assert_round_scope(target, state, meta, dispatch, result, locked_repo)
            if tree == "rounds" and rdir.name == last.get("round_id"):
                _check_last_round(last, rdir, dispatch, result)
            elif check_all_targets and dispatch and result and _conflicting_result_target(dispatch, result):
                raise ValueError(f"Dispatch target does not match its result at {rdir}")
            indexed = inflight.get(rdir.name) if tree == "rounds" else None
            if indexed is not None:
                owner = _receipt_owner(indexed, rdir.name)
                if (owner is None or dispatch is None or _receipt_owner(dispatch, rdir.name) != owner
                        or dispatch.get("phase") not in ("intent", "unknown", "queued", "queued_after_nonzero_exit")
                        or (result is not None and (_receipt_owner(result, rdir.name) != owner
                                                   or _terminal_receipt(result)))):
                    raise ValueError(f"Inconsistent in-flight receipts at {rdir}")
            else:
                issue = _settlement_issue(rdir, dispatch, result)
                if issue:
                    raise ValueError(f"{rdir}: {issue}")
    if not inflight.keys() <= active:
        raise ValueError("An in-flight index points outside the active round tree.")
    if last.get("round_id") and last["round_id"] not in active:
        raise ValueError("last_round points outside the active round tree.")


def _print_rows(rows: list[dict[str, Any]], key: str, as_json: bool) -> None:
    if as_json:
        print(json.dumps({key: rows}, ensure_ascii=False, indent=2))
        return
    if not rows:
        print(f"No {key} found.")
    for row in rows:
        name = row.get("round_id") or row["project"]
        reason = row.get("reason")
        if "source" in row and "target" in row:
            name = f"{name} ({row['source']} → {row['target']})"
        if "bound" in row:
            binding = "bound" if row["bound"] else "unbound"
            reason = f"{binding}, {len(row['in_flight_rounds'])} in flight"
            if row["desktop_lock_state"] is not None:
                reason += f", writer lock {row['desktop_lock_state']}"
        detail = f" ({reason})" if reason else ""
        print(f"{name}: {row['status']}{detail}")


def _status_all(args: argparse.Namespace) -> int:
    root = args.bridges_dir
    rows = []
    for pdir in _project_paths(root, None):
        try:
            pdir = project_dir(root, pdir.name)
            with _file_lock(pdir / ".state.lock", shared=True, nonblocking=True):
                state = _read_state_unlocked(root, pdir.name)
                _validate_round_snapshot(pdir, state, settled=False)
                _preview_status_reconciliation(root, pdir.name, state)
                summary = _status_summary(state, args.codex_home, live=False)
                rows.append({**_status_egress(summary), "status": "ok"})
        except BlockingIOError:
            rows.append({"project": pdir.name, "status": "busy", "reason": "project lock is held", "rollout_observation": None, "pending_questions": None, "subagent_telemetry": None})
        except (OSError, ValueError, RuntimeError) as exc:
            rows.append({"project": pdir.name, "status": "inconsistent", "reason": str(exc), "rollout_observation": None, "pending_questions": None, "subagent_telemetry": None})
    _print_rows(rows, "projects", args.json)
    return int(any(row["status"] != "ok" for row in rows))


def cmd_unbind(args: argparse.Namespace) -> int:
    root = args.bridges_dir
    pdir = project_dir(root, args.project)
    with state_lock(root, args.project):
        state = _read_state_unlocked(root, args.project)
        _assert_no_relay_activity(root, args.project)
        reconcile_project_state_unlocked(root, args.project, state)
        _validate_round_snapshot(pdir, state, settled=True)
        if any(state.get(key) != value for key, value in _UNBOUND_FIELDS.items()):
            state.update(_UNBOUND_FIELDS)
            _write_state_unlocked(root, args.project, state)
        else:
            with _confirm_directory_durability(pdir / "state.json"):
                _sync_directory_chain(pdir)
    if args.json:
        print(json.dumps({"project": args.project, "bound": False}, ensure_ascii=False))
    else:
        print(f"Project {args.project!r} is unbound.")
    return 0


def _archive_skip_reason(
    rdir: Path, state: dict[str, Any], dest: Path, archived: set[str], inflight: set[str],
    last_round: Optional[str], cutoff: dt.datetime,
) -> Optional[str]:
    round_id = rdir.name
    key = _identifier_key(round_id)
    if key in archived:
        return "archive entry already exists"
    if key in inflight:
        return "in flight"
    if key == last_round:
        return "last_round"
    project = state["project"]
    meta, dispatch, result = _read_round_sidecars(rdir, project)
    mode = meta.get("mode") if meta else None
    if not meta or meta.get("round_id") != round_id or not isinstance(mode, str) or mode not in MODE_TEMPLATES:
        return "unprepared round"
    if not dispatch:
        return "missing dispatch receipt"
    if dispatch.get("phase") == "rejected":
        return "rejected dispatch"
    issue = _settlement_issue(rdir, dispatch, result, require_sequence=True)
    if issue:
        return issue
    if any(record.get("project") != project for record in (meta, dispatch, result)):
        return "missing project ownership in round receipts"
    if result.get("delivery_status") != "verified" or result.get("report_updated") is not True:
        return "unverified report"
    try:
        completed_at = dt.datetime.fromisoformat(result["completed_at"].replace("Z", "+00:00"))
        if completed_at.utcoffset() is None:
            return "invalid completion timestamp"
    except (KeyError, ValueError, AttributeError, OverflowError):
        return "invalid completion timestamp"
    if completed_at >= cutoff:
        return "completion is newer than cutoff"
    locked_repo = {"repo_path": _prepared_repo_path(meta, rdir / "task.md")}
    for path in (rdir, dest):
        _assert_round_scope(path, state, meta, dispatch, result, locked_repo)
    return None


def _gc_project(pdir: Path, state: dict[str, Any], cutoff: dt.datetime, apply: bool) -> list[dict[str, Any]]:
    archive = _round_parent(pdir, "archive")
    archived = {_identifier_key(entry.name) for entry in _round_tree(pdir, "archive")}
    rounds = _round_tree(pdir, "rounds")
    round_keys: dict[str, int] = {}
    for entry in rounds:
        key = _identifier_key(entry.name)
        round_keys[key] = round_keys.get(key, 0) + 1
    inflight = {_identifier_key(rid) for rid in state["in_flight_rounds"]}
    last = state.get("last_round") or {}
    last_round = _identifier_key(last.get("round_id", ""))
    if last_round:
        matches = [entry for entry in rounds if _identifier_key(entry.name) == last_round]
        if len(matches) != 1:
            raise ValueError("last_round does not identify one active round.")
        _, dispatch, result = _read_round_sidecars(matches[0], state["project"])
        _check_last_round(last, matches[0], dispatch, result)
    rows = []
    for rdir in rounds:
        key = _identifier_key(rdir.name)
        dest = archive / rdir.name
        row = {"project": pdir.name, "round_id": rdir.name, "source": str(rdir), "target": str(dest)}
        try:
            if round_keys[key] != 1:
                raise ValueError("round ID has a case/Unicode collision")
            reason = _archive_skip_reason(rdir, state, dest, archived, inflight, last_round, cutoff)
            if reason is not None:
                status = "blocked" if key in archived else "skipped"
                rows.append({**row, "status": status, "reason": reason})
                continue
            for _ in _safe_tree_members(rdir):
                pass
            if apply:
                if not archive.is_dir():
                    archive.mkdir(mode=0o700, exist_ok=True)
                if os.path.lexists(dest):
                    raise FileExistsError(f"Archive entry already exists: {dest}")
                rdir.rename(dest)
                with _confirm_directory_durability(dest):
                    _sync_directory(archive)
                    _sync_directory(rdir.parent)
                    _sync_directory_chain(pdir)
            rows.append({**row, "status": "archived" if apply else "candidate"})
        except _DirectoryDurabilityError as exc:
            rows.append({**row, "status": "blocked", "reason": str(exc)})
            break
        except (OSError, ValueError, RuntimeError) as exc:
            rows.append({**row, "status": "blocked", "reason": str(exc)})
    return rows


@contextlib.contextmanager
def _prune_fd(parent: int, name: str, expected: os.stat_result) -> Iterator[int]:
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    if stat.S_ISDIR(expected.st_mode):
        flags |= os.O_DIRECTORY
    elif not stat.S_ISREG(expected.st_mode) or expected.st_nlink != 1:
        raise ValueError(f"Unsafe prune member: {name!r}")
    fd = os.open(name, flags, dir_fd=parent)
    try:
        if _file_identity(os.fstat(fd)) != _file_identity(expected):
            raise ValueError(f"Prune member changed: {name!r}")
        yield fd
    finally:
        os.close(fd)


_PRUNE_IMMUTABLE_FLAGS = sum(
    getattr(stat, flag, 0) for flag in ("UF_IMMUTABLE", "SF_IMMUTABLE", "UF_APPEND", "SF_APPEND")
)


def _check_prune_flags(info: os.stat_result, label: str) -> None:
    if getattr(info, "st_flags", 0) & _PRUNE_IMMUTABLE_FLAGS:
        raise PermissionError(f"Immutable or append-only entry cannot be pruned: {label}")


def _check_prune_dir_writable(dir_fd: int, label: str) -> os.stat_result:
    info = os.fstat(dir_fd)
    _check_prune_flags(info, label)
    if os.access not in os.supports_dir_fd or not os.access(
        ".", os.W_OK | os.X_OK, dir_fd=dir_fd, effective_ids=(os.access in os.supports_effective_ids),
    ):
        raise PermissionError(f"Directory is not writable for pruning: {label}")
    return info


# Darwin sys/unistd.h: write/search on a directory does not imply ACL delete rights.
_DARWIN_DELETE_OK = 1 << 12


def _check_prune_delete(parent: int, name: str) -> None:
    if sys.platform != "darwin":
        return
    try:
        allowed = os.access(name, _DARWIN_DELETE_OK, dir_fd=parent, effective_ids=True, follow_symlinks=False)
    except NotImplementedError as exc:
        raise PermissionError(f"Cannot verify deletion permission: {name!r}") from exc
    if not allowed:
        raise PermissionError(f"Deletion is not permitted for pruning: {name!r}")


def _check_prune_sticky(parent: os.stat_result, child: os.stat_result, name: str) -> None:
    if parent.st_mode & stat.S_ISVTX and os.geteuid() not in (parent.st_uid, child.st_uid):
        raise PermissionError(f"Sticky directory prevents removing entry: {name!r}")


@dataclass
class _PruneTree:
    # Preflight the entire tree before the first unlink. Keep the identity of
    # each member so the deletion pass cannot silently accept a replacement.
    entries: dict[str, tuple[os.stat_result, Optional[_PruneTree]]] = field(default_factory=dict)
    size: int = 0
    latest: Optional[dt.datetime] = None
    unknown: bool = False
    writable_error: Optional[str] = None

    def activity(self, stamp: Optional[dt.datetime]) -> None:
        if stamp is None:
            self.unknown = True
        elif self.latest is None or stamp > self.latest:
            self.latest = stamp

    def inspect(self, parent: int, parts: tuple[str, ...] = ()) -> None:
        parent_info = os.fstat(parent)
        for name in sorted(os.listdir(parent)):
            key = _identifier_key(name)
            if key in (".git", "plugin.json"):
                raise ValueError(f"Unsafe tree marker: {name!r}")
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            self.activity(dt.datetime.fromtimestamp(info.st_mtime, dt.timezone.utc))
            child = None
            with _prune_fd(parent, name, info) as fd:
                # Defer deletion-only errors until activity and settlement are known.
                # Opening or reading an unsafe/unreadable member still fails immediately.
                directory = stat.S_ISDIR(info.st_mode)
                try:
                    if directory:
                        _check_prune_dir_writable(fd, name)
                    else:
                        _check_prune_flags(info, name)
                    _check_prune_sticky(parent_info, info, name)
                    _check_prune_delete(parent, name)
                except PermissionError as exc:
                    self.writable_error = self.writable_error or str(exc)
                if directory:
                    child = _PruneTree()
                    child.inspect(fd, (*parts, key))
                    self.writable_error = self.writable_error or child.writable_error
                    self.size += child.size
                    self.unknown |= child.unknown
                    if child.latest is not None:
                        self.activity(child.latest)
                else:
                    self.size += info.st_size
                    state = not parts and key == "state.json"
                    result = len(parts) == 2 and parts[0] in ("rounds", "archive") and key == "result.json"
                    if state or result:
                        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
                            data = _strict_json(stream.read())
                        if not isinstance(data, dict):
                            raise ValueError(f"Invalid project metadata: {name!r}")
                        if state:
                            if data.get("bound") is not False:
                                raise ValueError("Missing explicit unbound state.")
                            for attr in ("archived_at", "unbound_at", "bound_at", "updated_at"):
                                if attr in data:
                                    self.activity(_parse_timing_timestamp(data[attr]))
                            data = data.get("last_round") or {}
                        if "completed_at" in data:
                            self.activity(_parse_timing_timestamp(data["completed_at"]))
            self.entries[name] = info, child

    def remove(self, parent: int, *, is_project_root: bool = False) -> None:
        # Keep the state and its lock until all history and auxiliary files are gone.
        def removal_order(entry):
            name, (_, child) = entry
            if is_project_root:
                return (name == ".state.lock", name == "state.json", child is None, name)
            return (child is None, name)

        for name, (info, child) in sorted(self.entries.items(), key=removal_order):
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if _file_identity(current) != _file_identity(info):
                raise ValueError(f"Prune member changed: {name!r}")
            if child is None:
                os.unlink(name, dir_fd=parent)
            else:
                with _prune_fd(parent, name, info) as fd:
                    child.remove(fd)
                    _prune_rmdir(parent, name, fd)


def _prune_rmdir(parent: int, name: str, fd: int) -> None:
    if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)):
        raise ValueError(f"Prune directory changed: {name!r}")
    os.rmdir(name, dir_fd=parent)


def _prune_project(
    root: Path, name: str, cutoff: dt.datetime, apply: bool, launchers: Optional[set[str]] = None,
) -> dict[str, Any]:
    with state_lock(root, name, shared=not apply, nonblocking=True), (
        _namespace_lock(root, nonblocking=True) if apply and launchers is None else contextlib.nullcontext()
    ):
        _check_migration_staging(root)
        pdir = project_dir(root, name)  # recheck identifiers, sibling aliases and directory types under both locks
        with _desktop_parent_fd(root, pdir) as projects, _prune_fd(projects, name, pdir.lstat()) as fd:
            state = _read_state_unlocked(root, name)
            if state.get("bound") is not False or state.get("thread_id") is not None:
                return {"status": "skipped", "reason": "project is bound"}
            if state["in_flight_rounds"] or "desktop_relay" in state:
                return {"status": "skipped", "reason": "project has in-flight rounds or a relay"}
            if launchers is None:
                _assert_no_relay_activity(root, name)
                launchers = _prune_launchers(root)
            if _identifier_key(name) in launchers:
                return {"status": "skipped", "reason": "project is a relay launcher"}
            tree = _PruneTree()
            tree.inspect(fd)
            if tree.unknown or tree.latest is None:
                return {"status": "skipped", "reason": "activity timestamp cannot be verified"}
            last = tree.latest.astimezone(dt.timezone.utc).isoformat()
            if tree.latest >= cutoff:
                return {"status": "skipped", "reason": "activity is newer than cutoff", "last_activity_at": last}
            # Check unindexed dispatches and target ownership across the entire history before deletion.
            _validate_round_snapshot(pdir, state, settled=True, check_all_targets=True)
            projects_info = _check_prune_dir_writable(projects, pdir.parent.name)
            pdir_info = os.fstat(fd)
            _check_prune_flags(pdir_info, name)
            _check_prune_sticky(projects_info, pdir_info, name)
            _check_prune_dir_writable(fd, name)
            _check_prune_delete(projects, name)
            if tree.writable_error is not None:
                raise PermissionError(tree.writable_error)
            if apply:
                if (not {"state.json", ".state.lock"} <= tree.entries.keys()
                        or not os.path.samestat(os.fstat(projects), pdir.parent.lstat())
                        or not os.path.samestat(os.fstat(fd), pdir.lstat())):
                    raise ValueError("Project directory or required state changed.")
                tree.remove(fd, is_project_root=True)
                _prune_rmdir(projects, name, fd)
                os.fsync(projects)
            return {"status": "pruned" if apply else "candidate", "last_activity_at": last, "reclaimed_bytes": tree.size}


def _hook_file_info(parent: int, name: str) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise ValueError(f"Unsafe hook file: {name!r}")
    return info


def _prune_hook(parent: int, name: str, cutoff: dt.datetime, apply: bool) -> dict[str, Any]:
    # guard.py can already be waiting on this inode without rechecking its
    # identity after flock. Never unlink or recreate a lock, even an orphan.
    lock = name[:-5] + ".lock"
    with _prune_fd(parent, lock, _hook_file_info(parent, lock)) as sentinel:
        fcntl.flock(sentinel, (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        lock_info = _hook_file_info(parent, lock)
        if not os.path.samestat(lock_info, os.fstat(sentinel)):
            raise ValueError("Hook lock changed.")
        info = _hook_file_info(parent, name)
        with _prune_fd(parent, name, info) as fd:
            latest = dt.datetime.fromtimestamp(max(os.fstat(fd).st_mtime, lock_info.st_mtime), dt.timezone.utc)
            if latest >= cutoff:
                return {"status": "skipped", "reason": "activity is newer than cutoff", "last_activity_at": latest.isoformat()}
            _check_prune_flags(info, name)
            _check_prune_delete(parent, name)
            if apply:
                if not os.path.samestat(os.fstat(fd), _hook_file_info(parent, name)):
                    raise ValueError("Hook state changed.")
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
            return {"status": "pruned" if apply else "candidate", "last_activity_at": latest.isoformat(),
                    "reclaimed_bytes": info.st_size}


def _prune_row(action: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
    try:
        return action(*args)
    except BlockingIOError:
        return {"status": "busy", "reason": "lock is held"}
    except (OSError, ValueError, RuntimeError, OverflowError) as exc:
        return {"status": "blocked", "reason": str(exc)}


def _prune_hooks(root: Path, cutoff: dt.datetime, apply: bool) -> tuple[list[dict[str, Any]], int]:
    directory = root / "hooks" / ".reviewer_loop_state"
    rows = []
    preserved = 0
    try:
        with _desktop_parent_fd(root, directory / "counter") as parent:
            info = _check_prune_dir_writable(parent, directory.name)
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise ValueError("Unsafe hook state directory.")
            for name in sorted(os.listdir(parent)):
                if re.fullmatch(r"[0-9a-f]{32}\.json", name):
                    row = _prune_row(_prune_hook, parent, name, cutoff, apply)
                else:
                    try:
                        _hook_file_info(parent, name)
                    except (OSError, ValueError) as exc:
                        row = {"status": "blocked", "reason": str(exc)}
                    else:
                        if re.fullmatch(r"[0-9a-f]{32}\.lock", name):
                            preserved += 1
                            continue
                        row = {"status": "skipped", "reason": "unrecognized hook file"}
                rows.append({"file": name, **row})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        rows.append({"file": directory.name, "status": "blocked", "reason": str(exc)})
    return rows, preserved


def _prune_launchers(root: Path) -> set[str]:
    # Consume the whole namespace before any deletion. An unreadable sibling may own a claim.
    return {_identifier_key(state["desktop_relay"]["launcher_project"])
            for state in _namespace_states(root) if "desktop_relay" in state}


def cmd_prune(args: argparse.Namespace) -> int:
    if args.older_than_days < 0:
        raise ValueError("--older-than-days must be nonnegative.")
    if args.project is not None and args.include_hook_state:
        raise ValueError("--include-hook-state is global and incompatible with --project. Use --all or unscoped dry-run.")
    if args.apply and not (args.project or args.all):
        raise ValueError("prune --apply requires --project NAME or --all.")
    root = args.bridges_dir
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.older_than_days)
    hooks, preserved = [], 0
    if args.project is not None:
        projects = [{"project": args.project, **_prune_row(_prune_project, root, args.project, cutoff, args.apply)}]
    else:
        # Relay creators take this same namespace lock before attaching a claim.
        # Never wait on a state lock here, since bind can acquire locks in reverse order.
        names = [path.name for path in _project_paths(root, None)]
        try:
            with _namespace_lock(root, nonblocking=True) if args.apply else contextlib.nullcontext():
                launchers = _prune_launchers(root)
                projects = [{"project": name, **_prune_row(_prune_project, root, name, cutoff, args.apply, launchers)}
                            for name in names]
                if args.include_hook_state:
                    hooks, preserved = _prune_hooks(root, cutoff, args.apply)
        except (OSError, ValueError, RuntimeError, OverflowError) as exc:
            busy = isinstance(exc, BlockingIOError)
            projects = [{"project": name, "status": "busy" if busy else "blocked",
                         "reason": "lock is held" if busy else str(exc)} for name in names or ["*"]]
    rows = projects + hooks
    size = sum(row.get("reclaimed_bytes", 0) for row in rows)
    if args.json:
        print(json.dumps({"dry_run": not args.apply, "projects": projects, "hook_state": hooks,
                          "preserved_locks": preserved, "reclaimed_bytes": size}, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(f"{row.get('project') or row.get('file')}: {row['status']} {row.get('reason', '')}".rstrip())
        print(f"{'Reclaimed' if args.apply else 'Would reclaim'} {size} bytes. Preserved hook locks: {preserved}.")
    return int(any(row["status"] in ("busy", "blocked") for row in rows))


def cmd_gc(args: argparse.Namespace) -> int:
    root = args.bridges_dir
    if args.older_than_days < 0:
        raise ValueError("--older-than-days must be nonnegative.")
    if args.apply and not (args.project or args.all):
        raise ValueError("gc --apply requires --project NAME or --all.")
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.older_than_days)
    rows = []
    for pdir in _project_paths(root, args.project):
        try:
            pdir = project_dir(root, pdir.name)
            with _file_lock(pdir / ".state.lock", shared=not args.apply, nonblocking=True):
                if args.apply:
                    _check_migration_staging(root)
                state = _read_state_unlocked(root, pdir.name)
                _assert_no_relay_activity(root, pdir.name)
                rows.extend(_gc_project(pdir, state, cutoff, args.apply))
        except BlockingIOError:
            rows.append({"project": pdir.name, "status": "busy", "reason": "project lock is held"})
        except (OSError, ValueError, RuntimeError) as exc:
            rows.append({"project": pdir.name, "status": "blocked", "reason": str(exc)})
    _print_rows(rows, "rounds", args.json)
    return int(any(row["status"] in ("busy", "blocked") for row in rows))


def _reconcile_home(
    explicit: Optional[str], *records: dict[str, Any],
) -> Path:
    values = [record["codex_home"] for record in records if record.get("codex_home") is not None]
    if any(not _absolute_text_path(value) for value in values):
        raise ValueError("Invalid recorded CODEX_HOME.")
    homes = {_checked_root_path(value, "--codex-home") for value in values}
    home = _checked_root_path(explicit, "--codex-home") if explicit is not None else (
        next(iter(homes)) if homes else _checked_root_path(str(DEFAULT_CODEX_HOME), "--codex-home")
    )
    if homes - {home}:
        raise ValueError("Conflicting CODEX_HOME values for the round.")
    return home


def _reconcile_receipt_terminal(
    explicit_home: Optional[str], state: dict[str, Any], dispatch: dict[str, Any], receipt: dict[str, Any],
    *, catalog_temp_exclusions: tuple[Path, ...] = (), compressed_audit: bool = False,
) -> Optional[dict[str, Any]]:
    thread = receipt.get("thread_id") or dispatch.get("thread_id")
    turn = receipt["turn_id"]
    if not isinstance(turn, str):
        raise ValueError("Invalid receipt turn ID.")
    if not thread:
        raise ValueError("Missing historical thread ID in dispatch and result receipts.")
    if dispatch.get("thread_id") not in (None, thread):
        raise ValueError("Conflicting thread IDs in dispatch and result receipts.")
    binding = state if state.get("thread_id") == thread else {}
    records = (receipt, dispatch)
    home = _reconcile_home(explicit_home, *(records if any(rec.get("codex_home") for rec in records) else (binding,)))
    checkpoint = dispatch.get("checkpoint")
    if (receipt.get("status") == "turn_aborted" and isinstance(checkpoint, dict)
            and checkpoint.get("question_entries_v1")):
        # An anonymous abort can have a proven owner only after replay. Use
        # the same verified dispatch cursor when rechecking a settled receipt.
        deadline = time.monotonic() + _RECONCILE_SECONDS
        recorded = _reconcile_rollout_path(home, dispatch.get("rollout_path"))
        hints = (str(recorded), checkpoint.get("rollout_path"), receipt.get("rollout_path"))
        with _reconcile_rollout_snapshot(
            home, thread, deadline, hints, catalog_temp_exclusions=catalog_temp_exclusions,
            compressed_audit=compressed_audit,
        ) as segments:
            follower = RolloutFollower(recorded, 0, home, thread)
            watch = follower.open_for_resume(dispatch, snapshot=segments, deadline=deadline)
        if watch.target_turn_id == turn and watch.terminal_status in TERMINAL_STATUSES:
            return {"rollout_path": str(follower.rollout_path), **_reconcile_terminal_fields(watch)}
        return None
    path, terminal, client_turn_ids = _exact_receipt_terminal(
        home, thread, turn, receipt.get("rollout_path"), dispatch.get("rollout_path"),
        binding.get("rollout_path") if not any(rec.get("rollout_path") for rec in records) else None,
        catalog_temp_exclusions=catalog_temp_exclusions, compressed_audit=compressed_audit,
    )
    if terminal is None:
        return None
    watch = TurnWatchState(target_turn_id=turn, turn_client_ids={turn: client_turn_ids} if client_turn_ids else {})
    process_rollout_object(terminal, watch)
    return {"rollout_path": str(path), **_reconcile_terminal_fields(watch)}


def _reconcile_inflight(
    args: argparse.Namespace, state: dict[str, Any], rdir: Path, row: dict[str, Any],
    metadata: Optional[dict[str, Any]], disk: Optional[dict[str, Any]], indexed: dict[str, Any],
) -> None:
    project, round_id = state["project"], rdir.name
    root = args.bridges_dir
    _require_binding(state)
    _active_round_path(rdir.parent.parent, round_id, state, rdir)
    _assert_round_scope(rdir, state, metadata, disk, indexed)
    # Dispatch can supersede the prepared thread or repo. The dispatch receipt,
    # index, and active binding must still agree on ownership.
    if (not metadata or not disk or any(record.get("project") != project or record.get("round_id") != round_id
                                       for record in (metadata, disk, indexed))
            or _receipt_owner(disk, round_id) is None or _receipt_owner(disk, round_id) != _receipt_owner(indexed, round_id)
            or any(disk.get(key) != indexed.get(key) for key in (
                "thread_id", "repo_path", "mode", "codex_home", "rollout_path", "start_offset", "start_fingerprint",
                "task_path", "report_path", "report_before_meta",
            ))
            or disk.get("thread_id") != state["thread_id"]
            or disk.get("repo_path") != state.get("repo_path")
            or metadata.get("batch_id") is not None and metadata["batch_id"] != disk.get("batch_id")
            or disk.get("mode") not in MODE_PROMPTS or disk["mode"] != metadata.get("mode")
            or any(record.get("phase") not in ("intent", "unknown", "queued_after_nonzero_exit", "queued")
                   for record in (disk, indexed))):
        raise ValueError("In-flight round metadata, binding, and dispatch ownership do not agree.")

    checkpoints = [record["checkpoint"] for record in (disk, indexed) if record.get("checkpoint") is not None]
    if any(not isinstance(cp, dict) for cp in checkpoints) or (
        len(checkpoints) == 2 and checkpoints[0] != checkpoints[1]
    ):
        raise ValueError("Dispatch and index contain different checkpoints.")
    targets = [rec["target_turn_id"] for rec in (disk, indexed, *checkpoints) if rec.get("target_turn_id") is not None]
    if any(not isinstance(target, str) or target != targets[0] for target in targets):
        raise ValueError("In-flight receipts have conflicting turn identities.")

    owner = _merge_dispatch_records(indexed, disk)
    thread, token, seq = owner["thread_id"], owner["run_token"], owner["dispatch_seq"]
    if not token.startswith(f"{quote(project, safe='')}:{quote(round_id, safe='')}:"):
        raise ValueError("Run marker does not belong to the owning project and round.")
    if seq > state["dispatch_seq"]:
        raise ValueError("Round sequence is outside its project index.")
    home = _reconcile_home(args.codex_home, owner, state)
    _assert_round_scope(rdir, state, owner, {"codex_home": str(home)})
    recorded = _reconcile_rollout_path(home, owner.get("rollout_path"))
    checkpoint_path = owner["checkpoint"].get("rollout_path") if owner.get("checkpoint") is not None else None
    report = _runtime_output_path(root, owner["report_path"], rdir, "--report-file") if owner.get("report_path") else None
    if report is not None:
        _assert_round_scope(report.parent, state, owner, metadata, {"codex_home": str(home)})
    row["turn_id"] = owner.get("target_turn_id")
    started = time.monotonic()
    deadline = started + _RECONCILE_SECONDS
    follower = RolloutFollower(recorded, 0, home, thread)
    result = None
    with _reconcile_rollout_snapshot(home, thread, deadline, (str(recorded), checkpoint_path)) as segments:
        if not segments:
            row.update(status="unverifiable", reason="No verified plaintext rollout for the dispatch.")
            return
        watch = follower.open_for_resume(owner, snapshot=segments, deadline=deadline)
        row.update(turn_id=watch.target_turn_id, rollout_path=str(follower.rollout_path))
        if watch.terminal_status not in TERMINAL_STATUSES:
            row["status"] = "active" if watch.target_turn_id or watch.pending_correlation else "unsettled"
            return
        row.update(kind="stale_inflight", status="settleable", **_reconcile_terminal_fields(watch),
                   settle_command=shlex.join(["bridge.py", "--bridges-dir", str(root), "--codex-home", str(home),
                                              "watch", f"--project={project}", "--resume-inflight",
                                              f"--round-id={round_id}", "--json"]))
        if args.apply:
            remaining = _RELAY_LOCK_DEADLINE.set(deadline)
            try:
                result = build_result_summary(
                    project=project, round_id=round_id, mode=owner["mode"], dispatch_seq=seq, thread_id=thread,
                    rollout_path=follower.rollout_path, status=watch.terminal_status, watch_state=watch,
                    task_path=Path(owner["task_path"]) if owner.get("task_path") else None,
                    report_path=report, report_root=root, report_before_meta=owner.get("report_before_meta"),
                    git_snapshot=capture_git_snapshot(owner.get("repo_path"), owner.get("pre_head")),
                    watch_elapsed_sec=time.monotonic() - started, dispatched_at=owner.get("dispatched_at"),
                    queued_msg_id=owner.get("queued_message_id"), telemetry_home=home, telemetry_deadline=deadline,
                )
            finally:
                _RELAY_LOCK_DEADLINE.reset(remaining)
    if result is not None:
        _, path = commit_round_result(
            bridges_dir=root, project=project, round_id=round_id, rdir=rdir, run_token=token, dispatch_seq=seq,
            result=result, watch_state=watch, terminal_checkpoint=follower.terminal_checkpoint, locked_state=state,
        )
        if path is None:
            raise ValueError("In-flight ownership changed before committing the result.")
        row.update(status="settled", mutated=True, result_path=str(path))


def _reconcile_project(args: argparse.Namespace, pdir: Path, state: dict[str, Any]) -> Iterator[dict[str, Any]]:
    rounds = _round_parent(pdir, "rounds")
    inflight = state["in_flight_rounds"]
    names = set(inflight)
    if rounds.exists():
        names.update(entry.name for entry in rounds.iterdir())
    for round_id in sorted(names):
        rdir = rounds / round_id
        row = {"project": pdir.name, "round_id": round_id, "mutated": False}
        try:
            meta, dispatch, result = _read_round_sidecars(rdir, pdir.name)
            indexed = inflight.get(round_id)
            if any("desktop_relay" in rec for rec in (meta, dispatch, indexed) if rec is not None):
                continue
            if result is not None:
                # A partially committed result still belongs to the original writer.
                if _terminal_receipt(result) and result.get("thread_id") and result.get("turn_id"):
                    row.update(kind="receipt", thread_id=result["thread_id"], turn_id=result["turn_id"],
                               recorded_status=result["status"], result_path=str(rdir / "result.json"))
                    observed = _reconcile_receipt_terminal(
                        args.codex_home, state, dispatch or {}, result, compressed_audit=indexed is None,
                    )
                    if observed is None:
                        row.update(status="unverifiable", reason="No verified terminal for the exact receipt turn.")
                    elif observed["observed_status"] != row["recorded_status"]:
                        row.update(kind="receipt_mismatch", status="mismatch", **observed)
                    else:
                        continue
                elif indexed is not None:
                    row.update(kind="in_flight", status="unsettled", reason="An existing result was preserved.")
                else:
                    continue
            elif indexed is not None and "desktop_relay" not in state:
                row.update(kind="in_flight", thread_id=indexed.get("thread_id"), turn_id=indexed.get("target_turn_id"))
                _reconcile_inflight(args, state, rdir, row, meta, dispatch, indexed)
            else:
                continue
        except (OSError, TypeError, ValueError, RuntimeError, sqlite3.Error) as exc:
            row.update(status="unverifiable", reason=getattr(exc, "reason", str(exc)), detail=str(exc))
        yield row


def cmd_reconcile(args: argparse.Namespace) -> int:
    rows = []
    if args.apply and not (args.project or args.all):
        rows.append({"project": None, "status": "blocked", "reason": "reconcile --apply requires --project NAME or --all."})
    else:
        for pdir in _project_paths(args.bridges_dir, args.project):
            try:
                with state_lock(args.bridges_dir, pdir.name, shared=not args.apply, nonblocking=True):
                    state = _read_state_unlocked(args.bridges_dir, pdir.name)
                    rows.extend(_reconcile_project(args, pdir, state))
            except BlockingIOError:
                rows.append({"project": pdir.name, "status": "busy", "reason": "project lock is held"})
            except (OSError, ValueError, RuntimeError) as exc:
                rows.append({"project": pdir.name, "status": "blocked", "reason": str(exc)})
    sidebar = _sidebar_lease_checks(args.bridges_dir, apply=args.apply) if (
        args.all or args.project is None and not args.apply
    ) else []
    if args.json and sidebar:
        print(json.dumps({"rounds": rows, "sidebar_badges": sidebar}, ensure_ascii=False, indent=2))
    elif args.json or not (rows or sidebar):
        _print_rows(rows, "rounds", args.json)
    else:
        for row in sidebar:
            print(f"{row['lease_path']}: {row['status']} ({row['reason']})")
        for row in rows:
            label = "/".join(value for value in (row.get("project"), row.get("round_id")) if value) or "reconcile"
            detail = row.get("detail") or row.get("reason") or " ".join(
                f"{key}={row[key]}" for key in ("recorded_status", "observed_status", "error_code") if row.get(key)
            )
            print(f"{label}: {row['status']}" + (f" ({detail})" if detail else ""))
            if row["status"] == "settleable":
                print(f"  {row['settle_command']}")
    return int(any(row["status"] in ("busy", "blocked", "unverifiable") for row in rows))


def _safe_tree_members(directory: Path) -> Iterator[tuple[Path, bool]]:
    """Walk a managed tree without following links or special files."""
    for entry in sorted(directory.iterdir()):
        if _identifier_key(entry.name) in (".git", "plugin.json"):
            raise ValueError(f"Unsafe runtime tree includes a Git or plugin root marker: {entry}")
        info = entry.lstat()
        is_directory = stat.S_ISDIR(info.st_mode)
        _check_path_type(entry, directory=is_directory, content=_is_content_path(entry))
        yield entry, is_directory
        if is_directory:
            yield from _safe_tree_members(entry)


def _managed_migration_pointer(value: Any, source: Path, target: Path) -> Any:
    if isinstance(value, str) and Path(value).is_absolute():
        path = _platform_path(Path(value))
        if _path_within(path, source):
            resolved = path.resolve()
            if _path_within(resolved, source):
                return str(target / resolved.relative_to(source))
    return value


def _remap_migration_record(data: dict[str, Any], source: Path, target: Path, fields: tuple[str, ...]) -> bool:
    changed = False
    for field in fields:
        if field in data:
            value = _managed_migration_pointer(data[field], source, target)
            if value != data[field]:
                data[field] = value
                changed = True
    return changed


def _migration_json(entry: Path, source: Path, target: Path) -> Optional[dict[str, Any]]:
    parts = entry.relative_to(source).parts
    handoff_fields = ("task_path", "report_path")
    if len(parts) == 3 and parts[0] in ("rounds", "archive") and parts[-1] in (
        "round_meta.json", "dispatch.json", "result.json",
    ):
        data = _read_runtime_json(entry)
        if data is not None and _remap_migration_record(data, source, target, handoff_fields):
            return data
    elif parts == ("state.json",):
        data = _read_project_state(source, legacy=True)
        changed = False
        last = data.get("last_round")
        if last:
            changed = _remap_migration_record(last, source, target, (*handoff_fields, "result_path"))
        inflight_records = list((data.get("in_flight_rounds") or {}).values())
        if data.get("in_flight"):
            inflight_records.append(data["in_flight"])
        for record in inflight_records:
            changed = _remap_migration_record(record, source, target, handoff_fields) or changed
        if changed:
            return data
    return None


def _check_migration_project(source: Path, target: Path, state: dict[str, Any]) -> None:
    if "desktop_relay" in state:
        raise ValueError(f"Unsettled Desktop relay in legacy project: {source}")
    _reject_identifier_alias(target.parent, target.name)
    if os.path.lexists(target):
        raise FileExistsError(f"Destination project already exists: {target}")
    if os.path.lexists(source / ".git") or os.path.lexists(source / "plugin.json"):
        raise ValueError(f"Legacy project includes a Git or plugin root marker: {source}")
    _assert_external_root(target, repo=state.get("repo_path"), codex_home=state.get("codex_home"))
    _validate_round_snapshot(source, state, settled=True, destination=target)
    for _ in _safe_tree_members(source):
        pass
    for rdir in _round_tree(source, "rounds"):
        task = rdir / "task.md"
        dispatch = _read_runtime_json(rdir / "dispatch.json")
        if task.exists() and (dispatch is None or dispatch.get("phase") == "rejected"):
            text = unicodedata.normalize("NFC", task.read_text(encoding="utf-8-sig"))
            aliases = (str(source), str(source).removeprefix("/private"))
            for prefix in aliases:
                if unicodedata.normalize("NFC", prefix + "/") in text:
                    raise ValueError(
                        f"Task {task} still refers to a legacy handoff path. Update the pending task's "
                        "instructions to use the report path from the dispatch prompt, then rerun migrate."
                    )


def _sha256_file(path: Path) -> bytes:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.digest()


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_directory_chain(directory: Path, *, directory_chain: Optional[list[int]] = None) -> None:
    """Sync directory entries through this filesystem's root, including existing ancestors."""
    if directory_chain is not None:
        device = os.fstat(directory_chain[-1]).st_dev
        for fd in reversed(directory_chain):
            if os.fstat(fd).st_dev != device:
                break
            os.fsync(fd)
        return
    directory = _platform_path(directory.absolute())
    device = directory.lstat().st_dev
    while True:
        _sync_directory(directory)
        parent = directory.parent
        if parent == directory or parent.lstat().st_dev != device:
            break
        directory = parent


def _stage_migration_project(source: Path, staged: Path, target: Path) -> None:
    staged.mkdir(mode=0o700)
    directories = [staged]
    for entry, is_directory in _safe_tree_members(source):
        output = staged / entry.relative_to(source)
        if is_directory:
            output.mkdir(mode=0o700)
            directories.append(output)
            continue
        data = _migration_json(entry, source, target)
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            if data is None:
                with entry.open("rb") as content:
                    shutil.copyfileobj(content, stream)
                expected = _sha256_file(entry)
            else:
                payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                stream.write(payload)
                expected = hashlib.sha256(payload).digest()
            stream.flush()
            os.fsync(stream.fileno())
        if _sha256_file(output) != expected:
            raise OSError(f"Staged file digest mismatch: {entry}")
    for directory in reversed(directories):
        _sync_directory(directory)


def _publish_migration(root: Path, rows: list[dict[str, Any]]) -> None:
    projects = root / "projects"
    stage = Path(tempfile.mkdtemp(prefix=".migrate-staging-", dir=root))
    published = []
    try:
        for row in rows:
            source, target = Path(row["source"]), Path(row["target"])
            _stage_migration_project(source, stage / target.name, target)
        _sync_directory(stage)
        _sync_directory(root)
        projects.mkdir(mode=0o700, exist_ok=True)
        for row in rows:
            target = Path(row["target"])
            _reject_identifier_alias(projects, target.name)
            if os.path.lexists(target):
                raise FileExistsError(f"Destination project already exists: {target}")
            (stage / target.name).rename(target)
            published.append(target.name)
            _sync_directory(projects)
            _sync_directory(stage)
        stage.rmdir()
        _sync_directory_chain(root)
    except Exception as exc:
        if published:
            raise RuntimeError(
                f"Migration stopped after publishing {', '.join(published)}. "
                f"Inspect {stage} and {projects} before continuing: {exc}"
            ) from exc
        shutil.rmtree(stage)
        raise


def cmd_migrate(args: argparse.Namespace) -> int:
    root = args.bridges_dir
    legacy = _checked_root_path(args.source, "--from")
    if _within_existing_path(root, legacy) or _within_existing_path(legacy, root):
        raise ValueError("Legacy source and external destination must be separate directories.")
    _check_migration_staging(root)
    sources = sorted(path for path in legacy.iterdir() if path.is_dir() or path.is_symlink())
    rows = []
    projects: dict[str, list[dict[str, Any]]] = {}
    bindings: dict[tuple[str, str], list[dict[str, Any]]] = {}
    with contextlib.ExitStack() as locks:
        for source in sources:
            target = root / "projects" / source.name
            row = {"project": source.name, "source": str(source), "target": str(target), "status": "candidate"}
            try:
                _validate_identifier(source.name, "project name")
                _check_path_type(source, directory=True)
                locks.enter_context(_file_lock(source / ".state.lock", shared=not args.apply, nonblocking=True))
                state = _normalize_state(_read_project_state(source, legacy=True))
                slug = state["project"]
                target = root / "projects" / slug
                row.update(project=slug, target=str(target))
                projects.setdefault(_identifier_key(slug), []).append(row)
                _check_migration_project(source, target, state)
                _assert_unique_thread_binding(root, slug, state.get("codex_home"), state.get("thread_id"))
                identity = _binding_identity(state.get("codex_home"), state.get("thread_id"))
                if identity is not None:
                    bindings.setdefault(identity, []).append(row)
            except BlockingIOError:
                row.update(status="busy", reason="legacy project lock is held")
            except (OSError, ValueError, RuntimeError) as exc:
                row.update(status="blocked", reason=str(exc))
            rows.append(row)
        for matches in projects.values():
            if len(matches) > 1:
                for row in matches:
                    row.update(status="blocked", reason="legacy projects have a case/Unicode identifier collision")
        for matches in bindings.values():
            if len(matches) > 1:
                for row in matches:
                    row.update(status="blocked", reason="legacy projects bind the same Codex home and thread UUID")
        if args.apply and rows and all(row["status"] == "candidate" for row in rows):
            with _namespace_lock(root):
                # A concurrent bind can create a project while legacy locks are obtained.
                for row in rows:
                    source, target = Path(row["source"]), Path(row["target"])
                    state = _normalize_state(_read_project_state(source, legacy=True))
                    _check_migration_project(source, target, state)
                    _assert_unique_thread_binding(root, state["project"], state.get("codex_home"), state.get("thread_id"))
                _publish_migration(root, rows)
            for row in rows:
                row["status"] = "migrated"
    _print_rows(rows, "projects", args.json)
    return int(any(row["status"] in ("busy", "blocked") for row in rows))


def _prepared_repo_path(meta: Optional[dict[str, Any]], task_path: Path) -> Optional[str]:
    repo_path = normalize_path_str(meta.get("repo_path")) if meta else None
    if repo_path is not None:
        return repo_path
    # Older generated tasks recorded the target in their Markdown header only.
    try:
        with task_path.open("rb") as stream:
            header = stream.read(8192).decode("utf-8-sig", errors="replace").split("\n## ", 1)[0]
    except OSError:
        return None
    match = re.search(r"^- \*\*目标仓库\*\*[：:]\s*`([^`\r\n]+)`\s*$", header, re.MULTILINE)
    if match and os.path.isabs(match.group(1)):
        return normalize_path_str(match.group(1))
    return None


def cmd_prepare_round(args: argparse.Namespace) -> int:
    bridges_dir = args.bridges_dir
    pdir = project_dir(bridges_dir, args.project)
    with state_lock(bridges_dir, args.project):
        state = _read_state_unlocked(bridges_dir, args.project)
        _assert_no_relay_activity(bridges_dir, args.project)
        rdir = _active_round_path(pdir, args.round_id, state) if args.round_id is not None else None
        existing_meta = _read_runtime_json(rdir / "round_meta.json") if rdir is not None else None
        if existing_meta is not None and "desktop_relay" in existing_meta:
            raise DesktopTaskError("reserved_round", "A dedicated Desktop relay round cannot be re-prepared.")
        config = _read_bridge_config(bridges_dir, resolve_profile=False) or {}
        roles, role_source = _round_roles(args, config, existing_meta)
        warnings = _persistent_warnings(config.get("thinking"), roles)
        profile, directive, profile_source = _round_profile(
            bridges_dir, state, args.profile, existing_meta, preparing=True, bridge_config=config,
        )
        reconcile_project_state_unlocked(bridges_dir, args.project, state)
        locked_batch_id = args.batch_id
        if rdir is not None:
            round_id = args.round_id
            existing_dispatch = _read_runtime_json(rdir / "dispatch.json")
            if existing_dispatch is not None or round_id in state["in_flight_rounds"]:
                raise RuntimeError(
                    f"Round {round_id!r} has already been dispatched and cannot be re-prepared."
                )
            if existing_meta is not None:
                prev_mode = existing_meta.get("mode")
                if prev_mode and prev_mode != args.mode:
                    raise RuntimeError(
                        f"Round {round_id!r} is already prepared with locked mode {prev_mode!r}; "
                        f"refusing to overwrite with mode {args.mode!r}. Allocate a new round instead."
                    )
                prev_batch = existing_meta.get("batch_id")
                if prev_batch is not None:
                    if args.batch_id is not None and args.batch_id != prev_batch:
                        raise RuntimeError(
                            f"Round {round_id!r} is already prepared with locked batch_id {prev_batch!r}; "
                            f"refusing conflicting --batch-id {args.batch_id!r}."
                        )
                    locked_batch_id = prev_batch
                prev_repo = _prepared_repo_path(existing_meta, rdir / "task.md")
                cur_repo = normalize_path_str(state.get("repo_path"))
                if prev_repo and prev_repo != cur_repo:
                    raise RuntimeError(
                        f"Round {round_id!r} was prepared for repo {prev_repo!r}, "
                        f"which conflicts with currently bound repo {cur_repo!r}."
                    )
            elif rdir.exists() and any(rdir.iterdir()):
                raise RuntimeError(
                    f"Round directory {rdir} already exists without round_meta.json; choose a new round id."
                )
            _sync_round_seq_from_explicit_id(state, round_id)
        else:
            round_id = _allocate_free_round_id_unlocked(pdir, state)
            rdir = _active_round_path(pdir, round_id, state)

        task_path = rdir / "task.md"
        report_path = rdir / "report.md"

        if args.task_file:
            _write_task_atomic(task_path, Path(args.task_file).expanduser())
        elif args.task_text is not None:
            _write_task_atomic(task_path, args.task_text)
        elif not task_path.exists():
            tpl_name = MODE_TEMPLATES[args.mode]
            tpl = TEMPLATES_DIR / tpl_name
            if tpl.exists():
                content = tpl.read_text(encoding="utf-8")
                content = (
                    content.replace("{{PROJECT}}", args.project)
                    .replace("{{ROUND_ID}}", round_id)
                    .replace("{{REPO_PATH}}", str(state.get("repo_path") or ""))
                    .replace("{{REPORT_PATH}}", str(report_path))
                )
                _write_task_atomic(task_path, content)
            else:
                _write_task_atomic(task_path, f"# Task {round_id}\n\n")

        round_meta = {
            "project": args.project,
            "round_id": round_id,
            "mode": args.mode,
            "batch_id": locked_batch_id,
            "repo_path": normalize_path_str(state.get("repo_path")),
            "thread_id": state.get("thread_id"),
            "prepared_at": now_iso(),
            "task_path": str(task_path),
            "report_path": str(report_path),
            "profile": profile,
            "inline_directive": directive,
            "role_models": roles, "role_models_source": role_source,
        }
        if existing_meta is None:
            round_meta["profile_source"] = profile_source
        elif "profile_source" in existing_meta:
            round_meta["profile_source"] = existing_meta["profile_source"]
        _write_json_atomic(rdir / "round_meta.json", round_meta)
        _write_state_unlocked(bridges_dir, args.project, state)

    if not args.json:
        _print_effort_warnings(warnings)
    print(
        json.dumps(
            {
                "project": args.project,
                "round_id": round_id,
                "role_models": roles, "role_models_source": role_source, "warnings": warnings,
                "mode": args.mode,
                "batch_id": locked_batch_id,
                "repo_path": round_meta["repo_path"],
                "round_dir": str(rdir),
                "task_path": str(task_path),
                "report_path": str(report_path),
                "profile": profile,
                "profile_source": profile_source,
                "inline_directive": directive,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _resolve_rollout_path(
    codex_home: Path, thread_id: str, recorded_path: Optional[str], *,
    allow_missing: bool = False, require_header: bool = True,
    catalog: Optional[_RolloutCatalog] = None, compressed_status: bool = False,
) -> Path:
    rpath = None
    if recorded_path:
        recorded = Path(recorded_path)
        rpath = _plaintext_rollout_path(recorded)
        try:
            info = _rollout_lstat(rpath)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Rollout must be a readable regular file for thread {thread_id}: {rpath}")
            if rpath != recorded:
                with _open_rollout_snapshot(rpath, codex_home, thread_id, require_header=True, catalog=catalog):
                    return rpath
            return rpath
        if _compressed_twin(rpath) is not None:
            if compressed_status and catalog is not None:
                history = catalog.read(strict=True)
                _catalog_uses_pagination(history)
                if (history and history.path and
                        _platform_path(_plaintext_rollout_path(history.path)) != _platform_path(rpath)):
                    raise _RolloutFormatError("unavailable")
                return _platform_path(rpath).with_suffix(".jsonl.zst")
            raise _RolloutFormatError("compressed_only")
    if catalog is None:
        catalog = _RolloutCatalog(codex_home, thread_id)
    history = catalog.read(strict=compressed_status)
    paginated = _catalog_uses_pagination(history)
    if history and history.path and (compressed_status or paginated or _plaintext_rollout_path(history.path) != history.path):
        for archived in (False, True):
            path = _rollout_in_sessions(codex_home, str(history.path), archived=archived)
            if path is not None:
                try:
                    with _open_rollout_snapshot(path, codex_home, thread_id, require_header=True, catalog=catalog):
                        return path
                except FileNotFoundError:
                    if _compressed_twin(path) is not None:
                        if compressed_status and (rpath is None or _platform_path(rpath) == path or (
                            archived and _rollout_in_sessions(codex_home, str(rpath)) is not None and rpath.name == path.name
                        )):
                            return path.with_suffix(".jsonl.zst")
                        raise _RolloutFormatError("compressed_only") from None
    found = find_rollout_by_glob(codex_home, thread_id)
    if found:
        path = Path(found)
        with _open_rollout_snapshot(path, codex_home, thread_id, require_header=require_header, catalog=catalog):
            return path
    if find_rollout_by_glob(codex_home, thread_id, compressed=True) is not None:
        raise _RolloutFormatError("compressed_only")
    if paginated:
        raise _RolloutFormatError("paginated_only")
    if rpath is None:
        raise _RolloutFormatError("unavailable")
    if allow_missing:
        return rpath
    raise FileNotFoundError(f"Rollout file missing for thread {thread_id}: {rpath}")


_RECONCILE_SECONDS = 5.0
_RECONCILE_REPORT_BYTES = 16 * 1024 * 1024
_RECONCILE_ROLLOUT_BYTES = 128 * 1024 * 1024
_RECONCILE_ENTRIES = 8192
_RECONCILE_SEGMENTS = 16
_RECONCILE_RECORDS = 131072
_RECONCILE_ROLLOUT_NAME = re.compile(r"(?P<base>rollout-.+?\.jsonl)(?P<suffix>\.zst|\.old|\.[0-9]{1,9})?")


def _reconcile_rollout_path(home: Path, raw: Any) -> Path:
    if not _absolute_text_path(raw):
        raise ValueError("Expected an absolute rollout path beneath CODEX_HOME.")
    path = _platform_path(Path(raw))
    if (home not in path.parents or ".." in path.parts
            or path.relative_to(home).parts[0] not in {"sessions", "archived_sessions"}
            or not _RECONCILE_ROLLOUT_NAME.fullmatch(path.name)):
        raise ValueError("Unsafe rollout path outside the supported CODEX_HOME session stores.")
    return path


def _reconcile_identity(path: Path) -> Optional[tuple[int, int, int, int, int]]:
    try:
        return _file_identity(_rollout_lstat(path))
    except FileNotFoundError:
        return None


def _reconcile_catalog(
    home: Path, thread: str, identities: dict, *, temp_exclusions: tuple[Path, ...] = (),
) -> Optional[_RolloutCatalog]:
    # Consult an independently stable catalog when available. A live WAL, an
    # oversized database, or a replaced file cannot veto self-identifying JSONL.
    db = home / "state_5.sqlite"
    paths = (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-journal"))
    try:
        before = {path: _reconcile_identity(path) for path in paths}
        if any(before[path] is not None and before[path][2] for path in paths[1:]):
            return None
        history = None
        if before[db] is not None:
            with contextlib.ExitStack() as stack:
                conn = stack.enter_context(contextlib.closing(sqlite3.connect(":memory:")))
                in_memory = hasattr(conn, "deserialize")
                if not in_memory and not temp_exclusions:
                    return None
                try:
                    raw = _read_bounded_regular_file(home, db, _RECONCILE_REPORT_BYTES, "rollout catalog")
                except (OSError, ValueError):
                    return None
                if not raw.startswith(b"SQLite format 3\x00") or len(raw) < 100:
                    return None
                # Deserialize a checkpointed WAL-mode database as rollback journal.
                if raw[18:20] == b"\x02\x02":
                    raw = raw[:18] + b"\x01\x01" + raw[20:]
                if in_memory:
                    conn.deserialize(raw)
                else:
                    # Older SQLite bindings can use a private copy during report reverification.
                    if any(_reconcile_identity(path) != identity for path, identity in before.items()):
                        return None
                    parent = _sqlite_snapshot_parent(db, excluded_roots=temp_exclusions)
                    scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="codex-bridge-sqlite-", dir=parent))
                    snapshot = Path(scratch) / "catalog.db"
                    snapshot.write_bytes(raw)
                    conn = stack.enter_context(contextlib.closing(sqlite3.connect(
                        f"{snapshot.as_uri()}?mode=ro&immutable=1", uri=True, timeout=0,
                    )))
                conn.execute("PRAGMA temp_store = MEMORY")
                conn.execute("PRAGMA trusted_schema = OFF")
                history = _thread_history_from_snapshot(conn, thread, strict=True)
        if any(_reconcile_identity(path) != identity for path, identity in before.items()):
            return None
    except (OSError, SQLiteSnapshotError, sqlite3.Error):
        return None
    identities.update(before)
    return _RolloutCatalog(home, thread, checked=True, history=history)


def _reconcile_rollout_paths(
    home: Path, thread: str, identities: dict, deadline: float, hints: set[Path],
) -> set[Path]:
    paths: set[Path] = set()
    remaining = _RECONCILE_ENTRIES
    named = re.compile(r"rollout-(?:.*-)?" + re.escape(thread) + r"\.jsonl(?:\..*)?")
    hinted_stems = {path.name.partition(".jsonl")[0] + ".jsonl" for path in hints}

    def visit(directory: Path, depth: int) -> None:
        nonlocal remaining
        try:
            with _desktop_parent_fd(home, directory / "probe") as parent, os.scandir(parent) as entries:
                identities[directory] = _file_identity(os.fstat(parent))
                for entry in entries:
                    _relay_wait_budget(deadline, 0.0)
                    remaining -= 1
                    if remaining < 0:
                        raise ValueError("Rollout discovery exceeded the entry limit.")
                    path = directory / entry.name
                    stem, marker, _ = entry.name.partition(".jsonl")
                    if named.fullmatch(entry.name) or marker and stem + marker in hinted_stems:
                        paths.add(_reconcile_rollout_path(home, str(path)))
                    elif depth < 3 and re.fullmatch(r"[0-9]{4}" if depth == 0 else r"[0-9]{2}", entry.name):
                        visit(path, depth + 1)
        except FileNotFoundError:
            if directory in identities:
                raise
            identities[directory] = None

    for store in ("sessions", "archived_sessions"):
        visit(home / store, 0)
    for parent in sorted({path.parent for path in hints} - identities.keys()):
        visit(parent, 3)
    return paths


@dataclass(frozen=True)
class _ReconcileSegment:
    path: Path
    fd: int
    size: int
    decoded_audit: bool = False


@contextlib.contextmanager
def _reconcile_rollout_snapshot(
    home: Path, thread: str, deadline: float, hints: tuple[Any, ...],
    *, catalog_temp_exclusions: tuple[Path, ...] = (), compressed_audit: bool = False,
) -> Iterator[list[_ReconcileSegment]]:
    """Select and hold one ordered history through the snapshot recheck."""
    if not isinstance(thread, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", thread):
        raise ValueError("Invalid rollout thread ID.")
    identities: dict[Path, Optional[tuple[int, int, int, int, int]]] = {}
    pointers = {_reconcile_rollout_path(home, hint) for hint in hints if hint is not None}
    catalog = _reconcile_catalog(home, thread, identities, temp_exclusions=catalog_temp_exclusions)
    if catalog is not None and catalog.history is not None and catalog.history.path is not None:
        pointers.add(_reconcile_rollout_path(home, str(catalog.history.path)))
    paths = _reconcile_rollout_paths(home, thread, identities, deadline, pointers)
    for path in pointers:
        # A missing pointer may be an ordinary move to archived_sessions.
        identities[path] = _reconcile_identity(path)
        if identities[path] is not None:
            paths.add(path)

    if len(paths) > _RECONCILE_SEGMENTS:
        raise ValueError("Rollout discovery exceeded the segment limit.")
    compressed = {path for path in paths if _plaintext_rollout_path(path) != path}
    if compressed_audit and len(paths) == 1 and compressed and pointers:
        source, = compressed
        plain = _plaintext_rollout_path(source)
        # Never infer a compressed history from a name/glob alone. Every
        # receipt/catalog hint must agree, allowing only a move to the archive.
        originals = set()
        for pointer in pointers:
            original = _plaintext_rollout_path(pointer)
            if original == plain:
                continue
            if (home / "sessions" not in original.parents or home / "archived_sessions" not in plain.parents
                    or original.name != plain.name):
                raise _RolloutFormatError("compressed_only")
            originals.add(original)
        if len(originals) > 1:
            raise _RolloutFormatError("compressed_only")
        if catalog is not None:
            _catalog_uses_pagination(catalog.history)
        with _open_compressed_rollout(home, plain, thread, deadline) as (fd, size):
            yield [_ReconcileSegment(source, fd, size, decoded_audit=True)]
            _relay_wait_budget(deadline, 0.0)
            if any(_reconcile_identity(path) != identity for path, identity in identities.items()):
                raise ValueError("Rollout history or catalog changed during verification.")
        return
    for path in compressed:
        if not stat.S_ISREG(_rollout_lstat(path).st_mode):
            raise ValueError("Unsafe compressed rollout candidate.")
        if _plaintext_rollout_path(path) not in paths:
            raise _RolloutFormatError("compressed_only")
    paths -= compressed
    if not paths:
        if catalog is None:
            raise ValueError("No plaintext rollout and no stable catalog for the exact thread.")
        if _catalog_uses_pagination(catalog.history):
            raise _RolloutFormatError("paginated_only")
    # Suppress the live watcher catalog fallback, which takes a disk-backed copy.
    catalog = catalog or _RolloutCatalog(home, thread, checked=True)

    generations = {}
    basenames = set()
    for path in paths:
        match = _RECONCILE_ROLLOUT_NAME.fullmatch(path.name)
        basename, suffix = match.group("base", "suffix")
        basenames.add(basename)
        generation = int(suffix[1:]) if suffix and suffix != ".old" else int(suffix == ".old")
        if generation in generations or suffix and generation == 0:
            raise ValueError("Conflicting plaintext rollout candidates.")
        generations[generation] = path
    if len(basenames) > 1 or (generations and (
        0 not in generations or max(generations) + 1 != len(generations)
        or len(paths) > 2 and any(path.name.endswith(".old") for path in paths)
    )):
        raise ValueError("Ambiguous or incomplete rollout generations.")

    with contextlib.ExitStack() as stack:
        segments = []
        remaining = _RECONCILE_ROLLOUT_BYTES
        for _, path in sorted(generations.items(), reverse=True):
            _relay_wait_budget(deadline, 0.0)
            expected = _reconcile_identity(path)
            twin_path = path.with_suffix(".jsonl.zst") if path.name.endswith(".jsonl") else None
            twin = _reconcile_identity(twin_path) if twin_path is not None else None
            fd, size, storage = stack.enter_context(_open_plaintext_rollout(
                path, home, thread, require_header=True, catalog=catalog,
            ))
            info = os.fstat(fd)
            identity = _file_identity(info)
            if (info.st_nlink != 1 or not 0 < size <= remaining or size != info.st_size
                    or identity != expected or _reconcile_identity(path) != identity
                    or identities.get(path, identity) != identity
                    or storage.compressed_twin and len(paths) > 1):
                raise ValueError("Unsafe, oversized, or changing plaintext rollout.")
            identities[path] = identity
            if twin_path is not None:
                if (storage.compressed_twin != (twin is not None) or _reconcile_identity(twin_path) != twin
                        or identities.get(twin_path, twin) != twin):
                    raise _RolloutFormatError("mixed_history")
                identities[twin_path] = twin
            remaining -= size
            segments.append(_ReconcileSegment(path, fd, size))
        yield segments
        _relay_wait_budget(deadline, 0.0)
        if (any(_file_identity(os.fstat(segment.fd)) != identities[segment.path] for segment in segments)
                or any(_reconcile_identity(path) != identity for path, identity in identities.items())):
            raise ValueError("Rollout history or catalog changed during verification.")


def _reconcile_cursor(segments: list[_ReconcileSegment], offset: Any, fp: Any) -> int:
    if not isinstance(fp, dict) or not _valid_observation_cursor(fp, offset, fp.get("dev"), fp.get("ino")):
        raise ValueError("Missing or malformed rollout cursor fingerprint.")
    # A decoded FD can never prove the identity of the original plaintext
    # inode, even if the filesystem happens to reuse that inode number.
    decoded_audit = len(segments) == 1 and segments[0].decoded_audit
    content = _fingerprint_content(fp)
    for expected in ((content,) if decoded_audit else (fp, content)):
        matches = [
            index for index, segment in enumerate(segments)
            if offset <= segment.size and verify_fd_fingerprint(segment.fd, expected)
            and (offset == 0 or os.pread(segment.fd, 1, offset - 1) == b"\n")
            and (expected is fp or offset > 0 and (
                decoded_audit or index < len(segments) - 1 or "archived_sessions" in segment.path.parts
            ))
        ]
        if len(matches) == 1:
            return matches[0]
        if matches:
            break
    raise ValueError("Rollout cursor has no unique verified segment.")


def _exact_receipt_terminal(
    home: Path, thread: str, turn: str, *hints: Any, catalog_temp_exclusions: tuple[Path, ...] = (),
    compressed_audit: bool = False,
) -> tuple[Optional[Path], Optional[dict[str, Any]], tuple[Optional[str], ...]]:
    deadline = time.monotonic() + _RECONCILE_SECONDS
    path = terminal = None
    client_turn_ids: tuple[Optional[str], ...] = ()
    with _reconcile_rollout_snapshot(
        home, thread, deadline, hints, catalog_temp_exclusions=catalog_temp_exclusions,
        compressed_audit=compressed_audit,
    ) as segments:
        for segment in segments:
            for _, obj, event, _ in _rollout_turn_events(
                segment.fd, segment.size, deadline=deadline, expected_thread=thread, record_limit=_RECONCILE_RECORDS,
            ):
                if obj["payload"].get("turn_id") != turn:
                    continue
                if event == "task_started" and terminal is None:
                    if _question_event_identity_agrees(obj, thread):
                        client_turn_ids = _merge_client_turn_ids(client_turn_ids, obj["payload"])
                    continue
                if not _is_explicit_terminal(obj, turn) or (terminal is not None and obj != terminal):
                    raise ValueError("Conflicting rollout evidence for the exact receipt turn.")
                _reconcile_terminal_identity(obj, thread)
                terminal, path = obj, segment.path
        if path is None and segments:
            path = segments[-1].path
    return path, terminal, client_turn_ids


def _question_event_identity_agrees(event: dict[str, Any], thread: str) -> bool:
    wire = _question_wire()
    payload = event["payload"]
    if event.get("type") == "event_msg":
        kind = _rollout_event_type(payload.get("type"))
        if kind == "task_started" or kind in _ROLLOUT_TERMINAL_EVENTS:
            return wire.rollout_identity_agrees(payload, thread)
    # Message projections can legitimately carry their turn only in metadata.
    return wire.question_record_owner(event, thread)[0]


def _reconcile_terminal_identity(event: dict[str, Any], thread: str) -> None:
    if not _question_event_identity_agrees(event, thread):
        raise ValueError("Conflicting thread or turn identity in rollout evidence.")


def _reconcile_terminal_fields(state: TurnWatchState) -> dict[str, Any]:
    payload = state.terminal_event["payload"]
    error = _decode_turn_error(payload.get("error"))
    if state.terminal_status == "turn_aborted" and payload.get("error") is None:
        error = (state.terminal_observation or {}).get("abort_error") or error
    return {"observed_status": state.terminal_status, "client_turn_id": state.client_turn_id,
            "abort_reason": payload.get("reason")
            if state.terminal_status == "turn_aborted" else None, **_result_error_projection(error)}


def _make_checkpoint_callback(
    bridges_dir: Path,
    project: str,
    round_id: str,
    rdir: Path,
    run_token: str,
    *,
    dispatch_seq: Optional[int] = None,
) -> Callable[[dict[str, Any]], bool]:
    def _on_checkpoint(cp: dict[str, Any]) -> bool:
        tid = cp.get("target_turn_id")
        with state_lock(bridges_dir, project):
            state = _read_state_unlocked(bridges_dir, project)
            active = _active_round_path(project_dir(bridges_dir, project), round_id, state, rdir)
            dpath = active / "dispatch.json"
            dmeta = _read_runtime_json(dpath)
            _check_round_identity(dmeta, project, round_id, dpath)
            cur = state["in_flight_rounds"].get(round_id)
            _assert_round_scope(active, state, dmeta, cur)
            current = _merge_dispatch_records(cur, dmeta)
            if (not current or current.get("run_token") != run_token or current.get("dispatch_seq") != dispatch_seq
                    or current.get("phase") in ("finalized", "rejected") or not _nonempty_text(tid)
                    or current.get("target_turn_id") not in (None, tid)):
                return False
            if cp.get("terminal_event") is None:
                settled = _read_runtime_json(active / "result.json")
                if settled and _terminal_receipt(settled) and not _conflicting_run_ownership(settled, current):
                    return False
            if "terminal_observation_v1" in cp and _validated_terminal_observation(
                current, cp, current.get("thread_id"),
            ) is None:
                cp = {key: value for key, value in cp.items() if key != "terminal_observation_v1"}
            current["checkpoint"] = _choose_checkpoint(current.get("checkpoint"), cp, current.get("target_turn_id"), tid)
            current["target_turn_id"] = tid
            if current.get("phase") in ("intent", "unknown"):
                current["phase"] = "queued"
            if dmeta != current:
                _write_json_atomic(dpath, current)
            if cur != current:
                state["in_flight_rounds"][round_id] = current
                _write_state_unlocked(bridges_dir, project, state)
            return current["checkpoint"] == cp

    return _on_checkpoint


@dataclass(frozen=True)
class _RolloutBoundary:
    offset: int
    fingerprint: dict[str, Any]
    active: set[str]
    pending_null_aborts: list[tuple[dict[str, Any], set[str]]]
    history: _OpenRolloutHistory
    observation_idle: bool


def _check_rollout_turns(
    fd: int, offset: int, storage: _PlaintextStorage, *, strict: bool = False, deadline: Optional[float] = None,
    expected_thread: Optional[str] = None, identity_thread: Optional[str] = None, compressed_snapshot: bool = False,
) -> _OpenRolloutHistory:
    try:
        return _scan_open_rollout_turns(
            fd, offset, strict=strict or storage.compressed_twin, deadline=deadline, expected_thread=expected_thread,
            identity_thread=identity_thread, record_limit=_RECONCILE_RECORDS if compressed_snapshot else None,
            require_consistent_events=compressed_snapshot,
        )
    except (OSError, ValueError) as exc:
        if storage.compressed_twin:
            raise _RolloutFormatError("mixed_history") from exc
        raise


def _capture_rollout_boundary(
    path: Path, raw_offset: Optional[int] = None, *, inspect_open_turns: bool = False,
    home: Optional[Path] = None, thread: Optional[str] = None, require_header: bool = False,
) -> _RolloutBoundary:
    """Capture the cursor and the state preceding it from the same log generation."""
    with _open_plaintext_rollout(path, home, thread, require_header=require_header,
                                 require_current_path=True) as (fd, size, storage):
        offset = _line_boundary_on_fd(fd, size if raw_offset is None else raw_offset)
        fingerprint = compute_fd_fingerprint(fd, offset)
        history = _check_rollout_turns(fd, offset, storage, strict=inspect_open_turns, identity_thread=thread) if (
            inspect_open_turns or storage.compressed_twin
        ) else None
        prefix = history if history is not None else _OpenRolloutHistory()
        active, pending = scan_history_state_before_offset(
            path, offset, fd=fd, require_complete=inspect_open_turns, open_history=prefix if history is None else None,
            identity_thread=thread,
        )
        if inspect_open_turns and (
            os.fstat(fd).st_size < size or fingerprint["offset"] != offset or not verify_fd_fingerprint(fd, fingerprint)
        ):
            raise OSError("Rollout changed while verifying the dispatch boundary.")
    return _RolloutBoundary(offset, fingerprint, active, pending, prefix, prefix.idle)


def _require_dispatch_rollout_identity(path: Path, fingerprint: dict[str, Any]) -> None:
    # A descriptor can still verify after its directory entry was replaced.
    path = _platform_path(path.absolute())
    with _desktop_parent_fd(Path(path.anchor), path) as parent:
        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    if (not stat.S_ISREG(info.st_mode) or info.st_size < fingerprint["offset"]
            or (info.st_dev, info.st_ino) != (fingerprint["dev"], fingerprint["ino"])):
        raise OSError(f"Rollout path changed after the dispatch snapshot: {path}")


def _seed_watch_question_prefix(
    follower: RolloutFollower, watch_state: TurnWatchState, fingerprint: dict[str, Any],
) -> None:
    """Seed calls before the cursor when the optional question history is verifiable."""
    records, calls = follower.skipped_question_prefix
    if not follower.session_verified or follower.fd is None:
        return
    if calls is None:
        watch_state.question_observation_enabled = False
        return
    if not calls:
        return
    offset = fingerprint["offset"]
    if records <= _RECONCILE_RECORDS and offset <= _RECONCILE_ROLLOUT_BYTES:
        try:
            tracker, verified = _scan_questions(follower.fd, offset, follower.thread_id)
        except ValueError:
            watch_state.question_observation_enabled = False
            return
        except DesktopTaskError as exc:
            if exc.reason != "timeout":
                raise
        else:
            if verified != fingerprint:
                raise _RolloutFormatError("unavailable")
            watch_state.question_tracker = tracker
            return
    # The cursor proves which calls came before the watched segment, even
    # when replaying their full question evidence exceeds the optional budget.
    if not verify_fd_fingerprint(follower.fd, fingerprint):
        raise _RolloutFormatError("unavailable")
    history = watch_state.attached_history or watch_state.question_history
    if history is None or not history.prefix_complete:
        watch_state.question_observation_enabled = False
        return
    watch_state.question_tracker = _QuestionTracker(deepcopy(history), skipped_calls=calls)


def _open_active_turn_watch(
    rollout_path: Path, codex_home: Path, thread_id: str, *, require_header: bool = False,
    expected_turn: Optional[_OpenRolloutTurn] = None, turn_id: Optional[str] = None,
    observe_questions: bool = True,
) -> tuple[RolloutFollower, TurnWatchState]:
    with _open_plaintext_rollout(rollout_path, codex_home, thread_id, require_header=require_header,
                                 require_current_path=True) as (fd, size, storage):
        end = _line_boundary_on_fd(fd, size)
        _validate_rollout_session_range(fd, 0, end, thread_id)
        history = _check_rollout_turns(fd, end, storage, identity_thread=thread_id)
        pinned = expected_turn.turn_id if expected_turn is not None else turn_id
        turn = history.open_turn(pinned) if pinned is not None else history.latest()
        if pinned is not None and (turn is None or expected_turn is not None and turn != expected_turn):
            raise DesktopTaskError(
                "attach_turn_unavailable", "The requested turn is no longer open or its ownership is ambiguous.",
                turn_id=pinned,
            )
        if turn is None:
            if not history.count:
                raise RuntimeError("No active open turn found in the rollout. Use plain watch to wait for a future turn.")
            raise RuntimeError("The latest open turn is ambiguous. Use plain watch or retry after the rollout clarifies.")
        start_fp = compute_fd_fingerprint(fd, turn.start_offset)
        prior = _check_rollout_turns(fd, turn.start_offset, storage, identity_thread=thread_id)
        watch_state = TurnWatchState(
            target_turn_id=turn.turn_id, attached_turn=turn, attached_history=prior,
            active_turns={key for key in prior.active if isinstance(key, str)},
            observation_prefix_idle=prior.idle, question_observation_enabled=observe_questions,
        )
        follower = RolloutFollower(
            rollout_path, turn.start_offset, codex_home, thread_id, expected_fingerprint=start_fp,
            require_header=require_header, survey_question_prefix=observe_questions,
        )
        follower.replay_opening = turn
        try:
            follower.open(snapshot_fd=fd, storage=storage)
            if observe_questions:
                _seed_watch_question_prefix(follower, watch_state, start_fp)
        except BaseException:
            follower.close()
            raise
    return follower, watch_state


def _queue_command_rejected(result: subprocess.CompletedProcess[str], thread_id: str) -> bool:
    """Recognize deterministic refusals from a failed Codex queue subprocess."""
    if result.returncode <= 0 or (result.stdout or "").strip():
        return False
    diagnostic = (result.stderr or "").strip()
    if re.match(r"^(?:error:\s*)?(?:(?:codex )?queue )?rejected\b", diagnostic, re.I):
        return True
    if result.returncode == 1:
        return diagnostic == (
            "Error: failed to queue session message: thread/queue/add failed: failed to read thread: "
            f"invalid thread-store request: no rollout found for thread id {thread_id} (code -32603)"
        )
    if result.returncode != 2 or not diagnostic:
        return False

    heading, *details = diagnostic.splitlines()
    required = heading == "error: the following required arguments were not provided:"
    bad_argument = re.fullmatch(r"error: unexpected argument '.+' found", heading)
    bad_value = re.fullmatch(
        r"error: invalid value '.*' for '--[a-z][a-z0-9-]*(?:[ \t]+[^']+)?'(?::[ \t]+(?P<reason>.*))?",
        heading,
    )
    if not (required or bad_argument or bad_value):
        return False
    if bad_value and bad_value["reason"] not in (
        None,
        "expected a WebSocket URL",
        "relative URL without a base",
        "invalid UUID",
        "invalid UUID format",
        "invalid digit found in string",
        "cannot parse integer from empty string",
        "number too large to fit in target type",
        "number too small to fit in target type",
    ):
        return False

    detail_pattern = (
        r"  --(?:thread <THREAD>|message <(?:TEXT|MESSAGE)>)"
        if required else
        r"  (?:tip: (?:a similar argument exists: '.+'|to pass '.+' as a value, use '.+')|\[possible values: .+\])"
    )
    for index, line in enumerate(details):
        if re.fullmatch(
            r"Usage: codex queue(?: \[OPTIONS\])?"
            r"(?: --thread <THREAD> --message <(?:TEXT|MESSAGE)>"
            r"(?: --resume(?: --remote <ADDR>)?| --remote <ADDR>(?: --resume)?)?)?",
            line,
        ):
            return (
                all(not detail.strip() or re.fullmatch(detail_pattern, detail) for detail in details[:index])
                and all(not detail.strip() or detail == "For more information, try '--help'."
                        for detail in details[index + 1:])
            )
    return False


def _runtime_output_path(root: Path, raw: str, round_dir: Path, option: str) -> Path:
    if not raw or not raw.strip():
        raise ValueError(f"Empty {option} path.")
    supplied = Path(raw).expanduser().absolute()
    _validate_identifier(supplied.name, "output filename")
    path = _checked_root_path(str(supplied.parent), option) / supplied.name
    if not _path_within(path, root):
        raise ValueError(f"{option} must be inside the runtime root {root}: {path}")
    parts = tuple(_identifier_key(part) for part in path.relative_to(root).parts)
    control_names = {"state.json", "round_meta.json", "dispatch.json", "result.json", "plugin.json"}
    control_names.add("task.md" if option == "--report-file" else "report.md")
    if (any(part.startswith(".") for part in parts) or parts[0] == "profiles"
            or parts[-1] in control_names
            or (parts[0] == "projects" and not _path_within(path, round_dir))):
        raise ValueError(f"{option} would use a reserved runtime path: {path}")
    _check_path_type(path, directory=False, content=_is_content_path(path))
    return path


@dataclass(frozen=True)
class DispatchPlan:
    round_id: str
    round_dir: Path
    round_seq: int
    mode: str
    batch_id: Optional[str]
    thread_id: str
    repo_path: Optional[str]
    prepared_repo: Optional[str]
    codex_home: Path
    rollout_path: Path
    require_rollout_header: bool
    task_path: Path
    report_path: Path
    has_task: bool
    profile: dict[str, str]
    inline_directive: Optional[str]
    rework_batch_key: Optional[str]
    run_token: str
    message: str
    profile_source: str
    role_models: dict[str, Any]
    role_models_source: str
    warnings: list[dict[str, Any]]


def _plan_dispatch(
    args: argparse.Namespace, pdir: Path, state: dict[str, Any], rdir: Optional[Path],
    metadata: Optional[dict[str, Any]], profile: dict[str, str], directive: Optional[str], *,
    profile_source: str = "pinned", role_pin: Optional[tuple[dict[str, Any], str]] = None,
    main_effort: Optional[str] = None,
) -> DispatchPlan:
    """Validate and render one attempt without changing persistent state or starting live observers."""
    codex_home = _resolve_effective_codex_home(args.codex_home if args.codex_home is not None else state.get("codex_home"))
    thread_id, repo_path = state["thread_id"], normalize_path_str(state.get("repo_path"))
    allocation = {"round_seq": state.get("round_seq", 0), "in_flight_rounds": state["in_flight_rounds"]}
    if rdir is not None:
        round_id = args.round_id
        if round_id in state["in_flight_rounds"]:
            raise RuntimeError(
                f"Round {round_id!r} already has an in-flight dispatch "
                f"(token={state['in_flight_rounds'][round_id].get('run_token')}). "
                "Use `watch --resume-inflight` or allocate a new round id."
            )
        existing_res = _read_runtime_json(rdir / "result.json")
        if existing_res and existing_res.get("status") in TERMINAL_STATUSES:
            raise RuntimeError(
                f"Round {round_id!r} is already finalized with status={existing_res.get('status')!r}. "
                "Allocate a new round id instead of re-dispatching."
            )
        existing_disp = _read_runtime_json(rdir / "dispatch.json")
        if existing_disp and existing_disp.get("phase") in ("intent", "queued", "unknown", "queued_after_nonzero_exit", "finalized"):
            raise RuntimeError(
                f"Round {round_id!r} already has dispatch.json with phase={existing_disp.get('phase')!r} "
                "and cannot be re-dispatched. Allocate a new round id or reconcile via `watch --resume-inflight`."
            )
        _sync_round_seq_from_explicit_id(allocation, round_id)
    else:
        round_id = _allocate_free_round_id_unlocked(pdir, allocation)
        rdir = _active_round_path(pdir, round_id, state)

    root = args.bridges_dir
    task_path = Path(args.task_file).expanduser().absolute() if args.task_file else (rdir / "task.md")
    if args.task_text is not None and args.task_file is not None:
        task_path = _runtime_output_path(root, args.task_file, rdir, "--task-file")
    report_path = (_runtime_output_path(root, args.report_file, rdir, "--report-file")
                   if args.report_file is not None else rdir / "report.md")

    prepared_repo = _prepared_repo_path(metadata, rdir / "task.md")
    _assert_external_root(rdir, repo=prepared_repo, codex_home=str(codex_home))
    for output in (report_path, *([task_path] if args.task_text is not None else [])):
        _assert_external_root(output.parent, repo=repo_path, codex_home=str(codex_home))
        if prepared_repo and prepared_repo != repo_path:
            _assert_external_root(output.parent, repo=prepared_repo)
    if _identifier_key(str(task_path.resolve())) == _identifier_key(str(report_path.resolve())):
        raise ValueError("Task and report must use distinct files.")
    if prepared_repo and prepared_repo != repo_path and not args.allow_repo_mismatch:
        raise RuntimeError(
            f"Round {round_id!r} was prepared for repo {prepared_repo!r}, but project {args.project!r} is now "
            f"bound to repo {repo_path!r}. Rebind to the original repo, prepare a new round, or pass --allow-repo-mismatch."
        )

    if profile["name"] != DEFAULT_PROFILE and args.raw_message is not None:
        raise RuntimeError("--raw-message is incompatible with a non-default workflow profile.")
    locked = metadata or {}
    dispatch_pinned = locked.get("dispatch_pinned") is True and "prepared_at" not in locked
    task_exists = _check_path_type(task_path, directory=False, content=_is_content_path(task_path))
    if locked.get("mode"):
        mode = locked["mode"]
        if args.mode is not None and args.mode != mode:
            raise RuntimeError(f"Round {round_id!r} was prepared with locked mode {mode!r}, refusing conflicting `--mode {args.mode}`.")
        if args.raw_message is not None and mode in ("design", "review") and not dispatch_pinned:
            raise RuntimeError(
                f"Refusing `--raw-message` on prepared read-only `{mode}` round {round_id!r} "
                "because it would bypass read-only & report-path prompt guardrails."
            )
    elif args.mode is not None:
        mode = args.mode
    elif args.round_id is not None and task_exists:
        raise RuntimeError(
            f"Legacy round {round_id!r} has {task_path.name} but no round_meta.json; "
            "pass an explicit `--mode design|impl|review|custom` so read-only tasks are never silently misrouted."
        )
    else:
        mode = "custom" if args.raw_message is not None else "impl"
    if not isinstance(mode, str) or mode not in MODE_PROMPTS:
        raise ValueError(f"Invalid locked dispatch mode: {mode!r}.")

    batch_id = locked.get("batch_id")
    if batch_id is not None:
        if args.batch_id is not None and args.batch_id != batch_id:
            raise RuntimeError(
                f"Round {round_id!r} was prepared with locked batch_id {batch_id!r}, "
                f"refusing conflicting `--batch-id {args.batch_id}`."
            )
    else:
        batch_id = args.batch_id

    if args.task_text is not None:
        try:
            args.task_text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("--task-text must be valid UTF-8.") from exc
    has_task = task_exists or args.task_text is not None
    if not has_task and args.raw_message is None:
        raise FileNotFoundError(
            f"Task file does not exist: {task_path}. Provide --task-file, --task-text, --raw-message, or run prepare-round first."
        )
    rework_batch_key = (batch_id or "default") if args.rework else None
    if rework_batch_key is not None:
        max_loops = int(state.get("max_auto_loops", 3))
        count = len(state["batch_rework_tokens"].get(rework_batch_key, []))
        if count >= max_loops:
            raise RuntimeError(
                f"Auto-rework circuit breaker tripped for batch {rework_batch_key!r}: "
                f"{count}/{max_loops} rework loops already reserved/used. Escalate to the user."
            )
    if args.allow_resume:
        lock_state = writer_lock_state(codex_home, thread_id)
        if lock_state != "idle":
            raise RuntimeError(
                f"Refusing `--allow-resume` because writer lock state for thread {thread_id} is `{lock_state}` "
                "(must be confirmed `idle`). Drop `--allow-resume` when Codex Desktop is running."
            )

    rollout_path = _resolve_rollout_path(codex_home, thread_id, state["rollout_path"])
    nonce = uuid.uuid4().hex[:8]
    run_token = f"{quote(args.project, safe='')}:{quote(round_id, safe='')}:{nonce}"
    roles, role_source = role_pin if role_pin is not None else _pinned_roles(metadata or {})
    body = args.raw_message
    if body is None:
        body = MODE_PROMPTS[mode].format(task_path=task_path, report_path=report_path)
        if profile["name"] != DEFAULT_PROFILE and directive is not None:
            body += f"\n\nProfile directive ({profile['name']}): {directive}"
        if summary := _role_summary(roles):
            body += ("\n\nRole model overrides (supersede profile defaults; pass exact model/effort to spawn_agent "
                     f"unless task.md overrides): {summary}.")
    if profile["name"] != DEFAULT_PROFILE:
        body += (f"\n\nRead the workflow profile pinned in `{rdir / 'round_meta.json'}` at `profile.text`. "
                 "Apply it within the mode and task instructions above.")
    message = f"{format_run_marker(run_token)}\n{body}"
    return DispatchPlan(round_id=round_id, round_dir=rdir, round_seq=allocation["round_seq"], mode=mode, batch_id=batch_id,
                        thread_id=thread_id, repo_path=repo_path, prepared_repo=prepared_repo, codex_home=codex_home,
                        rollout_path=rollout_path, require_rollout_header=str(rollout_path) != state.get("rollout_path"),
                        task_path=task_path, report_path=report_path, has_task=has_task,
                        profile=profile, inline_directive=directive, rework_batch_key=rework_batch_key,
                        role_models=roles, role_models_source=role_source, warnings=_persistent_warnings(main_effort, roles),
                        run_token=run_token, message=message, profile_source=profile_source)


def _resolve_watch_timeout(explicit: Optional[float], config: dict[str, Any]) -> float:
    return explicit if explicit is not None else config.get("watch_timeout_sec", float(_WATCH_TIMEOUT_DEFAULT))


def _resolve_reviewer_limit(args: argparse.Namespace, config: dict[str, Any]) -> Optional[int]:
    override = getattr(args, "max_reviewers", None)
    return config.get("max_reviewers_per_round") if override is None else override or None


def _watch_defaults(args: argparse.Namespace) -> tuple[float, Optional[int]]:
    needs_limit = getattr(args, "max_reviewers", None) is None
    config = {}
    if args.timeout is None or needs_limit:
        config = _read_bridge_config(args.bridges_dir, resolve_profile=False,
                                     ignore_watch_timeout=args.timeout is not None) or {}
    return _resolve_watch_timeout(args.timeout, config), _resolve_reviewer_limit(args, config)


def _reviewer_limit_arg(value: str) -> int:
    if not re.fullmatch(r"[0-9]+", value):
        raise argparse.ArgumentTypeError("Expected a non-negative decimal integer.")
    try:
        return int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Reviewer limit is too large.") from exc


def _add_role_args(command: argparse.ArgumentParser, *, unset: bool = False) -> None:
    for role, field in _ROLE_LEAVES:
        flag = f"--{role}-{field}"
        if unset:
            command.add_argument(flag, action="store_true")
        else:
            command.add_argument(flag, metavar="MODEL" if field == "model" else "EFFORT")


def _add_reviewer_limit_args(command: argparse.ArgumentParser) -> None:
    options = command.add_mutually_exclusive_group()
    options.add_argument("--max-reviewers", type=_reviewer_limit_arg, metavar="N",
                         help="Pause after more than N reviewers have spawned (0 disables)")
    options.add_argument("--no-loop-guard", dest="max_reviewers", action="store_const", const=0,
                         help="Disable the watcher reviewer limit for this invocation")


def _reviewer_limit_flag(limit: Optional[int]) -> str:
    return "--no-loop-guard" if limit is None else f"--max-reviewers={limit}"


def _print_dispatch_preview(args: argparse.Namespace, plan: DispatchPlan, notify: Optional[int]) -> None:
    if args.json:
        print(json.dumps({
            "dry_run": True, "project": args.project, "round_id": plan.round_id,
            "round_provisional": args.round_id is None, "run_token_provisional": True,
            "mode": plan.mode, "batch_id": plan.batch_id, "thread_id": plan.thread_id, "repo_path": plan.repo_path,
            "task_path": str(plan.task_path) if plan.has_task else None, "report_path": str(plan.report_path),
            "profile": plan.profile, "profile_source": plan.profile_source, "inline_directive": plan.inline_directive,
            "role_models": plan.role_models, "role_models_source": plan.role_models_source, "warnings": plan.warnings,
            "rework": args.rework, "message": plan.message,
            "watch_timeout_sec": args.timeout, "notify_interval_sec": notify,
            "max_reviewers_per_round": args.reviewer_limit,
            "recommended_notification_timeout_sec": notify,
        }, ensure_ascii=False, indent=2))
    else:
        round_note = " (provisional round ID)" if args.round_id is None else ""
        print(f"Dry run for {args.project}/{plan.round_id}{round_note}, mode {plan.mode}, profile {plan.profile['name']}.")
        print(f"Monitor timeout: {args.timeout:g}s. Reminder cadence: {str(notify) + 's' if notify is not None else 'Auto'}.")
        print(f"Reviewer limit: {args.reviewer_limit if args.reviewer_limit is not None else 'Off'}.")
        _print_effort_warnings(plan.warnings)
        print("Run token is provisional.")
        print(plan.message)


def _guard_dispatch_active_turn(
    args: argparse.Namespace, plan: DispatchPlan, history: Optional[_OpenRolloutHistory],
) -> None:
    assert history is not None
    # Keep the legacy cursor fields for replay. Admission uses the decoded history
    # so an already-resolved abort in that cursor cannot block a fresh dispatch.
    pending_aborts = sum(obj["payload"]["type"] == "turn_aborted" for obj, _ in history.pending)
    if getattr(args, "allow_queue_while_active", False) or not (history.count or pending_aborts):
        return
    active_turns = sorted(turn_id for turn_id in history.active if isinstance(turn_id, str))
    count = max(history.count, len(active_turns))
    latest = history.latest()
    turn_id = latest.turn_id if latest is not None else None
    started_at = latest.started_at if latest is not None else None
    attach = _active_turn_attach_command(args.project)
    facts = [f"count={count}"]
    if turn_id is not None:
        facts.append(f"id={turn_id!r}")
    if started_at is not None:
        facts.append(f"started_at={started_at}")
    raise DesktopTaskError(
        "active_turn_in_progress",
        f"The bound rollout already has an active or unresolved open turn ({', '.join(facts)}). "
        f"Use `{attach}` or pass --allow-queue-while-active to queue behind it.",
        project=args.project, thread_id=plan.thread_id, active_turn_count=count,
        active_turn_id=turn_id, active_turn_started_at=started_at, active_turns=active_turns,
        active_turn_trigger=latest.turn_trigger if latest else None,
        pending_null_abort_count=pending_aborts, attach_command=attach,
    )


def cmd_dispatch(args: argparse.Namespace) -> int:
    started_monotonic = time.monotonic()
    bridges_dir = args.bridges_dir
    pdir = project_dir(bridges_dir, args.project)
    with _binding_command_lock(bridges_dir, args.project, shared=args.dry_run):
        state = _read_state_unlocked(bridges_dir, args.project)
        _require_binding(state)
        _assert_no_relay_activity(bridges_dir, args.project)
        selected = _active_round_path(pdir, args.round_id, state) if args.round_id is not None else None
        metadata = _read_runtime_json(selected / "round_meta.json") if selected is not None else None
        if metadata is not None and "desktop_relay" in metadata:
            raise DesktopTaskError("reserved_round", "A dedicated Desktop relay round cannot be dispatched again.")
        profile_metadata = metadata
        if selected is not None and metadata is None:
            receipt_path = selected / "dispatch.json"
            receipt = _read_runtime_json(receipt_path)
            if receipt is not None:
                _check_round_identity(receipt, args.project, selected.name, receipt_path)
                if _receipt_owner(receipt, selected.name, require_sequence=False) is None:
                    raise ValueError(f"Cannot verify ownership of the legacy dispatch receipt for round {selected.name!r}.")
                # Earlier bridge versions dispatched some rounds without round metadata.
                profile_metadata = {}
        config = _read_bridge_config(bridges_dir, resolve_profile=False) or {}
        role_pin = _round_roles(args, config, profile_metadata)
        args.timeout = _resolve_watch_timeout(args.timeout, config)
        args.reviewer_limit = _resolve_reviewer_limit(args, config)
        profile, directive, profile_source = _round_profile(
            bridges_dir, state, args.profile, profile_metadata, bridge_config=config,
        )
        planned_state = deepcopy(state)
        needs_reconciliation = reconcile_project_state_unlocked(
            bridges_dir, args.project, planned_state, write=False, keep_preview=True,
        )
        plan = _plan_dispatch(args, pdir, planned_state, selected, metadata, profile, directive,
                              profile_source=profile_source, role_pin=role_pin, main_effort=config.get("thinking"))
        if args.dry_run:
            boundary = _capture_rollout_boundary(
                plan.rollout_path, inspect_open_turns=True, home=plan.codex_home, thread=plan.thread_id,
                require_header=plan.require_rollout_header,
            )
            _guard_dispatch_active_turn(args, plan, boundary.history)
            _require_dispatch_rollout_identity(plan.rollout_path, boundary.fingerprint)
            if needs_reconciliation:
                raise RuntimeError("Project state needs reconciliation; run status before previewing dispatch.")
            _print_dispatch_preview(args, plan, config.get("notify_interval_sec"))
            return 0

        dispatch_meta, codex_bin = _reserve_dispatch(
            args, plan, state, metadata, needs_reconciliation=needs_reconciliation,
        )
    return _run_dispatch(args, plan, dispatch_meta, codex_bin, started_monotonic=started_monotonic)


def _reserve_dispatch(
    args: argparse.Namespace, plan: DispatchPlan, state: dict[str, Any],
    metadata: Optional[dict[str, Any]], *, deadline: Optional[float] = None, needs_reconciliation: bool = False,
) -> tuple[dict[str, Any], str]:
    bridges_dir = args.bridges_dir
    round_id, rdir = plan.round_id, plan.round_dir
    effective_mode, effective_batch_id = plan.mode, plan.batch_id
    codex_home, thread_id, repo_path = plan.codex_home, plan.thread_id, plan.repo_path
    task_path, report_path = plan.task_path, plan.report_path
    run_token = plan.run_token
    rework_batch_key = plan.rework_batch_key
    rollout_path = plan.rollout_path

    relay = (metadata or {}).get("desktop_relay")
    if relay is not None and os.path.lexists(report_path):
        raise DesktopTaskError("report_exists", "A dedicated relay round must start without a report.")
    pre_head = capture_git_head(repo_path)
    report_before_meta = ({"exists": False, "size": 0, "non_empty": False, "sha256": None}
                          if relay is not None else stat_file_digest(report_path))
    boundary = _capture_rollout_boundary(
        rollout_path, inspect_open_turns=relay is None, home=codex_home, thread=thread_id,
        require_header=relay is not None or plan.require_rollout_header,
    )
    if relay is None:
        _guard_dispatch_active_turn(args, plan, boundary.history)
    elif boundary.active or boundary.pending_null_aborts:
        raise DesktopTaskError("launcher_busy", "The Desktop launcher rollout has an active or unresolved turn.")

    codex_bin = find_codex_binary()
    _require_dispatch_rollout_identity(rollout_path, boundary.fingerprint)
    if needs_reconciliation:
        reconcile_project_state_unlocked(bridges_dir, args.project, state)
    state["rollout_path"] = str(rollout_path)
    if metadata is None:
        _write_json_atomic(rdir / "round_meta.json", {
            "project": args.project, "round_id": round_id, "mode": effective_mode, "batch_id": effective_batch_id,
            "repo_path": plan.prepared_repo or repo_path, "thread_id": thread_id,
            "task_path": str(task_path) if plan.has_task else None, "report_path": str(report_path),
            "dispatch_pinned": True, "profile": plan.profile, "profile_source": plan.profile_source,
            "inline_directive": plan.inline_directive,
            "role_models": plan.role_models, "role_models_source": plan.role_models_source,
        })
    if args.task_text is not None:
        _write_task_atomic(task_path, args.task_text)
    if rework_batch_key is not None:
        tokens = state["batch_rework_tokens"].setdefault(rework_batch_key, [])
        tokens.append(run_token)
        state["batch_loops"][rework_batch_key] = len(tokens)
    state["round_seq"] = plan.round_seq

    state["dispatch_seq"] = int(state.get("dispatch_seq", 0)) + 1
    dispatch_seq = state["dispatch_seq"]

    dispatch_meta: dict[str, Any] = {
        "phase": "intent",
        "dispatch_seq": dispatch_seq,
        "project": args.project,
        "round_id": round_id,
        "mode": effective_mode,
        "batch_id": effective_batch_id,
        "rework_batch_key": rework_batch_key,
        "thread_id": thread_id,
        "rollout_path": str(rollout_path),
        "repo_path": repo_path,
        "codex_home": str(codex_home),
        "start_offset": boundary.offset,
        "start_fingerprint": boundary.fingerprint,
        "pre_active_turns": sorted(boundary.active),
        "pre_pending_null_aborts": serialize_pending_null_aborts(boundary.pending_null_aborts),
        "pre_observation_idle": boundary.observation_idle,
        **({"pre_question_history_v1": boundary.history.question_checkpoint()}
           if boundary.history is not None and not boundary.observation_idle else {}),
        "run_token": run_token,
        "target_turn_id": None,
        "checkpoint": None,
        "queued_message_id": None,
        "pre_head": pre_head,
        "report_before_meta": report_before_meta,
        "task_path": str(task_path) if task_path.exists() else None,
        "report_path": str(report_path),
        "dispatched_at": now_iso(),
        "queue_stdout": None,
    }
    _ensure_desktop_deadline(deadline)
    _write_json_atomic(rdir / "dispatch.json", dispatch_meta)
    state["in_flight_rounds"][round_id] = dispatch_meta
    _write_state_unlocked(bridges_dir, args.project, state)

    return dispatch_meta, codex_bin


def _standalone_report_args(path: Optional[Path], baseline: Optional[dict[str, Any]]) -> list[str]:
    if path is None:
        return []
    flags = ["--report-file=" + str(path.absolute())]
    if baseline is not None:
        digest = baseline["sha256"] if baseline["exists"] else "missing"
        flags.append("--report-baseline=" + digest)
    return flags


def _question_watch_command(
    args: argparse.Namespace, round_id: Optional[str], turn_id: str,
    *, report_path: Optional[Path] = None, report_before_meta: Optional[dict[str, Any]] = None,
    disable_guard: bool = False, codex_home: Optional[Path] = None,
) -> str:
    command = _question_cli(args, "watch", codex_home=codex_home)
    if round_id:
        command.extend(("--resume-inflight", "--round-id=" + round_id))
    else:
        command.extend(("--attach-active", "--turn-id=" + turn_id))
        command.extend(_standalone_report_args(report_path, report_before_meta))
    paused_limit = getattr(args, "reviewer_limit", None) if not disable_guard else None
    command.extend((_reviewer_limit_flag(paused_limit), "--json"))
    if disable_guard:
        if getattr(args, "no_question_pause", False):
            command.append("--no-question-pause")
        command.extend("--ignore-call-id=" + call for call in getattr(args, "ignore_call_id", ()))
        if getattr(args, "no_sidebar_badge", False):
            command.append("--no-sidebar-badge")
    return shlex.join(command)


def _question_cli(args: argparse.Namespace, command: str, *, codex_home: Optional[Path] = None) -> list[str]:
    result = [sys.executable, "-B", str(SOURCE_FILE), "--bridges-dir=" + str(args.bridges_dir)]
    home = codex_home or args.codex_home
    if home is not None:
        result.append("--codex-home=" + str(home))
    return result + [command, "--project=" + args.project]


def _question_probe(
    args: argparse.Namespace, thread: str,
) -> Callable[[_QuestionTracker, Optional[str]], list[dict[str, Any]]]:
    ignored = frozenset(getattr(args, "ignore_call_id", ()))

    def probe(tracker: _QuestionTracker, turn: Optional[str]) -> list[dict[str, Any]]:
        if getattr(args, "no_question_pause", False):
            return []
        pending = _pending_questions(args.bridges_dir, args.project, thread, tracker.pending(turn))
        return pending if any(q["call_id"] not in ignored and not q["reply_submitted"] for q in pending) else []

    return probe


def _print_question_pause(
    args: argparse.Namespace, watch_state: TurnWatchState, round_id: Optional[str], badge: Optional[_SidebarBadge],
    *, answer_receipt: Optional[dict[str, Any]] = None, emit: bool = True,
    report_path: Optional[Path] = None, report_before_meta: Optional[dict[str, Any]] = None,
) -> int:
    if badge is not None:
        badge.exit_code = EXIT_QUESTION_PENDING
    if not emit:
        return EXIT_QUESTION_PENDING
    pending = watch_state.pending_questions
    ignored = frozenset(getattr(args, "ignore_call_id", ()))
    question = next(q for q in pending if q["call_id"] not in ignored and not q["reply_submitted"])
    call = question["call_id"]
    answer_command = None
    if question["question_kind"] == "blocking":
        note = "Answer this blocking question in Codex Desktop, then resume watching."
    else:
        command = _question_cli(args, "answer-question")
        command.append("--call-id=" + call)
        if len(question["questions"]) == 1:
            command.append("--answer=<ANSWER>")
        else:
            command.extend(f"--answer-item={index}=<ANSWER_{index}>" for index in range(len(question["questions"])))
        command.extend(("--watch", "--json", _reviewer_limit_flag(getattr(args, "reviewer_limit", None))))
        if round_id is None:
            command.extend(_standalone_report_args(report_path, report_before_meta))
        answer_command = shlex.join(command)
        note = "Submit an answer with answer-question, or answer in Codex Desktop."
        if not question["hook_active"]:
            note += " No live question-reply hook was detected. Check Desktop Settings → Hooks."
    out = {**question, "status": "question_pending", "pending_questions": pending,
           "answer_command": answer_command, "note": note, "round_id": round_id,
           "watch_command": _question_watch_command(
               args, round_id, question["turn_id"], report_path=report_path, report_before_meta=report_before_meta,
           )}
    if answer_receipt is not None:
        out["answer_receipt"] = answer_receipt
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return EXIT_QUESTION_PENDING


def _print_loop_limit(
    args: argparse.Namespace, watch_state: TurnWatchState, round_id: Optional[str],
    badge: Optional[_SidebarBadge], home: Path, thread: str,
    *, answer_receipt: Optional[dict[str, Any]] = None, report_path: Optional[Path] = None,
    report_before_meta: Optional[dict[str, Any]] = None,
) -> int:
    assert watch_state.loop_limit_observation is not None and args.reviewer_limit is not None
    turn, sampled = watch_state.loop_limit_observation
    observed = sampled["role_counts"]["reviewer"]
    resume = _question_watch_command(
        args, round_id, turn, report_path=report_path, report_before_meta=report_before_meta,
        disable_guard=True, codex_home=home,
    )
    if badge is not None:
        badge.exit_code = EXIT_LOOP_LIMIT
    out = {
        "status": "loop_limit_exceeded", "reason": "max_reviewers_exceeded",
        "project": args.project, "thread_id": thread, "turn_id": turn, "round_id": round_id,
        "observed_reviewers": observed, "max_reviewers": args.reviewer_limit,
        "subagent_telemetry": sampled, "resume_watch_command": resume,
    }
    if answer_receipt is not None:
        out["answer_receipt"] = answer_receipt
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"loop_limit_exceeded: {observed} Reviewers (limit {args.reviewer_limit}) for "
              f"{args.project} / {thread} / {turn}" + (f" / {round_id}" if round_id else ""))
        print(f"Resume the same turn with {resume}")
    return EXIT_LOOP_LIMIT


def _run_dispatch(
    args: argparse.Namespace, plan: DispatchPlan, dispatch_meta: dict[str, Any], codex_bin: str,
    *, deadline: Optional[float] = None, relay: Optional[dict[str, Any]] = None,
    started_monotonic: Optional[float] = None,
) -> int:
    if started_monotonic is None:
        started_monotonic = time.monotonic()
    bridges_dir = args.bridges_dir
    pdir = project_dir(bridges_dir, args.project)
    round_id, rdir = plan.round_id, plan.round_dir
    effective_mode = plan.mode
    codex_home, thread_id, repo_path = plan.codex_home, plan.thread_id, plan.repo_path
    task_path, report_path = plan.task_path, plan.report_path
    rollout_path, run_token, trigger_msg = plan.rollout_path, plan.run_token, plan.message
    rework_batch_key = plan.rework_batch_key
    start_offset, start_fp = dispatch_meta["start_offset"], dispatch_meta["start_fingerprint"]
    pre_active_turns = dispatch_meta["pre_active_turns"]
    pre_pending_aborts = deserialize_pending_null_aborts(dispatch_meta["pre_pending_null_aborts"])
    pre_head, report_before_meta = dispatch_meta["pre_head"], dispatch_meta["report_before_meta"]
    dispatch_seq = dispatch_meta["dispatch_seq"]
    dispatched_at = dispatch_meta["dispatched_at"]
    # Attach kqueue BEFORE queuing message (zero race condition)
    follower = RolloutFollower(
        rollout_path,
        start_offset,
        codex_home,
        thread_id,
        expected_fingerprint=start_fp,
    )
    queued_msg_id: Optional[str] = None
    effective_phase = "intent"

    with contextlib.ExitStack() as cleanup:
        cleanup.callback(follower.close)
        previous_sigterm = signal.signal(signal.SIGTERM, _exit_on_signal)
        cleanup.callback(signal.signal, signal.SIGTERM, previous_sigterm)
        cmd = [codex_bin, "queue", "--thread", thread_id, "--message", trigger_msg]
        if args.allow_resume:
            cmd.append("--resume")

        sub_env = dict(os.environ)
        sub_env["CODEX_HOME"] = str(codex_home)

        qres: Optional[subprocess.CompletedProcess[str]] = None
        queue_exc: Optional[Exception] = None
        rollout_refusal: Optional[RuntimeError] = None
        try:
            if relay is not None:
                catalog = _verify_relay_queue_scope(bridges_dir, codex_home, relay, rollout_path)
            else:
                catalog = _RolloutCatalog(codex_home, thread_id)
            _resolve_rollout_path(codex_home, thread_id, str(rollout_path), catalog=catalog)
            with _open_plaintext_rollout(
                rollout_path, codex_home, thread_id, require_header=relay is not None or plan.require_rollout_header,
                catalog=catalog, require_current_path=True,
            ) as (fd, size, storage):
                if not verify_fd_fingerprint(fd, start_fp) and storage.compressed_twin:
                    raise _RolloutFormatError("mixed_history")
                follower.open(snapshot_fd=fd, storage=storage)
                offset = _line_boundary_on_fd(fd, size)
                if offset > start_offset:
                    history = _check_rollout_turns(fd, offset, storage, strict=True)
                    if relay is None:
                        _guard_dispatch_active_turn(args, plan, history)
                    elif history.count or history.pending:
                        raise DesktopTaskError("launcher_busy", "The Desktop launcher rollout has an active or unresolved turn.")
                _require_dispatch_rollout_identity(rollout_path, start_fp)
        except _RolloutFormatError as exc:
            rollout_refusal = exc
        except DesktopTaskError as exc:
            rollout_refusal = DesktopTaskError(
                exc.reason, f"{exc} The dispatch reservation was rejected before queueing.", **exc.fields,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            rollout_refusal = RuntimeError(f"Dispatch rollout could not be verified before queueing: {exc}")
        remaining = deadline - time.monotonic() if deadline is not None else 30.0
        expired_before_queue = remaining <= 0
        if rollout_refusal is not None:
            queue_exc = rollout_refusal
        elif expired_before_queue:
            queue_exc = DesktopTaskError("timeout", "The Desktop relay deadline expired before queuing.")
        else:
            try:
                qres = subprocess.run(cmd, capture_output=True, text=True, timeout=min(remaining, 30.0), env=sub_env)
            except Exception as exc:
                queue_exc = exc

        output = qres.stdout if qres is not None else getattr(queue_exc, "output", "")
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        receipt = QUEUED_ID_RE.search(output or "")
        if receipt and receipt.group(2).rstrip(".,") == thread_id:
            queued_msg_id = receipt.group(1)

        queue_failed = queue_exc is not None or (qres is not None and qres.returncode != 0)
        probe = TurnWatchState(run_token=run_token)
        qstate = "unavailable"
        replay_unavailable = False
        if queue_failed and not queued_msg_id and rollout_refusal is None:
            qstate, queued_msg_id = _observe_round_queue(
                bridges_dir, args.project, round_id, rdir, codex_home, thread_id, run_token
            )
            if not queued_msg_id:
                if follower.fd is not None:
                    try:
                        replay_segment_into_state(rollout_path, probe, home=codex_home, thread=thread_id,
                                                  start_fingerprint=start_fp, already_open=follower.fd,
                                                  strict_records=follower.strict_records)
                    except _RolloutFormatError:
                        replay_unavailable = True
                if not probe.saw_target_marker:
                    probe = TurnWatchState(run_token=run_token)
                    for segment in find_all_rollout_segments_chronological(codex_home, thread_id, rollout_path):
                        try:
                            replay_segment_into_state(segment, probe, home=codex_home, thread=thread_id,
                                                      start_fingerprint=start_fp)
                        except _RolloutFormatError:
                            replay_unavailable = True
                        if probe.saw_target_marker:
                            break
                if not probe.saw_target_marker:
                    try:
                        _resolve_rollout_path(codex_home, thread_id, str(rollout_path), allow_missing=True)
                    except (_RolloutFormatError, OSError, ValueError):
                        replay_unavailable = True

        with state_lock(bridges_dir, args.project):
            current_state = _read_state_unlocked(bridges_dir, args.project)
            rdir = _active_round_path(pdir, round_id, current_state, rdir)
            reconcile_project_state_unlocked(bridges_dir, args.project, current_state)
            disk = _read_runtime_json(rdir / "dispatch.json")
            current = _merge_dispatch_records(current_state["in_flight_rounds"].get(round_id), disk)
            if not current or current.get("run_token") != run_token:
                raise RuntimeError(f"Dispatch attempt for {round_id!r} is no longer current.")
            _assert_round_scope(rdir, current_state, current)

            effective_phase = current["phase"]
            if effective_phase not in ("finalized", "rejected"):
                queued_msg_id = queued_msg_id or current.get("queued_message_id")
                if queue_failed and not queued_msg_id and not probe.saw_target_marker and rollout_refusal is None:
                    qstate, queued_msg_id = check_target_queue_state(codex_home, thread_id, None, run_token)
                accepted = (
                    not queue_failed or queued_msg_id or probe.saw_target_marker
                    or probe.target_turn_id or current.get("target_turn_id")
                    or effective_phase in ("queued", "queued_after_nonzero_exit")
                )
                if accepted:
                    effective_phase = "queued_after_nonzero_exit" if queue_failed else "queued"
                else:
                    # A missing queue row can also mean the item was consumed. Release
                    # its reservation only for a pre-exec failure or an explicit refusal.
                    launch_failed = expired_before_queue or isinstance(queue_exc, (FileNotFoundError, PermissionError))
                    refused = qres is not None and _queue_command_rejected(qres, thread_id)
                    proven_rejection = rollout_refusal is not None or (
                        qstate == "absent" and (launch_failed or refused and not replay_unavailable)
                    )
                    effective_phase = "rejected" if proven_rejection else "unknown"

                current["phase"] = effective_phase
                current["queued_message_id"] = queued_msg_id
                if probe.target_turn_id and not current.get("target_turn_id"):
                    current["target_turn_id"] = probe.target_turn_id
                if output:
                    current["queue_stdout"] = output.strip()
                if queue_failed:
                    if queue_exc is not None:
                        current["queue_error"] = str(queue_exc)
                    else:
                        assert qres is not None
                        current["queue_error"] = f"exit={qres.returncode}: {(qres.stderr or '').strip()}"
                _write_json_atomic(rdir / "dispatch.json", current)
                if effective_phase == "rejected":
                    current_state["in_flight_rounds"].pop(round_id, None)
                    _release_rework_token_unlocked(current_state, rework_batch_key, run_token)
                else:
                    current_state["in_flight_rounds"][round_id] = current
                _write_state_unlocked(bridges_dir, args.project, current_state)
            dispatch_meta = current

        if effective_phase == "rejected":
            if isinstance(rollout_refusal, DesktopTaskError):
                raise rollout_refusal
            raise RuntimeError(f"Queue rejected {round_id!r}: {current.get('queue_error', '')}")
        if effective_phase == "unknown":
            print(
                f"Queue outcome unknown for {round_id!r}. Reservation retained. "
                f"Resume with watch --resume-inflight --round-id {round_id}.",
                file=sys.stderr,
            )
            return 6

        if args.no_wait:
            print(json.dumps({"dispatched": True, "waiting": False, "dispatch": dispatch_meta}, ensure_ascii=False, indent=2))
            return 0

        watch_state = TurnWatchState(
            run_token=run_token,
            active_turns=set(pre_active_turns) if follower.boundary_verified else set(),
            pending_null_aborts=pre_pending_aborts if follower.boundary_verified else [],
            requires_explicit_abort=not follower.boundary_verified,
            observation_prefix_idle=dispatch_meta.get("pre_observation_idle") is True,
            question_history=_OpenRolloutHistory.from_question_checkpoint(dispatch_meta["pre_question_history_v1"])
            if follower.boundary_verified and "pre_question_history_v1" in dispatch_meta else None,
        )
        if watch_state.question_history is not None:
            watch_state.turn_client_ids = watch_state.question_history.client_turn_ids()
        on_cp = _make_checkpoint_callback(bridges_dir, args.project, round_id, rdir, run_token, dispatch_seq=dispatch_seq)
        badge = cleanup.enter_context(_sidebar_badge_wait(args, deadline))
        status = follower.wait_for_terminal(
            on_wait=badge.begin if badge else None,
            watch_state=watch_state,
            timeout_sec=_relay_wait_budget(deadline, args.timeout),
            start_timeout_sec=args.start_timeout,
            queued_msg_id=queued_msg_id,
            correlation_grace_sec=args.correlation_grace,
            dispatch_phase=effective_phase,
            on_checkpoint=on_cp,
            question_probe=_question_probe(args, thread_id),
            max_reviewers=getattr(args, "reviewer_limit", None) if deadline is None else None,
            dispatch_seq=dispatch_seq,
            queue_probe=lambda: _observe_round_queue(
                bridges_dir, args.project, round_id, rdir, codex_home, thread_id, run_token, queued_msg_id
            ),
        )
        if status == "question_pending":
            return _print_question_pause(args, watch_state, round_id, badge, emit=deadline is None)
        if status == "loop_limit_exceeded":
            return _print_loop_limit(args, watch_state, round_id, badge, codex_home, thread_id)
        queued_msg_id = watch_state.queued_message_id or queued_msg_id
        git_snap = capture_git_snapshot(repo_path, pre_head=pre_head)
        note_for_queue_id = functools.partial(
            _interpret_status_note,
            status=status,
            project=args.project,
            round_id=round_id,
            timeout_sec=args.timeout,
            start_timeout_sec=args.start_timeout,
            correlation_grace_sec=args.correlation_grace,
        )

        result = build_result_summary(
            project=args.project,
            round_id=round_id,
            mode=effective_mode,
            dispatch_seq=dispatch_seq,
            thread_id=thread_id,
            rollout_path=follower.rollout_path,
            status=status,
            watch_state=watch_state,
            task_path=task_path if task_path.exists() else None,
            report_path=report_path,
            report_before_meta=report_before_meta,
            relay=relay,
            git_snapshot=git_snap,
            watch_elapsed_sec=time.monotonic() - started_monotonic,
            dispatched_at=dispatched_at,
            queued_msg_id=queued_msg_id,
            note=note_for_queue_id(queued_msg_id=queued_msg_id),
            telemetry_home=codex_home, telemetry_deadline=follower.wait_deadline,
        )
        final_result, result_path = commit_round_result(
            bridges_dir=bridges_dir,
            project=args.project,
            round_id=round_id,
            rdir=rdir,
            run_token=run_token,
            dispatch_seq=dispatch_seq,
            result=result,
            terminal_checkpoint=follower.terminal_checkpoint,
            watch_state=watch_state,
            queue_status_note=lambda queue_id: _with_checkpoint_warning(
                note_for_queue_id(queued_msg_id=queue_id), watch_state.checkpoint_warning,
            ),
        )

        if deadline is not None:
            return _exit_code_for_result(final_result)
        out = _egress_result(final_result)
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print_result_for_agent(out, result_path)
        code = _exit_code_for_result(final_result)
        if badge is not None:
            badge.exit_code = code
        return code


def _interpret_status_note(
    *,
    status: str,
    project: str,
    round_id: Optional[str] = None,
    queued_msg_id: Optional[str] = None,
    timeout_sec: float = 0,
    start_timeout_sec: float = 0,
    correlation_grace_sec: float = 0,
    error_code: Optional[str] = None,
    error_http_status: Optional[int] = None,
    error_limit_kind: Optional[str] = None,
) -> Optional[str]:
    if status == "task_complete":
        return None
    if status in ("task_error", "turn_aborted"):
        note = ("Codex turn stopped with an error" if status == "task_error"
                else "Codex turn was aborted/interrupted before completion")
        code = _redact_error_text(error_code, 128, one_line=True) if error_code else None
        if code:
            note += f" ({code})"
        if _valid_http_status(error_http_status):
            note += f" [HTTP {error_http_status}]"
        return note + "." + _turn_error_guidance(status, error_limit_kind, error_code, error_http_status)
    rid_flag = f" --round-id {round_id}" if round_id else ""
    if status == "queue_not_consumed":
        return (
            f"Queued message {queued_msg_id} remained unconsumed in queue_1.sqlite after {start_timeout_sec}s "
            "while thread appeared idle. First inspect Codex Desktop and `bridge.py status` — DO NOT blindly re-queue "
            f"(risk of duplicate delivery); once Desktop resumes or drains it, run `bridge.py watch --project {project} --resume-inflight{rid_flag}`."
        )
    if status == "timeout":
        return (
            f"Timed out after {timeout_sec}s waiting for Codex turn to finish. "
            f"In-flight state preserved; run `bridge.py watch --project {project} --resume-inflight{rid_flag}` to resume watching."
        )
    if status == "queue_consumed_uncorrelated":
        return (
            f"Target message {queued_msg_id} is no longer in queue_1.sqlite (or marker lacked turn_id), "
            f"and no matching turn resolved within {correlation_grace_sec}s grace window. Inspect Codex Desktop manually."
        )
    if status == "dispatch_outcome_unknown":
        return (
            "Dispatch crashed in `intent`/`unknown` phase before queue confirmation, and target marker was found "
            "neither in queue_1.sqlite nor in rollout. Verify Codex Desktop before deciding whether to dispatch a new round."
        )
    return f"Unexpected status: {status}"


def _turn_error_guidance(
    status: str, kind: Optional[str], code: Optional[str], http_status: Optional[int],
) -> str:
    key = _error_code_key(code)
    if kind == "auth":
        if key == "access_program_not_enabled":
            return " Pause automatic retries. Ask the user to verify access program eligibility and enablement before resuming."
        return " Pause automatic retries. Ask the user to re-authenticate with passkey/SSO for a strong session before resuming."
    if kind == "spend_limit":
        scope = {"gateway_spend_limit_exceeded": "gateway",
                 "api_key_spend_limit_exceeded": "API key", "project_spend_limit_exceeded": "project",
                 "organization_spend_limit_exceeded": "organization"}.get(key, "API key, project or organization")
        return f" Pause automatic retries and ask the {scope} budget owner to check the spend cap."
    if kind == "rate_limit":
        return " Pause automatic retries. Check the service's wait window and the original turn state."
    if kind == "usage_limit":
        return " Pause automatic retries. Check quota recovery or an authorized quota change and verify settlement."
    if kind == "session_budget":
        return " Pause the automatic loop and check the session budget and usage."
    if kind == "context_window":
        return " Check the context size and the permitted scope before choosing how to recover."
    if kind == "policy":
        if key == "policy_capacity_unavailable":
            return " Pause automatic retries and check the capacity of the authorized route."
        return " Pause automatic retries. Verify the workspace state and check the provider policy block."
    if http_status == 429:
        return " Check the service's limit and the original turn state before considering another dispatch."
    if kind == "transport":
        return " Check connectivity, the original receipt, and the queue before deciding whether to retry."
    if key in ("flex_unavailable", "server_overloaded", "internal_server_error") or (http_status is not None and http_status >= 500):
        return " Check service capacity and the original turn state."
    if key in ("unauthorized", "model_not_found", "bad_request", "invalid_prompt", "sandbox_error") or http_status in (401, 403):
        return " Check the service configuration and authorization before resuming."
    if status == "turn_aborted" and kind is None and code is None and http_status is None:
        return (
            " Run status --project PROJECT --json first. "
            "If Desktop resumed the turn, follow it with --attach-active. "
            "If active_turn_count is 0, treat it as a possible manual stop. "
            "Pause automatic retries, re-dispatch, archiving, and chat replacement. "
            "Report abort_reason and the current workspace Git state, then wait for user confirmation."
        )
    return " Confirm the cause and the original turn state in Desktop." if status == "task_error" or code else ""


def _reverify_cached_result_if_requested(
    bridges_dir: Path,
    project: str,
    round_id: str,
    inflight: dict[str, Any],
    cached: dict[str, Any],
    reverify: bool,
    codex_home_arg: Optional[str] = None,
) -> dict[str, Any]:
    with state_lock(bridges_dir, project):
        state = _read_state_unlocked(bridges_dir, project)
        rdir = _active_round_path(project_dir(bridges_dir, project), round_id, state)
        _require_binding(state)
        if not reverify or cached.get("status") != "task_complete":
            return cached
        if "desktop_relay" in (_read_runtime_json(rdir / "round_meta.json") or {}):
            raise DesktopTaskError("reserved_round", "A Desktop relay report cannot be reverified.")
        # Read the current receipt and the file inside the same critical section.
        # A verifier waiting for the lock must sample the report again when it gets in.
        current = _read_runtime_json(rdir / "result.json")
        if (not current or current.get("status") != "task_complete"
                or current.get("run_token") != cached.get("run_token") or _conflicting_run_ownership(current, cached)
                or current.get("turn_id") != cached.get("turn_id") or current.get("thread_id") != cached.get("thread_id")):
            raise RuntimeError(f"The finalized receipt for {round_id!r} changed before reverification.")
        dispatch = _read_runtime_json(rdir / "dispatch.json") or inflight
        _check_round_identity(current, project, round_id, rdir / "result.json")
        _check_round_identity(dispatch, project, round_id, rdir / "dispatch.json")
        _assert_round_scope(rdir, state, dispatch, current)
        if _conflicting_run_ownership(dispatch, current) or _conflicting_result_target(dispatch, current):
            raise RuntimeError(f"Dispatch and completion receipts for {round_id!r} have different owners or targets.")
        receipt_report, dispatch_report = current.get("report_path"), dispatch.get("report_path")
        if receipt_report and dispatch_report and receipt_report != dispatch_report:
            raise RuntimeError(f"Dispatch and completion receipts for {round_id!r} have different report paths.")
        if current.get("turn_id"):
            try:
                repo_roots = tuple(
                    Path(record["repo_path"]).expanduser().resolve()
                    for record in (state, dispatch, current) if record.get("repo_path")
                )
                observed = _reconcile_receipt_terminal(
                    codex_home_arg, state, dispatch, current, catalog_temp_exclusions=(bridges_dir, *repo_roots),
                )
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                raise RuntimeError(f"Rollout unverifiable for {round_id!r}: {exc}") from exc
            if observed is not None and observed["observed_status"] != "task_complete":
                code = observed["error_code"]
                detail = f", error_code={code}" if code is not None else ""
                raise RuntimeError(f"Receipt mismatch for {round_id!r}: recorded=task_complete, "
                                   f"observed={observed['observed_status']}{detail}.")
        mode = current.get("mode") or dispatch.get("mode") or cached.get("mode")
        path = receipt_report or dispatch_report
        report_path = Path(path) if path else None
        exists, updated, text, digest = evaluate_report_freshness(report_path, dispatch.get("report_before_meta"))
        required = mode in ("design", "review")
        if updated is True:
            delivery = "verified"
        elif required or updated is False:
            delivery = "missing_or_stale_report"
        else:
            delivery = "unverified_legacy_baseline"
        initial = current.get("delivery_status")
        if initial is None and required:
            initial = "verified" if current.get("report_updated") is True else "missing_or_stale_report"
        if current.get("initial_delivery_status") is None:
            current["initial_delivery_status"] = initial
        current.update(
            mode=mode,
            report_exists=exists,
            report_updated=updated,
            report_digest=digest,
            delivery_status=delivery,
            reverified_at=now_iso(),
            report_preview=text[:6000] if text else None,
            report_truncated=bool(text and len(text) > 6000),
        )
        if delivery == "verified" and current.get("note"):
            old_warning = f"WARNING: `{mode}` mode completed without"
            notes = [part for part in current["note"].split(" | ") if not part.startswith(old_warning)]
            current["note"] = " | ".join(notes) or None
        _write_json_atomic(rdir / "result.json", current)
        reconcile_project_state_unlocked(bridges_dir, project, state)
        return current


def _select_inflight_record(
    bridges_dir: Path,
    project: str,
    round_id: Optional[str],
) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    """
    Under exclusive lock, idempotently reconcile partial crash states FIRST, then select the target
    in-flight round (or return the finalized cached result for an explicit round_id).
    """
    pdir = project_dir(bridges_dir, project)
    with state_lock(bridges_dir, project):
        state = _read_state_unlocked(bridges_dir, project)
        _require_binding(state)
        rdir = _active_round_path(pdir, round_id, state) if round_id is not None else None
        reconcile_project_state_unlocked(bridges_dir, project, state)
        inflight_map: dict[str, Any] = state.get("in_flight_rounds") or {}

        if rdir is not None:
            existing_res = _read_runtime_json(rdir / "result.json")
            rec_state = inflight_map.get(round_id)
            rec_disk = _read_runtime_json(rdir / "dispatch.json")
            _check_round_identity(existing_res, project, round_id, rdir / "result.json")
            merged = _merge_dispatch_records(rec_state, rec_disk)
            if existing_res and existing_res.get("status") in TERMINAL_STATUSES:
                if merged is None or not existing_res.get("run_token") or existing_res.get("run_token") == merged.get("run_token"):
                    if not existing_res.get("mode"):
                        meta = _read_runtime_json(rdir / "round_meta.json") or {}
                        existing_res["mode"] = (merged or {}).get("mode") or meta.get("mode")
                    return merged or {"round_id": round_id}, existing_res
            if merged is None:
                raise FileNotFoundError(f"No in-flight record found for round {round_id!r}.")
            if merged.get("phase") == "rejected":
                raise RuntimeError(f"Round {round_id!r} was previously rejected and is not in flight.")
            if merged.get("phase") == "finalized":
                raise RuntimeError(
                    f"Round {round_id!r} is already marked `finalized` in dispatch.json (result.json missing)."
                )
            return merged, None

        if not inflight_map:
            raise FileNotFoundError(f"No in-flight dispatch recorded for project {project!r}.")

        candidates: list[dict[str, Any]] = []
        for rid, rec_state in inflight_map.items():
            rdir = _active_round_path(pdir, rid, state)
            rec_disk = _read_runtime_json(rdir / "dispatch.json")
            merged = _merge_dispatch_records(rec_state, rec_disk)
            if merged and merged.get("phase") not in ("finalized", "rejected"):
                candidates.append(merged)
        if not candidates:
            raise FileNotFoundError(f"No active in-flight dispatch recorded for project {project!r}.")
        candidates.sort(
            key=lambda r: (int(r.get("dispatch_seq") or 0), r.get("dispatched_at") or "", r.get("round_id") or ""),
            reverse=True,
        )
        return candidates[0], None


def _observe_round_queue(
    bridges_dir: Path, project: str, round_id: str, rdir: Path,
    codex_home: Path, thread_id: str, run_token: str, queued_msg_id: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """Observe acceptance and make it durable before a competing failure can release the reservation."""
    with state_lock(bridges_dir, project):
        state = _read_state_unlocked(bridges_dir, project)
        active = _active_round_path(project_dir(bridges_dir, project), round_id, state, rdir)
        dpath = active / "dispatch.json"
        disk = _read_runtime_json(dpath)
        _check_round_identity(disk, project, round_id, dpath)
        current = _merge_dispatch_records(state["in_flight_rounds"].get(round_id), disk)
        if not current or current.get("run_token") != run_token or current.get("phase") in ("rejected", "finalized"):
            return "unavailable", None
        _assert_round_scope(active, state, current, {"codex_home": str(codex_home)})
        known_id = current.get("queued_message_id") or queued_msg_id
        qstate, found = check_target_queue_state(codex_home, thread_id, known_id, run_token)
        if found and (found != current.get("queued_message_id") or current.get("phase") in ("intent", "unknown")):
            current["queued_message_id"] = found
            if current.get("phase") in ("intent", "unknown"):
                current["phase"] = "queued"
            _write_json_atomic(dpath, current)
            state["in_flight_rounds"][round_id] = current
            _write_state_unlocked(bridges_dir, project, state)
        return qstate, found or known_id


def _answer_error(status: str, note: str, **fields: Any) -> tuple[int, dict[str, Any]]:
    return 1, {"status": status, "note": note, **fields}


def _answer_watch_reservation(
    args: argparse.Namespace, state: dict[str, Any], home: Path, turn: str,
) -> Optional[dict[str, Any]]:
    pdir = project_dir(args.bridges_dir, args.project)
    inflight = state.get("in_flight_rounds") or {}
    ids = [args.round_id] if args.round_id else inflight
    matches = []
    for round_id in ids:
        indexed = inflight.get(round_id)
        if (not indexed or indexed.get("target_turn_id") not in (None, turn)
                or indexed.get("thread_id") != state["thread_id"]):
            continue
        # The dispatch sidecar can lead the in-flight index at a checkpoint.
        rdir = _active_round_path(pdir, round_id, state)
        disk = _read_runtime_json(rdir / "dispatch.json")
        _check_round_identity(disk, args.project, round_id, rdir / "dispatch.json")
        record = _merge_dispatch_records(indexed, disk)
        _assert_round_scope(rdir, state, record, {"codex_home": str(home)})
        result = _read_runtime_json(rdir / "result.json")
        if (record and record.get("round_id") == round_id and record.get("project") == args.project
                and record.get("thread_id") == state["thread_id"] and record.get("target_turn_id") == turn
                and record.get("codex_home") == str(home) and record.get("run_token")
                and record.get("phase") in ("queued", "queued_after_nonzero_exit")
                and not (result and _terminal_receipt(result))):
            matches.append(record)
    if len(matches) > 1 or args.round_id and not matches:
        raise ValueError("Select an in-flight round reserved for this exact thread and turn.")
    return matches[0] if matches else None


def _wait_question_ack(fd: int, state: dict[str, Any], entry: dict[str, Any], submitted_at: str) -> bool:
    ends = time.monotonic() + 1.5
    try:
        with contextlib.closing(KqueueWatcher()) as watcher:
            watcher.watch_fd(fd)
            while True:
                if _settled_question_ack(fd, entry["call_id"], state["thread_id"], entry["turn_id"], submitted_at):
                    return True
                remaining = ends - time.monotonic()
                if remaining <= 0 or any(event.invalidated for event in watcher.wait(remaining)):
                    return False
    except (OSError, ValueError, RecursionError):
        return False


def _question_reply_xml(call: str, index: int, title: str, answer: str) -> str:
    return _question_replies_xml(call, [{"question_index": index, "question": title, "answer": answer}])


def _question_replies_xml(call: str, answers: list[dict[str, Any]]) -> str:
    wire = _question_wire()
    items = [
        {"questionItemId": json.dumps([wire.ASYNC_TOOL, call, item["question_index"]], separators=(",", ":")),
         "question": item["question"], "answer": item["answer"]}
        for item in answers
    ]
    return wire.REPLY_OPEN + "\n" + json.dumps(items, ensure_ascii=False, separators=(",", ":")) + "\n" + wire.REPLY_CLOSE


def _require_current_question_boundary(path: Path, fd: int, fingerprint: dict[str, Any]) -> None:
    _require_dispatch_rollout_identity(path, fingerprint)
    if os.fstat(fd).st_size != fingerprint["offset"] or not verify_fd_fingerprint(fd, fingerprint):
        raise ValueError("The rollout changed while preparing the answer. Recheck the question before retrying.")


def _release_question_queue_fence(fd: int, name: str, reservation: dict[str, Any]) -> bool:
    # Called under the same project lock used to publish the reservation.
    if _question_wire().read_json_file(fd, name) != reservation:
        return False
    os.unlink(name, dir_fd=fd)
    os.fsync(fd)
    return True


def _question_queue_refusal_proven(
    result: subprocess.CompletedProcess[str], home: Path, thread: str, call: str,
    path: Path, fd: int, fingerprint: dict[str, Any],
) -> bool:
    if not _queue_command_rejected(result, thread):
        return False
    available, items = get_queued_items_for_thread(home, thread)
    if not available:
        return False
    try:
        wire = _question_wire()
        for item in items:
            raw = item["payload_json"]
            if not isinstance(raw, str) or len(raw) > wire.LINE_LIMIT or len(raw.encode("utf-8")) > wire.LINE_LIMIT:
                return False
            parts = list(itertools.islice(_queue_payload_texts(raw, strict=True), _RECONCILE_ENTRIES + 1))
            if not parts or len(parts) > _RECONCILE_ENTRIES:
                return False
            # Codex can store an envelope as several text parts of the same
            # queued input. Check both literal pieces and the complete input.
            joined = ("\n".join(parts), "".join(parts)) if len(parts) > 1 else ()
            for value in itertools.chain(parts, joined):
                reply = wire.native_replies(value)
                if reply.uncertain or call in reply.calls:
                    return False
        # Even a deterministic diagnostic cannot prove refusal if the reply
        # might have been consumed after the last verified rollout boundary.
        _require_current_question_boundary(path, fd, fingerprint)
    except (OSError, ValueError, RecursionError, TypeError):
        return False
    return True


class _InvalidQuestionAnswer(ValueError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _parse_question_answers(args: argparse.Namespace) -> dict[int, str]:
    wire = _question_wire()
    modes = (args.answer, args.answer_item, args.answers_json)
    if sum(mode is not None for mode in modes) != 1 or (args.answer is None and args.question_index is not None):
        raise _InvalidQuestionAnswer(
            "invalid_answer_options", "Use exactly one answer mode. --question-index requires --answer.",
        )
    if args.answer is not None:
        index = 0
        for raw_index in args.question_index or ():
            try:
                index = int(raw_index)
            except ValueError:
                args.answer_usage_error(f"argument --question-index: invalid int value: {raw_index!r}")
        items = [{"question_index": index, "answer": args.answer}]
    elif args.answers_json is not None:
        if len(args.answers_json) != 1:
            raise _InvalidQuestionAnswer("invalid_answer_options", "--answers-json may only be specified once.")
        try:
            items = wire.decode_json(args.answers_json[0])
        except (ValueError, RecursionError):
            items = None
        if (not isinstance(items, list) or not items
                or any(not isinstance(item, dict) or item.keys() != {"question_index", "answer"} for item in items)):
            raise _InvalidQuestionAnswer("invalid_answer_options", "--answers-json requires a non-empty array of answer items.")
    else:
        items = []
        for raw in args.answer_item:
            index, separator, answer = raw.partition("=")
            if not separator:
                raise _InvalidQuestionAnswer("invalid_answer_options", "--answer-item requires INDEX=TEXT.")
            try:
                parsed_index = int(index) if re.fullmatch(r"0|[1-9][0-9]*", index) else None
            except ValueError:
                parsed_index = None
            items.append({"question_index": parsed_index, "answer": answer})

    answers = {}
    for item in items:
        index, answer = item["question_index"], item["answer"]
        if (type(index) is not int or index < 0) and args.answer is None:
            raise _InvalidQuestionAnswer("invalid_question_index", "Question indices must be non-negative integers.")
        if index in answers:
            raise _InvalidQuestionAnswer("duplicate_question_index", "Each question index may be answered once.")
        if not wire.answer_valid(answer):
            raise _InvalidQuestionAnswer("invalid_answer", "Answer must be visible UTF-8 text within 8 KiB with no protocol markers.")
        answers[index] = answer
    return answers


def _submit_question(
    args: argparse.Namespace, cleanup: contextlib.ExitStack,
) -> tuple[int, dict[str, Any], Optional[dict[str, Any]], Optional[tuple[RolloutFollower, TurnWatchState]]]:
    def reject(status: str, note: str, **fields: Any):
        return (*_answer_error(status, note, call_id=args.call_id, **fields), None, None)

    wire = _question_wire()
    if not wire.call_id_valid(args.call_id):
        return reject("rejected", "Invalid call ID.", reason="invalid_call_id")
    try:
        requested_answers = _parse_question_answers(args)
    except _InvalidQuestionAnswer as exc:
        return reject("rejected", str(exc), reason=exc.reason)
    if args.round_id is not None:
        _validate_identifier(args.round_id, "round ID")
    report_file = getattr(args, "report_file", None)
    if (report_file and not args.watch) or (getattr(args, "report_baseline", None) and not report_file):
        return reject("rejected", "A standalone report requires --report-file and --watch.", reason="invalid_report_options")
    root, project = args.bridges_dir, args.project
    pdir = project_dir(root, project)
    reserve = prepared = ack_fd = submitted_at = None
    with state_lock(root, project):
        state = _read_state_unlocked(root, project)
        _require_binding(state)
        thread = state["thread_id"]
        home = _resolve_effective_codex_home(args.codex_home or state.get("codex_home"))
        if state.get("codex_home") and normalize_path_str(state["codex_home"]) != str(home):
            return reject("rejected", "The supplied Codex home does not match the binding.", reason="binding_mismatch")
        _assert_external_root(pdir, repo=state.get("repo_path"), codex_home=str(home))
        catalog = _RolloutCatalog(home, thread)
        path = _resolve_rollout_path(home, thread, state.get("rollout_path"), catalog=catalog)
        with _open_plaintext_rollout(path, home, thread, catalog=catalog,
                                     require_header=True, require_current_path=True) as (fd, size, storage):
            tracker, fingerprint = _scan_questions(fd, size, thread)
            entry = tracker.entries.get(args.call_id)
            if entry is None:
                return reject("question_not_found", "No such question exists in the bound rollout.")
            if entry["answered"]:
                return reject("already_answered", "The rollout records an answer.", answered_by=entry["answered_by"])
            if entry["question_kind"] == "async" and (
                tracker.reply_scan_uncertain or entry.get("deferred_reply_overflow")
            ):
                return reject("rejected", "The rollout contains a reply that could not be fully inspected.",
                              reason="unverified_reply_history")
            turn = entry["turn_id"]
            if not turn or turn in tracker.history.uncertain_terminals:
                return reject("rejected", "The exact owning turn is unverified.", reason="unverified_question_turn")
            if any(not 0 <= index < len(entry["questions"]) for index in requested_answers):
                return reject("rejected", "Question index is outside the question card.", reason="invalid_question_index")
            opening = tracker.history.open_turn(turn)
            active = opening is not None
            if active:
                reserve = _answer_watch_reservation(args, state, home, turn)
            round_id = reserve["round_id"] if reserve else None
            standalone_report = Path(report_file).expanduser().absolute() if report_file and active and not reserve else None
            if standalone_report is not None:
                args.report_file = str(standalone_report)
                if getattr(args, "report_baseline", None) is None:
                    args.report_baseline = stat_file_digest(standalone_report)
            watch_command = _question_watch_command(
                args, round_id, turn, report_path=standalone_report,
                report_before_meta=getattr(args, "report_baseline", None),
            )
            if entry["question_kind"] == "blocking":
                return reject("blocking_desktop_required", "Answer this blocking question in Codex Desktop.",
                              watch_command=watch_command, turn_id=turn)
            answers = [{"question_index": index, "question": entry["questions"][index]["title"], "answer": answer}
                       for index, answer in sorted(requested_answers.items())]
            base = {"status": "answered", "call_id": args.call_id, "turn_id": turn, "warnings": [],
                    "watch_command": watch_command, "hook_acknowledged": False,
                    "answered_questions": [{"question_index": item["question_index"], "question": item["question"]}
                                           for item in answers]}
            if active:
                submitted_at = now_iso()
                reply = {
                    "schema_version": 1 if len(answers) == 1 else 2,
                    "project": project, "thread_id": thread, "turn_id": turn, "call_id": args.call_id,
                    **(answers[0] if len(answers) == 1 else {"answers": answers}), "submitted_at": submitted_at,
                }
                if len(wire.encode_reply_json(reply)) > wire.REPLY_LIMIT:
                    return reject("rejected", "The serialized reply exceeds 16 KiB. Shorten the answer or choose a shorter option.",
                                  reason="reply_too_large", reply_limit_bytes=wire.REPLY_LIMIT)
                if args.watch and reserve is None:
                    prepared = _open_active_turn_watch(path, home, thread, require_header=True, expected_turn=opening)
                    cleanup.callback(prepared[0].close)
                ack_fd = cleanup.enter_context(_question_reply_dir(pdir, create=True))
                name = wire.sidecar_name(args.call_id)
                existing = wire.read_json_file(ack_fd, name)
                fence = wire.read_json_file(ack_fd, wire.sidecar_name(args.call_id, "queue"))
                if wire.reply_valid(existing, project, args.call_id, thread, turn) or (
                    wire.matches(fence, args.call_id, thread, turn) and fence.get("project") == project
                ):
                    return reject("already_submitted", "A Bridge answer is already submitted.",
                                  turn_id=turn, watch_command=watch_command)
                if existing is not None or fence is not None:
                    return reject("rejected", "An invalid reply file occupies this call ID.", reason="unsafe_reply_file")
                _require_current_question_boundary(path, fd, fingerprint)
                wire.write_json_file(ack_fd, name, reply)
                base["reply_file"] = str(pdir / "question_replies" / name)
            else:
                if tracker.history.count or tracker.history.pending:
                    return reject("rejected", "A different or unresolved turn is active.", reason="different_active_turn")
                if not entry["ended"] or not tracker.history.idle:
                    return reject("rejected", "The owning turn's completion is unverified.", reason="unverified_question_turn")
                if args.round_id:
                    return reject("rejected", "The reply would start a new turn outside the requested round.",
                                  reason="different_round")
                payload = _question_replies_xml(args.call_id, answers)
                # The legacy single-answer CLI permits an escaped envelope over 16 KiB.
                payload_size = len(payload.encode("utf-8"))
                if args.answer is None and payload_size > wire.REPLY_LIMIT:
                    return reject("rejected", "The serialized reply exceeds 16 KiB. Shorten the answer or choose a shorter option.",
                                  reason="reply_too_large", reply_limit_bytes=wire.REPLY_LIMIT)
                native = wire.native_replies(payload)
                if (native.uncertain or native.calls != {args.call_id}
                        or len(native.envelopes) != 1 or len(native.envelopes[0]) != len(answers)):
                    return reject("rejected", "The native reply could not be verified.", reason="invalid_native_reply")
                with _question_reply_dir(pdir, create=True) as reply_fd:
                    existing = wire.read_json_file(reply_fd, wire.sidecar_name(args.call_id))
                    fence_name = wire.sidecar_name(args.call_id, "queue")
                    fence = wire.read_json_file(reply_fd, fence_name)
                    if wire.reply_valid(existing, project, args.call_id, thread, turn) or (
                        wire.matches(fence, args.call_id, thread, turn) and fence.get("project") == project
                    ):
                        return reject("already_submitted", "This question already has a Bridge reply or queue reservation.",
                                      turn_id=turn)
                    if existing is not None or fence is not None:
                        return reject("rejected", "An invalid reply or queue reservation occupies this call ID.",
                                      reason="unsafe_reply_file")
                    codex = find_codex_binary()
                    if args.watch:
                        follower = RolloutFollower(path, size, home, thread, expected_fingerprint=fingerprint,
                                                   require_header=True)
                        cleanup.callback(follower.close)
                        follower.open(snapshot_fd=fd, storage=storage)
                        if not follower.boundary_verified:
                            raise ValueError("Cannot pin the pre-enqueue rollout boundary.")
                        prepared = follower, TurnWatchState(
                            expected_queue_reply=native.envelopes[0], observation_prefix_idle=True,
                            queue_reply_openings=dict.fromkeys(tracker.ended_turns, False),
                        )
                    _require_current_question_boundary(path, fd, fingerprint)
                    reservation = {"project": project, "call_id": args.call_id, "thread_id": thread, "turn_id": turn,
                                   "submitted_at": now_iso(), "state": "pending", "attempt_id": uuid.uuid4().hex}
                    wire.write_json_file(reply_fd, fence_name, reservation, replace=False)
                    os.fsync(reply_fd)
                    try:
                        _require_current_question_boundary(path, fd, fingerprint)
                    except (OSError, ValueError):
                        _release_question_queue_fence(reply_fd, fence_name, reservation)
                        raise
                    try:
                        queued = subprocess.run(
                            [codex, "queue", "--thread", thread, "--message", payload],
                            capture_output=True, text=True, timeout=30,
                            env={**os.environ, "CODEX_HOME": str(home)},
                        )
                    except (subprocess.TimeoutExpired, OSError):
                        return reject("rejected", "Queue acceptance is unverified. Check Codex Desktop before retrying.",
                                      reason="queue_outcome_unknown")
                    receipt = QUEUED_ID_RE.search(queued.stdout or "")
                    if not receipt or receipt.group(2).rstrip(".,") != thread:
                        if _question_queue_refusal_proven(queued, home, thread, args.call_id, path, fd, fingerprint):
                            if _release_question_queue_fence(reply_fd, fence_name, reservation):
                                return reject("rejected", "Codex refused the queue submission. You can retry.",
                                              reason="queue_rejected")
                        return reject("rejected", "Queue acceptance is unverified. Check Codex Desktop before retrying.",
                                      reason="queue_outcome_unknown")
                    message_id = receipt.group(1)
                    wire.write_json_file(reply_fd, fence_name,
                                         {**reservation, "state": "accepted", "queued_message_id": message_id})
                    os.fsync(reply_fd)
                if prepared is not None:
                    prepared[1].queued_message_id = message_id
                base.update(delivery_mode="idle_turn_queue_fallback", queued_message_id=message_id,
                            watch_command=None)
    if ack_fd is not None:
        acknowledged = _wait_question_ack(ack_fd, state, entry, submitted_at)
        base.update(hook_acknowledged=acknowledged,
                    delivery_mode="active_turn_hook" if acknowledged else "active_turn_file_only")
        if acknowledged:
            base["desktop_card_note"] = (
                "Answer injected into the active turn via hook. The Codex Desktop question card may remain "
                "visible until the turn completes or is dismissed; do not click options or Send in Desktop "
                "(ignore it or click Skip/×)."
            )
        else:
            base["warnings"].append(
                "No hook acknowledgment observed. See templates/hooks/README.md to install and trust "
                "question_reply.py in Codex Desktop Settings → Hooks, or answer directly in Codex Desktop."
            )
    return 0, base, reserve, prepared


def cmd_answer_question(args: argparse.Namespace) -> int:
    with contextlib.ExitStack() as cleanup:
        try:
            timeout, limit = _watch_defaults(args) if args.watch else (None, None)
            code, receipt, reserve, prepared = _submit_question(args, cleanup)
        except (OSError, RuntimeError, ValueError, RecursionError) as exc:
            code, receipt = _answer_error("rejected", str(exc), call_id=args.call_id)
        if code or not args.watch:
            print(json.dumps(receipt, ensure_ascii=False, indent=2))
            return code
        standalone_active = reserve is None and receipt["delivery_mode"] in ("active_turn_hook", "active_turn_file_only")
        watch_args = argparse.Namespace(
            bridges_dir=args.bridges_dir, project=args.project, codex_home=args.codex_home,
            round_id=reserve["round_id"] if reserve else None, resume_inflight=reserve is not None,
            attach_active=False, reverify_report=False, from_offset=None, timeout=timeout,
            report_file=getattr(args, "report_file", None) if standalone_active else None,
            report_baseline=getattr(args, "report_baseline", None) if standalone_active else None,
            correlation_grace=30, start_timeout=120, no_sidebar_badge=args.no_sidebar_badge, json=True,
            ignore_call_id=[args.call_id], max_reviewers=limit or 0,
        )
        try:
            return cmd_watch(watch_args, answer_receipt=receipt, prepared=prepared, expected_reservation=reserve)
        except (OSError, RuntimeError, ValueError) as exc:
            out = {"status": "error", "note": str(exc), "answer_receipt": receipt}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 1


def cmd_watch(
    args: argparse.Namespace, *, deadline: Optional[float] = None, answer_receipt: Optional[dict[str, Any]] = None,
    prepared: Optional[tuple[RolloutFollower, TurnWatchState]] = None,
    expected_reservation: Optional[dict[str, Any]] = None,
) -> int:
    started_monotonic = time.monotonic()
    bridges_dir = args.bridges_dir
    if deadline is None:
        timeout, args.reviewer_limit = _watch_defaults(args)
    else:
        timeout, args.reviewer_limit = args.timeout, None
    attach_active = getattr(args, "attach_active", False)
    turn_id = getattr(args, "turn_id", None)
    observe_questions = not getattr(args, "no_question_pause", False)
    report_baseline = getattr(args, "report_baseline", None)
    if report_baseline is not None and (args.resume_inflight or not args.report_file):
        raise ValueError("A report baseline requires a standalone --report-file watch.")
    if turn_id is not None:
        if not attach_active:
            raise ValueError("watch --turn-id requires --attach-active.")
        if not _question_wire().identity_text(turn_id):
            raise ValueError("Invalid turn ID.")
    if attach_active:
        for option, enabled in (
            ("--resume-inflight", args.resume_inflight), ("--round-id", args.round_id is not None),
            ("--reverify-report", args.reverify_report), ("--from-offset", args.from_offset is not None),
        ):
            if enabled:
                raise ValueError(f"watch --attach-active cannot be combined with {option}.")
    if args.round_id is not None and not args.resume_inflight:
        raise ValueError("watch --round-id requires --resume-inflight.")

    inflight: Optional[dict[str, Any]] = None
    relay: Optional[dict[str, Any]] = None
    if args.resume_inflight:
        inflight, already_done = _select_inflight_record(bridges_dir, args.project, args.round_id)
        if expected_reservation is not None and any(
            inflight.get(key) != expected_reservation.get(key)
            for key in ("run_token", "dispatch_seq", "thread_id", "target_turn_id")
        ):
            raise ValueError("The in-flight round reservation changed after answer submission.")
        review_dir = project_dir(bridges_dir, args.project) / "rounds" / inflight["round_id"]
        meta = _read_runtime_json(review_dir / "round_meta.json") or {}
        if "desktop_relay" in meta:
            relay = meta["desktop_relay"]
            _validate_relay_claim(relay, relay.get("project") if isinstance(relay, dict) else None)
            if args.reverify_report or args.report_file is not None:
                raise DesktopTaskError("reserved_round", "A Desktop relay report cannot be overridden or reverified.")
            if (inflight.get("report_path") != str(review_dir / "report.md")
                    or inflight.get("task_path") != str(review_dir / "task.md")):
                raise DesktopTaskError("reserved_round", "A Desktop relay watch requires its reserved task and report paths.")
        recorded_home = inflight.get("codex_home")
        codex_home = _resolve_effective_codex_home(args.codex_home or recorded_home)
        if args.codex_home is not None and recorded_home and normalize_path_str(recorded_home) != str(codex_home):
            raise RuntimeError(
                f"Round {inflight['round_id']!r} was dispatched with CODEX_HOME={recorded_home!r}, "
                f"which conflicts with explicit --codex-home {codex_home}."
            )
        _assert_external_root(project_dir(bridges_dir, args.project), repo=inflight.get("repo_path"),
                              codex_home=str(codex_home))
        if already_done is not None:
            rid = inflight["round_id"]
            final_cached = _reverify_cached_result_if_requested(
                bridges_dir, args.project, rid, inflight, already_done, args.reverify_report, args.codex_home,
            )
            if deadline is not None:
                return _exit_code_for_result(final_cached)
            rpath_json = project_dir(bridges_dir, args.project) / "rounds" / rid / "result.json"
            out = _egress_result(final_cached)
            if args.json:
                if answer_receipt is not None:
                    out = {**out, "answer_receipt": answer_receipt}
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print_result_for_agent(out, rpath_json)
            return _exit_code_for_result(final_cached)

    if inflight:
        thread_id = inflight["thread_id"]
        repo_path = inflight.get("repo_path")
        recorded_rollout = Path(inflight["rollout_path"])
        run_token = inflight.get("run_token")
        queued_msg_id = inflight.get("queued_message_id")
        dispatch_phase = str(inflight.get("phase") or "queued")
        dispatch_seq = inflight.get("dispatch_seq")
        dispatched_at = inflight.get("dispatched_at")
        round_id = inflight.get("round_id")
        mode = inflight.get("mode")
        pre_head = inflight.get("pre_head")
        report_before_meta = inflight.get("report_before_meta")
        task_path = Path(inflight["task_path"]) if inflight.get("task_path") else None
        report_path = Path(inflight["report_path"]) if inflight.get("report_path") else None
        with state_lock(bridges_dir, args.project):
            state = _read_state_unlocked(bridges_dir, args.project)
            rdir = _active_round_path(project_dir(bridges_dir, args.project), round_id, state)
            _assert_round_scope(rdir, state, inflight, {"codex_home": str(codex_home)})

        follower = RolloutFollower(recorded_rollout, 0, codex_home, thread_id)
        try:
            watch_state = follower.open_for_resume(inflight, observe_questions=observe_questions)
            if not queued_msg_id and run_token:
                _, disc_id = _observe_round_queue(
                    bridges_dir, args.project, round_id, rdir, codex_home, thread_id, run_token,
                )
                if disc_id:
                    queued_msg_id = disc_id
                    dispatch_phase = "queued"
        except BaseException:
            follower.close()
            raise
    else:
        state = load_state(bridges_dir, args.project, reconcile=True)
        _require_binding(state)
        codex_home = (
            Path(args.codex_home).expanduser().resolve()
            if args.codex_home is not None
            else Path(state.get("codex_home") or DEFAULT_CODEX_HOME).expanduser().resolve()
        )
        thread_id = state["thread_id"]
        repo_path = state.get("repo_path")
        rollout_path = _resolve_rollout_path(codex_home, thread_id, state["rollout_path"])
        require_header = str(rollout_path) != state.get("rollout_path")
        if prepared is None and not attach_active:
            boundary = _capture_rollout_boundary(rollout_path, args.from_offset, home=codex_home, thread=thread_id,
                                                 require_header=require_header)
            start_offset, start_fp = boundary.offset, boundary.fingerprint
            pa, pna = boundary.active, boundary.pending_null_aborts
        run_token = None
        queued_msg_id = None
        dispatch_phase = "watch"
        dispatch_seq = None
        dispatched_at = None
        round_id = None
        mode = "watch"
        pre_head = capture_git_head(repo_path)
        report_path = Path(os.path.expanduser(args.report_file)) if args.report_file else None
        report_before_meta = report_baseline
        if report_before_meta is None and report_path is not None:
            report_before_meta = stat_file_digest(report_path)
        task_path = None
        rdir = None
        if prepared is not None:
            follower, watch_state = prepared
            if (follower.thread_id, follower.codex_home, follower.live_path) != (thread_id, codex_home, rollout_path):
                raise ValueError("The bound rollout changed after answer submission.")
        elif attach_active:
            follower, watch_state = _open_active_turn_watch(
                rollout_path, codex_home, thread_id, require_header=require_header, turn_id=turn_id,
                observe_questions=observe_questions,
            )
        else:
            follower = RolloutFollower(
                rollout_path, start_offset, codex_home, thread_id, expected_fingerprint=start_fp,
                require_header=require_header, survey_question_prefix=observe_questions,
            )
            try:
                follower.open()
                watch_state = TurnWatchState(
                    requires_explicit_abort=not follower.boundary_verified, question_observation_enabled=observe_questions,
                )
                if follower.boundary_verified:
                    watch_state.active_turns = pa
                    watch_state.pending_null_aborts = pna
                    watch_state.observation_prefix_idle = boundary.observation_idle
                    watch_state.question_history = boundary.history
                    watch_state.turn_client_ids = boundary.history.client_turn_ids()
                    if observe_questions:
                        _seed_watch_question_prefix(follower, watch_state, start_fp)
            except BaseException:
                follower.close()
                raise
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(follower.close)
        badge = cleanup.enter_context(_sidebar_badge_wait(args, deadline))
        on_cp = (
            _make_checkpoint_callback(bridges_dir, args.project, round_id, rdir, run_token, dispatch_seq=dispatch_seq)
            if (inflight and round_id and rdir and run_token)
            else None
        )
        status = follower.wait_for_terminal(
            watch_state=watch_state,
            timeout_sec=_relay_wait_budget(deadline, timeout),
            start_timeout_sec=args.start_timeout if inflight else 0,
            on_wait=badge.begin if badge else None,
            queued_msg_id=queued_msg_id,
            correlation_grace_sec=args.correlation_grace,
            dispatch_phase=dispatch_phase,
            on_checkpoint=on_cp,
            question_probe=_question_probe(args, thread_id),
            max_reviewers=getattr(args, "reviewer_limit", None) if deadline is None else None,
            dispatch_seq=dispatch_seq,
            queue_probe=(
                lambda: _observe_round_queue(
                    bridges_dir, args.project, round_id, rdir, codex_home, thread_id, run_token, queued_msg_id
                )
            ) if inflight and run_token else None,
        )
        if status == "question_pending":
            return _print_question_pause(
                args, watch_state, round_id, badge, emit=deadline is None, answer_receipt=answer_receipt,
                report_path=report_path, report_before_meta=report_before_meta,
            )
        if status == "loop_limit_exceeded":
            return _print_loop_limit(
                args, watch_state, round_id, badge, codex_home, thread_id, answer_receipt=answer_receipt,
                report_path=report_path, report_before_meta=report_before_meta,
            )
        queued_msg_id = watch_state.queued_message_id or queued_msg_id
        git_snap = capture_git_snapshot(repo_path, pre_head=pre_head)
        note_for_queue_id = functools.partial(
            _interpret_status_note,
            status=status,
            project=args.project,
            round_id=round_id,
            timeout_sec=timeout,
            start_timeout_sec=args.start_timeout,
            correlation_grace_sec=args.correlation_grace,
        )

        result = build_result_summary(
            project=args.project,
            round_id=round_id,
            mode=mode,
            dispatch_seq=dispatch_seq,
            thread_id=thread_id,
            rollout_path=follower.rollout_path,
            status=status,
            watch_state=watch_state,
            task_path=task_path,
            report_path=report_path,
            report_before_meta=report_before_meta,
            relay=relay,
            git_snapshot=git_snap,
            watch_elapsed_sec=time.monotonic() - started_monotonic,
            dispatched_at=dispatched_at,
            queued_msg_id=queued_msg_id,
            note=note_for_queue_id(queued_msg_id=queued_msg_id),
            telemetry_home=codex_home, telemetry_deadline=follower.wait_deadline,
        )

        final_result, result_path = commit_round_result(
            bridges_dir=bridges_dir,
            project=args.project,
            round_id=round_id,
            rdir=rdir,
            run_token=run_token,
            dispatch_seq=dispatch_seq,
            result=result,
            terminal_checkpoint=follower.terminal_checkpoint,
            watch_state=watch_state,
            queue_status_note=lambda queue_id: _with_checkpoint_warning(
                note_for_queue_id(queued_msg_id=queue_id), watch_state.checkpoint_warning,
            ),
        )

        if deadline is not None:
            return _exit_code_for_result(final_result)
        out = _egress_result(final_result)
        if args.json:
            if answer_receipt is not None:
                out = {**out, "answer_receipt": answer_receipt}
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print_result_for_agent(out, result_path)
        code = _exit_code_for_result(final_result)
        if badge is not None:
            badge.exit_code = code
        return code


def _standalone_report_baseline(value: str) -> dict[str, Any]:
    if value == "missing":
        return {"exists": False, "sha256": None}
    if _HEX_SHA256.fullmatch(value):
        return {"exists": True, "sha256": value}
    raise argparse.ArgumentTypeError("Report baseline must be a SHA-256 digest or missing.")


def _watch_timeout(value: str) -> float:
    seconds = float(value)
    # An explicit zero checks the existing rollout without waiting for new events.
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("Timeout must be non-negative and finite.")
    return seconds


def _question_timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("Timeout must be positive and finite.")
    return seconds


def _catalog_timeout(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite positive duration")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bridge.py",
        description="Antigravity <-> Codex Desktop event-driven bidirectional bridge",
    )
    p.add_argument(
        "--codex-home",
        default=None,
        help="Path to Codex state directory (defaults to persisted dispatch/state codex_home or ~/.codex)",
    )
    p.add_argument(
        "--bridges-dir",
        default=None,
        help="External runtime state directory (defaults to CODEX_DESKTOP_BRIDGE_HOME, CODEX_BRIDGE_HOME, "
             "or ~/.local/share/codex-desktop-bridge)",
    )

    sub = p.add_subparsers(dest="command", required=True)

    p_doctor = sub.add_parser("doctor", help="Probe bridge readiness without changing runtime or Codex state")
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.set_defaults(func=cmd_doctor)

    p_config = sub.add_parser("config", help="Inspect or update Bridge launch defaults")
    config_commands = p_config.add_subparsers(dest="config_action", required=True)
    for action, help_text in (("show", "Inspect the effective defaults"), ("set", "Store Bridge overrides"),
                              ("unset", "Remove Bridge overrides")):
        command = config_commands.add_parser(action, help=help_text)
        command.add_argument("--json", action="store_true")
        command.set_defaults(func=cmd_config)
        if action == "set":
            command.add_argument("--model", metavar="MODEL")
            command.add_argument("--thinking", metavar="EFFORT")
            command.add_argument("--default-profile", metavar="NAME")
            for key, flag in _MONITOR_FLAGS.items():
                command.add_argument(flag, dest=key, type=int, metavar="SEC")
            command.add_argument("--max-reviewers", dest="max_reviewers_per_round", type=_reviewer_limit_arg, metavar="N")
            command.add_argument("--ui-locale", choices=_UI_LOCALES)
            _add_role_args(command)
            targets = (*_BRIDGE_CONFIG_FIELDS, *ROLE_MODEL_ROLES, *(f"{r}.{k}" for r, k in _ROLE_LEAVES))
            command.add_argument("--unset", action="append", choices=targets, metavar="FIELD",
                                 help="Remove this override in the same update (repeatable)")
            command.add_argument("--sync-codex-config", action="store_true")
        elif action == "unset":
            _add_role_args(command, unset=True)
            command.add_argument("--all", action="store_true", help="Clear all overrides including UI language")
            for key in _BRIDGE_CONFIG_FIELDS:
                flag = ("--max-reviewers" if key == "max_reviewers_per_round"
                        else _MONITOR_FLAGS.get(key, "--" + key.replace("_", "-")))
                command.add_argument(flag, dest=key, action="store_true")

    p_models = sub.add_parser("models", help="Read the Codex model catalog")
    p_models.add_argument("--timeout", type=_catalog_timeout, default=5.0, metavar="SEC")
    p_models.add_argument("--include-hidden", action="store_true")
    p_models.add_argument("--json", action="store_true")
    p_models.set_defaults(func=cmd_models)

    p_profiles = sub.add_parser("profiles", help="List built-in and custom workflow profiles")
    p_profiles.add_argument("--bridges-dir", default=argparse.SUPPRESS, metavar="DIR")
    p_profiles.add_argument("--codex-home", default=argparse.SUPPRESS, metavar="DIR")
    p_profiles.add_argument("--json", action="store_true")
    p_profiles.set_defaults(func=cmd_profiles)

    p_list = sub.add_parser("list", help="List recent Codex sessions (read-only)")
    p_list.add_argument("--cwd", help="Filter by workspace path")
    p_list.add_argument("--include-archived", action="store_true")
    p_list.add_argument("--limit", type=int, default=15)
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_projects = sub.add_parser("projects", help="List Codex Desktop projects and registered root directories")
    p_projects.add_argument("--json", action="store_true")
    p_projects.set_defaults(func=cmd_projects)

    p_new_task = sub.add_parser("new-task", help="Create or guide safe binding of a new Codex Desktop chat")
    target = p_new_task.add_mutually_exclusive_group(required=True)
    target.add_argument("--codex-project", metavar="NAME")
    target.add_argument("--codex-project-id", metavar="ID")
    target.add_argument("--cwd", metavar="PATH")
    p_new_task.add_argument("--project", required=True, metavar="BRIDGE_KEY")
    p_new_task.add_argument("--root", metavar="PATH")
    p_new_task.add_argument("--open", action="store_true", help="Open the link with a verified Desktop app")
    p_new_task.add_argument("--wait", action="store_true", help="Wait for fresh, cross-verified binding evidence")
    p_new_task.add_argument("--timeout", metavar="SECONDS", help="Positive deadline (30 seconds direct, 180 seconds otherwise)")
    p_new_task.add_argument("--attach-thread", metavar="UUID")
    p_new_task.add_argument("--request-id", metavar="HEX")
    p_new_task.add_argument("--created-after", metavar="EPOCH_MS")
    p_new_task.add_argument("--via", metavar="LAUNCHER_PROJECT", help="Create through an existing local Desktop binding")
    p_new_task.add_argument("--direct", action="store_true", help="Create directly through the local Codex app server")
    p_new_task.add_argument("--resume-relay", action="store_true", help="Resume the previously reserved launcher round")
    p_new_task.add_argument("--model", metavar="MODEL", help="Explicit native model for direct or relay creation")
    p_new_task.add_argument("--thinking", metavar="EFFORT", help="Explicit native reasoning effort for direct or relay creation")
    p_new_task.add_argument("--title", metavar="TITLE", help="Explicit native title for direct or relay creation")
    p_new_task.add_argument("--json", action="store_true")
    p_new_task.set_defaults(func=cmd_new_task)

    p_archive = sub.add_parser("archive", help="Archive a settled, idle Desktop chat and clear its binding")
    p_archive.add_argument("--project", required=True, metavar="BRIDGE_KEY")
    archive_mode = p_archive.add_mutually_exclusive_group(required=True)
    archive_mode.add_argument("--via", metavar="LAUNCHER_PROJECT", help="Use a distinct active launcher chat")
    archive_mode.add_argument("--direct", action="store_true", help="Archive through the local app server or queue self-archive for a verified turn-idle chat")
    p_archive.add_argument("--resume-relay", action="store_true", help="Resume the previous archive without queuing another request")
    p_archive.add_argument("--timeout", metavar="SECONDS", help="Positive deadline (30 seconds direct, 180 seconds via relay)")
    p_archive.add_argument("--json", action="store_true")
    p_archive.set_defaults(func=cmd_archive)

    p_bind = sub.add_parser("bind", help="Bind a project name to a Codex Desktop thread")
    p_bind.add_argument("--project", required=True, help="Logical project key (e.g., example-project)")
    p_bind.add_argument("--thread", help="Codex thread UUID or session name (auto-detects by --repo/--cwd if omitted)")
    p_bind.add_argument("--repo", help="Target project repository path (used for git diff snapshot & auto-discovery)")
    p_bind.add_argument("--cwd", help="Explicit Codex session cwd filter for auto-discovery")
    p_bind.add_argument("--default-profile", metavar="NAME", help="Workflow profile for new rounds (preserved on rebind)")
    p_bind.add_argument(
        "--max-auto-loops",
        type=int,
        default=None,
        help="Max auto-rework loops per batch (inherits existing value on rebind; default 3 for new bindings)",
    )
    p_bind.add_argument("--json", action="store_true")
    p_bind.set_defaults(func=cmd_bind)

    p_status = sub.add_parser("status", help="Show binding status, writer lock, queue state, and in-flight rounds")
    status_scope = p_status.add_mutually_exclusive_group(required=True)
    status_scope.add_argument("--project")
    status_scope.add_argument("--all", action="store_true")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_unbind = sub.add_parser("unbind", help="Clear a settled project's active thread binding")
    p_unbind.add_argument("--project", required=True)
    p_unbind.add_argument("--json", action="store_true")
    p_unbind.set_defaults(func=cmd_unbind)

    p_gc = sub.add_parser("gc", help="Archive settled rounds without deleting their files")
    gc_scope = p_gc.add_mutually_exclusive_group()
    gc_scope.add_argument("--project")
    gc_scope.add_argument("--all", action="store_true")
    p_gc.add_argument("--older-than-days", type=int, default=30)
    p_gc.add_argument("--apply", action="store_true")
    p_gc.add_argument("--json", action="store_true")
    p_gc.set_defaults(func=cmd_gc)

    p_prune = sub.add_parser("prune", allow_abbrev=False, help="Preview or remove old settled unbound projects")
    prune_scope = p_prune.add_mutually_exclusive_group()
    prune_scope.add_argument("--project")
    prune_scope.add_argument("--all", action="store_true")
    p_prune.add_argument("--older-than-days", type=int, default=14)
    p_prune.add_argument("--include-hook-state", action="store_true", help="Include global expired reviewer counters")
    p_prune.add_argument("--apply", action="store_true", help="Delete verified candidates (requires --project or --all)")
    p_prune.add_argument("--json", action="store_true")
    p_prune.set_defaults(func=cmd_prune)

    p_reconcile = sub.add_parser("reconcile", help="Audit rollout receipts and optionally settle terminated rounds")
    reconcile_scope = p_reconcile.add_mutually_exclusive_group()
    reconcile_scope.add_argument("--project")
    reconcile_scope.add_argument("--all", action="store_true")
    p_reconcile.add_argument("--apply", action="store_true")
    p_reconcile.add_argument("--json", action="store_true")
    p_reconcile.set_defaults(func=cmd_reconcile)

    p_migrate = sub.add_parser("migrate", help="Copy settled legacy projects to the external runtime root")
    p_migrate.add_argument("--from", required=True, dest="source")
    p_migrate.add_argument("--apply", action="store_true")
    p_migrate.add_argument("--json", action="store_true")
    p_migrate.set_defaults(func=cmd_migrate)

    p_prep = sub.add_parser("prepare-round", help="Allocate next unused round directory and task.md/report.md paths")
    p_prep.add_argument("--project", required=True)
    p_prep.add_argument("--mode", choices=["design", "impl", "review", "custom"], default="impl")
    p_prep.add_argument("--batch-id", help="Optional logical batch ID for tracking max_auto_loops (locked once set)")
    p_prep.add_argument("--round-id", help="Optional explicit round id (default: auto next unused round-NNN)")
    p_prep.add_argument("--profile", metavar="NAME", help="Workflow profile to pin in this round")
    p_prep.add_argument("--task-file", help="Copy initial task.md content from this file")
    p_prep.add_argument("--task-text", help="Write initial task.md content directly")
    p_prep.add_argument("--json", action="store_true")
    p_prep.set_defaults(func=cmd_prepare_round)

    p_disp = sub.add_parser("dispatch", help="Queue task to Codex Desktop and wait via kqueue until completion")
    p_disp.add_argument("--project", required=True)
    p_disp.add_argument(
        "--mode",
        choices=["design", "impl", "review", "custom"],
        default=None,
        help="Dispatch mode (inherits locked round_meta.json mode; required for legacy rounds without round_meta.json)",
    )
    p_disp.add_argument("--batch-id", help="Logical batch ID for rework loop tracking (must match round_meta.json if locked)")
    p_disp.add_argument("--profile", metavar="NAME", help="Workflow profile for a new round; must match any pinned profile")
    p_disp.add_argument("--rework", action="store_true", help="Reserve/count this dispatch against max_auto_loops")
    p_disp.add_argument("--round-id", help="Use an existing prepared round id (or allocate next unused round-NNN)")
    p_disp.add_argument("--task-file", help="Path to Markdown task instruction file")
    p_disp.add_argument("--task-text", help="Inline task content to write into round task.md")
    p_disp.add_argument("--report-file", help="Override output report.md path")
    p_disp.add_argument("--raw-message", help="Send a short raw message with the default profile (disallowed on prepared design/review rounds)")
    p_disp.add_argument("--dry-run", action="store_true", help="Preview validation and queue message without writing or sending anything")
    p_disp.add_argument(
        "--allow-queue-while-active", action="store_true",
        help="Allow queuing a new message even when the rollout already has an active or unresolved open turn",
    )
    p_disp.add_argument(
        "--allow-repo-mismatch",
        action="store_true",
        help="Explicitly allow dispatching a prepared round onto a different rebound repository",
    )
    p_disp.add_argument(
        "--allow-resume",
        action="store_true",
        help="Pass --resume to codex queue (permitted ONLY when writer lock is confirmed `idle`; refused on `active`/`probe_failed`)",
    )
    p_disp.add_argument("--no-wait", action="store_true", help="Queue message and return immediately without watching")
    p_disp.add_argument("--no-question-pause", action="store_true", help="Keep watching through pending questions")
    p_disp.add_argument("--no-sidebar-badge", action="store_true", help="Disable Antigravity sidebar title updates")
    p_disp.add_argument("--timeout", type=_watch_timeout, help="Max wait seconds (Bridge setting or 4h by default)")
    p_disp.add_argument("--start-timeout", type=float, default=120.0, help="Idle queue-not-consumed watchdog seconds")
    p_disp.add_argument("--correlation-grace", type=float, default=30.0, help="Grace seconds after queue drain before reporting uncorrelated")
    p_disp.add_argument("--json", action="store_true")
    _add_reviewer_limit_args(p_disp)
    for command in (p_prep, p_disp):
        _add_role_args(command)
        command.add_argument("--no-role-model-overrides", action="store_true", help="Use profile role defaults")
    p_disp.set_defaults(func=cmd_dispatch)

    p_watch = sub.add_parser("watch", help="Passively watch for next Codex completion or resume an in-flight round")
    p_watch.add_argument("--project", required=True)
    p_watch.add_argument("--resume-inflight", action="store_true", help="Resume watching from persisted in-flight record")
    p_watch.add_argument("--attach-active", action="store_true", help="Watch an open turn from its start")
    p_watch.add_argument("--turn-id", help="Exact open turn to watch with --attach-active (defaults to the latest)")
    p_watch.add_argument("--no-question-pause", action="store_true", help="Keep watching through pending questions")
    p_watch.add_argument("--ignore-call-id", action="append", default=[], metavar="CALL_ID")
    p_watch.add_argument("--no-sidebar-badge", action="store_true", help="Disable Antigravity sidebar title updates")
    p_watch.add_argument("--round-id", help="Specific in-flight round id to resume (defaults to highest dispatch_seq)")
    p_watch.add_argument(
        "--reverify-report",
        action="store_true",
        help="Re-verify report.md freshness on an already finalized task_complete round (preserves initial_delivery_status)",
    )
    p_watch.add_argument("--from-offset", type=int, help="Explicit rollout byte offset to start scanning from")
    p_watch.add_argument("--report-file", help="Optional report.md path to read on completion")
    p_watch.add_argument("--report-baseline", type=_standalone_report_baseline, help=argparse.SUPPRESS)
    p_watch.add_argument("--timeout", type=_watch_timeout, help="Bridge setting or 4h by default")
    p_watch.add_argument("--start-timeout", type=float, default=120.0)
    p_watch.add_argument("--correlation-grace", type=float, default=30.0)
    p_watch.add_argument("--json", action="store_true")
    _add_reviewer_limit_args(p_watch)
    p_watch.set_defaults(func=cmd_watch)

    p_answer = sub.add_parser("answer-question", help="Answer an async Codex Desktop question")
    p_answer.add_argument("--project", required=True)
    p_answer.add_argument("--call-id", required=True)
    p_answer.add_argument("--answer")
    # Keep each raw index until the answer mode is known, then validate
    # every legacy occurrence and use the last value, as argparse's store did.
    p_answer.add_argument("--question-index", action="append")
    p_answer.add_argument("--answer-item", action="append", metavar="INDEX=TEXT")
    p_answer.add_argument("--answers-json", action="append", metavar="JSON")
    p_answer.add_argument("--watch", action="store_true")
    p_answer.add_argument("--round-id")
    p_answer.add_argument("--report-file", help="Optional report path for a standalone active --watch")
    p_answer.add_argument("--report-baseline", type=_standalone_report_baseline, help=argparse.SUPPRESS)
    p_answer.add_argument("--timeout", type=_question_timeout, help="Bridge setting or 4h by default")
    p_answer.add_argument("--no-sidebar-badge", action="store_true")
    p_answer.add_argument("--bridges-dir", default=argparse.SUPPRESS, metavar="DIR")
    p_answer.add_argument("--codex-home", default=argparse.SUPPRESS, metavar="DIR")
    p_answer.add_argument("--json", action="store_true")
    _add_reviewer_limit_args(p_answer)
    p_answer.set_defaults(func=cmd_answer_question, answer_usage_error=p_answer.error)

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "answer-question" and not args.watch and args.max_reviewers is not None:
        args.answer_usage_error("Reviewer limit options require --watch.")
    try:
        if args.command not in ("doctor", "projects", "new-task", "archive", "models", "profiles") and (args.command != "list" or args.bridges_dir is not None):
            args.bridges_dir = _resolve_runtime_root(
                args.bridges_dir, args.codex_home, migration=args.command in ("migrate", "list"),
            )
        return args.func(args)
    except KeyboardInterrupt as exc:
        detail = getattr(exc, "fields", {}).get("process_cleanup_detail")
        if detail is not None:
            print(detail, file=sys.stderr)
        return 130
    except Exception as exc:
        if getattr(args, "json", False) and (
            args.command in ("dispatch", "watch") and isinstance(exc, _RolloutFormatError)
            or args.command == "dispatch" and isinstance(exc, DesktopTaskError) and exc.reason == "active_turn_in_progress"
            or args.command == "watch" and isinstance(exc, DesktopTaskError) and exc.reason == "attach_turn_unavailable"
        ):
            watch_fields = {**_decode_turn_error(None), "token_usage": None} if args.command == "watch" else {}
            print(json.dumps({"status": "rejected" if args.command == "dispatch" else "error",
                              "reason": exc.reason, **exc.fields, "detail": str(exc), **watch_fields},
                             ensure_ascii=False, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Optional, standalone PostToolUse handler for a bound Bridge session."""

import argparse
import base64
import codecs
from contextlib import closing, contextmanager, ExitStack, suppress
import datetime as dt
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import signal
import stat
import sys
import time
import unicodedata
from typing import Any, NamedTuple

ASYNC_TOOL = "request_user_input_async"
REPLY_OPEN = "<send_user_message_question_reply>"
REPLY_CLOSE = "</send_user_message_question_reply>"
CONTEXT_PREFIX = "[CODEX-BRIDGE-QUESTION-REPLY:"
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
REPLY_LIMIT = 16 * 1024
TRANSCRIPT_LIMIT = 128 * 1024 * 1024
LINE_LIMIT = 1024 * 1024
ENVELOPE_LIMIT = 128 * 1024
MAX_ENVELOPES = 32
INVALIDATED = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE if hasattr(select, "kqueue") else 0


def call_id_valid(value):
    return (isinstance(value, str) and value != "." and ".." not in value
            and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value) is not None)


_SIDECAR_SUFFIXES = {
    "reply": ".json", "hook": ".hook.json", "ack": ".delivered.json", "queue": ".queue.json",
}


def sidecar_name(call, kind="reply"):
    if not call_id_valid(call):
        raise ValueError("Invalid question call ID.")
    # Lowercase ASCII retains ordinary names and behaves identically on
    # case-insensitive filesystems. The escape prefix is outside the ID grammar.
    basename = call
    if call != call.lower() or call.endswith((".hook", ".delivered", ".queue")):
        basename = "~" + base64.b32encode(call.encode("ascii")).decode("ascii").rstrip("=").lower()
    return basename + _SIDECAR_SUFFIXES[kind]


def identity_text(value):
    return (isinstance(value, str) and 0 < len(value) <= 256
            and all(ch.isprintable() and not ch.isspace() for ch in value))


def answer_valid(value):
    if not isinstance(value, str) or not any(ch.isprintable() and not ch.isspace() for ch in value):
        return False
    if any(marker in value for marker in ("[AGY-BRIDGE-RUN:", "[CODEX-BRIDGE-", REPLY_OPEN, REPLY_CLOSE)):
        return False
    if any(ch not in "\n\t" and unicodedata.category(ch) in {"Cc", "Cf", "Cs"} for ch in value):
        return False
    return len(value.encode("utf-8")) <= 8192


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _unique_fields(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def _invalid_constant(_value):
    raise ValueError("invalid JSON constant")


def decode_json(data):
    return json.loads(data, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(part["text"] for part in content
                         if isinstance(part, dict) and isinstance(part.get("text"), str))
    return ""


class ReplyEvidence(NamedTuple):
    calls: set
    envelopes: list
    uncertain: bool


def native_replies(text):
    """Inspect bounded JSON envelopes independently of the surrounding message."""
    calls, envelopes = set(), []
    position = 0
    decoder = json.JSONDecoder(object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
    uncertain = False
    for _ in range(MAX_ENVELOPES):
        start = text.find(REPLY_OPEN, position)
        if start == -1:
            return ReplyEvidence(calls, envelopes, uncertain)
        start += len(REPLY_OPEN)
        position = start
        limit = start + ENVELOPE_LIMIT
        # Bound parsing and whitespace work for each candidate. Searching resumes
        # after the opening delimiter on failure, so nested candidates are considered.
        window = text[start:limit]
        tail = window.lstrip()
        try:
            items, end = decoder.raw_decode(tail)
        except (ValueError, RecursionError):
            uncertain |= limit < len(text)
            continue
        close = tail[end:].lstrip()
        if not close.startswith(REPLY_CLOSE):
            # A closing delimiter hidden by the budget cannot prove absence.
            uncertain |= limit < len(text) and (not close or REPLY_CLOSE.startswith(close))
            continue
        position = start + len(window) - len(close) + len(REPLY_CLOSE)
        if not isinstance(items, list):
            continue
        envelope_calls = set()
        for item in items:
            raw = item.get("questionItemId") if isinstance(item, dict) else None
            if not isinstance(raw, str):
                continue
            try:
                key = decode_json(raw)
            except (ValueError, RecursionError):
                continue
            if (isinstance(key, list) and len(key) == 3 and key[0] == ASYNC_TOOL
                    and call_id_valid(key[1]) and type(key[2]) is int and key[2] >= 0):
                envelope_calls.add(key[1])
        if envelope_calls:
            calls.update(envelope_calls)
            envelopes.append(items)
    return ReplyEvidence(calls, envelopes, uncertain or text.find(REPLY_OPEN, position) != -1)


def native_reply_ids(text):
    return native_replies(text).calls


def question_message(obj):
    """Return the source and parsed answer evidence from a Codex message projection."""
    payload = obj.get("payload")
    if isinstance(payload, dict):
        kind, event = obj.get("type"), payload.get("type")
        if kind == "response_item" and event == "message":
            if payload.get("role") == "user":
                return "desktop_user", native_replies(message_text(payload.get("content")))
            if payload.get("role") == "developer":
                content = payload.get("content")
                calls = set()
                for part in content if isinstance(content, list) else []:
                    if not isinstance(part, dict) or part.get("type") != "input_text":
                        continue
                    match = re.match(r"\[CODEX-BRIDGE-QUESTION-REPLY:([A-Za-z0-9._-]{1,128})\]", message_text(part.get("text")))
                    if match and call_id_valid(match[1]):
                        calls.add(match[1])
                if calls:
                    return "bridge_hook", ReplyEvidence(calls, [], False)
        if kind == "event_msg" and event == "user_message":
            text = message_text(payload.get("message") or payload.get("content"))
            return "desktop_user", native_replies(text)
        if kind == "event_msg" and event == "item_completed":
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") == "UserMessage":
                return "desktop_user", native_replies(message_text(item.get("content")))
    return None, ReplyEvidence(set(), [], False)


def consensus_text(record, keys):
    values = [record[key] for key in keys if key in record]
    if values and all(isinstance(value, str) and value.strip() and value == values[0] for value in values):
        return values[0]
    return None


THREAD_KEYS = ("thread_id", "threadId")
TURN_KEYS = ("turn_id", "turnId")
MESSAGE_METADATA = "internal_chat_message_metadata_passthrough"
QUESTION_TOOLS = {ASYNC_TOOL, "request_user_input"}


LIFECYCLE_EVENTS = {"task_started", "turn_started", "task_complete", "turn_complete", "turn_aborted"}


def lifecycle_turn_id(payload):
    turn = payload.get("turn_id")
    return None if turn == "" else turn


def rollout_record_identity(payload, *, anonymous_lifecycle=False):
    """Reject conflicting aliases and metadata before accepting or inferring an owner."""
    metadata = payload.get(MESSAGE_METADATA)
    if metadata is not None and not isinstance(metadata, dict):
        return False, None, None
    records = (payload, metadata) if metadata is not None else (payload,)
    owners = []
    for keys in (THREAD_KEYS, TURN_KEYS):
        candidates = []
        for record in records:
            supplied = tuple(key for key in keys if key in record)
            if not supplied:
                continue
            if keys == TURN_KEYS:
                if anonymous_lifecycle:
                    supplied = tuple(key for key in supplied if record[key] not in (None, ""))
                if all(record[key] is None for key in supplied):
                    continue
            value = consensus_text(record, supplied)
            if value is None:
                return False, None, None
            candidates.append(value)
        if any(value != candidates[0] for value in candidates):
            return False, None, None
        owners.append(candidates[0] if candidates else None)
    session, turn = owners
    return True, session, turn


def rollout_record_owner(payload, thread, *, anonymous_lifecycle=False):
    valid, session, turn = rollout_record_identity(payload, anonymous_lifecycle=anonymous_lifecycle)
    return valid and (thread is None or session in (None, thread)), turn


def question_record_owner(obj, thread):
    payload = obj["payload"]
    kind, event = obj.get("type"), payload.get("type")
    lifecycle = kind == "event_msg" and isinstance(event, str) and event in LIFECYCLE_EVENTS
    valid, owner = rollout_record_owner(payload, thread, anonymous_lifecycle=lifecycle)
    if not valid:
        return False, None
    if kind == "event_msg" and event == "item_completed":
        item = payload.get("item")
        if isinstance(item, dict):
            item_valid, item_owner = rollout_record_owner(item, thread)
            if not item_valid or owner is not None and item_owner not in (None, owner):
                return False, None
            owner = owner or item_owner
    return True, owner


def rollout_identity_agrees(payload, thread):
    valid, owner = rollout_record_owner(payload, thread, anonymous_lifecycle=True)
    return valid and owner == lifecycle_turn_id(payload)


def session_header_matches(obj, thread):
    payload = obj.get("payload")
    return (isinstance(payload, dict) and payload.get("id") == thread
            and rollout_record_owner(payload, thread) == (True, None))


def normalize_questions(raw):
    if not isinstance(raw, list) or len(raw) > 32:
        return []
    result = []
    for entry in raw:
        if not isinstance(entry, dict):
            return []
        title = entry.get("title") or entry.get("question")
        if not isinstance(title, str) or not title.strip() or len(title) > 8192:
            return []
        options = entry.get("options") or []
        if not isinstance(options, list) or len(options) > 64:
            return []
        normalized = []
        for option in options:
            if isinstance(option, str):
                label, description = option, None
            elif isinstance(option, dict):
                label, description = option.get("label"), option.get("description")
            else:
                continue
            if isinstance(label, str) and len(label) <= 8192:
                normalized.append({"label": label, "description": description
                                   if isinstance(description, str) and len(description) <= 8192 else None})
        result.append({"id": entry.get("id") if isinstance(entry.get("id"), str) else None,
                       "header": entry.get("header") if isinstance(entry.get("header"), str) else None,
                       "title": title, "options": normalized})
    return result


def questions_from_call(payload):
    arguments = payload.get("arguments")
    if not isinstance(arguments, str) or len(arguments) > ENVELOPE_LIMIT:
        return []
    try:
        args = decode_json(arguments)
    except (ValueError, RecursionError):
        return []
    return normalize_questions(args.get("questions")) if isinstance(args, dict) else []


def record_tool_call(payload, owner, calls):
    call, name = payload.get("call_id"), payload.get("name")
    if not call_id_valid(call) or not isinstance(name, str) or not name:
        return
    if call not in calls and len(calls) >= 16384:
        return
    previous = calls.get(call, owner)
    calls[call] = owner if name not in QUESTION_TOOLS and previous == owner else False


def verified_unrelated_output(obj, thread, calls):
    payload = obj.get("payload") if isinstance(obj, dict) and obj.get("type") == "response_item" else None
    if not isinstance(payload, dict) or payload.get("type") != "function_call_output":
        return False
    valid, owner = rollout_record_owner(payload, thread)
    call = payload.get("call_id")
    if not valid or not call_id_valid(call) or call not in calls:
        return False
    recorded = calls[call]
    return recorded is not False and (recorded is None or owner is None or owner == recorded)


_ROLLOUT_STRING_RUN = re.compile(r'[^"\\\x00-\x1f]*(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})[^"\\\x00-\x1f]*)*')
_ROLLOUT_JSON_TOKEN = re.compile(r'["{}\[\],:]')
_ROLLOUT_AUDIT_KEY_LIMIT = 8192
# Enough for all typed classifiers even if every character is written as a Unicode escape.
_ROLLOUT_AUDIT_CLASSIFIER_LIMIT = 128
_ROLLOUT_AUDIT_DEPTH_LIMIT = 128


_JSON_WHITESPACE = " \t\r\n"
_JSON_ATOM_PART = re.compile(r"[^ \t\r\n]+|[ \t\r\n]+")
_JSON_ATOM = re.compile(r"true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")


class _SkippedOutputJSON:
    """Validate one discarded container, retaining only its grammar and current scalar."""

    def __init__(self, opening: str) -> None:
        self.stack = [self._container(opening)]
        self.atom_parts: list[str] = []
        self.atom_size = 0

    @staticmethod
    def _container(opening: str) -> tuple[str, str]:
        return ("}", "first_key") if opening == "{" else ("]", "first_value")

    def _token(self, token: str) -> None:
        closer, state = self.stack[-1]
        if token == closer and state in ("first_key", "first_value", "separator"):
            self.stack.pop()
            return
        if state in ("first_key", "key") and token == '"':
            self.stack[-1] = closer, "colon"
        elif state == "colon" and token == ":":
            self.stack[-1] = closer, "value"
        elif state == "separator" and token == ",":
            self.stack[-1] = closer, "key" if closer == "}" else "value"
        elif state in ("first_value", "value") and token in ('"', "atom", "{", "["):
            self.stack[-1] = closer, "separator"
            if token in ("{", "["):
                self.stack.append(self._container(token))
        else:
            raise ValueError("Invalid JSON structure in skipped rollout output.")

    def _finish_atom(self) -> None:
        if self.atom_parts:
            if _JSON_ATOM.fullmatch("".join(self.atom_parts)) is None:
                raise ValueError("Invalid scalar in skipped rollout output.")
            self._token("atom")
            self.atom_parts.clear()
            self.atom_size = 0

    def feed(self, fragment: str) -> None:
        # The outer lexer has already validated each string byte. Its
        # fragments contain either one empty string or raw text and a token.
        token = None
        if fragment == '""':
            token, fragment = '"', ""
        elif fragment and fragment[-1] in "{}[],:":
            token, fragment = fragment[-1], fragment[:-1]
        for match in _JSON_ATOM_PART.finditer(fragment):
            part = match[0]
            if part[0] in _JSON_WHITESPACE:
                self._finish_atom()
            else:
                self.atom_size += len(part)
                if self.atom_size >= LINE_LIMIT:
                    raise ValueError("Scalar exceeds the skipped rollout output limit.")
                self.atom_parts.append(part)
        if token is not None:
            self._finish_atom()
            self._token(token)


class OversizedRolloutSkeleton:
    """Keep a bounded JSON skeleton and validate even the discarded string bytes."""

    def __init__(self, *, skip_tool_output: bool = False) -> None:
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.skip_tool_output = skip_tool_output
        self.output_omitted = False
        self.skipped_depth = None
        self.skipped_output = None
        self.skeleton = io.StringIO()
        self.containers: list[str] = []
        self.payload_object = False
        self.metadata_object = False
        self.key = ""
        self.last_token = ""
        self.is_key = False
        self.string_limit = 0
        self.in_string = False
        self.string = ""
        self.escape_tail = ""

    def _append(self, fragment: str) -> None:
        if self.skipped_output is not None:
            self.skipped_output.feed(fragment)
            return
        if self.skeleton.tell() + len(fragment) >= LINE_LIMIT:
            raise ValueError("Oversized rollout record has too much JSON structure.")
        self.skeleton.write(fragment)

    def feed(self, data: bytes, *, final: bool = False) -> None:
        text = self.escape_tail + self.decoder.decode(data, final=final)
        self.escape_tail = ""
        pos = 0
        while pos < len(text):
            if not self.in_string:
                match = _ROLLOUT_JSON_TOKEN.search(text, pos)
                if match is None:
                    self._append(text[pos:])
                    break
                token = match[0]
                depth = len(self.containers)
                if token == '"':
                    self._append(text[pos:match.start()])
                    self.in_string = True
                    self.is_key = bool(depth and self.containers[-1] == "}" and self.last_token in ("{", ","))
                    if self.skipped_depth is not None:
                        self.string_limit = 0
                    elif self.is_key:
                        self.string_limit = _ROLLOUT_AUDIT_KEY_LIMIT
                    elif self.last_token == ":" and (
                        depth == 1 and self.key == "type"
                        or depth == 2 and self.payload_object and self.key in ("type", "role", "call_id", *THREAD_KEYS, *TURN_KEYS)
                        or depth == 3 and self.metadata_object and self.key in (*THREAD_KEYS, *TURN_KEYS)
                    ):
                        self.string_limit = _ROLLOUT_AUDIT_CLASSIFIER_LIMIT
                    else:
                        self.string_limit = 0
                else:
                    self._append(text[pos:match.end()])
                    if token in ("{", "["):
                        if depth >= _ROLLOUT_AUDIT_DEPTH_LIMIT:
                            raise ValueError("Oversized rollout record has too much JSON nesting.")
                        if depth == 1:
                            self.payload_object = token == "{" and self.last_token == ":" and self.key == "payload"
                        if depth == 2:
                            self.metadata_object = (self.payload_object and token == "{" and self.last_token == ":"
                                                    and self.key == MESSAGE_METADATA)
                            if (self.skip_tool_output and self.payload_object and self.last_token == ":"
                                    and self.key == "output"):
                                # Classify the outer record at EOF, independent of member order.
                                self.output_omitted = True
                                self.skipped_depth = depth + 1
                                self.skipped_output = _SkippedOutputJSON(token)
                        self.containers.append("}" if token == "{" else "]")
                    elif token in ("}", "]"):
                        if not self.containers or self.containers.pop() != token:
                            raise ValueError("Invalid container in oversized rollout JSON.")
                        if self.skipped_depth == depth:
                            self.skipped_depth = None
                            self.skipped_output = None
                            self._append(token)
                self.last_token = token
                pos = match.end()
                continue

            end = _ROLLOUT_STRING_RUN.match(text, pos).end()
            if self.string_limit:
                if len(self.string) + end - pos > self.string_limit:
                    raise ValueError("Oversized rollout record has a JSON key or classifier above the proof limit.")
                self.string += text[pos:end]
            if end == len(text):
                break
            if text[end] == '"':
                # An empty string preserves the token's grammar without retaining ordinary text.
                literal = '"' + self.string + '"'
                self._append(literal)
                if self.is_key and (len(self.containers) == 1 or len(self.containers) == 2 and self.payload_object
                                    or len(self.containers) == 3 and self.metadata_object):
                    self.key = json.loads(literal) if "\\" in self.string else self.string
                self.in_string, self.string = False, ""
                pos = end + 1
            elif text[end] == "\\" and not final and len(text) - end < 6:
                self.escape_tail = text[end:]
                break
            else:
                raise ValueError("Invalid string in oversized rollout JSON.")

    def finish(self) -> dict[str, Any]:
        self.feed(b"", final=True)
        if self.in_string or self.containers:
            raise ValueError("Incomplete string or container in oversized rollout JSON.")
        obj = decode_json(self.skeleton.getvalue())
        if self.output_omitted:
            payload = obj.get("payload") if isinstance(obj, dict) else None
            if (not isinstance(payload, dict) or obj.get("type") != "response_item"
                    or payload.get("type") not in ("function_call_output", "custom_tool_call_output")
                    or not rollout_record_owner(payload, None)[0]):
                raise ValueError("Skipped rollout output has an unverified record type or identity.")
        return obj

@contextmanager
def directory(path, parent=None):
    fd = os.open(path, DIR_FLAGS, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def absolute_directory(path):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid directory path")
    with ExitStack() as stack:
        fd = stack.enter_context(directory(path.anchor))
        for part in path.parts[1:]:
            fd = stack.enter_context(directory(part, fd))
        yield fd


@contextmanager
def reply_directory(project_fd, *, create=False):
    if create:
        with suppress(FileExistsError):
            os.mkdir("question_replies", mode=0o700, dir_fd=project_fd)
    with directory("question_replies", project_fd) as fd:
        info = os.fstat(fd)
        if stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
            raise ValueError("unsafe question reply directory")
        yield fd


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_json_file(fd, name, *, limit=REPLY_LIMIT, private=True):
    try:
        child = os.open(name, FILE_FLAGS, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(child, "rb") as stream:
        info = os.fstat(child)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit
                or (private and (stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid()))):
            raise ValueError("unsafe question exchange file")
        data = stream.read(limit + 1)
        if (len(data) != info.st_size or _identity(os.fstat(child)) != _identity(info)
                or _identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) != _identity(info)):
            raise ValueError("question exchange file changed")
    obj = decode_json(data)
    if not isinstance(obj, dict):
        raise ValueError("question exchange file is not an object")
    return obj


def encode_reply_json(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def write_json_file(fd, name, value, *, replace=True):
    data = encode_reply_json(value)
    if len(data) > REPLY_LIMIT:
        raise ValueError("question exchange file exceeds size limit")
    # An exclusive temporary file, opened relative to the verified directory.
    # This is the descriptor-relative equivalent of mkstemp.
    temporary = ".question-" + secrets.token_hex(16)
    child = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600, dir_fd=fd)
    try:
        with os.fdopen(child, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        else:
            os.link(temporary, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=fd)


def matches(value, call, thread, turn, *, thread_key="thread_id"):
    return (isinstance(value, dict) and value.get("call_id") == call
            and value.get(thread_key) == thread and value.get("turn_id") == turn)


_REPLY_ITEM_FIELDS = {"question_index", "question", "answer"}
_BATCH_REPLY_FIELDS = {"schema_version", "project", "thread_id", "turn_id", "call_id", "submitted_at", "answers"}


def _reply_item_valid(item):
    return (type(item.get("question_index")) is int and item["question_index"] >= 0
            and isinstance(item.get("question"), str) and bool(item["question"].strip())
            and answer_valid(item.get("answer")))


def reply_valid(value, project, call, thread, turn):
    if (not matches(value, call, thread, turn) or type(value.get("schema_version")) is not int
            or value.get("project") != project or not valid_timestamp(value.get("submitted_at"))):
        return False
    if value["schema_version"] == 1:
        return _reply_item_valid(value)
    if value["schema_version"] != 2 or value.keys() != _BATCH_REPLY_FIELDS:
        return False
    answers = value["answers"]
    if not isinstance(answers, list) or not answers:
        return False
    indices = set()
    for item in answers:
        if (not isinstance(item, dict) or item.keys() != _REPLY_ITEM_FIELDS or not _reply_item_valid(item)
                or re.search(r"[\ud800-\udfff]", item["question"]) or item["question_index"] in indices):
            return False
        indices.add(item["question_index"])
    return True


def reply_answers(reply):
    """Return the answered items from a validated reply in card order."""
    if reply["schema_version"] == 1:
        return [{key: reply[key] for key in ("question_index", "question", "answer")}]
    return sorted(reply["answers"], key=lambda item: item["question_index"])


def reply_matches_card(reply, questions):
    return all(item["question_index"] < len(questions)
               and item["question"] == questions[item["question_index"]]["title"]
               for item in reply_answers(reply))


def format_reply_context(call, reply):
    answers = reply_answers(reply)
    if len(answers) == 1:
        item = answers[0]
        return (f"{CONTEXT_PREFIX}{call}]\nQuestion: {item['question']}\nAnswer: {item['answer']}\n"
                "The user/orchestrator answered this pending async question via Codex Desktop Bridge. "
                "Treat this answer as authoritative for this question and continue immediately without asking again.")
    context = "\n\n".join(
        f"Question {item['question_index']}: {item['question']}\nAnswer {item['question_index']}: {item['answer']}"
        for item in answers
    )
    return (f"{CONTEXT_PREFIX}{call}]\n{context}\n"
            "The user/orchestrator answered these pending async questions via Codex Desktop Bridge. "
            "Treat these answers as authoritative for these questions and continue immediately without asking again.")


def valid_timestamp(value):
    if not isinstance(value, str):
        return False
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is not None
    except (ValueError, OverflowError):
        return False


def timestamp_at_least(value, earlier):
    return (valid_timestamp(value) and valid_timestamp(earlier)
            and dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            >= dt.datetime.fromisoformat(earlier.replace("Z", "+00:00")))


def live_marker(value, call, thread, turn):
    if not matches(value, call, thread, turn, thread_key="session_id") or not valid_timestamp(value.get("started_at")):
        return False
    pid = value.get("pid")
    if type(pid) is not int or not 0 < pid <= 2**31 - 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    age = time.time() - dt.datetime.fromisoformat(value["started_at"].replace("Z", "+00:00")).timestamp()
    return -5 <= age <= 600


def _bound_projects(projects_fd, session):
    found = []
    with os.scandir(projects_fd) as entries:
        for index, entry in enumerate(entries):
            if index >= 512:
                raise ValueError("too many projects")
            try:
                with directory(entry.name, projects_fd) as fd:
                    state = read_json_file(fd, "state.json", limit=1024 * 1024, private=False)
            except (OSError, ValueError, RecursionError):
                continue
            if _bound(state, entry.name, session):
                found.append(entry.name)
    return found


def _bound(state, project, session):
    return (isinstance(state, dict) and state.get("bound") is True
            and state.get("project") == project and state.get("thread_id") == session)


class Transcript:
    def __init__(self, parent, name, fd, session, turn, call):
        self.parent, self.name, self.fd = parent, name, fd
        self.session, self.turn, self.call = session, turn, call
        self.offset = 0
        self.partial = b""
        self.oversized = None
        self.tool_calls = {}
        self.card_tool = None
        self.card_explicit_turn = None
        self.card_turn = None
        self.card_questions = []
        self.seen_header = False
        self.open = False
        self.seal = b""
        self.head = b""
        self.last_stat = None

    @property
    def at_record_boundary(self):
        return not (self.partial or self.oversized)

    def check(self):
        info = os.fstat(self.fd)
        path = os.stat(self.name, dir_fd=self.parent, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < self.offset
                or info.st_size > TRANSCRIPT_LIMIT or (info.st_dev, info.st_ino) != (path.st_dev, path.st_ino)
                or self.seal != os.pread(self.fd, len(self.seal), self.offset - len(self.seal))
                or self.head != os.pread(self.fd, len(self.head), 0)):
            raise ValueError("transcript changed")
        modified = (info.st_mtime_ns, info.st_ctime_ns)
        if self.last_stat is not None and info.st_size == self.offset and modified != self.last_stat:
            raise ValueError("transcript changed without an append")
        self.last_stat = modified
        if not self.head:
            self.head = os.pread(self.fd, min(info.st_size, 512), 0)
        while self.offset < info.st_size:
            chunk = os.pread(self.fd, min(64 * 1024, info.st_size - self.offset), self.offset)
            if not chunk:
                raise ValueError("transcript truncated")
            self.offset += len(chunk)
            self.seal = (self.seal + chunk)[-512:]
            for index, part in enumerate(chunk.split(b"\n")):
                if index:
                    if self.oversized is not None:
                        if not verified_unrelated_output(self.oversized.finish(), self.session, self.tool_calls):
                            return False
                    elif self._stopped(self.partial):
                        return False
                    self.partial = b""
                    self.oversized = None
                if self.oversized is None and len(self.partial) + len(part) >= LINE_LIMIT:
                    if not self.seen_header:
                        return False
                    self.oversized = OversizedRolloutSkeleton()
                    self.oversized.feed(self.partial)
                    self.partial = b""
                if self.oversized is not None:
                    self.oversized.feed(part)
                else:
                    self.partial += part
        return True

    def _stopped(self, line):
        if not line.strip() and self.seen_header:
            return False
        obj = decode_json(line)
        kind = obj.get("type") if isinstance(obj, dict) else None
        if not self.seen_header or kind == "session_meta":
            if kind != "session_meta" or not session_header_matches(obj, self.session):
                raise ValueError("transcript session mismatch")
            self.seen_header = True
        payload = obj.get("payload") if isinstance(obj, dict) else None
        if not isinstance(payload, dict):
            return False
        event = payload.get("type")
        if kind == "event_msg" and isinstance(event, str) and event in LIFECYCLE_EVENTS:
            valid, session, owner = rollout_record_identity(payload, anonymous_lifecycle=True)
            if event in ("task_started", "turn_started"):
                if valid and session in (None, self.session) and owner == self.turn:
                    self.open = True
                return False
            if valid:
                return owner == self.turn or (
                    event == "turn_aborted" and self.open and owner is None and session in (None, self.session)
                )
            # A contradictory terminal naming our turn, or an abort whose
            # scope could still be ours, cannot justify injecting the reply.
            metadata = payload.get(MESSAGE_METADATA)
            matches_turn = any(record.get(key) == self.turn for record in (payload, metadata)
                               if isinstance(record, dict) for key in TURN_KEYS)
            return matches_turn or (event == "turn_aborted" and self.open)
        valid, owner = question_record_owner(obj, self.session)
        if not valid:
            return False
        if kind == "response_item" and event == "function_call":
            record_tool_call(payload, owner, self.tool_calls)
        self._observe_card(kind, event, payload, owner)
        if owner not in (None, self.turn):
            return False
        _, reply = question_message(obj)
        return reply.uncertain or self.call in reply.calls

    def _observe_card(self, kind, event, payload, owner):
        if kind == "response_item" and event == "function_call" and payload.get("call_id") == self.call:
            tool = payload.get("name")
            if self.card_tool is None and isinstance(tool, str) and tool in QUESTION_TOOLS:
                self.card_tool = tool
                self.card_explicit_turn = owner
                self.card_questions = questions_from_call(payload)
        elif kind == "event_msg" and event == "item_completed" and self.card_tool == ASYNC_TOOL:
            item = payload.get("item")
            if (isinstance(item, dict) and item.get("type") == "AgentMessage" and item.get("delivery") == "async"
                    and item.get("id") == self.call and owner is not None
                    and self.card_explicit_turn in (None, owner)):
                # Conflicting completions permanently invalidate this call's owner.
                self.card_turn = owner if self.card_turn in (None, owner) else False
                self.card_questions = self.card_questions or normalize_questions(item.get("questions"))

    def accepts_reply(self, reply):
        return self.at_record_boundary and (
            reply["schema_version"] == 1 or
            (self.card_turn == self.turn and reply_matches_card(reply, self.card_questions))
        )


def _current_directory(parent_fd, name, fd):
    expected = os.fstat(fd)
    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    return (expected.st_dev, expected.st_ino) == (current.st_dev, current.st_ino)


def _wait_for_reply(projects_fd, project_fd, replies, transcript, value, project, timeout):
    call, thread, turn = value["tool_use_id"], value["session_id"], value["turn_id"]
    marker = {"call_id": call, "session_id": thread, "turn_id": turn,
              "pid": os.getpid(), "started_at": timestamp()}
    marker_name, ack_name = sidecar_name(call, "hook"), sidecar_name(call, "ack")
    deadline = time.monotonic() + timeout
    if not transcript.check() or not transcript.open:
        return None
    with closing(select.kqueue()) as queue:
        queue.control([
            select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                          fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | INVALIDATED)
            for fd in (replies, transcript.fd)
        ], 0, 0)
        write_json_file(replies, marker_name, marker, replace=False)
        try:
            while time.monotonic() < deadline:
                if (not _current_directory(projects_fd, project, project_fd)
                        or not _current_directory(project_fd, "question_replies", replies) or not transcript.check()):
                    return None
                if read_json_file(replies, ack_name) is not None:
                    return None  # Never replay a previously emitted answer.
                reply = read_json_file(replies, sidecar_name(call))
                if reply_valid(reply, project, call, thread, turn) and transcript.accepts_reply(reply):
                    state = read_json_file(project_fd, "state.json", limit=1024 * 1024, private=False)
                    if (not _bound(state, project, thread) or state.get("rollout_path") != value["transcript_path"]
                            or not _current_directory(projects_fd, project, project_fd)
                            or not _current_directory(project_fd, "question_replies", replies)):
                        return None
                    if not transcript.check() or time.monotonic() >= deadline:
                        return None
                    if transcript.accepts_reply(reply):
                        ack = {"call_id": call, "thread_id": thread, "turn_id": turn, "delivered_at": timestamp()}
                        emitted = False
                        try:
                            write_json_file(replies, ack_name, ack)
                            # An event can arrive while publishing the acknowledgment.
                            if not transcript.check() or time.monotonic() >= deadline:
                                return None
                            if transcript.accepts_reply(reply):
                                print(json.dumps({"hookSpecificOutput": {
                                    "hookEventName": "PostToolUse", "additionalContext": format_reply_context(call, reply),
                                }}), flush=True)
                                emitted = True
                                return None
                        finally:
                            if not emitted:
                                with suppress(OSError, ValueError):
                                    if read_json_file(replies, ack_name) == ack:
                                        os.unlink(ack_name, dir_fd=replies)
                # A partial record may become a manual reply or terminal. Keep
                # the live marker while waiting for the next vnode notification.
                ready = queue.control(None, 2, max(0, deadline - time.monotonic()))
                if any(event.fflags & INVALIDATED for event in ready):
                    return None
        finally:
            with suppress(OSError, ValueError):
                if read_json_file(replies, marker_name) == marker:
                    os.unlink(marker_name, dir_fd=replies)


def run(root, value, timeout):
    session = value.get("session_id")
    raw_path = value.get("transcript_path")
    if (value.get("hook_event_name") != "PostToolUse" or value.get("tool_name") != ASYNC_TOOL
            or not call_id_valid(value.get("tool_use_id")) or not identity_text(session)
            or not identity_text(value.get("turn_id")) or not isinstance(raw_path, str)
            or len(raw_path) > 4096 or not hasattr(select, "kqueue")):
        return
    path = Path(raw_path)
    with ExitStack() as stack:
        try:
            root_fd = stack.enter_context(absolute_directory(root))
            projects = stack.enter_context(directory("projects", root_fd))
        except FileNotFoundError:
            return
        bound = _bound_projects(projects, session)
        if len(bound) != 1:
            return
        project = bound[0]
        project_fd = stack.enter_context(directory(project, projects))
        state = read_json_file(project_fd, "state.json", limit=1024 * 1024, private=False)
        if not _bound(state, project, session):
            return
        recorded = state.get("rollout_path")
        if not isinstance(recorded, str) or path != Path(recorded):
            return
        parent = stack.enter_context(absolute_directory(path.parent))
        transcript_fd = os.open(path.name, FILE_FLAGS, dir_fd=parent)
        stack.callback(os.close, transcript_fd)
        transcript = Transcript(parent, path.name, transcript_fd, session, value["turn_id"], value["tool_use_id"])
        if not transcript.check() or not transcript.open:
            return
        replies = stack.enter_context(reply_directory(project_fd, create=True))
        _wait_for_reply(projects, project_fd, replies, transcript, value, project, timeout)


def _stop(_signum, _frame):
    raise InterruptedError


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bridges-dir", type=Path)
    parser.add_argument("--wait-timeout", type=float, default=540)
    args = parser.parse_args()
    if not math.isfinite(args.wait_timeout):
        return
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _stop)
    root = args.bridges_dir or Path(os.environ.get("CODEX_DESKTOP_BRIDGE_HOME")
                                   or os.environ.get("CODEX_BRIDGE_HOME")
                                   or "~/.local/share/codex-desktop-bridge")
    try:
        data = sys.stdin.buffer.read(128 * 1024 + 1)
        if len(data) > 128 * 1024:
            return
        value = decode_json(data)
        if isinstance(value, dict):
            run(root.expanduser().absolute(), value, max(1, min(590, args.wait_timeout)))
    except (OSError, ValueError, OverflowError, RecursionError):
        print("Bridge question hook did not deliver a reply.", file=sys.stderr)


if __name__ == "__main__":
    main()

"""Opt-in local Codex PreToolUse command. Run with Python 3.10+ in isolated mode."""

import codecs
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import sys
import time
import unicodedata


INPUT_LIMIT = 128 * 1024
POLICY_LIMIT = 64 * 1024
TEXT_LIMIT = 32 * 1024
PATTERN_COUNT = 32
PATTERN_LIMIT = 256
REGEX_SECONDS = 0.5
GUARDS = {"read_only", "protected_branch", "upload_privacy"}
MODES = {"design", "review", "impl", "custom"}
POLICY_KEYS = {
    "version", "mode", "guards", "read_tools", "repository", "git_tool",
    "protected_grants", "upload_tools", "deny_literals", "deny_regex",
}
EVENT_KEYS = {"hook_event_name", "session_id", "turn_id", "cwd", "tool_name", "tool_input", "tool_use_id"}
EVENT_METADATA = {"transcript_path", "model", "permission_mode", "agent_id", "agent_type"}
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,255}")
RAW_TOOLS = {
    "agent", "apply_patch", "bash", "code_mode", "collaborationclose_agent", "collaborationresume_agent",
    "collaborationsend_input", "collaborationspawn_agent", "delegate", "dispatch", "edit", "edit_file",
    "exec", "exec_command", "execute", "git", "interpreter", "node", "node_repl", "parallel",
    "patch", "python", "python3", "run_command", "send_input", "send_message_to_thread", "sh",
    "shell", "shell_command", "spawn_agent", "tool_call", "unified_exec", "write", "write_file", "write_stdin", "zsh",
}
INDIRECT_UPLOAD_FIELDS = {
    "archive", "attachment", "attachments", "base64", "blob", "bytes", "dir", "directory", "encoding",
    "file", "files", "filename", "path", "paths", "source", "uri", "uris", "url", "urls",
}
OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
REF_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
GIT_ARGS = {"operation", "repo_path", "target_ref", "expected_head"}


REVIEWER_ROUTES = {"spawn_agent": "multi_agent_v1", "collaborationspawn_agent": "collaboration"}
REVIEWER_ROLE = re.compile(r"^\s*\[ROLE:\s*REVIEWER\]", re.ASCII | re.IGNORECASE)
LOOP_LIMIT = ("BRIDGE_LOOP_LIMIT: Reviewer limit reached for this turn. Do not spawn another Reviewer. "
              "Stop the review loop, report STATUS: BLOCKED, and return control to the operator.")
LOOP_UNVERIFIED = ("BRIDGE_LOOP_UNVERIFIED: Reviewer history could not be verified. "
                   "Stop spawning Reviewers and return control to the operator.")
TRANSCRIPT_LIMIT = 32 * 1024 * 1024
LINE_LIMIT = 1024 * 1024
CHUNK_SIZE = 64 * 1024
REVIEWER_SECONDS = 0.75
RECORD_LIMIT = 200_000
TERMINALS = {"task_complete", "turn_complete", "turn_aborted"}
TRANSCRIPT_METADATA = {"turn_context", "world_state", "token_usage_record", "inter_agent_communication_metadata"}
JSON_TOKEN = re.compile(r'["{}\[\],:]')
HEX = r"[0-9a-fA-F]"
JSON_STRING_RUN = re.compile(
    r'(?:[^"\\\x00-\x1f]+|\\(?:["\\/bfnrt]|u(?:[dD][89aAbB]' + HEX + r'{2}\\u[dD][c-fC-F]'
    + HEX + r'{2}|(?:[0-9a-cA-Ce-fE-F]' + HEX + r'|[dD][0-7])' + HEX + r'{2})))*'
)


class RegexTimeout(Exception):
    pass


def require(condition):
    if not condition:
        raise ValueError("Invalid guard input")


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def finite_float(value):
    number = float(value)
    require(math.isfinite(number))
    return number


def utf8_tree(value):
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            key.encode("utf-8")
            utf8_tree(item)
    elif isinstance(value, list):
        for item in value:
            utf8_tree(item)


def parse_json(data, limit):
    require(len(data) <= limit)
    value = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object,
                       parse_float=finite_float, parse_constant=finite_float)
    utf8_tree(value)
    return value


def exact_object(value, keys):
    require(isinstance(value, dict) and value.keys() == keys)


def path_syntax(value):
    require(isinstance(value, str) and value and "\\" not in value and value != "."
            and not any(ord(char) < 32 or ord(char) == 127 for char in value))
    path = Path(value)
    require(str(path) == value and path.anchor != "//" and ".." not in path.parts)
    return path


def local_path(value, base=None):
    path = path_syntax(value)
    if not path.is_absolute():
        require(base is not None)
        path = base / path
    require(path.resolve(strict=True) == path)
    return path


def fingerprint(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_policy(location):
    path = path_syntax(location)
    require(path.is_absolute() and path.name)
    directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as opened:
        parent = os.open(path.anchor, directories)
        opened.callback(os.close, parent)
        for part in path.parts[1:-1]:
            parent = os.open(part, directories, dir_fd=parent)
            opened.callback(os.close, parent)
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(path.name, flags, dir_fd=parent), "rb") as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size <= POLICY_LIMIT)
            data = stream.read(POLICY_LIMIT + 1)
            after = os.fstat(stream.fileno())
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(len(data) == before.st_size and fingerprint(before) == fingerprint(after) == fingerprint(current))
    return parse_json(data, POLICY_LIMIT)


def identifier(value):
    return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None


def tool_name(value):
    require(identifier(value))
    names = value.casefold().split("__")
    require(names[0] != "mcp" or len(names) >= 3 and all(names))
    require(names[-1] not in RAW_TOOLS)
    return value


def upload_field(value):
    require(identifier(value))
    words = re.split(r"[_-]+|(?<=[a-z0-9])(?=[A-Z])", value)
    require(INDIRECT_UPLOAD_FIELDS.isdisjoint(word.casefold() for word in words))


def target_ref(value):
    require(isinstance(value, str) and value.startswith("refs/heads/") and ".." not in value)
    require(all(REF_PART.fullmatch(part) and not part.endswith((".", ".lock"))
                for part in value[len("refs/heads/"):].split("/")))
    return value


def remote_name(value):
    require(isinstance(value, str) and REF_PART.fullmatch(value) and ".." not in value)
    return value


def object_id(value):
    return isinstance(value, str) and OID.fullmatch(value) is not None and any(char != "0" for char in value)


def read_rules(rules):
    require(isinstance(rules, list))
    result = {}
    for rule in rules:
        exact_object(rule, {"name", "path_arg", "root"})
        name = tool_name(rule["name"])
        arg = rule["path_arg"]
        root = rule["root"]
        require(name not in result)
        if arg is None:
            require(root is None)
        else:
            require(identifier(arg))
            root = local_path(root)
            require(root.is_dir())
        result[name] = (arg, root)
    return result


def git_rules(policy):
    declaration, repo, grants = (policy[key] for key in ("git_tool", "repository", "protected_grants"))
    require(isinstance(grants, list))
    if declaration is None:
        require(repo is None and not grants)
        return None, None, set()
    require("protected_branch" in policy["guards"])
    exact_object(declaration, {"name"})
    name = tool_name(declaration["name"])
    repo = local_path(repo)
    require(repo.is_dir())
    marker = (repo / ".git").lstat()
    require(stat.S_ISDIR(marker.st_mode) or stat.S_ISREG(marker.st_mode) and marker.st_nlink == 1)
    allowed = set()
    for grant in grants:
        exact_object(grant, {"operation", "repository", "target_ref", "remote"})
        operation, remote = grant["operation"], grant["remote"]
        require(grant["repository"] == str(repo) and operation in ("commit", "push"))
        if operation == "commit":
            require(remote is None)
        else:
            remote_name(remote)
        rule = (operation, str(repo), target_ref(grant["target_ref"]), remote)
        require(rule not in allowed)
        allowed.add(rule)
    return name, str(repo), allowed


def upload_rules(rules):
    require(isinstance(rules, list))
    result = {}
    for rule in rules:
        exact_object(rule, {"name", "text_arg", "fixed_args"})
        name = tool_name(rule["name"])
        text_arg, fixed = rule["text_arg"], rule["fixed_args"]
        upload_field(text_arg)
        require(name not in result and isinstance(fixed, dict) and fixed and text_arg not in fixed)
        for key, value in fixed.items():
            upload_field(key)
            require(type(value) in (str, int, bool, type(None)))
        result[name] = (text_arg, fixed)
    return result


def pattern_list(entries):
    require(isinstance(entries, list) and len(entries) <= PATTERN_COUNT)
    require(all(isinstance(item, str) and 0 < len(item.encode("utf-8")) <= PATTERN_LIMIT for item in entries))
    require(len(set(entries)) == len(entries))
    return entries


def validate_policy(policy):
    require(isinstance(policy, dict))
    version = policy.get("version")
    require(type(version) is int and version in (1, 2))
    exact_object(policy, POLICY_KEYS if version == 1 else POLICY_KEYS | {"max_reviewers_per_turn"})
    require(isinstance(policy["mode"], str) and policy["mode"] in MODES)
    guards = policy["guards"]
    allowed = GUARDS if version == 1 else GUARDS | {"reviewer_loop"}
    require(isinstance(guards, list) and guards and all(isinstance(rule, str) and rule in allowed for rule in guards))
    reviewers = policy.get("max_reviewers_per_turn")
    require((type(reviewers) is int and 1 <= reviewers <= 20) if "reviewer_loop" in guards else reviewers is None)
    require(len(guards) == len(set(guards)))
    reads = read_rules(policy["read_tools"])
    git, repo, grants = git_rules(policy)
    uploads = upload_rules(policy["upload_tools"])
    literals = pattern_list(policy["deny_literals"])
    regex = pattern_list(policy["deny_regex"])
    require("upload_privacy" in guards or not (uploads or literals or regex))
    require(reads.keys().isdisjoint(uploads) and git not in reads and git not in uploads)
    return reads, (git, repo, grants), uploads, literals, [re.compile(pattern) for pattern in regex]


def validate_event(event):
    require(isinstance(event, dict) and EVENT_KEYS <= event.keys() <= EVENT_KEYS | EVENT_METADATA)
    require(event["hook_event_name"] == "PreToolUse")
    for key in ("session_id", "turn_id", "tool_use_id"):
        require(isinstance(event[key], str) and event[key])
    for key in EVENT_METADATA & event.keys():
        value = event[key]
        require(isinstance(value, str) or key in {"transcript_path", "agent_id", "agent_type"} and value is None)
    require(identifier(event["tool_name"]) and isinstance(event["tool_input"], dict))
    cwd = path_syntax(event["cwd"])
    require(cwd.is_absolute())
    return cwd


def read_allowed(rule, args, cwd):
    arg, root = rule
    if arg is None:
        return not args
    if args.keys() != {arg}:
        return False
    try:
        path = local_path(args[arg], base=cwd)
        if not path.is_relative_to(root):
            return False
        info = path.lstat()
        return stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except (OSError, ValueError, RuntimeError):
        return False


def git_allowed(args, repo, grants):
    operation = args.get("operation")
    expected = GIT_ARGS | {"remote", "source_oid"} if operation == "push" else GIT_ARGS
    if args.keys() != expected or args["repo_path"] != repo or not object_id(args["expected_head"]):
        return False
    try:
        ref = target_ref(args["target_ref"])
        remote = None
        if operation == "push":
            remote = remote_name(args["remote"])
            if not object_id(args["source_oid"]) or len(args["source_oid"]) != len(args["expected_head"]):
                return False
        return isinstance(operation, str) and (operation, repo, ref, remote) in grants
    except ValueError:
        return False


def timed_out(*_):
    raise RegexTimeout


def upload_denial(rule, args, literals, regex):
    arg, fixed = rule
    if args.keys() != fixed.keys() | {arg} or any(type(args[k]) is not type(v) or args[k] != v for k, v in fixed.items()):
        return "upload.arguments"
    text = args[arg]
    if not isinstance(text, str) or len(text.encode("utf-8")) > TEXT_LIMIT:
        return "upload.text"
    forms = (text, unicodedata.normalize("NFC", text))
    if len(forms[1].encode("utf-8")) > TEXT_LIMIT:
        return "upload.text"
    normalized = [unicodedata.normalize("NFC", literal) for literal in literals]
    if any(literal in form for literal in (*literals, *normalized) for form in forms):
        return "upload.literal"
    if regex:
        signal.signal(signal.SIGALRM, timed_out)
        signal.setitimer(signal.ITIMER_REAL, REGEX_SECONDS)
        try:
            if any(pattern.search(form) for pattern in regex for form in forms):
                return "upload.regex"
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    return None


def reviewer_message(message):
    return REVIEWER_ROLE.match(message.split("\n", 1)[0].split("\r", 1)[0]) is not None


class OversizedRecord:
    """Keep JSON structure, keys and short classifiers, dropping only long value strings."""

    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.stack = []
        self.last_token = ""
        self.string = None
        self.key = False
        self.tail = ""
        self.parts = []
        self.size = 0

    def append(self, text):
        self.size += len(text)
        require(self.size < LINE_LIMIT)
        self.parts.append(text)

    def feed(self, data, *, final=False):
        text = self.tail + self.decoder.decode(data, final=final)
        self.tail = ""
        pos = 0
        while pos < len(text):
            if self.string is not None:
                end = JSON_STRING_RUN.match(text, pos).end()
                if len(self.string) <= 16384:
                    self.string += text[pos:min(end, pos + 16385 - len(self.string))]
                if end == len(text):
                    break
                if text[end] == "\\" and not final and len(text) - end < 12:
                    self.tail = text[end:]
                    break
                require(text[end] == '"')
                require(not self.key or len(self.string) <= 16384)
                self.append('"' + (self.string if len(self.string) <= 16384 else "") + '"')
                self.string = None
                self.last_token = '"'
                pos = end + 1
                continue
            match = JSON_TOKEN.search(text, pos)
            if match is None:
                self.append(text[pos:])
                break
            token = match[0]
            self.append(text[pos:match.start()])
            pos = match.end()
            if token == '"':
                self.string = ""
                self.key = self.stack and self.stack[-1] == "}" and self.last_token in ("{", ",")
                continue
            self.append(token)
            if token in ("{", "["):
                require(len(self.stack) < 128)
                self.stack.append("}" if token == "{" else "]")
            elif token in ("}", "]"):
                require(self.stack and self.stack.pop() == token)
            self.last_token = token

    def finish(self):
        self.feed(b"", final=True)
        require(self.string is None and not self.stack and not self.tail)
        return parse_json("".join(self.parts).encode("utf-8"), LINE_LIMIT)


def transcript_records(fd, size, deadline):
    partial = bytearray()
    large = None
    count = 0
    malformed_large = False
    for offset in range(0, size, CHUNK_SIZE):
        require(time.monotonic() < deadline)
        length = min(CHUNK_SIZE, size - offset)
        block = os.pread(fd, length, offset)
        require(len(block) == length)
        start = 0
        while start < len(block):
            newline = block.find(b"\n", start)
            end = len(block) if newline < 0 else newline + 1
            piece = block[start:end]
            start = end
            if large is None and len(partial) + len(piece) <= LINE_LIMIT:
                partial.extend(piece)
            else:
                if large is None:
                    large = OversizedRecord()
                    try:
                        large.feed(bytes(partial))
                    except (ValueError, RecursionError):
                        malformed_large = True
                    partial.clear()
                if not malformed_large:
                    try:
                        large.feed(piece)
                    except (ValueError, RecursionError):
                        malformed_large = True
            if newline >= 0:
                count += 1
                require(count <= RECORD_LIMIT and time.monotonic() < deadline)
                if large is None:
                    yield parse_json(partial, LINE_LIMIT), False
                    partial.clear()
                else:
                    require(not malformed_large)
                    yield large.finish(), True
                    large = None


def transcript_identity(path, before):
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and 0 < before.st_size <= TRANSCRIPT_LIMIT)
    require(path.suffix == ".jsonl")
    try:
        path.with_suffix(".jsonl.zst").lstat()
    except FileNotFoundError:
        return
    raise ValueError("Ambiguous transcript history")


def lifecycle_id(payload, session):
    # Recognize the recorded explicit identities, and reject conflicting projections.
    attribution = payload.get("turn_attribution")
    require(attribution is None or isinstance(attribution, dict))
    claims = [part[key] for part in (payload, attribution or {}) for key in ("turn_id", "turnId")
              if key in part and part[key] is not None]
    require(claims and isinstance(claims[0], str) and claims[0] and all(claim == claims[0] for claim in claims))
    require(all(payload[key] == session for key in ("thread_id", "threadId", "session_id") if key in payload))
    return claims[0]


def call_route(payload):
    namespace, name = payload.get("namespace"), payload.get("name")
    require(identifier(name))
    if name == "spawn_agent":
        require(isinstance(namespace, str) and namespace in REVIEWER_ROUTES.values())
        return namespace
    require(name != "collaborationspawn_agent")
    return None


def verified_reviewer_ordinal(fd, size, deadline, event, message):
    target, current, session = (event[key] for key in ("turn_id", "tool_use_id", "session_id"))
    active = None
    seen_turns = set()
    seen_calls = set()
    attempts = 0
    ordinal = None
    for index, (item, oversized) in enumerate(transcript_records(fd, size, deadline)):
        require(isinstance(item, dict) and isinstance(item.get("type"), str) and isinstance(item.get("payload"), dict))
        kind, payload = item["type"], item["payload"]
        event_type = payload.get("type")
        if index == 0:
            require(not oversized and kind == "session_meta" and payload.get("id") == session
                    and payload.get("history_base") is None and payload.get("history_mode") in (None, "legacy", "paginated"))
            continue
        require(kind not in ("session_meta", "compacted"))
        if kind == "event_msg":
            require(not oversized or event_type in ("agent_message", "agent_reasoning", "user_message"))
            if event_type in ("task_started", "turn_started"):
                require(active is None)
                active = lifecycle_id(payload, session)
                require(active not in seen_turns)
                seen_turns.add(active)
            elif event_type in TERMINALS:
                require(active == lifecycle_id(payload, session) and active != target)
                active = None
        elif kind == "response_item":
            if oversized:
                require(event_type in ("function_call", "function_call_output", "custom_tool_call_output", "message"))
            if event_type not in ("function_call", "custom_tool_call"):
                continue
            call = payload.get("call_id")
            require(isinstance(call, str) and 0 < len(call) <= 256 and call.isprintable() and call not in seen_calls)
            seen_calls.add(call)
            route = call_route(payload)
            if call == current:
                require(active == target and route == REVIEWER_ROUTES[event["tool_name"]])
            if route is None:
                continue
            require(not oversized and event_type == "function_call" and active is not None)
            if active != target:
                continue
            arguments = payload.get("arguments")
            require(isinstance(arguments, str))
            args = parse_json(arguments.encode("utf-8"), LINE_LIMIT)
            require(isinstance(args, dict) and isinstance(args.get("message"), str))
            if call == current:
                require(args["message"] == message)
                ordinal = attempts + 1
            if ordinal is None and reviewer_message(args["message"]):
                attempts += 1
        else:
            require(not oversized and kind in TRANSCRIPT_METADATA)
            if kind == "world_state":
                require(type(payload.get("full")) is bool and isinstance(payload.get("state"), dict))
            elif kind == "token_usage_record":
                require(active == lifecycle_id(payload, session))
            elif kind == "inter_agent_communication_metadata":
                require(type(payload.get("trigger_turn")) is bool)
    require(ordinal is not None and active == target)
    return ordinal


def reviewer_denial(event, limit):
    name, args = event["tool_name"], event["tool_input"]
    if name not in REVIEWER_ROUTES:
        return None
    message = args.get("message")
    if not isinstance(message, str):
        return LOOP_UNVERIFIED
    if not reviewer_message(message):
        return None
    signal.signal(signal.SIGALRM, timed_out)
    try:
        signal.setitimer(signal.ITIMER_REAL, REVIEWER_SECONDS)
        deadline = time.monotonic() + REVIEWER_SECONDS
        path = path_syntax(event.get("transcript_path"))
        home = local_path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
        require(path.is_absolute() and home / "sessions" in path.parents)
        directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as opened:
            parent = os.open(path.anchor, directories)
            opened.callback(os.close, parent)
            for part in path.parts[1:-1]:
                parent = os.open(part, directories, dir_fd=parent)
                opened.callback(os.close, parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
            opened.callback(os.close, fd)
            before = os.fstat(fd)
            transcript_identity(path, before)
            size = before.st_size
            span = min(size, 4096)
            head = os.pread(fd, span, 0)
            anchor = os.pread(fd, span, size - span)
            require(len(head) == len(anchor) == span)
            ordinal = verified_reviewer_ordinal(fd, size, deadline, event, message)
            current = path.lstat()
            after = os.fstat(fd)
            require(stat.S_ISREG(current.st_mode) and current.st_nlink == after.st_nlink == 1
                    and fingerprint(current)[:4] == fingerprint(before)[:4] == fingerprint(after)[:4]
                    and current.st_size >= after.st_size >= size
                    and (after.st_size > size or fingerprint(before) == fingerprint(after))
                    and os.pread(fd, span, 0) == head and os.pread(fd, span, size - span) == anchor)
            # A second path lookup after the anchors rules out a replaced leaf or ancestor.
            require(path.resolve(strict=True) == path and fingerprint(path.lstat())[:4] == fingerprint(before)[:4])
            transcript_identity(path, before)
            require(time.monotonic() < deadline)
            return LOOP_LIMIT if ordinal > limit else None
    except (OSError, ValueError, TypeError, RecursionError, RegexTimeout):
        return LOOP_UNVERIFIED
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def access_denial(policy, name, args, cwd, reads, git_ruleset, uploads, literals, regex):
    git, repo, grants = git_ruleset
    guards = policy["guards"]
    if "read_only" in guards and policy["mode"] in {"design", "review"}:
        return None if name in reads and read_allowed(reads[name], args, cwd) else "read_only.tool"

    protected = "protected_branch" in guards
    private = "upload_privacy" in guards
    if not (protected or private):
        return None
    if name in reads:
        return None if read_allowed(reads[name], args, cwd) else "read_tool.arguments"
    if name == git:
        if private and args.get("operation") == "push":
            return "upload.git_push"
        return None if git_allowed(args, repo, grants) else "protected_branch.git"
    if name in uploads:
        return upload_denial(uploads[name], args, literals, regex)
    return "protected_branch.tool" if protected else "upload.tool"


def evaluate(policy, event):
    declarations = validate_policy(policy)
    cwd = validate_event(event)
    denied = access_denial(policy, event["tool_name"], event["tool_input"], cwd, *declarations)
    if denied is not None or "reviewer_loop" not in policy["guards"]:
        return denied
    return reviewer_denial(event, policy["max_reviewers_per_turn"])


def main():
    try:
        require(len(sys.argv) == 3 and sys.argv[1] == "--policy")
        policy = read_policy(sys.argv[2])
        event = parse_json(sys.stdin.buffer.read(INPUT_LIMIT + 1), INPUT_LIMIT)
        reason = evaluate(policy, event)
    except RegexTimeout:
        print("guard.regex_timeout", file=sys.stderr)
        return 1
    except Exception:
        # Never let a parser, regex, or OS exception print its untrusted input.
        print("guard.invalid_or_unavailable", file=sys.stderr)
        return 1
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Opt-in local Codex PreToolUse command. Run with Python 3.10+ in isolated mode."""

from contextlib import ExitStack, suppress
import fcntl
import hashlib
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
NULLABLE_EVENT_STRINGS = {"transcript_path", "agent_id", "agent_type", "parent_tool_use_id", "workspace_cwd"}
REQUIRED_TYPE_EVENT_STRINGS = {"model", "permission_mode"}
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


REVIEWER_ROLE = re.compile(r"^\s*\[ROLE:\s*REVIEWER\]", re.ASCII | re.IGNORECASE)
REVIEWER_TASK = re.compile(r"(?:^|[^A-Za-z0-9])reviewer(?:[0-9]+)?(?:$|[^A-Za-z0-9])",
                           re.ASCII | re.IGNORECASE)
OPAQUE_ENCRYPTED_MESSAGE = re.compile(r"^gAAAAA[A-Za-z0-9_-]{90,}={0,2}$", re.ASCII)
LOOP_LIMIT = ("BRIDGE_LOOP_LIMIT: Reviewer limit reached for this turn. Do not spawn another Reviewer. "
              "Stop the review loop, report STATUS: BLOCKED, and return control to the operator.")
LOOP_UNVERIFIED = ("BRIDGE_LOOP_UNVERIFIED: Reviewer history could not be verified. "
                   "Stop spawning Reviewers and return control to the operator.")
REVIEWER_STATE_LIMIT = 16 * 1024
REVIEWER_TURN_LIMIT = 16
REVIEWER_LOCK_SECONDS = 1.5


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
    require(isinstance(event, dict) and EVENT_KEYS <= event.keys())
    require(event["hook_event_name"] == "PreToolUse")
    for key in ("session_id", "turn_id", "tool_use_id"):
        require(isinstance(event[key], str) and event[key])
    for key in NULLABLE_EVENT_STRINGS:
        require(event.get(key) is None or isinstance(event[key], str))
    for key in REQUIRED_TYPE_EVENT_STRINGS & event.keys():
        require(isinstance(event[key], str))
    remote = event.get("tool_target_is_remote")
    require(remote is None or type(remote) is bool)
    require(type(event.get("review_only", False)) is bool)
    roots = event.get("workspace_roots")
    require(roots is None or isinstance(roots, list) and all(isinstance(item, str) for item in roots))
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


def reviewer_id(value):
    return isinstance(value, str) and 0 < len(value) <= 256


def reviewer_file(fd):
    info = os.fstat(fd)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600)
    return info


def open_reviewer_lock(dir_fd, name, deadline):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    while time.monotonic() < deadline:
        try:
            return os.open(name, flags, dir_fd=dir_fd)
        except FileNotFoundError:
            try:
                return os.open(name, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
            except (FileExistsError, FileNotFoundError):
                # Concurrent creation can transiently return ENOENT on macOS.
                time.sleep(max(0, min(0.01, deadline - time.monotonic())))
    raise TimeoutError


def read_reviewer_turns(dir_fd, name, session_id):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as stream:
        require(reviewer_file(stream.fileno()).st_size <= REVIEWER_STATE_LIMIT)
        state = parse_json(stream.read(REVIEWER_STATE_LIMIT + 1), REVIEWER_STATE_LIMIT)
    exact_object(state, {"schema_version", "session_id", "turns"})
    require(type(state["schema_version"]) is int and state["schema_version"] == 1
            and state["session_id"] == session_id)
    turns = state["turns"]
    require(isinstance(turns, dict) and len(turns) <= REVIEWER_TURN_LIMIT)
    for turn_id, ids in turns.items():
        require(reviewer_id(turn_id) and isinstance(ids, list) and len(ids) <= 20
                and all(reviewer_id(tool_id) for tool_id in ids) and len(set(ids)) == len(ids))
    return turns


def write_reviewer_turns(dir_fd, key, name, session_id, turns):
    data = json.dumps({"schema_version": 1, "session_id": session_id, "turns": turns},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    require(len(data) <= REVIEWER_STATE_LIMIT)
    tmp = f"{key}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        os.fsync(dir_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=dir_fd)


def reviewer_denial(event, limit, state_dir):
    if event["tool_name"] not in {"spawn_agent", "collaborationspawn_agent"}:
        return None
    args = event["tool_input"]
    message, task_name = args.get("message"), args.get("task_name")
    if any(value is not None and not isinstance(value, str) for value in (message, task_name)):
        return LOOP_UNVERIFIED
    reviewer = ((message and REVIEWER_ROLE.match(message.splitlines()[0]))
                or (task_name and REVIEWER_TASK.search(task_name)))
    if not reviewer:
        if isinstance(message, str) and not OPAQUE_ENCRYPTED_MESSAGE.match(message):
            return None
        if task_name and task_name.strip() and not OPAQUE_ENCRYPTED_MESSAGE.match(task_name.strip()):
            return None
        return LOOP_UNVERIFIED

    review_only = event.get("review_only") is True
    session_id, turn_id, tool_id = event["session_id"], event["turn_id"], event["tool_use_id"]
    try:
        require(state_dir is not None and reviewer_id(turn_id) and reviewer_id(tool_id))
        key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
        if not review_only:
            with suppress(FileExistsError):
                os.mkdir(state_dir, 0o700)
        with ExitStack() as opened:
            try:
                dir_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                if review_only:
                    return None
                raise
            opened.callback(os.close, dir_fd)
            info = os.fstat(dir_fd)
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                    and stat.S_IMODE(info.st_mode) == 0o700)
            deadline = time.monotonic() + REVIEWER_LOCK_SECONDS
            name = f"{key}.json"
            lock_name = f"{key}.lock"
            if review_only:
                try:
                    os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return None
                lock_fd = os.open(lock_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            else:
                lock_fd = open_reviewer_lock(dir_fd, lock_name, deadline)
            opened.callback(os.close, lock_fd)
            reviewer_file(lock_fd)
            lock_mode = fcntl.LOCK_SH if review_only else fcntl.LOCK_EX
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(lock_fd, lock_mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(max(0, min(0.01, deadline - time.monotonic())))
            else:
                return LOOP_UNVERIFIED

            turns = read_reviewer_turns(dir_fd, name, session_id)
            ids = list(turns.get(turn_id, ()))
            if tool_id in ids:
                return None
            if len(ids) >= limit:
                return LOOP_LIMIT
            if review_only:
                return None
            ids.append(tool_id)
            turns.pop(turn_id, None)
            turns[turn_id] = ids
            if len(turns) > REVIEWER_TURN_LIMIT:
                del turns[next(iter(turns))]
            write_reviewer_turns(dir_fd, key, name, session_id, turns)
    except (OSError, ValueError, RecursionError):
        return LOOP_UNVERIFIED
    return None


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


def evaluate(policy, event, state_dir=None):
    declarations = validate_policy(policy)
    cwd = validate_event(event)
    denied = access_denial(policy, event["tool_name"], event["tool_input"], cwd, *declarations)
    if denied is not None or "reviewer_loop" not in policy["guards"]:
        return denied
    return reviewer_denial(event, policy["max_reviewers_per_turn"], state_dir)


def main():
    try:
        require(len(sys.argv) == 3 and sys.argv[1] == "--policy")
        policy = read_policy(sys.argv[2])
        policy_path = Path(sys.argv[2])
        event = parse_json(sys.stdin.buffer.read(INPUT_LIMIT + 1), INPUT_LIMIT)
        reason = evaluate(policy, event, policy_path.parent / ".reviewer_loop_state")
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

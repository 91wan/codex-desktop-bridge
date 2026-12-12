#!/usr/bin/env bash
set -eu

exec python3 -B - "${BASH_SOURCE[0]}" "$@" <<'PY'
import argparse
from contextlib import contextmanager
import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import time


NAME = "codex-desktop-bridge"
MCP_SERVER_NAME = f"{NAME}_defaults"
REPOSITORY = "https://github.com/91wan/codex-desktop-bridge"
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
SKILL_PATH = Path("skills") / NAME
TEMPLATE_PATH = SKILL_PATH / "templates"
REFERENCES_PATH = SKILL_PATH / "references"
PROFILES_REF = REFERENCES_PATH / "profiles.md"
HOOK_PATH = TEMPLATE_PATH / "hooks"
MANIFEST_PATH = Path("plugin.json")
FIRST_HOOK_VERSION = (2, 3, 0)
FIRST_PROFILES_REF_VERSION = (2, 3, 2)
FIRST_MCP_APP_VERSION = (2, 4, 0)
# Question hook files first shipped in v2.5.0. Keep this layout threshold across upgrades.
FIRST_QUESTION_HOOK_VERSION = (2, 5, 0)
MCP_DIR = Path("mcp")
MCP_CONFIG = Path("mcp_config.json")
HISTORICAL_VERSIONS = {(2, 0, 0), (2, 0, 1), (2, 1, 0), *((2, 2, patch) for patch in range(7))}
MANIFEST_KEYS = {
    "name", "displayName", "description", "version", "author", "homepage",
    "repository", "logo", "suggestedPrompts", "disabled",
}
# Leaves are files. A staged copy includes only these named paths.
PAYLOAD = {
    "plugin.json": None,
    "LICENSE": None,
    "README.md": None,
    "README.zh-CN.md": None,
    "assets": {"logo.svg": None},
    "mcp_config.json": None,
    "mcp": {"server.py": None, "app.html": None},
    "skills": {
        NAME: {
            "SKILL.md": None,
            "__init__.py": None,
            "bridge.py": None,
            "references": {"protocol.md": None, "recovery.md": None, "profiles.md": None},
            "templates": {
                "design_task.md": None,
                "impl_task.md": None,
                "review_task.md": None,
                "report_template.md": None,
                "profiles": {"pr-review-loop.md": None},
                "hooks": {
                    "README.md": None,
                    "hooks.example.json": None,
                    "guard.py": None,
                    "guard-policy.example.json": None,
                    "question_reply.py": None,
                    "question-hooks.example.json": None,
                },
            },
        },
    },
}


@contextmanager
def open_directory(path, parent_fd=None):
    fd = os.open(path, DIRECTORY_FLAGS, dir_fd=parent_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def file_snapshot(fd, name):
    original = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(original.st_mode) or original.st_nlink != 1:
        raise ValueError(f"Expected a regular, single-link payload file at {name}")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd), "rb") as stream:
        identity = fingerprint(original)
        if fingerprint(os.fstat(stream.fileno())) != identity:
            raise ValueError(f"Payload file changed while opening {name}")
        data = stream.read()
        if (fingerprint(os.fstat(stream.fileno())) != identity
                or fingerprint(os.stat(name, dir_fd=fd, follow_symlinks=False)) != identity):
            raise ValueError(f"Payload file changed while reading {name}")
        return data, identity


def read_tree(fd, allowed, path, *, exact, version):
    if path == Path():
        mcp_names = {MCP_CONFIG.name, MCP_DIR.name}
        present = {name for name in os.listdir(fd) if name.casefold() in mcp_names}
        if version < FIRST_MCP_APP_VERSION:
            if present:
                raise ValueError("Earlier package contains an unexpected MCP App layout")
            allowed = {name: subtree for name, subtree in allowed.items() if name not in mcp_names}
        elif present != mcp_names:
            raise ValueError("Expected the MCP App at its exact payload paths")
    if path == MCP_DIR:
        # Development sources can include UI build inputs. Copies contain only the payload.
        entries = set(os.listdir(fd))
        if not exact:
            entries.discard("ui")
        if entries != set(allowed):
            raise ValueError(f"Unexpected or missing MCP App files at {path}")
    if path == TEMPLATE_PATH and version < FIRST_HOOK_VERSION:
        entries = set(os.listdir(fd))
        if "hooks" in entries:
            raise ValueError("Historical package contains a newer hooks layout")
        omitted = {"hooks"}
        if version == (2, 0, 0) and "profiles" not in entries:
            omitted.add("profiles")
        allowed = {name: subtree for name, subtree in allowed.items() if name not in omitted}
    if path == REFERENCES_PATH:
        guides = {name for name in os.listdir(fd) if name.casefold() == PROFILES_REF.name}
        if version < FIRST_PROFILES_REF_VERSION:
            if guides:
                raise ValueError("Earlier package contains an unexpected workflow profiles guide")
            allowed = {name: subtree for name, subtree in allowed.items() if name != PROFILES_REF.name}
        elif guides != {PROFILES_REF.name}:
            raise ValueError("Expected the workflow profiles guide at its exact payload path")
    if path == HOOK_PATH and version < FIRST_QUESTION_HOOK_VERSION:
        question_files = {"question_reply.py", "question-hooks.example.json"}
        allowed = {name: subtree for name, subtree in allowed.items() if name not in question_files}
    if (exact or path == HOOK_PATH) and set(os.listdir(fd)) != set(allowed):
        raise ValueError(f"Unexpected or missing files at {path}")
    for name, subtree in allowed.items():
        child = path / name
        if child == MANIFEST_PATH:
            continue
        if subtree is None:
            data, _ = file_snapshot(fd, name)
            if child == PROFILES_REF and not data.decode("utf-8").strip():
                raise ValueError("The workflow profiles guide is empty")
            if child == MCP_CONFIG:
                config = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object,
                                    parse_constant=reject_json_constant)
                if not isinstance(config, dict) or not isinstance(config.get("mcpServers"), dict) or not config["mcpServers"]:
                    raise ValueError("The MCP server configuration requires a nonempty mcpServers object")
            if child.parent == MCP_DIR and not data.decode("utf-8").strip():
                raise ValueError(f"The MCP App file at {child} is empty")
            if child.parent == HOOK_PATH and version >= FIRST_QUESTION_HOOK_VERSION:
                if not data.decode("utf-8").strip():
                    raise ValueError(f"The hook template at {child} is empty")
                if name == "question-hooks.example.json":
                    config = json.loads(data, object_pairs_hook=unique_object, parse_constant=reject_json_constant)
                    if not isinstance(config, dict) or not isinstance(config.get("hooks"), dict):
                        raise ValueError("The question hook template requires a hooks object")
            yield child, data
        else:
            with open_directory(name, fd) as child_fd:
                yield from read_tree(child_fd, subtree, child, exact=exact, version=version)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Package manifest contains a duplicate field")
    return result


def reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def parse_manifest(data, *, allow_previous):
    manifest = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
    if (
        not isinstance(manifest, dict)
        or set(manifest) != MANIFEST_KEYS
        or manifest["name"] != NAME
        or manifest["displayName"] != "Codex Desktop Bridge"
        or manifest["author"] != {"name": "91wan", "url": "https://github.com/91wan"}
        or manifest["homepage"] != REPOSITORY
        or manifest["repository"] != REPOSITORY
        or manifest["logo"] != "assets/logo.svg"
    ):
        raise ValueError("Package manifest does not identify Codex Desktop Bridge")
    if not isinstance(manifest["description"], str) or not manifest["description"].strip():
        raise ValueError("Package manifest requires a nonempty description")
    prompts = manifest["suggestedPrompts"]
    if (
        not isinstance(manifest["disabled"], bool)
        or not isinstance(prompts, list)
        or not 1 <= len(prompts) <= 3
        or any(not isinstance(prompt, str) or not prompt.strip() for prompt in prompts)
        or len(set(prompts)) != len(prompts)
    ):
        raise ValueError("Package manifest has invalid disabled or suggestedPrompts fields")
    raw_version = manifest["version"]
    if not isinstance(raw_version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", raw_version):
        raise ValueError("Package manifest requires a release version")
    version = tuple(map(int, raw_version.split(".")))
    if version < FIRST_HOOK_VERSION and not (allow_previous and version in HISTORICAL_VERSIONS):
        raise ValueError("Unsupported package layout version")
    return manifest, version


def read_package(path, parent_fd=None, *, exact=False, allow_previous=False):
    with open_directory(path, parent_fd) as fd:
        if exact and ".git" in os.listdir(fd):
            raise ValueError("Git checkout detected. Manage this checkout with Git or move it first.")
        snapshot = file_snapshot(fd, MANIFEST_PATH.name)
        manifest, version = parse_manifest(snapshot[0], allow_previous=allow_previous)
        payload = {MANIFEST_PATH: snapshot[0]}
        payload.update(read_tree(fd, PAYLOAD, Path(), exact=exact, version=version))
        if file_snapshot(fd, MANIFEST_PATH.name) != snapshot:
            raise ValueError("Package manifest changed during layout validation")
        return payload, manifest, snapshot


def fingerprint(info):
    if info is None:
        return None
    return info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def target_info(parent_fd):
    try:
        return os.stat(NAME, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def verify_target(plugins, parent_fd, original):
    if original is None:
        return
    try:
        if stat.S_ISLNK(original.st_mode):
            source = (plugins / os.readlink(NAME, dir_fd=parent_fd)).resolve(strict=True)
            _, manifest, snapshot = read_package(source, allow_previous=True)
        elif stat.S_ISDIR(original.st_mode):
            _, manifest, snapshot = read_package(NAME, parent_fd, exact=True, allow_previous=True)
        else:
            raise ValueError("Expected a packaged directory or a development link")
        return manifest["disabled"], snapshot
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(f"Refusing to modify unrecognized target {plugins / NAME}. {exc}") from exc


def check_target(plugins, parent_fd, original, installed):
    if installed is not None and installed != verify_target(plugins, parent_fd, original):
        raise ValueError("The installed manifest changed during installation. Retry after checking it.")
    current = target_info(parent_fd)
    if fingerprint(current) != fingerprint(original):
        raise ValueError("The plugin target changed during installation. Retry after checking it.")


def rename_entry(src_fd, src, dst_fd, dst, *, swap=False):
    # An exclusive rename protects occupied targets. An atomic swap keeps an
    # existing install visible until the complete replacement is ready.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = libc.renameatx_np
        flag = 0x00000002 if swap else 0x00000004  # RENAME_SWAP / RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        flag = 0x2 if swap else 0x1  # RENAME_EXCHANGE / RENAME_NOREPLACE
    else:
        raise ValueError("This system does not support the installer's atomic rename operations")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst), flag) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(dst))


def scopes_overlap(source, target):
    def directory_entry(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino

    source_entry = directory_entry(source)
    target_entry = directory_entry(target)
    return (
        source.is_relative_to(target)
        or target.is_relative_to(source)
        or source_entry is not None and any(source_entry == directory_entry(path) for path in target.parents)
        or target_entry is not None and any(target_entry == directory_entry(path) for path in (source, *source.parents))
    )


def refresh_mcp(host, port, token):
    import http.client

    hosts = ("127.0.0.1", "::1") if host.casefold() == "localhost" else (host.strip("[]"),)
    headers = {"Content-Type": "application/json", "x-codeium-csrf-token": token}
    body = json.dumps({"serverName": MCP_SERVER_NAME})

    def expire(signum, frame):
        raise TimeoutError

    # A socket timeout alone restarts with every read. Bound even a trickling
    # response across both addresses in this single-threaded installer.
    previous = signal.signal(signal.SIGALRM, expire)
    try:
        deadline = time.monotonic() + 2.0
        signal.setitimer(signal.ITIMER_REAL, 2.0)
        for address in hosts:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            connection = http.client.HTTPConnection(address, port, timeout=remaining)
            try:
                try:
                    connection.connect()
                except OSError:
                    if address != hosts[-1]:
                        continue
                    raise
                connection.request("POST", "/exa.language_server_pb.LanguageServerService/RefreshMcpServers",
                                   body=body, headers=headers)
                with connection.getresponse() as response:
                    response.read(4096)
                    return response.status
            finally:
                connection.close()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def maybe_refresh_mcp(args, manifest, default_plugins_target):
    if args.no_refresh_mcp or manifest["disabled"] is not False:
        return
    opted_out = os.environ.get("CODEX_BRIDGE_NO_REFRESH_MCP", "").strip().casefold() in {"1", "true", "yes", "on"}
    if not args.refresh_mcp and (not default_plugins_target or opted_out):
        return
    address = os.environ.get("ANTIGRAVITY_LS_ADDRESS")
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
    if not address or not token:
        return
    match = re.fullmatch(r"(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})", address, re.IGNORECASE | re.ASCII)
    if not match or not 1 <= int(match[2]) <= 65535:
        print("Warning: MCP refresh skipped (invalid loopback address).", file=sys.stderr)
        return
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        print("Warning: MCP refresh skipped (invalid CSRF token).", file=sys.stderr)
        return
    try:
        status = refresh_mcp(match[1], int(match[2]), token)
    except Exception:
        # Exception messages and response text may contain sensitive data.
        print("Warning: MCP refresh failed. Installation succeeded.", file=sys.stderr)
        return
    if 200 <= status < 300:
        print(f"Refreshed MCP server {MCP_SERVER_NAME}")
    else:
        print(f"Warning: MCP refresh failed (HTTP {status}).", file=sys.stderr)


def parse_args():
    parser = argparse.ArgumentParser(prog="install.sh", description="Install the native Antigravity plugin.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dev", action="store_true", help="Link to a development checkout")
    mode.add_argument("--uninstall", action="store_true", help="Remove a verified install")
    parser.add_argument("--source", type=Path, help="Source repository or extracted package directory")
    parser.add_argument("--plugins-dir", type=Path, help="Antigravity plugins directory")
    refresh = parser.add_mutually_exclusive_group()
    refresh.add_argument("--refresh-mcp", action="store_true", help="Request an MCP refresh even for a custom directory")
    refresh.add_argument("--no-refresh-mcp", action="store_true", help="Skip the MCP refresh")
    args = parser.parse_args(sys.argv[2:])
    if args.uninstall and args.refresh_mcp:
        parser.error("--refresh-mcp cannot be used with --uninstall")
    return args


def main():
    args = parse_args()
    home = Path.home()
    config = home / ".gemini" / "config"
    legacy = config / "skills" / "codex-bridge"
    if os.path.lexists(legacy):
        print(f"Legacy skill detected at {legacy}. Review and move it yourself to avoid a duplicate skill.", file=sys.stderr)

    default_plugins_target = args.plugins_dir is None and not os.environ.get("ANTIGRAVITY_PLUGINS_DIR")
    plugins = args.plugins_dir or Path(os.environ.get("ANTIGRAVITY_PLUGINS_DIR") or config / "plugins")
    plugins = plugins.expanduser().resolve()
    destination = plugins / NAME
    if args.uninstall:
        if not plugins.exists():
            print(f"No installation at {destination}")
            return
    else:
        given = (args.source or Path(sys.argv[1]).resolve().parent.parent).expanduser()
        given = Path(os.path.abspath(given))
        source = given.resolve(strict=True)
        if scopes_overlap(given, destination) or scopes_overlap(source, destination):
            raise ValueError("Source and plugin destination must be separate trees")
        payload, manifest, source_snapshot = read_package(source)
        plugins.mkdir(parents=True, exist_ok=True)

    with open_directory(plugins) as parent_fd:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        original = target_info(parent_fd)
        installed = verify_target(plugins, parent_fd, original)
        installed_disabled = installed[0] if installed is not None else None
        if args.uninstall and (original is None or stat.S_ISLNK(original.st_mode)):
            check_target(plugins, parent_fd, original, installed)
            if original is None:
                print(f"No installation at {destination}")
            else:
                os.unlink(NAME, dir_fd=parent_fd)
                print(f"Removed development link {destination}")
            return

        setting_notice = None
        if not args.uninstall and installed_disabled is not None and installed_disabled != manifest["disabled"]:
            previous = json.dumps(installed_disabled)
            if args.dev:
                linked = json.dumps(manifest["disabled"])
                setting_notice = f"The development link uses the checkout's disabled={linked} (previously disabled={previous})."
            else:
                manifest["disabled"] = installed_disabled
                payload[MANIFEST_PATH] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                setting_notice = f"Preserved the installed manifest's disabled={previous}."

        with tempfile.TemporaryDirectory(prefix=f".{NAME}-", dir=plugins) as temporary:
            stage = Path(temporary)
            with open_directory(stage) as stage_fd:
                if args.uninstall:
                    check_target(plugins, parent_fd, original, installed)
                    rename_entry(parent_fd, NAME, stage_fd, NAME)
                else:
                    replacement = stage / NAME
                    if args.dev:
                        if read_package(source)[2] != source_snapshot:
                            raise ValueError("The development source manifest changed during installation")
                        replacement.symlink_to(source, target_is_directory=True)
                    else:
                        for path, data in payload.items():
                            output = replacement / path
                            output.parent.mkdir(parents=True, exist_ok=True)
                            output.write_bytes(data)
                        read_package(NAME, stage_fd, exact=True)
                    check_target(plugins, parent_fd, original, installed)
                    rename_entry(stage_fd, NAME, parent_fd, NAME, swap=original is not None)
        if setting_notice is not None:
            print(setting_notice, file=sys.stderr)
        action = "Removed" if args.uninstall else "Linked" if args.dev else "Installed"
        print(f"{action} {destination}", flush=True)

    if not args.uninstall:
        maybe_refresh_mcp(args, manifest, default_plugins_target)


try:
    main()
except (OSError, ValueError, RuntimeError) as exc:
    sys.exit(f"install.sh: {exc}")
PY

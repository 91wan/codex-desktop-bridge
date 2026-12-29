"""Stdio MCP entrypoint for the locally installed Bridge defaults panel."""

import json
import math
import os
import re
import selectors
import shlex
from pathlib import Path
import stat
import subprocess
import sys
import time
import unicodedata


VERSION = "2.8.4"
SERVER_PY = Path(__file__).resolve()
APP_DIR = SERVER_PY.parent
PLUGIN_JSON = APP_DIR.parent / "plugin.json"
MANIFEST_LIMIT = 64 * 1024
BRIDGE_PY = APP_DIR.parent / "skills" / "codex-desktop-bridge" / "bridge.py"
LINE_LIMIT = 1024 * 1024
CLI_STDOUT_LIMIT = 512 * 1024
TOOL_RESULT_LIMIT = 1024 * 1024
RESOURCE_LIMIT = 10 * 1024 * 1024
CODEX_FIELDS = ("model", "thinking")
MONITOR_BOUNDS = {"watch_timeout_sec": (60, 86400), "notify_interval_sec": (60, 14400),
                  "max_reviewers_per_round": (1, 20)}
ROLES = ("planner", "coder", "reviewer")
EMPTY_ROLES = {role: dict.fromkeys(CODEX_FIELDS) for role in ROLES}
OVERRIDE_FIELDS = (*CODEX_FIELDS, "default_profile", *MONITOR_BOUNDS, "role_models")
ALL_FIELDS = (*OVERRIDE_FIELDS, "ui_locale")
BRIDGE_ONLY_DEFAULTS = {"role_models": EMPTY_ROLES, "default_profile": "default", "watch_timeout_sec": 14400,
                        "notify_interval_sec": None, "max_reviewers_per_round": None, "ui_locale": "auto"}
LOCALES = ("auto", "zh-CN", "en", None)
CONFIG_FLAGS = {"watch_timeout_sec": "--watch-timeout", "notify_interval_sec": "--notify-interval",
                "max_reviewers_per_round": "--max-reviewers"}
BUILTIN_PROFILES = ("default", "pr-review-loop")
LAUNCH_IDS = {"model": re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"),
              "thinking": re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")}
RESOURCE = {
    "uri": "ui://codex-desktop-bridge/defaults.html",
    "name": "Codex Bridge Defaults Panel",
    "description": "Interactive Antigravity MCP App for inspecting and updating Codex Desktop Bridge defaults.",
    "mimeType": "text/html;profile=mcp-app",
    "_meta": {"ui": {"prefersBorder": False}},
}
BOOL = {"type": "boolean"}
APP_ONLY = {"ui": {"visibility": ["app"]}}
UPDATE_OPTIONS = {key: {"type": "boolean", "default": False}
                  for key in ("sync_codex_config", "reset_all", "include_hidden")}


def tool(name, description, properties, meta, *, required=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "additionalProperties": False,
                        **({"required": list(required)} if required else {})},
        "annotations": {
            "readOnlyHint": name in ("open_codex_defaults", "app_get_defaults"),
            "destructiveHint": False, "idempotentHint": True, "openWorldHint": False,
        },
        "_meta": meta,
    }


TOOLS = [
    tool("open_codex_defaults", "Open the Codex Bridge defaults panel.", {
        "include_hidden": {"type": "boolean", "description": "Include hidden models from the Codex catalog."},
    }, {
        "ui": {"resourceUri": RESOURCE["uri"]},
        "com.google.antigravity/ui": {"entrypoints": [
            {"type": "aux_pane", "title": "Codex Defaults", "hideFloatingComposer": True},
            {"type": "global", "title": "Codex Bridge"},
        ]},
    }),
    tool("app_get_defaults", "Read the defaults, model catalog and workflow profiles for the panel.", {
        "include_hidden": BOOL,
        "timeout": {"type": "number", "minimum": 1, "maximum": 30},
    }, APP_ONLY),
    tool("app_update_defaults", "Save or reset Bridge defaults. Sync to Codex only when explicitly requested.", {
        **{key: {"type": ["string", "null"]} for key in (*CODEX_FIELDS, "default_profile")},
        **{key: {"type": ["integer", "null"], "minimum": bounds[0], "maximum": bounds[1]}
           for key, bounds in MONITOR_BOUNDS.items()},
        "role_models": {
            "type": ["object", "null"], "additionalProperties": False,
            "properties": {role: {
                "type": ["object", "null"], "additionalProperties": False,
                "properties": {key: {"type": ["string", "null"], "pattern": f"^(?:{pattern.pattern})?$"}
                               for key, pattern in LAUNCH_IDS.items()},
            } for role in ROLES},
        },
        **UPDATE_OPTIONS,
    }, APP_ONLY),
    tool("app_set_ui_locale", "Store the panel language preference.", {
        "ui_locale": {"type": ["string", "null"], "enum": list(LOCALES)},
    }, APP_ONLY, required=("ui_locale",)),
]
TOOL_SCHEMAS = {entry["name"]: entry["inputSchema"] for entry in TOOLS}


class InvalidParams(ValueError):
    pass


class BridgeCommandError(RuntimeError):
    pass


def disk_file(path, *, optional=False, read_manifest=False):
    try:
        before = path.lstat()
    except FileNotFoundError:
        if optional:
            return None, None
        raise
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise ValueError("Unsafe plugin file.")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not os.path.samestat(before, info) or info.st_nlink != 1:
            raise ValueError("Plugin file changed while opening.")
        data = None
        if read_manifest:
            if info.st_size > MANIFEST_LIMIT:
                raise ValueError("Plugin manifest too large.")
            data = stream.read(MANIFEST_LIMIT)
            if len(data) != info.st_size:
                raise ValueError("Incomplete plugin manifest.")
        after = path.lstat()
        if (not os.path.samestat(info, after) or after.st_nlink != 1
                or info.st_size != after.st_size or info.st_mtime_ns != after.st_mtime_ns):
            raise ValueError("Plugin file changed while checking.")
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size), data


def startup_fingerprints():
    return (disk_file(SERVER_PY)[0], disk_file(BRIDGE_PY)[0], disk_file(PLUGIN_JSON, optional=True)[0])


STARTUP = startup_fingerprints()


def detect_server_drift():
    disk_version = None
    try:
        manifest_id, raw = disk_file(PLUGIN_JSON, optional=True, read_manifest=True)
        if raw is not None:
            manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
            if isinstance(manifest, dict) and isinstance(manifest.get("version"), str):
                disk_version = manifest["version"]
        current = (disk_file(SERVER_PY)[0], disk_file(BRIDGE_PY)[0], manifest_id)
        if current == STARTUP and disk_version in (None, VERSION):
            return None
    except (OSError, ValueError, RecursionError):
        pass
    return {"running_version": VERSION, "disk_version": disk_version}


def read_resource():
    path = APP_DIR / "app.html"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not 0 < before.st_size < RESOURCE_LIMIT:
            raise ValueError("Unsafe MCP App resource.")
        data = stream.read(RESOURCE_LIMIT)
        after = os.fstat(fd)
        if (len(data) != before.st_size or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns or after.st_nlink != 1
                or not os.path.samestat(after, path.lstat())):
            raise ValueError("MCP App resource changed while reading it.")
    return data.decode("utf-8")


def bridge_json(*args, timeout=5):
    deadline = time.monotonic() + timeout

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise BridgeCommandError("The Bridge command timed out.")
        return seconds

    try:
        process = subprocess.Popen(
            [sys.executable, "-B", str(BRIDGE_PY), *args, "--json"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
    except OSError:
        raise BridgeCommandError("The Bridge command could not start.") from None

    output = bytearray()
    with process:
        try:
            with selectors.DefaultSelector() as selector:
                fd = process.stdout.fileno()
                selector.register(fd, selectors.EVENT_READ)
                while True:
                    if not selector.select(remaining()):
                        raise BridgeCommandError("The Bridge command timed out.")
                    available = CLI_STDOUT_LIMIT - len(output)
                    chunk = os.read(fd, min(64 * 1024, available + 1))
                    if not chunk:
                        break
                    if len(chunk) > available:
                        raise BridgeCommandError(f"The Bridge command exceeded {CLI_STDOUT_LIMIT // 1024} KiB of stdout.")
                    output.extend(chunk)
            code = process.wait(timeout=remaining())
        except subprocess.TimeoutExpired:
            raise BridgeCommandError("The Bridge command timed out.") from None
        except OSError:
            raise BridgeCommandError("The Bridge command output could not be read.") from None
        finally:
            if process.poll() is None:
                process.kill()
    try:
        receipt = json.loads(output, object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (ValueError, RecursionError):
        raise BridgeCommandError("The Bridge command returned no usable receipt.") from None
    if not isinstance(receipt, dict):
        raise BridgeCommandError("The Bridge command returned no usable receipt.")
    return receipt, code


def valid_role_patch(value):
    if value is None:
        return True
    if not isinstance(value, dict) or value.keys() - set(ROLES):
        return False
    return all(fields is None or (
        isinstance(fields, dict) and not fields.keys() - set(CODEX_FIELDS)
        and all(item == "" or valid_field(key, item, stored=True) for key, item in fields.items())
    ) for fields in value.values())


def role_changes(patch):
    """Expand group/role clears into explicit leaves for receipt comparison."""
    if patch is None:
        return EMPTY_ROLES
    return {role: dict.fromkeys(CODEX_FIELDS) if fields is None else {k: v or None for k, v in fields.items()}
            for role, fields in patch.items() if fields is None or fields}


def valid_field(key, value, *, stored=False):
    if key == "role_models":
        return (isinstance(value, dict) and value.keys() == set(ROLES)
                and all(has_defaults(fields, CODEX_FIELDS, stored=True) for fields in value.values()))
    if value is None:
        return True
    if key in MONITOR_BOUNDS:
        minimum, maximum = MONITOR_BOUNDS[key]
        return type(value) is int and minimum <= value <= maximum
    if key == "ui_locale":
        return value in LOCALES
    if not isinstance(value, str) or not value:
        return False
    if key == "default_profile":
        normalized = unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).casefold())
        return (value == value.strip() and not value.startswith(".") and not value.endswith(".")
                and "/" not in value and "\\" not in value
                and not any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in value)
                and (normalized not in BUILTIN_PROFILES or value in BUILTIN_PROFILES))
    return not stored or LAUNCH_IDS[key].fullmatch(value) is not None


def has_defaults(value, fields, *, stored=False):
    return (isinstance(value, dict) and value.keys() == set(fields)
            and all(valid_field(key, item, stored=stored) for key, item in value.items()))


def resolve_defaults(bridge, codex):
    effective = {key: bridge[key] if bridge[key] is not None else codex[key] for key in CODEX_FIELDS}
    sources = {
        key: "bridge_config" if bridge[key] is not None else "codex_config" if codex[key] is not None else "unset"
        for key in CODEX_FIELDS
    }
    for key, default in BRIDGE_ONLY_DEFAULTS.items():
        effective[key] = bridge[key] if bridge[key] is not None else default
        sources[key] = "bridge_config" if bridge[key] is not None else "default"
    if bridge["role_models"] == EMPTY_ROLES:
        sources["role_models"] = "default"
    return effective, sources


def defaults_snapshot(include_hidden=False, timeout=5):
    warnings = []
    effective = sources = None
    try:
        args = ["models", f"--timeout={timeout}"]
        if include_hidden:
            args.append("--include-hidden")
        # Leave time for Bridge startup and the catalog's bounded child cleanup.
        models, code = bridge_json(*args, timeout=timeout + 5)
        if (models.get("status"), code) not in (("ok", 0), ("unavailable", 1)):
            raise BridgeCommandError("The model catalog returned no usable receipt.")
        if models.get("reason") == "invalid_bridge_config":
            raise BridgeCommandError(models.get("detail") or "Bridge defaults could not be read.")
        if not (has_defaults(models.get("bridge_defaults"), ALL_FIELDS, stored=True)
                and has_defaults(models.get("codex_defaults"), CODEX_FIELDS)
                and isinstance(models.get("models"), list)
                and isinstance(models.get("warnings"), list)
                and all(isinstance(warning, str) for warning in models["warnings"])):
            raise BridgeCommandError("The model catalog returned no usable defaults receipt.")
        effective, sources = resolve_defaults(models["bridge_defaults"], models["codex_defaults"])
        native_sources = {key: "none" if source == "unset" else source for key, source in sources.items()}
        if not has_defaults(models.get("effective_defaults"), ALL_FIELDS) or models["effective_defaults"] != effective or (
            models.get("sources") not in (sources, native_sources)
        ):
            raise BridgeCommandError("The model catalog returned contradictory defaults.")
    except BridgeCommandError as exc:
        effective = sources = None
        models = {"status": "unavailable", "reason": "bridge_command_failed", "detail": str(exc)}
    try:
        profiles, code = bridge_json("profiles")
        if code != 0:
            raise BridgeCommandError("The profile list returned no usable receipt.")
    except BridgeCommandError as exc:
        profiles = {}
        warnings.append(str(exc))

    return {
        "server_version": VERSION,
        "defaults_status": "verified" if effective is not None else "unavailable",
        "bridge_defaults": models.get("bridge_defaults"),
        "codex_defaults": models.get("codex_defaults"),
        "effective_defaults": effective,
        "sources": sources,
        "catalog": {key: models.get(key) for key in ("status", "reason", "detail", "cli_source", "cli_version")},
        "models": models.get("models", []),
        "profiles": profiles.get("profiles", []),
        "profiles_dir": profiles.get("profiles_dir"),
        "config_path": profiles.get("config_path"),
        "config_exists": profiles.get("config_exists"),
        "include_hidden": include_hidden,
        "warnings": list(dict.fromkeys([*warnings, *models.get("warnings", []), *profiles.get("warnings", [])])),
    }


def result(message, data, *, error=False):
    response = {"content": [{"type": "text", "text": message}], "structuredContent": data, "isError": error}
    # Count the serialized tool result as the host receives it, including JSON escapes.
    if len(json.dumps(response, ensure_ascii=True)) >= TOOL_RESULT_LIMIT:
        return {"content": [{"type": "text", "text": (
            "The Bridge result exceeded 1 MiB. Refresh defaults before making another change."
        )}], "isError": True}
    return response


def validate_tool_args(name, args):
    schema = TOOL_SCHEMAS.get(name)
    if (schema is None or not isinstance(args, dict) or args.keys() - schema["properties"].keys()
            or set(schema.get("required", ())) - args.keys()):
        raise InvalidParams("Expected a known tool and its documented arguments.")
    for key, value in args.items():
        kind = schema["properties"][key]["type"]
        if key == "role_models":
            valid = valid_role_patch(value)
        elif kind == "boolean":
            valid = type(value) is bool
        elif kind == "number":
            valid = type(value) in (float, int) and 1 <= value <= 30
        elif kind == ["string", "null"] and key != "ui_locale" and value == "":
            valid = True  # Keep accepting the original clearing syntax for string overrides.
        else:
            valid = valid_field(key, value, stored=True)
        if not valid:
            raise InvalidParams(f"Invalid value for {key}.")


def config_path(value, filename):
    return (isinstance(value, str) and "\0" not in value
            and Path(value).is_absolute() and Path(value).name == filename)


def valid_update_receipt(receipt, code, expected, sync):
    status = receipt.get("status")
    exits = {"ok": (0,), "partial": (1, 130), "error": (1,)}
    if not isinstance(status, str) or code not in exits.get(status, ()):
        return False
    if any(type(receipt.get(key, False)) is not bool for key in (
        "bridge_config_published", "codex_config_published", "codex_config_synced",
    )):
        return False

    bridge = receipt.get("bridge_defaults")
    bridge_published = receipt.get("bridge_config_published", False)
    codex_published = receipt.get("codex_config_published", False)
    synced = receipt.get("codex_config_synced", False)
    codex_path = receipt.get("codex_config_path")
    if (receipt.get("bridge_config_observed") is not True
            or not has_defaults(bridge, ALL_FIELDS, stored=True) or type(receipt.get("exists")) is not bool
            or not config_path(receipt.get("config_path"), "config.json")
            or receipt["exists"] != any(v != (EMPTY_ROLES if k == "role_models" else None)
                                        for k, v in bridge.items())
            or bridge_published != (status == "partial")
            or bridge_published and not expected
            or synced != (sync and status == "ok")
            or codex_published and (not sync or status == "ok")
            or codex_path is not None and (not sync or not config_path(codex_path, "config.toml"))
            or (synced or codex_published or sync and bridge_published)
            and (codex_path is None or not any(bridge[key] for key in CODEX_FIELDS))
            or status != "ok" and not isinstance(receipt.get("detail"), str)):
        return False
    if status == "error" and not codex_published:
        return True
    for key, value in expected.items():
        if key == "role_models":
            for role, fields in role_changes(value).items():
                if any(bridge[key][role][k] != v for k, v in fields.items()):
                    return False
        elif bridge[key] != value:
            return False
    return True


def retry_commands(receipt, command, sync):
    if receipt["status"] != "partial" and not receipt.get("codex_config_published"):
        return {}
    bridge_root = Path(receipt["config_path"]).parent
    base = [sys.executable, "-B", str(BRIDGE_PY), f"--bridges-dir={bridge_root}"]
    retry = {}
    if receipt["status"] == "partial" and not receipt.get("codex_config_published"):
        bridge_command = [arg for arg in command if arg != "--sync-codex-config"]
        retry["bridge"] = shlex.join([*base, *bridge_command, "--json"])
    if sync:
        codex_home = Path(receipt["codex_config_path"]).parent
        retry["codex"] = shlex.join([*base, f"--codex-home={codex_home}", "config", "set",
                                    "--sync-codex-config", "--json"])
    return retry


def config_flag(key):
    return CONFIG_FLAGS.get(key, "--" + key.replace("_", "-"))


def update_defaults(args):
    fields = {key: args[key] for key in OVERRIDE_FIELDS if key in args}
    sync = args.get("sync_codex_config", False)
    reset = args.get("reset_all", False)
    if not reset and "role_models" in fields and not role_changes(fields["role_models"]):
        del fields["role_models"]
    if reset and (fields or sync) or not (reset or fields or sync):
        raise InvalidParams("Supply overrides, explicit sync, or reset by itself.")

    if reset:
        command = ["config", "unset", *(config_flag(key) for key in OVERRIDE_FIELDS)]
    else:
        command = ["config", "set"]
        for key, value in fields.items():
            if value is None or value == "":
                command.append(f"--unset={key}")
            elif key == "role_models":
                for role, patch in value.items():
                    if patch is None:
                        command.append(f"--unset={role}")
                    else:
                        for field, item in patch.items():
                            command.append(f"--{role}-{field}={item}" if item else f"--unset={role}.{field}")
            else:
                command.append(f"{config_flag(key)}={value}")
        if sync:
            command.append("--sync-codex-config")

    expected = dict.fromkeys(OVERRIDE_FIELDS) if reset else {key: value or None for key, value in fields.items()}
    recovery = None
    receipt_verified = False
    retries = {}
    try:
        receipt, code = bridge_json(*command, timeout=10)
        if not valid_update_receipt(receipt, code, expected, sync):
            raise BridgeCommandError("The Bridge update returned no usable receipt.")
        status = receipt["status"]
    except BridgeCommandError as exc:
        status = "error"
        receipt = {"status": status, "detail": str(exc)}
    else:
        receipt_verified = True
        retries = retry_commands(receipt, command, sync)
        if receipt.get("codex_config_published") is True:
            recovery = ("The Codex TOML change may already be visible. Its durability is unconfirmed. "
                        "Use config set --sync-codex-config to retry the sync.")
        elif status == "partial":
            recovery = ("Bridge published the overrides. Use config set --sync-codex-config to retry the sync."
                        if sync else "Bridge published the overrides. Repeat the same update to confirm durability.")
    snapshot = defaults_snapshot(args.get("include_hidden", False))
    message = {
        "ok": "Bridge defaults reset." if reset else "Bridge defaults saved.",
        "partial": "Bridge defaults were partly updated. Check the panel for recovery steps.",
        "error": "The Bridge defaults update could not be confirmed.",
    }[status]
    if receipt.get("codex_config_published") is True:
        message = "The Codex TOML change may already be visible. Its durability is unconfirmed."
    if snapshot["defaults_status"] == "unavailable":
        message += " The defaults refresh was unavailable."
        refresh_first = "Refresh defaults to verify the current settings before making another change."
        recovery = (f"{refresh_first} After a successful refresh, follow this recovery guidance. {recovery}"
                    if recovery else refresh_first)
    elif not receipt_verified:
        recovery = "Review the refreshed settings to confirm what persisted before trying again."
    return result(message, {
        "status": status, "receipt": receipt, "receipt_verified": receipt_verified,
        "recovery": recovery, "retry_commands": retries, "snapshot": snapshot,
    }, error=status != "ok")


def set_ui_locale(locale):
    flag = "--unset=ui_locale" if locale is None else f"--ui-locale={locale}"
    command = ["config", "set", flag]
    retries = {}
    recovery = None
    try:
        receipt, code = bridge_json(*command)
        if not valid_update_receipt(receipt, code, {"ui_locale": locale}, False):
            raise BridgeCommandError("The Bridge language update returned no usable receipt.")
    except BridgeCommandError as exc:
        receipt = {"status": "error", "detail": str(exc)}
        verified = False
    else:
        verified = True
        retries = retry_commands(receipt, command, False)
        if receipt["status"] == "partial":
            recovery = "Repeat the same language update to confirm durability."
    status = receipt["status"]
    stored = receipt["bridge_defaults"]["ui_locale"] if verified else None
    return result("Panel language saved." if status == "ok" else "The panel language update could not be confirmed.", {
        "status": status, "receipt": receipt, "receipt_verified": verified,
        "recovery": recovery, "retry_commands": retries, "ui_locale": stored,
        "effective_ui_locale": (stored or "auto") if verified else None,
        "source": ("default" if stored is None else "bridge_config") if verified else None,
    }, error=status != "ok")


def restart_required(name, args, drift):
    message = ("The plugin changed on disk. Toggle codex-desktop-bridge off and on in Plugins, "
               "or restart Antigravity to reload the MCP server.")
    common = {"defaults_status": "server_restart_required", "server_version": VERSION, **drift}
    snapshot = {
        **common, "bridge_defaults": None, "codex_defaults": None, "effective_defaults": None, "sources": None,
        "catalog": {"status": "unavailable", "reason": "server_restart_required", "detail": message,
                    "cli_source": None, "cli_version": None},
        "models": [], "profiles": [], "profiles_dir": None, "config_path": None, "config_exists": None,
        "include_hidden": bool(args.get("include_hidden", False)), "warnings": [],
    }
    if name in ("open_codex_defaults", "app_get_defaults"):
        return result(message, snapshot, error=True)
    fields = ({"snapshot": snapshot} if name == "app_update_defaults" else
              {"ui_locale": None, "effective_ui_locale": None, "source": None})
    return result(message, {
        **common, "status": "error", "receipt": {"status": "error", "detail": message},
        "receipt_verified": False, "recovery": None, "retry_commands": {}, **fields,
    }, error=True)


def call_tool(params):
    name = params.get("name")
    if not isinstance(name, str):
        raise InvalidParams("tools/call requires a tool name.")
    args = params.get("arguments", {})
    validate_tool_args(name, args)
    drift = detect_server_drift()
    if drift is not None:
        return restart_required(name, args, drift)
    if name == "app_update_defaults":
        return update_defaults(args)
    if name == "app_set_ui_locale":
        return set_ui_locale(args["ui_locale"])
    snapshot = defaults_snapshot(args.get("include_hidden", False), args.get("timeout", 5))
    if snapshot["defaults_status"] == "unavailable":
        return result("Codex Bridge defaults are unavailable. Try refreshing.", snapshot, error=True)
    labels = {"bridge_config": "Bridge override", "codex_config": "Codex default",
              "default": "built-in", "unset": "unset"}
    model, effort, profile = (labels[snapshot["sources"][field]] for field in (*CODEX_FIELDS, "default_profile"))
    catalog = "Live model catalog." if snapshot["catalog"]["status"] == "ok" else "Model catalog unavailable."
    return result(f"Codex Bridge defaults. Model {model}, effort {effort}, profile {profile}. {catalog}", snapshot)


def handle(method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        return {
            "protocolVersion": version if isinstance(version, str) and version else "2025-06-18",
            "serverInfo": {"name": "codex-desktop-bridge-defaults", "version": VERSION},
            "capabilities": {
                "tools": {}, "resources": {},
                "extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": [RESOURCE["mimeType"]]}},
            },
        }
    if method == "ping":
        return {}
    if method == "resources/list":
        return {"resources": [RESOURCE]}
    if method == "resources/read":
        if params.get("uri") != RESOURCE["uri"]:
            raise InvalidParams("Unknown resource URI.")
        return {"contents": [{"uri": RESOURCE["uri"], "mimeType": RESOURCE["mimeType"], "text": read_resource()}]}
    if method == "tools/list":
        return {"tools": TOOLS}
    return call_tool(params)


METHODS = {"initialize", "ping", "resources/list", "resources/read", "tools/list", "tools/call"}


def error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate JSON key.")
    return value


def invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def dispatch(line):
    try:
        request = json.loads(line.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (ValueError, RecursionError):
        return error(None, -32700, "Parse error.")
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)):
        return error(None, -32600, "Invalid request.")
    if "id" not in request:
        return None
    request_id = request["id"]
    if (request_id is not None and type(request_id) not in (int, float, str)
            or isinstance(request_id, float) and not math.isfinite(request_id)):
        return error(None, -32600, "Invalid request ID.")
    method = request["method"]
    if method not in METHODS:
        return error(request_id, -32601, "Method not found.")
    params = request.get("params", {})
    if not isinstance(params, dict):
        return error(request_id, -32602, "Expected an object for params.")
    try:
        return {"jsonrpc": "2.0", "id": request_id, "result": handle(method, params)}
    except InvalidParams as exc:
        return error(request_id, -32602, str(exc))
    except Exception:
        print("MCP request failed internally.", file=sys.stderr)
        return error(request_id, -32603, "Internal error.")


def main():
    stream = sys.stdin.buffer
    while line := stream.readline(LINE_LIMIT + 1):
        if len(line) > LINE_LIMIT:
            while line and not line.endswith(b"\n"):
                line = stream.readline(LINE_LIMIT + 1)
            response = error(None, -32700, "Input line exceeds the size limit.")
        else:
            response = dispatch(line)
        if response is not None:
            print(json.dumps(response, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    main()

"""Release contracts for the native plugin, standalone CLI and diagnostics."""

import contextlib
import datetime as dt
import fcntl
import fnmatch
import http.server
import importlib.metadata
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import socketserver
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import unquote, urlsplit

from _loader import PACKAGE_DIR, ROOT, bridge


BRAND = "codex-desktop-bridge"
PACKAGE = "codex_desktop_bridge"
PROJECT_URL = "https://github.com/91wan/" + BRAND
SKILL_PATH = Path("skills") / BRAND
TEMPLATES = {"design_task.md", "impl_task.md", "review_task.md", "report_template.md"}
PROFILE_TEMPLATE = SKILL_PATH / "templates" / "profiles" / "pr-review-loop.md"
HOOK_DIR = SKILL_PATH / "templates" / "hooks"
GUARD_FILES = {HOOK_DIR / name for name in ("README.md", "hooks.example.json", "guard.py", "guard-policy.example.json")}
HISTORICAL_PLUGIN_FILES = {
    Path("plugin.json"), Path("assets/logo.svg"), Path("LICENSE"),
    Path("README.md"), Path("README.zh-CN.md"), SKILL_PATH / "SKILL.md",
    SKILL_PATH / "bridge.py", SKILL_PATH / "__init__.py",
    SKILL_PATH / "references" / "protocol.md", SKILL_PATH / "references" / "recovery.md",
    *(SKILL_PATH / "templates" / name for name in TEMPLATES),
    PROFILE_TEMPLATE,
}
PROFILES_GUIDE = SKILL_PATH / "references" / "profiles.md"
QUESTION_HOOK_FILES = {HOOK_DIR / name for name in ("question_reply.py", "question-hooks.example.json")}
HOOK_FILES = GUARD_FILES | QUESTION_HOOK_FILES
HOOK_PLUGIN_FILES = HISTORICAL_PLUGIN_FILES | GUARD_FILES
PROFILE_PLUGIN_FILES = HOOK_PLUGIN_FILES | {PROFILES_GUIDE}
MCP_FILES = {Path("mcp_config.json"), Path("mcp/server.py"), Path("mcp/app.html")}
MCP_PLUGIN_FILES = PROFILE_PLUGIN_FILES | MCP_FILES
PLUGIN_FILES = MCP_PLUGIN_FILES | QUESTION_HOOK_FILES
HISTORICAL_LAYOUTS = [("2.0.0", HISTORICAL_PLUGIN_FILES - {PROFILE_TEMPLATE})] + [
    (version, HISTORICAL_PLUGIN_FILES) for version in (
        "2.0.0", "2.0.1", "2.1.0", "2.2.0", "2.2.1", "2.2.2", "2.2.3", "2.2.4", "2.2.5", "2.2.6",
    )
]
PREVIOUS_RELEASE = "cc0e388f1fe476937eb1fa5c6599c92d3108af1d"
STATE_DB = "state_5.sqlite"
QUEUE_DB = "queue_1.sqlite"
HISTORY_DB = "thread_history_1.sqlite"
HOME_PREFIXES = tuple("/" + root + "/" for root in ("Users", "home"))
LEGACY_DIRECTORY = "bridges" + "/"
DATABASE_REFERENCE = re.compile(r"\b[\w#?-]+[.]sqlite(?:3)?(?:-(?:wal|shm|journal))?\b", re.IGNORECASE)
EMAIL = re.compile(r"\b[\w.+%-]+@[\w.-]+[.][A-Za-z]{2,}\b")
UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)
SECRET = re.compile(
    r"\b(?:gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{25,}|"
    r"sk-(?:proj-)?[0-9A-Za-z_-]{24,}|xox[baprs]-[0-9A-Za-z-]{20,}|AKIA[0-9A-Z]{16})\b"
    r"|-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
)
SYNTHETIC_UUID = re.compile(
    r"(?:([1-9])\1{7}-\1{4}-\1{4}-\1{4}-\1{12}|00000000-0000-4000-8000-[0-9]{12})"
)
SDK_UUID_SENTINELS = {"-".join(ch * length for length in (8, 4, 4, 4, 12)) for ch in "0f"}
PRIVATE_ROUND_TEXT = re.compile(
    r"\b(?:" + "|".join(re.escape(name) for name in (
        "s" + "ol", "as" + "tra", "squ" + "ad.md", "lean-pr-" + "loop",
        "bid" + "workflow", "w24-" + "canary", "sentinel-gate-" + "v1",
    )) + r")\b|" + "gpt" + r"-6|\bv6" + r"-p[\w.-]*",
    re.IGNORECASE,
)


def _text_findings(path, text):
    allowed_databases = {STATE_DB, QUEUE_DB, HISTORY_DB}
    if path in ("tests/test_bridge.py", "tests/test_release.py"):
        # Known SQLite protocol files in fixture code can have private-copy sidecars.
        allowed_databases |= {name + ext for name in (STATE_DB, QUEUE_DB) for ext in ("-wal", "-shm", "-journal")}
    for line_no, line in enumerate(text.splitlines(), 1):
        if any(prefix.casefold() in line.casefold() for prefix in HOME_PREFIXES):
            yield line_no, "absolute home path"
        if LEGACY_DIRECTORY in line.casefold() and (path, line) != (".gitignore", LEGACY_DIRECTORY):
            yield line_no, "legacy runtime path"
        if EMAIL.search(line):
            yield line_no, "email"
        if SECRET.search(line):
            yield line_no, "credential"
        if PRIVATE_ROUND_TEXT.search(line):
            yield line_no, "private round identifier"
        if any(match.group() not in allowed_databases for match in DATABASE_REFERENCE.finditer(line)):
            yield line_no, "SQLite artifact reference"
        for match in UUID.finditer(line):
            in_fixture = path == "tests/test_bridge.py" and SYNTHETIC_UUID.fullmatch(match.group())
            in_bundle = path == "mcp/app.html" and match.group() in SDK_UUID_SENTINELS
            if not (in_fixture or in_bundle):
                yield line_no, "session identifier"


def _path_findings(path):
    parts = Path(path).parts
    private_components = {".git", "bridges", ".venv", "__pycache__", ".ds_store", ".env", "auth.json"}
    if any(part.casefold() in private_components for part in parts):
        yield 0, "private runtime path component"
    if re.search(r"[.]sqlite(?:3)?(?:-(?:wal|shm|journal))?$", path, re.IGNORECASE):
        yield 0, "SQLite artifact"
    yield from _text_findings(path, path)


def _isolated_env(home, **extra):
    env = dict(os.environ)
    for key in (
        "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_PLUGINS_DIR", "CODEX_BIN", "CODEX_BRIDGE_BIN", "CODEX_BRIDGE_HOME",
        "CODEX_DESKTOP_BRIDGE_HOME", "CODEX_HOME", "PYTHONPATH", "PYTHONHOME",
    ):
        env.pop(key, None)
    env.pop("CODEX_SQLITE_HOME", None)
    return {
        **env, "HOME": str(home), "CODEX_HOME": str(home / ".codex"),
        "PYTHONDONTWRITEBYTECODE": "1", **extra,
    }


def _sections(text):
    """Read the simple fields pinned by the packaging contract on Python 3.10+."""
    result = {}
    current = None
    lines = iter(text.splitlines())
    for line in lines:
        if re.fullmatch(r"\[[\w.-]+\]", line):
            current = result.setdefault(line[1:-1], {})
        elif current is not None:
            name, separator, value = line.partition("=")
            if separator and re.fullmatch(r"[\w-]+", name.strip()):
                value = value.strip()
                if value == "[":
                    entries = []
                    for entry in lines:
                        if entry.strip() == "]":
                            break
                        entries.append(entry.strip())
                    value = "[" + "".join(entries).removesuffix(",") + "]"
                current[name.strip()] = value
    return result


class ReleaseLayoutTests(unittest.TestCase):
    def test_manifest_logo_and_skill(self):
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest), {
            "name", "displayName", "description", "version", "author", "homepage",
            "repository", "logo", "suggestedPrompts", "disabled",
        })
        self.assertEqual(manifest["name"], BRAND)
        self.assertEqual(manifest["displayName"], "Codex Desktop Bridge")
        self.assertEqual(
            manifest["description"],
            "Orchestrate and review tasks in live Codex Desktop chats from Antigravity via codex queue and macOS kqueue.",
        )
        self.assertEqual(manifest["version"], "2.8.5")
        self.assertEqual(manifest["author"], {"name": "91wan", "url": "https://github.com/91wan"})
        self.assertEqual(manifest["homepage"], PROJECT_URL)
        self.assertEqual(manifest["repository"], PROJECT_URL)
        self.assertIs(manifest["disabled"], False)
        prompts = manifest["suggestedPrompts"]
        self.assertIsInstance(prompts, list)
        self.assertEqual(len(prompts), 3)
        self.assertTrue(all(isinstance(prompt, str) and prompt == prompt.strip() and prompt for prompt in prompts))
        self.assertEqual(len({prompt.casefold() for prompt in prompts}), len(prompts))
        self.assertEqual(prompts, [
            "Act as architect and reviewer: create a new Codex Desktop task in one of my Codex projects and drive implementation through review",
            "Bind an existing Codex Desktop chat for this repo, dispatch a scoped round, and review the changes",
            "Check whether Codex Desktop Bridge is ready on this Mac and list my Codex Desktop projects",
        ])
        self.assertEqual(manifest["logo"], "assets/logo.svg")
        logo = Path(manifest["logo"])
        self.assertFalse(logo.is_absolute())
        self.assertTrue((ROOT / logo).resolve().is_relative_to(ROOT))
        icon = ET.parse(ROOT / logo).getroot()
        self.assertEqual(icon.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual(icon.attrib["viewBox"], "0 0 256 256")
        self.assertEqual(icon.attrib["width"], "256")
        self.assertEqual(icon.attrib["height"], "256")
        skill = (PACKAGE_DIR / "SKILL.md").read_text(encoding="utf-8")
        self.assertEqual(PACKAGE_DIR.name, manifest["name"])
        self.assertRegex(skill, r"\A---\nname: " + BRAND + r"\n")
        frontmatter, end, _ = skill.partition("\n---\n")
        self.assertTrue(end)
        self.assertIn("\nmetadata:\n  icon: swap_horiz\n", frontmatter + "\n")
        for name in ("protocol.md", "recovery.md"):
            self.assertIn("references/" + name, skill)
            self.assertTrue((PACKAGE_DIR / "references" / name).is_file())
        self.assertIn("Copyright (c) 2026 91wan", (ROOT / "LICENSE").read_text(encoding="utf-8"))

    def test_mcp_versions_match_the_release_manifest(self):
        version = json.loads((ROOT / "plugin.json").read_bytes())["version"]
        ui = ROOT / "mcp" / "ui"
        self.assertEqual(json.loads((ui / "package.json").read_bytes())["version"], version)
        locked = json.loads((ui / "package-lock.json").read_bytes())
        self.assertEqual((locked["version"], locked["packages"][""]["version"]), (version, version))
        self.assertIn(f'VERSION = "{version}"', (ROOT / "mcp" / "server.py").read_text())
        source = (ui / "src" / "app.js").read_text()
        self.assertIn(f'const appVersion = "{version}"', source)
        self.assertIn('name: "Codex Bridge Defaults", version: appVersion', source)
        bundle = (ROOT / "mcp" / "app.html").read_text()
        self.assertRegex(bundle, rf'([\w$]+)="{re.escape(version)}",[^;]+name:"Codex Bridge Defaults",version:\1\b')

    def test_readme_has_in_page_language_switch_and_identical_chinese_body(self):
        readme = (ROOT / "README.md").read_bytes().decode("utf-8")
        self.assertEqual(readme.splitlines()[:5], [
            "# Codex Desktop Bridge", "", "[English](#english) · [简体中文](#简体中文)", "", "## English",
        ])
        self.assertEqual(re.findall(r"(?m)^## (.+)$", readme), ["English", "简体中文"])
        _, bilingual_body = readme.split("\n## English\n\n", 1)
        english, chinese = bilingual_body.split("\n## 简体中文\n\n", 1)
        for section in (english, chinese):
            self.assertRegex(section, r"(?m)^### \S")
            self.assertIn("```mermaid\n", section)

        file_url = PROJECT_URL + "/blob/main/"
        navigation, _, chinese_body = chinese.partition("\n\n")
        self.assertEqual(navigation, f"[English](#english) · [独立中文版]({file_url}README.zh-CN.md)")
        standalone = (ROOT / "README.zh-CN.md").read_bytes().decode("utf-8")
        self.assertEqual(standalone, f"# Codex Desktop Bridge\n\n[English]({file_url}README.md#english)\n\n" + chinese_body)

    def test_readme_project_file_links_use_absolute_github_urls(self):
        file_url = PROJECT_URL + "/blob/main/"
        required = {file_url + str(path) for path in (
            Path("LICENSE"), SKILL_PATH / "SKILL.md", SKILL_PATH / "references" / "protocol.md",
            SKILL_PATH / "references" / "recovery.md", PROFILES_GUIDE,
        )}
        for filename in ("README.md", "README.zh-CN.md"):
            with self.subTest(filename=filename):
                readme = (ROOT / filename).read_text(encoding="utf-8")
                targets = set(re.findall(r"\[[^\[\]\n]+\]\(([^\s)]+)\)", readme))
                self.assertEqual({target for target in targets if not target.startswith(("#", "https://"))}, set())
                self.assertLessEqual(required, targets)

    def test_git_tracked_privacy_and_hygiene(self):
        index = subprocess.check_output(
            ["git", "--no-optional-locks", "ls-files", "-z", "--stage"], cwd=ROOT,
        )
        findings = []
        tracked = set()
        for entry in index.decode("utf-8").split("\0"):
            if not entry:
                continue
            metadata, name = entry.split("\t", 1)
            mode, _, stage = metadata.split()
            tracked.add(Path(name))
            findings.extend(f"{name}:{line} {reason}" for line, reason in _path_findings(name))
            source = ROOT / name
            if (stage != "0" or mode not in ("100644", "100755") or source.resolve() != source
                    or not stat.S_ISREG(source.lstat().st_mode)):
                findings.append(f"{name}:0 tracked path is linked or has no regular tracked blob")
                continue
            data = source.read_bytes()
            if data.startswith(b"SQLite format 3\x00"):
                findings.append(f"{name}:0 SQLite binary")
            findings.extend(f"{name}:{line} {reason}" for line, reason in _text_findings(
                name, data.decode("utf-8", errors="replace"),
            ))
        self.assertEqual({path for path in tracked if path.name == "bridge.py"}, {SKILL_PATH / "bridge.py"})
        self.assertEqual({path for path in tracked if path.name in TEMPLATES},
                         {SKILL_PATH / "templates" / name for name in TEMPLATES})
        self.assertEqual({path for path in tracked if path.name == "SKILL.md"}, {SKILL_PATH / "SKILL.md"})
        self.assertEqual({path for path in tracked if path.is_relative_to(HOOK_DIR)}, HOOK_FILES)
        self.assertEqual(findings, [], "\n".join(findings))

    def test_privacy_rules_detect_leaks_and_limit_fixture_exceptions(self):
        examples = (
            (HOME_PREFIXES[0] + "someone/file", "absolute home path"),
            (HOME_PREFIXES[1] + "someone/file", "absolute home path"),
            ("fixture" + "@" + "example.invalid", "email"),
            ("gh" + "p_" + "A" * 32, "credential"),
            ("11111111-" + "1111-" * 3 + "1" * 12, "session identifier"),
            (LEGACY_DIRECTORY + "fixture", "legacy runtime path"),
            ("export." + "sqlite", "SQLite artifact reference"),
            ("GPT" + "-6 Pro", "private round identifier"),
            ("as" + "tra", "private round identifier"),
            ("squ" + "ad.md", "private round identifier"),
            ("v6-" + "p3", "private round identifier"),
        )
        for value, reason in examples:
            with self.subTest(rule=reason):
                self.assertIn((1, reason), list(_text_findings("README.md", value)))
        self.assertEqual(list(_text_findings("tests/test_bridge.py", examples[4][0])), [])
        self.assertIn((1, "session identifier"), list(_text_findings("mcp/app.html", examples[4][0])))
        for sentinel in SDK_UUID_SENTINELS:
            self.assertEqual(list(_text_findings("mcp/app.html", sentinel)), [])
            for path in ("README.md", "mcp/ui/src/app.js", "other/mcp/app.html"):
                self.assertEqual(list(_text_findings(path, sentinel)), [(1, "session identifier")])
        self.assertEqual(list(_text_findings(".gitignore", LEGACY_DIRECTORY)), [])
        self.assertEqual(list(_text_findings("README.md", STATE_DB)), [])
        self.assertTrue(list(_path_findings("data/" + STATE_DB)))

    def test_custom_plugin_directory_excludes_legacy_state_even_in_a_git_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            home = base / "home"
            plugins = base / "custom-plugins"
            clone = plugins / BRAND
            legacy = clone / "bridges"
            binding = legacy / "fixture" / "state.json"
            binding.parent.mkdir(parents=True)
            binding.write_text("{}", encoding="utf-8")
            (clone / ".git").mkdir()
            with (
                mock.patch.dict(os.environ, _isolated_env(home), clear=True),
                mock.patch.object(bridge, "REPO_ROOT", clone),
                mock.patch.object(bridge, "SOURCE_FILE", clone / SKILL_PATH / "bridge.py"),
            ):
                self.assertEqual(bridge._checkout_legacy_dir(), legacy)
                with mock.patch.dict(os.environ, {"ANTIGRAVITY_PLUGINS_DIR": str(plugins)}):
                    self.assertIsNone(bridge._checkout_legacy_dir())

    def test_standalone_packaging_resolves_the_exact_source_and_templates(self):
        config = _sections((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(config["project"]["name"]), BRAND)
        self.assertEqual(json.loads(config["project"]["version"]), manifest["version"])
        self.assertEqual(bridge.BRIDGE_VERSION, manifest["version"])
        self.assertEqual(json.loads(config["project"]["requires-python"]), ">=3.10")
        self.assertEqual(json.loads(config["project"]["dependencies"]), [])
        self.assertEqual(json.loads(config["project.scripts"][BRAND]), PACKAGE + ".bridge:main")
        self.assertEqual(json.loads(config["tool.setuptools"]["packages"]), [PACKAGE])
        self.assertEqual(
            re.sub(r"\s+", "", config["tool.setuptools"]["package-dir"]),
            '{' + PACKAGE + '="skills/' + BRAND + '"}',
        )
        patterns = json.loads(config["tool.setuptools.package-data"][PACKAGE])
        self.assertCountEqual(patterns, [
            "templates/*.md", "templates/profiles/*.md",
            *(path.relative_to(SKILL_PATH).as_posix() for path in HOOK_FILES | {PROFILES_GUIDE}),
        ])
        self.assertEqual(Path(bridge.__file__).resolve(), PACKAGE_DIR / "bridge.py")
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp).resolve()
            home = temp / "home"
            home.mkdir()
            site = temp / "site"
            env = _isolated_env(home, PIP_DISABLE_PIP_VERSION_CHECK="1")
            wheel_tools = all(importlib.util.find_spec(name) for name in ("pip", "setuptools", "wheel"))
            if wheel_tools:
                minimum = re.search(r"setuptools>=(\d+)", config["build-system"]["requires"])
                installed_major = importlib.metadata.version("setuptools").split(".", 1)[0]
                wheel_tools = int(installed_major) >= int(minimum.group(1))
            if wheel_tools:
                env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(
                    str(importlib.metadata.distribution(name).locate_file("")) for name in ("setuptools", "wheel")
                ))
                source = temp / "checkout"
                package = source / SKILL_PATH
                shutil.copytree(PACKAGE_DIR, package, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                for file in ("pyproject.toml", "README.md", "LICENSE"):
                    shutil.copyfile(ROOT / file, source / file)
                wheels = temp / "wheels"
                wheels.mkdir()
                for args in (
                    ["wheel", "--no-deps", "--no-build-isolation", "--no-index", "--wheel-dir", str(wheels), str(source)],
                    ["install", "--no-deps", "--no-index", "--no-compile", "--target", str(site)],
                ):
                    invocation = [*args, *map(str, wheels.glob("*.whl"))] if args[0] == "install" else args
                    run = subprocess.run(
                        [sys.executable, "-B", "-m", "pip", "--no-cache-dir", *invocation],
                        cwd=temp, env=env, capture_output=True, text=True, timeout=40,
                    )
                    self.assertEqual(run.returncode, 0, run.stderr)
                wheel, = wheels.glob("*.whl")
                self.assertTrue(wheel.name.startswith("codex_desktop_bridge-2.8.5-"))
                with zipfile.ZipFile(wheel) as archive:
                    metadata, = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
                    self.assertIn(f"Version: {manifest['version']}", archive.read(metadata).decode("utf-8").splitlines())
                    prefix = PACKAGE + "/templates/hooks/"
                    self.assertEqual({name for name in archive.namelist() if name.startswith(prefix)},
                                     {prefix + path.name for path in HOOK_FILES})
                    for path in HOOK_FILES | {PROFILES_GUIDE}:
                        packaged = PACKAGE + "/" + path.relative_to(SKILL_PATH).as_posix()
                        self.assertEqual(archive.read(packaged), (ROOT / path).read_bytes())
                script = site / "bin" / BRAND
                command = [sys.executable, "-B", str(script), "--help"]
            else:
                package = site / PACKAGE
                package.mkdir(parents=True)
                for path in PACKAGE_DIR.rglob("*"):
                    relative = path.relative_to(PACKAGE_DIR)
                    if path.is_file() and (path.name in ("__init__.py", "bridge.py")
                                           or any(fnmatch.fnmatch(relative.as_posix(), pattern) for pattern in patterns)):
                        dest = package / relative
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(path, dest)
                command = [sys.executable, "-B", "-m", PACKAGE + ".bridge", "--help"]
            env["PYTHONPATH"] = str(site)
            command_result = subprocess.run(command, env=env, cwd=temp, capture_output=True, text=True, timeout=10)
            self.assertEqual(command_result.returncode, 0, command_result.stderr)
            self.assertIn("doctor", command_result.stdout)
            self.assertIn("config", command_result.stdout)
            self.assertIn("models", command_result.stdout)
            self.assertIn("profiles", command_result.stdout)
            installed = site / PACKAGE
            self.assertEqual((installed / "bridge.py").read_bytes(), (PACKAGE_DIR / "bridge.py").read_bytes())
            self.assertEqual({path.name for path in (installed / "templates").glob("*.md")}, TEMPLATES)
            for template in TEMPLATES:
                self.assertEqual((installed / "templates" / template).read_bytes(),
                                 (PACKAGE_DIR / "templates" / template).read_bytes())
            for reference in (PROFILE_TEMPLATE, PROFILES_GUIDE):
                asset = installed / reference.relative_to(SKILL_PATH)
                self.assertTrue(stat.S_ISREG(asset.lstat().st_mode))
                self.assertEqual(asset.read_bytes(), (ROOT / reference).read_bytes())
            self.assertEqual({path.name for path in (installed / HOOK_DIR.relative_to(SKILL_PATH)).iterdir()},
                             {path.name for path in HOOK_FILES})
            for path in HOOK_FILES:
                asset = installed / path.relative_to(SKILL_PATH)
                self.assertTrue(stat.S_ISREG(asset.lstat().st_mode))
                self.assertEqual(asset.read_bytes(), (ROOT / path).read_bytes())
            resolved = subprocess.run(
                [sys.executable, "-B", "-c", "from codex_desktop_bridge import bridge; print(bridge.TEMPLATES_DIR)"],
                env=env, cwd=temp, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(resolved.returncode, 0, resolved.stderr)
            self.assertEqual(Path(resolved.stdout.strip()), installed / "templates")


def _installer():
    script = ROOT / "scripts" / "install.sh"
    definitions = script.read_text(encoding="utf-8").split("<<'PY'\n", 1)[1].rsplit("\ntry:\n    main()", 1)[0]
    installer = {}
    exec(compile(definitions, str(script), "exec"), installer)
    return installer


class RefreshServer(http.server.HTTPServer):
    def server_bind(self):
        # Skip HTTPServer's reverse DNS lookup.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class InstallerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.source = self.base / "checkout with space"
        self.target = self.home / ".gemini" / "config" / "plugins" / BRAND
        for relative in PLUGIN_FILES:
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, path)

    def install(self, *args, **extra):
        return subprocess.run(
            ["bash", str(ROOT / "scripts" / "install.sh"), "--source", str(self.source), *args],
            env=_isolated_env(self.home, **extra), cwd=self.base, capture_output=True, text=True, timeout=12,
        )

    def refresh_env(self):
        self.requests = []
        self.reply_status = 200
        self.stall = False
        stop = threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(handler, *args):
                pass

            def do_POST(handler):
                body = handler.rfile.read(int(handler.headers["Content-Length"]))
                self.requests.append((handler.path, handler.headers["Content-Type"],
                                      handler.headers["x-codeium-csrf-token"], json.loads(body)))
                if self.target.parent.exists():
                    # The installer must have released its lock before sending.
                    fd = os.open(self.target.parent, os.O_RDONLY)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        os.close(fd)
                handler.send_response(self.reply_status)
                handler.end_headers()
                if self.stall:
                    # Keep the socket active past the total deadline.
                    for _ in range(30):
                        if stop.wait(0.1):
                            break
                        try:
                            handler.wfile.write(b".")
                        except OSError:
                            break

        server = RefreshServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.addCleanup(stop.set)
        return dict(ANTIGRAVITY_LS_ADDRESS=f"127.0.0.1:{server.server_port}",
                    ANTIGRAVITY_CSRF_TOKEN="fixture-csrf", CODEX_BRIDGE_NO_REFRESH_MCP="")

    def test_refresh_default_install(self):
        env = self.refresh_env()
        result = self.install(**env)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout.splitlines(), [
            f"Installed {self.target}", f"Refreshed MCP server {BRAND}_defaults",
        ])
        self.assertEqual(self.requests, [(
            "/exa.language_server_pb.LanguageServerService/RefreshMcpServers", "application/json",
            env["ANTIGRAVITY_CSRF_TOKEN"], {"serverName": f"{BRAND}_defaults"},
        )])

    def test_refresh_failures_leave_install_intact(self):
        env = self.refresh_env()
        for status, stall in ((500, False), (200, True)):
            with self.subTest(status=status, stall=stall):
                self.reply_status, self.stall = status, stall
                self.requests.clear()
                result = self.install(**env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(self.requests), 1)
                self.assertRegex(result.stderr, r"\AWarning: MCP refresh failed[^\n]*\n\Z")
                self.assertNotIn(env["ANTIGRAVITY_CSRF_TOKEN"], result.stdout + result.stderr)
                self.assertEqual(result.stdout.splitlines(), [f"Installed {self.target}"])
                for path in PLUGIN_FILES:
                    self.assertEqual((self.target / path).read_bytes(), (self.source / path).read_bytes())

    def test_refresh_rejects_invalid_inputs_before_connecting(self):
        env = self.refresh_env()
        address = env["ANTIGRAVITY_LS_ADDRESS"]
        token = env["ANTIGRAVITY_CSRF_TOKEN"]
        invalid_addresses = (
            "example.com:8080", "192.168.1.10:8080", "http://" + address, "user@" + address, address + "/",
            address + "\r\n", address + "?q", address + "#x", " " + address, "localhost:0", "[::1]:65536",
        )
        invalid_tokens = (token + "\r\nx:y", token + " x", token + "字", token + "\x7f")
        main = _installer()["main"]
        argv = ["-", "install.sh", "--source", str(self.source)]
        # Run the full install in-process so even a validation regression cannot dial an external host.
        with mock.patch("http.client.HTTPConnection") as connection, mock.patch.object(sys, "argv", argv):
            for addr, csrf in ([(a, token) for a in invalid_addresses] + [(address, t) for t in invalid_tokens]):
                with self.subTest(address=addr, token=csrf):
                    out, err = io.StringIO(), io.StringIO()
                    env.update(ANTIGRAVITY_LS_ADDRESS=addr, ANTIGRAVITY_CSRF_TOKEN=csrf)
                    with (mock.patch.dict(os.environ, _isolated_env(self.home, **env), clear=True),
                          contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
                        self.assertIsNone(main())
                    connection.assert_not_called()
                    self.assertEqual(out.getvalue().splitlines(), [f"Installed {self.target}"])
                    self.assertRegex(err.getvalue(), r"\AWarning: MCP refresh skipped[^\n]*\n\Z")
                    self.assertNotIn(token, out.getvalue() + err.getvalue())
        self.assertEqual(self.requests, [])

    def test_refresh_pins_loopback_and_only_retries_connect(self):
        refresh = _installer()["refresh_mcp"]
        for host, fail_connect, addresses in (
            ("LOCALHOST", True, ["127.0.0.1", "::1"]), ("localhost", False, ["127.0.0.1"]),
            ("127.0.0.1", True, ["127.0.0.1"]), ("[::1]", True, ["::1"]),
        ):
            with self.subTest(host=host, fail_connect=fail_connect), mock.patch("http.client.HTTPConnection") as client:
                if fail_connect:
                    client.return_value.connect.side_effect = OSError
                client.return_value.request.side_effect = OSError
                with self.assertRaises(OSError):
                    refresh(host, 8080, "fixture-csrf")
                self.assertEqual([call.args[0] for call in client.call_args_list], addresses)
                self.assertEqual(client.return_value.close.call_count, len(addresses))
                self.assertTrue(all(0 < call.kwargs["timeout"] <= 2 for call in client.call_args_list))

    def test_refresh_custom_directories_and_opt_out(self):
        env = self.refresh_env()
        custom = str(self.base / "custom")
        for args, settings in (
            (("--plugins-dir", custom), {}), ((), {"ANTIGRAVITY_PLUGINS_DIR": custom}),
            (("--no-refresh-mcp",), {}), ((), {"CODEX_BRIDGE_NO_REFRESH_MCP": "1"}),
            ((), {"CODEX_BRIDGE_NO_REFRESH_MCP": " YeS "}),
        ):
            with self.subTest(args=args, settings=settings):
                result = self.install(*args, **{**env, **settings})
                self.assertEqual((result.returncode, result.stderr, self.requests), (0, "", []))
        env["CODEX_BRIDGE_NO_REFRESH_MCP"] = "1"
        result = self.install("--plugins-dir", custom, "--refresh-mcp", **env)
        self.assertEqual((result.returncode, result.stderr, len(self.requests)), (0, "", 1))

    def test_refresh_uninstall_and_conflicting_flags(self):
        env = self.refresh_env()
        self.assertEqual(self.install("--no-refresh-mcp", **env).returncode, 0)
        for flag in ("--uninstall", "--no-refresh-mcp"):
            result = self.install(flag, "--refresh-mcp", **env)
            self.assertEqual(result.returncode, 2)
            self.assertIn("error:", result.stderr)
            self.assertTrue(self.target.exists())
        self.assertEqual(self.install("--uninstall", **env).returncode, 0)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.requests, [])

    def test_refresh_uses_effective_disabled_setting(self):
        env = self.refresh_env()
        self.fixture_layout(self.target, "2.8.0", PLUGIN_FILES, disabled=True)
        result = self.install("--refresh-mcp", **env)
        self.assertEqual((result.returncode, self.requests), (0, []))
        self.assertIs(json.loads((self.target / "plugin.json").read_bytes())["disabled"], True)
        path = self.source / "plugin.json"
        manifest = json.loads(path.read_bytes())
        for disabled in (True, False):
            path.write_text(json.dumps({**manifest, "disabled": disabled}), encoding="utf-8")
            result = self.install("--dev", **env)
            self.assertTrue(self.target.is_symlink())
            self.assertEqual((result.returncode, len(self.requests)), (0, 0 if disabled else 1))

    def test_refresh_missing_or_empty_inputs_are_silent(self):
        env = self.refresh_env()
        for key in ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN"):
            missing = env.copy()
            missing.pop(key)
            for settings in (missing, {**env, key: ""}):
                result = self.install("--refresh-mcp", **settings)
                self.assertEqual((result.returncode, result.stderr, self.requests), (0, "", []))

    def test_installer_syntax(self):
        result = subprocess.run(
            ["bash", "-n", str(ROOT / "scripts" / "install.sh")],
            env=_isolated_env(self.home), cwd=self.base, capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_default_install_copies_only_allowlisted_payload_and_leaves_legacy_skill(self):
        legacy = self.home / ".gemini" / "config" / "skills" / "codex-bridge"
        extras = (
            ".git/marker", LEGACY_DIRECTORY + "fixture", "tests/fixture.py", "mcp/ui/src/app.js",
            "assets/.DS_Store", "assets/private." + "sqlite",
            (SKILL_PATH / "__pycache__" / "fixture.pyc").as_posix(),
        )
        for relative in extras:
            file = self.source / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("fixture\n", encoding="utf-8")
        legacy.mkdir(parents=True)
        (legacy / "owner-content").write_text("keep\n", encoding="utf-8")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        actual_files = {path.relative_to(self.target) for path in self.target.rglob("*") if path.is_file()}
        self.assertEqual(actual_files, PLUGIN_FILES)
        for relative in PLUGIN_FILES:
            self.assertEqual((self.target / relative).read_bytes(), (self.source / relative).read_bytes())
        self.assertIn("codex-bridge", result.stdout + result.stderr)
        self.assertEqual((legacy / "owner-content").read_text(), "keep\n")
        self.assertFalse((self.home / ".codex").exists())

    def test_copy_upgrade_preserves_the_installed_disable_setting(self):
        source_manifest = self.source / "plugin.json"
        original = source_manifest.read_bytes()
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stderr)
        manifest = self.target / "plugin.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertIs(data["disabled"], False)
        manifest.write_text(json.dumps({**data, "disabled": True}), encoding="utf-8")
        (self.source / "README.md").write_text("Updated fixture\n", encoding="utf-8")
        upgraded = self.install()
        self.assertEqual(upgraded.returncode, 0, upgraded.stderr)
        self.assertIs(json.loads(manifest.read_text())["disabled"], True)
        self.assertEqual((self.target / "README.md").read_text(), "Updated fixture\n")
        self.assertEqual(source_manifest.read_bytes(), original)
        linked = self.install("--dev")
        self.assertEqual(linked.returncode, 0, linked.stderr)
        self.assertTrue(self.target.is_symlink())
        self.assertIn("disabled", linked.stdout + linked.stderr)
        self.assertEqual(source_manifest.read_bytes(), original)

    def fixture_layout(self, root, version, files, *, disabled=True):
        for file in files:
            destination = root / file
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.source / file, destination)
        manifest = root / "plugin.json"
        data = json.loads(manifest.read_bytes())
        manifest.write_text(json.dumps({**data, "version": version, "disabled": disabled}), encoding="utf-8")

    def test_historical_copy_layouts_upgrade_and_uninstall(self):
        for version, files in HISTORICAL_LAYOUTS:
            for operation in ("upgrade", "uninstall"):
                with self.subTest(version=version, profile=PROFILE_TEMPLATE in files, operation=operation):
                    self.fixture_layout(self.target, version, files)
                    if operation == "upgrade":
                        result = self.install()
                        self.assertEqual(result.returncode, 0, result.stderr)
                        data = json.loads((self.target / "plugin.json").read_bytes())
                        self.assertEqual(data["version"], "2.8.5")
                        self.assertIs(data["disabled"], True)
                        self.assertEqual({p.relative_to(self.target) for p in self.target.rglob("*") if p.is_file()},
                                         PLUGIN_FILES)
                        for file in HOOK_FILES:
                            self.assertEqual((self.target / file).read_bytes(), (self.source / file).read_bytes())
                    removed = self.install("--uninstall")
                    self.assertEqual(removed.returncode, 0, removed.stderr)
                    self.assertFalse(self.target.exists())

    def test_copy_upgrade_from_v230_with_full_hooks(self):
        self.assert_copy_upgrade_with_full_hooks("2.3.0")

    def test_copy_upgrade_from_v231_with_full_hooks(self):
        self.assert_copy_upgrade_with_full_hooks("2.3.1")

    def test_copy_upgrade_from_v232_and_v233_with_profiles_guide(self):
        for version in ("2.3.2", "2.3.3"):
            with self.subTest(version=version):
                self.assert_copy_upgrade_with_full_hooks(version, PROFILE_PLUGIN_FILES)
                shutil.rmtree(self.target)

    def test_copy_upgrade_from_v240_with_mcp_app(self):
        self.assert_copy_upgrade_with_full_hooks("2.4.0", MCP_PLUGIN_FILES)

    def test_copy_upgrade_from_v250_with_question_hooks(self):
        self.assert_copy_upgrade_with_full_hooks("2.5.0", PLUGIN_FILES)

    def test_copy_upgrade_from_v260_with_defaults_panel(self):
        self.assert_copy_upgrade_with_full_hooks("2.6.0", PLUGIN_FILES)

    def test_copy_upgrade_from_v261_with_compact_panel(self):
        self.assert_copy_upgrade_with_full_hooks("2.6.1", PLUGIN_FILES)

    def test_copy_upgrade_from_v262_with_compact_panel(self):
        self.assert_copy_upgrade_with_full_hooks("2.6.2", PLUGIN_FILES)

    def test_question_hook_layout_rejects_mixed_or_malformed_copies(self):
        for version, files, malformed in (
            ("2.3.3", PROFILE_PLUGIN_FILES | QUESTION_HOOK_FILES, None),
            ("2.4.0", PLUGIN_FILES, None),
            ("2.5.0", PLUGIN_FILES - {HOOK_DIR / "question_reply.py"}, None),
            ("2.5.0", PLUGIN_FILES, (HOOK_DIR / "question_reply.py", b"")),
            ("2.5.0", PLUGIN_FILES, (HOOK_DIR / "question-hooks.example.json", b"invalid JSON")),
        ):
            with self.subTest(version=version, malformed=malformed):
                self.fixture_layout(self.target, version, files)
                if malformed is not None:
                    relative, data = malformed
                    (self.target / relative).write_bytes(data)
                self.assertNotEqual(self.install().returncode, 0)
                self.assertNotEqual(self.install("--uninstall").returncode, 0)
                self.assertTrue(self.target.is_dir())
                shutil.rmtree(self.target)

    def test_copy_upgrade_from_v27_and_v28_preserves_disabled_and_replaces_payload(self):
        for version in ("2.7.0", "2.7.1", "2.7.2", "2.8.0", "2.8.1", "2.8.2", "2.8.3", "2.8.4"):
            with self.subTest(version=version):
                self.assert_copy_upgrade_with_full_hooks(version, PLUGIN_FILES)
                shutil.rmtree(self.target)

    def assert_copy_upgrade_with_full_hooks(self, version, fixture_files=HOOK_PLUGIN_FILES):
        self.fixture_layout(self.target, version, fixture_files)
        self.assertEqual((self.target / PROFILES_GUIDE).exists(), PROFILES_GUIDE in fixture_files)
        installed_bridge = self.target / SKILL_PATH / "bridge.py"
        prior = f'BRIDGE_VERSION = "{version}"'.encode()
        installed_bridge.write_bytes(installed_bridge.read_bytes().replace(b'BRIDGE_VERSION = "2.8.5"', prior))
        self.assertIn(prior, installed_bridge.read_bytes())
        policy = self.target / HOOK_DIR / "guard-policy.example.json"
        original_policy = json.loads(policy.read_bytes())
        original_policy.pop("max_reviewers_per_turn")
        policy.write_text(json.dumps({**original_policy, "version": 1}), encoding="utf-8")
        older_assets = [SKILL_PATH / "bridge.py", HOOK_DIR / "README.md"]
        if PROFILES_GUIDE in fixture_files:
            older_assets.append(PROFILES_GUIDE)
        for path in older_assets:
            with (self.target / path).open("ab") as stream:
                stream.write(b"\n# Prior fixture\n")
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.target / "plugin.json").read_bytes())
        self.assertEqual(manifest["version"], "2.8.5")
        self.assertIs(manifest["disabled"], True)
        self.assertEqual({p.relative_to(self.target) for p in self.target.rglob("*") if p.is_file()}, PLUGIN_FILES)
        for path in PLUGIN_FILES - {Path("plugin.json")}:
            self.assertEqual((self.target / path).read_bytes(), (self.source / path).read_bytes())

    def test_malformed_and_mixed_copy_layouts_are_preserved(self):
        missing = HOOK_DIR / "guard.py"
        for version, files in (
            ("2.3.0", HOOK_PLUGIN_FILES - {missing}), ("2.3.1", HISTORICAL_PLUGIN_FILES),
            ("2.3.1", HOOK_PLUGIN_FILES - {missing}), ("2.3.0", HOOK_PLUGIN_FILES - {PROFILE_TEMPLATE}),
            ("2.2.6", HOOK_PLUGIN_FILES),
            ("2.2.6", HISTORICAL_PLUGIN_FILES - {PROFILE_TEMPLATE}), ("2.2.7", HISTORICAL_PLUGIN_FILES),
            ("2.0.1", HISTORICAL_PLUGIN_FILES - {PROFILE_TEMPLATE}), ("2.3", PLUGIN_FILES),
        ):
            with self.subTest(version=version, files=files):
                self.fixture_layout(self.target, version, files)
                before = (self.target / "plugin.json").read_bytes()
                self.assertNotEqual(self.install().returncode, 0)
                self.assertNotEqual(self.install("--uninstall").returncode, 0)
                self.assertEqual((self.target / "plugin.json").read_bytes(), before)
                shutil.rmtree(self.target)

    def test_older_layouts_reject_unexpected_profiles_guide_in_copies_and_dev_links(self):
        layouts = [HISTORICAL_LAYOUTS[0], HISTORICAL_LAYOUTS[-1],
                   ("2.3.0", HOOK_PLUGIN_FILES), ("2.3.1", HOOK_PLUGIN_FILES)]
        for version, files in layouts:
            with self.subTest(version=version, profile=PROFILE_TEMPLATE in files):
                self.fixture_layout(self.target, version, files | {PROFILES_GUIDE})
                original = (self.target / PROFILES_GUIDE).read_bytes()
                for flags in ((), ("--uninstall",)):
                    self.assertIn("unexpected workflow profiles guide", self.install(*flags).stderr)
                    self.assertEqual((self.target / PROFILES_GUIDE).read_bytes(), original)
                checkout = self.base / ("historical checkout " + version)
                self.target.rename(checkout)
                (checkout / ".git").mkdir()
                source_result = self.install("--source", str(checkout), "--dev")
                self.assertNotEqual(source_result.returncode, 0)
                if version.startswith("2.3."):
                    self.assertIn("unexpected workflow profiles guide", source_result.stderr)
                self.assertFalse(os.path.lexists(self.target))
                self.target.symlink_to(checkout, target_is_directory=True)
                for flags in ((), ("--uninstall",)):
                    self.assertIn("unexpected workflow profiles guide", self.install(*flags).stderr)
                    self.assertTrue(self.target.is_symlink())
                    self.assertEqual((checkout / PROFILES_GUIDE).read_bytes(), original)
                self.target.unlink()
                shutil.rmtree(checkout)

    def test_current_layout_requires_a_regular_nonempty_utf8_profiles_guide(self):
        guide = self.source / PROFILES_GUIDE
        original = guide.read_bytes()
        manifest = guide.parent / "protocol.md"
        for payload in (None, b"  \n", b"\xff", manifest):
            with self.subTest(payload=payload):
                guide.unlink()
                if isinstance(payload, Path):
                    guide.symlink_to(payload)
                elif payload is not None:
                    guide.write_bytes(payload)
                for flags in ((), ("--dev",)):
                    rejected = self.install(*flags)
                    self.assertNotEqual(rejected.returncode, 0)
                    self.assertFalse(os.path.lexists(self.target))
                if os.path.lexists(guide):
                    guide.unlink()
                guide.write_bytes(original)

        self.fixture_layout(self.target, "2.3.2", HOOK_PLUGIN_FILES)
        installed_manifest = (self.target / "plugin.json").read_bytes()
        for flags in ((), ("--dev",), ("--uninstall",)):
            rejected = self.install(*flags)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("workflow profiles guide", rejected.stderr)
            self.assertEqual((self.target / "plugin.json").read_bytes(), installed_manifest)
            self.assertFalse((self.target / PROFILES_GUIDE).exists())

    def test_older_layouts_reject_current_mcp_paths_and_case_aliases(self):
        for version, files, name in (
            ("2.2.6", HISTORICAL_PLUGIN_FILES, "mcp_config.json"),
            ("2.3.0", HOOK_PLUGIN_FILES, "MCP"),
            ("2.3.2", PROFILE_PLUGIN_FILES, "MCP_CONFIG.JSON"),
            ("2.3.3", PROFILE_PLUGIN_FILES, "mcp"),
        ):
            with self.subTest(version=version, name=name):
                self.fixture_layout(self.target, version, files)
                (self.target / name).write_text("unexpected fixture")
                self.assertIn("unexpected MCP App layout", self.install().stderr)
                checkout = self.base / "old development source"
                self.target.rename(checkout)
                self.target.symlink_to(checkout, target_is_directory=True)
                self.assertIn("unexpected MCP App layout", self.install("--uninstall").stderr)
                self.assertTrue(self.target.is_symlink())
                self.target.unlink()
                shutil.rmtree(checkout)

    def test_current_layout_rejects_malformed_mcp_payload(self):
        def replace(path, value):
            path.unlink()
            if isinstance(value, bytes):
                path.write_bytes(value)
            elif isinstance(value, Path):
                path.symlink_to(value)

        for relative, malformed in (
            ("mcp_config.json", b"not JSON"), ("mcp_config.json", b'{"mcpServers": {}}'),
            ("mcp/server.py", b" "), ("mcp/app.html", None), ("mcp/app.html", self.source / "README.md"),
        ):
            with self.subTest(file=relative, value=malformed):
                path = self.source / relative
                original = path.read_bytes()
                replace(path, malformed)
                self.assertNotEqual(self.install().returncode, 0)
                self.assertFalse(self.target.exists())
                if os.path.lexists(path):
                    path.unlink()
                path.write_bytes(original)
                self.fixture_layout(self.target, "2.5.0", PLUGIN_FILES)
                replace(self.target / relative, malformed)
                self.assertNotEqual(self.install().returncode, 0)
                self.assertNotEqual(self.install("--uninstall").returncode, 0)
                self.assertTrue(self.target.is_dir())
                shutil.rmtree(self.target)

    def test_copied_mcp_directory_rejects_source_and_cache_extras(self):
        self.assertEqual(self.install().returncode, 0)
        for name in ("ui", "__pycache__"):
            with self.subTest(name=name):
                extra = self.target / "mcp" / name
                extra.mkdir()
                self.assertIn("Unexpected or missing", self.install().stderr)
                self.assertIn("Unexpected or missing", self.install("--uninstall").stderr)
                extra.rmdir()

    def test_installer_rechecks_manifest_identity_during_validation_and_before_replacement(self):
        installer = _installer()
        self.fixture_layout(self.target, "2.2.6", HISTORICAL_PLUGIN_FILES)
        manifest = self.target / "plugin.json"
        original = manifest.read_bytes()
        tree = installer["read_tree"]

        def change_after_read(fd, allowed, path, **settings):
            yield from tree(fd, allowed, path, **settings)
            if path == Path():
                manifest.write_bytes(original + b"\n")

        with mock.patch.dict(installer, {"read_tree": change_after_read}):
            with self.assertRaisesRegex(ValueError, "manifest changed during layout validation"):
                installer["read_package"](self.target, exact=True, allow_previous=True)
        with installer["open_directory"](self.target.parent) as parent_fd:
            target_info = installer["target_info"](parent_fd)
            installed = installer["verify_target"](self.target.parent, parent_fd, target_info)
            manifest.write_bytes(original)
            with self.assertRaisesRegex(ValueError, "installed manifest changed"):
                installer["check_target"](self.target.parent, parent_fd, target_info, installed)
        self.assertEqual(manifest.read_bytes(), original)

    def test_installer_rejects_unexpected_or_linked_hook_entries(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        hook = self.target / HOOK_DIR / "guard.py"
        elsewhere = self.base / "retained-guard.py"
        missing = hook.read_bytes()
        extra = hook.parent / "unrecognized.py"
        extra.write_text("fixture", encoding="utf-8")
        self.assertNotEqual(self.install("--uninstall").returncode, 0)
        self.assertEqual(extra.read_text(encoding="utf-8"), "fixture")
        extra.unlink()
        hook.rename(elsewhere)
        for link in (hook.symlink_to, lambda target: os.link(target, hook)):
            link(elsewhere)
            self.assertNotEqual(self.install("--uninstall").returncode, 0)
            self.assertEqual(elsewhere.read_bytes(), missing)
            hook.unlink()
        elsewhere.rename(hook)
        self.assertEqual(self.install("--uninstall").returncode, 0)
        for name in ("guard.py", "unexpected.py"):
            path = self.source / HOOK_DIR / name
            if path.exists():
                path.unlink()
            else:
                path.write_text("fixture", encoding="utf-8")
            self.assertNotEqual(self.install().returncode, 0)
            self.assertNotEqual(self.install("--dev").returncode, 0)
            self.assertFalse(os.path.lexists(self.target))
            if path.exists():
                path.unlink()
            else:
                shutil.copyfile(ROOT / HOOK_DIR / name, path)

    def test_new_installer_rejects_an_old_source_before_replacing_copy(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        old_source = self.base / "previous"
        self.fixture_layout(old_source, "2.2.6", HISTORICAL_PLUGIN_FILES)
        denied = self.install("--source", str(old_source))
        self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(json.loads((self.target / "plugin.json").read_bytes())["version"], "2.8.5")

    def test_historical_installer_refuses_direct_copy_downgrade(self):
        previous = None
        for spec in (
            "v2.2.6:scripts/install.sh",
            f"{PREVIOUS_RELEASE}:scripts/install.sh",
            "629eb08476d1b433f4b6219f60cae0b811752be6",
        ):
            candidate = subprocess.run(["git", "show", spec], cwd=ROOT, capture_output=True)
            if candidate.returncode == 0 and candidate.stdout:
                previous = candidate
                break
        if previous is None:
            self.skipTest("The v2.2.6 installer blob is unavailable in this checkout")
        old_script = self.base / "historical-install.sh"
        old_script.write_bytes(previous.stdout)
        old_source = self.base / "previous"
        self.fixture_layout(old_source, "2.2.6", HISTORICAL_PLUGIN_FILES)

        def downgrade():
            return subprocess.run(["bash", str(old_script), "--source", str(old_source)],
                                  cwd=self.base, env=_isolated_env(self.home), capture_output=True, text=True, timeout=12)

        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        blocked = downgrade()
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("Unexpected or missing files", blocked.stderr)
        self.assertEqual(json.loads((self.target / "plugin.json").read_bytes())["version"], "2.8.5")
        self.assertEqual(self.install("--uninstall").returncode, 0)
        installed = downgrade()
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.assertEqual(json.loads((self.target / "plugin.json").read_bytes())["version"], "2.2.6")

    def test_dev_links_uninstall_and_honor_explicit_plugins_dir(self):
        explicit = self.base / "explicit plugins"
        from_env = self.base / "environment plugins"
        result = self.install("--plugins-dir", str(explicit), "--dev", ANTIGRAVITY_PLUGINS_DIR=str(from_env))
        self.assertEqual(result.returncode, 0, result.stderr)
        link = explicit / BRAND
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), self.source)
        for file in HOOK_FILES:
            self.assertTrue(stat.S_ISREG((link / file).lstat().st_mode))
            self.assertEqual((link / file).read_bytes(), (ROOT / file).read_bytes())
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse(from_env.exists())
        removed = self.install("--plugins-dir", str(explicit), "--uninstall")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue((self.source / "plugin.json").is_file())
        regular = self.install(ANTIGRAVITY_PLUGINS_DIR=str(from_env))
        self.assertEqual(regular.returncode, 0, regular.stderr)
        self.assertTrue((from_env / BRAND).is_dir())
        copy_profile = from_env / BRAND / PROFILE_TEMPLATE
        self.assertEqual(copy_profile.read_bytes(), (self.source / PROFILE_TEMPLATE).read_bytes())
        removed = self.install("--uninstall", ANTIGRAVITY_PLUGINS_DIR=str(from_env))
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(copy_profile.exists())
        self.assertFalse((from_env / BRAND).exists())

    def test_old_dev_link_upgrades_without_modifying_linked_checkout(self):
        old_source = self.base / "previous checkout"
        self.fixture_layout(old_source, "2.0.0", HISTORICAL_PLUGIN_FILES - {PROFILE_TEMPLATE})
        (old_source / ".git").mkdir()
        self.target.parent.mkdir(parents=True)
        self.target.symlink_to(old_source, target_is_directory=True)
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.target.is_symlink())
        self.assertIs(json.loads((self.target / "plugin.json").read_bytes())["disabled"], True)
        self.assertEqual(json.loads((old_source / "plugin.json").read_bytes())["version"], "2.0.0")
        self.assertFalse((old_source / HOOK_DIR).exists())

    def test_unknown_or_git_backed_targets_and_unsafe_sources_are_preserved(self):
        self.target.mkdir(parents=True)
        local = self.target / "ownership"
        local.write_bytes(b"keep existing data")
        (self.target / "plugin.json").write_text(json.dumps({"name": BRAND}))
        for flags in ((), ("--uninstall",), ("--dev",)):
            result = self.install(*flags)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(local.read_bytes(), b"keep existing data")
        alternate = self.base / "alternative plugins"
        logo = self.source / "assets" / "logo.svg"
        original = logo.read_bytes()
        other = self.base / "different asset"
        other.write_bytes(original)
        logo.unlink()
        logo.symlink_to(other)
        result = self.install("--plugins-dir", str(alternate))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(os.path.lexists(alternate / BRAND))
        logo.unlink()
        logo.write_bytes(original)
        valid = self.install("--plugins-dir", str(alternate))
        self.assertEqual(valid.returncode, 0, valid.stderr)
        selected = alternate / BRAND
        (selected / ".git").mkdir()
        for flags in ((), ("--uninstall",)):
            result = self.install("--plugins-dir", str(alternate), *flags)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue((selected / ".git").is_dir())
            self.assertEqual((selected / "assets" / "logo.svg").read_bytes(), original)


class SnapshotTests(unittest.TestCase):
    def test_optional_history_snapshot_limits_main_plus_wal_and_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            source = home / STATE_DB
            wal = source.with_name(source.name + "-wal")
            for path, size in ((source, 31 * 1024 * 1024), (wal, 1024 * 1024 + 1)):
                with path.open("wb") as stream:
                    stream.truncate(size)
            with (mock.patch.object(Path, "open", side_effect=AssertionError("oversize snapshot copied bytes")),
                  mock.patch.object(sqlite3, "connect", side_effect=AssertionError("oversize snapshot opened SQLite"))):
                self.assertIsNone(bridge._bounded_thread_history(home, "fixture"))

            with mock.patch.object(bridge, "_copy_sqlite_snapshot", return_value=False) as racing:
                self.assertIsNone(bridge._bounded_thread_history(home, "fixture"))
            racing.assert_called_once()
            self.assertEqual(racing.call_args.kwargs["byte_limit"], 32 * 1024 * 1024)
            self.assertFalse(racing.call_args.args[1].parent.exists())

    def test_wal_only_row_is_visible_through_private_read_only_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp).resolve()
            source = fixture / ("state # 数据." + "sqlite")
            with contextlib.closing(sqlite3.connect(source)) as writer:
                self.assertEqual(writer.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                writer.execute("PRAGMA wal_autocheckpoint=0")
                writer.execute("CREATE TABLE fixture(value INTEGER)")
                writer.commit()
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                writer.execute("INSERT INTO fixture VALUES (73)")
                writer.commit()
                main_only = fixture / "main-only.db"
                shutil.copyfile(source, main_only)
                with contextlib.closing(sqlite3.connect(
                    main_only.as_uri() + "?mode=ro&immutable=1", uri=True,
                )) as reader:
                    self.assertEqual(reader.execute("SELECT value FROM fixture").fetchall(), [])
                before = {path.name: path.read_bytes() for path in fixture.iterdir()}
                with mock.patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
                    with bridge.open_ro_sqlite_snapshot(source) as snapshot:
                        self.assertEqual(snapshot.execute("SELECT value FROM fixture").fetchall(), [(73,)])
                        self.assertEqual(snapshot.execute("PRAGMA query_only").fetchone(), (1,))
                        with self.assertRaises(sqlite3.OperationalError):
                            snapshot.execute("DELETE FROM fixture")
                        copy = Path(snapshot.execute("PRAGMA database_list").fetchone()[2])
                        private = copy.parent
                        self.assertNotEqual(private, fixture)
                        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
                    self.assertEqual(connect.call_count, 1)
                    uri = urlsplit(connect.call_args.args[0])
                    self.assertEqual(uri.scheme, "file")
                    self.assertEqual(uri.query, "mode=ro")
                    self.assertEqual(Path(unquote(uri.path)).resolve(), copy.resolve())
                    self.assertIs(connect.call_args.kwargs["uri"], True)
                self.assertFalse(private.exists())
                self.assertEqual({path.name: path.read_bytes() for path in fixture.iterdir()}, before)

    def test_snapshot_busy_retries_three_times_and_private_copies_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            source = directory / STATE_DB
            source.touch()
            attempts = []

            def unstable(_source, target):
                self.assertEqual(_source, source)
                attempts.append(target.parent)
                return False

            with mock.patch.object(bridge, "_copy_sqlite_snapshot", side_effect=unstable):
                with self.assertRaises(bridge.SQLiteSnapshotError) as captured:
                    with bridge.open_ro_sqlite_snapshot(source):
                        self.fail("An unstable snapshot was opened")
            self.assertEqual(captured.exception.code, "snapshot_busy")
            self.assertEqual(len(attempts), 3)
            self.assertTrue(all(not path.exists() for path in attempts))
            self.assertEqual(list(directory.iterdir()), [source])

    def test_snapshot_accepts_the_stable_zero_header_of_a_committed_persist_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "stable-persist.db"
            with contextlib.closing(sqlite3.connect(source)) as writer:
                self.assertEqual(writer.execute("PRAGMA journal_mode=PERSIST").fetchone()[0], "persist")
                writer.execute("CREATE TABLE fixture(value INTEGER)")
                writer.execute("INSERT INTO fixture VALUES (73)")
                writer.commit()
                journal = source.with_name(source.name + "-journal")
                original = journal.read_bytes()
                self.assertGreater(len(original), 28)
                self.assertEqual(original[:28], bytes(28))
                with bridge.open_ro_sqlite_snapshot(source) as snapshot:
                    self.assertEqual(snapshot.execute("SELECT value FROM fixture").fetchall(), [(73,)])
                self.assertEqual(journal.read_bytes(), original)

    def test_snapshot_refuses_an_open_rollback_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "rollback.db"
            with contextlib.closing(sqlite3.connect(source)) as writer:
                writer.execute("PRAGMA journal_mode=DELETE")
                writer.execute("CREATE TABLE fixture(value INTEGER)")
                writer.execute("INSERT INTO fixture VALUES (73)")
                writer.commit()
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE fixture SET value = 74")
                journal = source.with_name(source.name + "-journal")
                self.assertGreater(journal.stat().st_size, 0)
                with self.assertRaises(bridge.SQLiteSnapshotError) as captured:
                    with bridge.open_ro_sqlite_snapshot(source):
                        self.fail("An active rollback journal was ignored")
                self.assertEqual(captured.exception.code, "snapshot_busy")
                writer.rollback()
                with bridge.open_ro_sqlite_snapshot(source) as snapshot:
                    self.assertEqual(snapshot.execute("SELECT value FROM fixture").fetchall(), [(73,)])

    def test_snapshot_distinguishes_missing_corrupt_and_unsafe_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            absent = directory / "missing.db"
            malformed = directory / "malformed.db"
            malformed.write_bytes(b"malformed SQLite fixture")
            linked = directory / "linked.db"
            linked.symlink_to(malformed)
            for source, code in ((absent, "missing"), (malformed, "corrupt"), (linked, "unreadable")):
                with self.subTest(code=code):
                    with self.assertRaises(bridge.SQLiteSnapshotError) as captured:
                        with bridge.open_ro_sqlite_snapshot(source) as snapshot:
                            snapshot.execute("SELECT name FROM sqlite_schema").fetchall()
                    self.assertEqual(captured.exception.code, code)


BUNDLED_CLI = Path("Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
ALTERNATE_CLI = Path("Contents/Resources/codex")


def _write_fixture_cli(path, *, version="0.180.0", queue=True, app=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    queue_usage = "Usage: codex queue --thread <THREAD> --message <TEXT>" if queue else "Usage: codex queue --thread-plan --message-file"
    app_usage = "Usage: codex app [PATH]" if app else "Unknown command: app"
    path.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  '--version') printf '%s\\n' 'codex-cli {version}' ;;\n"
        f"  'queue --help') printf '%s\\n' '{queue_usage}' ;;\n"
        f"  'app --help') printf '%s\\n' '{app_usage}' ;;\n"
        "  *) exit 9 ;;\n"
        "esac\n", encoding="utf-8",
    )
    path.chmod(0o700)
    return path


class DoctorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.codex = self.home / ".codex"
        self.codex.mkdir(parents=True)
        self.runtime = self.base / "not yet created"
        self.bin = self.base / "path-bin"
        self.bin.mkdir()
        lsof = self.bin / "lsof"
        lsof.write_text("#!/bin/sh\nexit 0\n")
        lsof.chmod(0o700)
        self.apps = (self.base / "ChatGPT.app", self.base / "Codex.app")

    def environment(self, **extra):
        return _isolated_env(
            self.home, PATH=str(self.bin), CODEX_DESKTOP_BRIDGE_HOME=str(self.runtime), **extra,
        )

    def seed_state(self, *, project_schema=True):
        with contextlib.closing(sqlite3.connect(self.codex / STATE_DB)) as connection:
            project_id = ", project_id TEXT" if project_schema else ""
            connection.execute(
                "CREATE TABLE threads (id TEXT, name TEXT, title TEXT, rollout_path TEXT, updated_at INTEGER, "
                "originator TEXT, source TEXT, cwd TEXT, first_user_message TEXT, archived INTEGER"
                + project_id + ")"
            )
            if project_schema:
                connection.execute("CREATE TABLE projects (id TEXT, name TEXT, position INTEGER)")
                connection.execute("CREATE TABLE project_roots (project_id TEXT, path TEXT, position INTEGER)")
            else:
                connection.execute("CREATE TABLE projects (label TEXT)")
                connection.execute("CREATE TABLE project_roots (root TEXT)")
            connection.commit()

    def seed_queue(self):
        with contextlib.closing(sqlite3.connect(self.codex / QUEUE_DB)) as connection:
            connection.execute(
                "CREATE TABLE queued_items (id TEXT, thread_id TEXT, queue_order INTEGER, "
                "created_at_ms INTEGER, payload_json TEXT)"
            )
            connection.commit()

    def doctor(self, *, runtime=None, codex_home=None, **extra):
        args = ["--codex-home", str(codex_home or self.codex), "--bridges-dir", str(runtime or self.runtime)]
        out, err = io.StringIO(), io.StringIO()
        real_probe_cli = bridge._probe_cli_output

        def probe_cli_with_headroom(binary, probe_args, scratch, *, timeout=2.0):
            return real_probe_cli(binary, probe_args, scratch, timeout=max(timeout, 8.0))

        with (
            mock.patch.dict(os.environ, self.environment(**extra), clear=True),
            mock.patch.object(bridge, "DEFAULT_CODEX_HOME", self.codex),
            mock.patch.object(bridge, "DESKTOP_APP_BUNDLES", self.apps),
            mock.patch.object(bridge, "_probe_cli_output", side_effect=probe_cli_with_headroom),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = bridge.main([*args, "doctor", "--json"])
        self.assertEqual(err.getvalue(), "")
        result = json.loads(out.getvalue())
        self.assertEqual(set(result), {"checks", "ready_for", "exit_code", "plugin_version", "default_model",
                                       "selected_cli_source", "selected_cli_version", "hooks_outdated"})
        self.assertEqual(result["plugin_version"], bridge.BRIDGE_VERSION)
        self.assertIsInstance(result["ready_for"]["direct_self_archive"], bool)
        self.assertEqual(result["exit_code"], code)
        self.assertIn(code, (0, 1))
        for check in result["checks"]:
            self.assertEqual(set(check), {"id", "status", "component", "detail", "hint"})
            self.assertIn(check["status"], ("ok", "warning", "error"))
        checks = {check["id"]: check for check in result["checks"]}
        self.assertEqual(len(checks), len(result["checks"]))
        return result, checks

    def test_explicit_legacy_bundle_and_path_precedence_with_containment(self):
        primary = _write_fixture_cli(self.apps[0] / BUNDLED_CLI)
        other_in_primary = _write_fixture_cli(self.apps[0] / ALTERNATE_CLI)
        secondary = _write_fixture_cli(self.apps[1] / BUNDLED_CLI)
        fallback = _write_fixture_cli(self.bin / "codex")
        legacy = _write_fixture_cli(self.base / "legacy-codex")
        explicit = _write_fixture_cli(self.base / "explicit-codex")
        with mock.patch.object(bridge, "DESKTOP_APP_BUNDLES", self.apps):
            cases = (
                ({"CODEX_BIN": str(explicit), "CODEX_BRIDGE_BIN": str(legacy)}, explicit),
                ({"CODEX_BRIDGE_BIN": str(legacy)}, legacy),
                ({}, primary),
            )
            for env, expected in cases:
                with self.subTest(selected=expected.name), mock.patch.dict(os.environ, self.environment(**env), clear=True):
                    self.assertEqual(Path(bridge.find_codex_binary()), expected)
            explicit.chmod(0o600)
            with mock.patch.dict(os.environ, self.environment(CODEX_BIN=str(explicit)), clear=True):
                with self.assertRaisesRegex((ValueError, RuntimeError, OSError), "CODEX_BIN"):
                    bridge.find_codex_binary()
            primary.unlink()
            primary.symlink_to(fallback)
            with mock.patch.dict(os.environ, self.environment(), clear=True):
                self.assertEqual(Path(bridge.find_codex_binary()), other_in_primary)
                other_in_primary.unlink()
                self.assertEqual(Path(bridge.find_codex_binary()), secondary)
                secondary.unlink()
                self.assertEqual(Path(bridge.find_codex_binary()), fallback)

    def test_doctor_success_is_read_only_and_warns_about_stale_path(self):
        _write_fixture_cli(self.apps[0] / BUNDLED_CLI, version="0.180.0")
        _write_fixture_cli(self.bin / "codex", version="0.180.0-alpha.3")
        self.seed_state()
        self.seed_queue()
        before = {path.name: path.read_bytes() for path in self.codex.iterdir()}
        result, checks = self.doctor()
        self.assertEqual((result["selected_cli_source"], result["selected_cli_version"]), ("desktop_bundle", "0.180.0"))
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["hooks_outdated"], [])
        self.assertNotIn("hooks_outdated", checks)
        self.assertTrue(result["ready_for"]["dispatch"])
        self.assertTrue(result["ready_for"]["projects"])
        self.assertTrue(result["ready_for"]["new_task"])
        for name in ("state_db", "state_threads", "state_projects", "state_project_roots", "state_threads_project_id",
                     "state_threads_cwd", "queue_db", "queue_capability", "app_capability", "runtime_root"):
            self.assertEqual(checks[name]["status"], "ok", checks[name])
        self.assertEqual(checks["path_cli"]["status"], "warning")
        self.assertTrue(checks["path_cli"]["hint"])
        self.assertFalse(self.runtime.exists())
        self.assertEqual({path.name: path.read_bytes() for path in self.codex.iterdir()}, before)

    def test_doctor_hook_drift_and_stale_badges_leave_readiness_and_files_unchanged(self):
        _write_fixture_cli(self.apps[0] / BUNDLED_CLI)
        self.seed_state()
        self.seed_queue()
        baseline, _ = self.doctor()
        guard = self.codex / "guard.py"
        guard.write_text("# Earlier fixture copy")
        config = self.codex / "hooks.json"
        config.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [
            {"type": "command", "command": shlex.join(["python3", str(guard)])},
        ]}]}}))
        folder = self.runtime / ".sidebar_badges"
        folder.mkdir(parents=True)
        lease = folder / ("a" * 64 + ".json")
        lease.write_text("{}")
        before = {path: path.read_bytes() for path in (guard, config, lease)}
        current, checks = self.doctor()
        self.assertEqual(current["ready_for"], baseline["ready_for"])
        self.assertEqual(current["exit_code"], baseline["exit_code"])
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        self.assertEqual(list(folder.iterdir()), [lease])
        self.assertEqual(current["hooks_outdated"][0]["status"], "outdated")
        self.assertEqual(checks["hooks_outdated"]["status"], "warning")
        self.assertEqual(checks["sidebar_badges"]["status"], "warning")
        self.assertIn("reconcile --all --apply", checks["sidebar_badges"]["hint"])

    def test_doctor_reports_catalog_columns_without_advertising_deferred_commands(self):
        _write_fixture_cli(self.bin / "codex")
        self.seed_state()
        self.seed_queue()
        result, checks = self.doctor()
        self.assertEqual(result["selected_cli_source"], "path")
        self.assertIn(checks["desktop_bundle"]["status"], ("warning", "error"))
        for name in ("state_projects", "state_project_roots", "state_threads_project_id", "app_capability"):
            self.assertEqual(checks[name]["status"], "ok")
        self.assertTrue(result["ready_for"]["projects"])
        self.assertFalse(result["ready_for"]["new_task"])

    def test_doctor_reports_invalid_override_missing_queue_and_missing_schema(self):
        good = _write_fixture_cli(self.apps[0] / BUNDLED_CLI)
        bad = _write_fixture_cli(self.base / "old-codex", queue=False, app=False)
        self.seed_state(project_schema=False)
        result, checks = self.doctor(CODEX_BIN=str(bad))
        self.assertEqual(result["exit_code"], 1)
        self.assertFalse(result["ready_for"]["dispatch"])
        self.assertFalse(result["ready_for"]["projects"])
        self.assertNotEqual(checks["queue_capability"]["status"], "ok")
        self.assertNotEqual(checks["app_capability"]["status"], "ok")
        self.assertNotEqual(checks["state_projects"]["status"], "ok")
        self.assertNotEqual(checks["state_threads_project_id"]["status"], "ok")
        self.assertEqual(checks["state_threads_cwd"]["status"], "ok")
        result, checks = self.doctor(CODEX_BIN=str(self.base / "missing-executable"))
        self.assertIsNone(result["selected_cli_source"])
        self.assertIsNone(result["selected_cli_version"])
        self.assertEqual(result["exit_code"], 1)
        self.assertFalse(result["ready_for"]["dispatch"])
        self.assertEqual(checks["codex_cli"]["status"], "error")
        result, checks = self.doctor(CODEX_BRIDGE_BIN=str(good))
        self.assertEqual(result["selected_cli_source"], "env")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["hooks_outdated"], [])
        self.assertNotIn("hooks_outdated", checks)
        self.assertTrue(result["ready_for"]["dispatch"])
        self.assertIn("CODEX_BRIDGE_BIN", checks["codex_cli"]["detail"] + checks["codex_cli"]["hint"])
        self.assertFalse(self.runtime.exists())

    def test_selected_feature_probe_is_isolated_and_keeps_cli_probe_cache(self):
        desktop = _write_fixture_cli(self.apps[0] / BUNDLED_CLI, version="0.180.0-alpha.4.1")
        path = _write_fixture_cli(self.bin / "codex", version="0.166.0")
        override = _write_fixture_cli(self.base / "override", version="0.171.0")
        self.seed_state()
        self.seed_queue()
        real_probe = bridge._bounded_probe_stdout
        calls = []
        feature_data = b"background_paginated_rollout_migration\tunder development false\nlocal_thread_store_compression stable true\n"

        def probe(argv, timeout, limit, *, cwd=None, env=None):
            calls.append(argv)
            if argv[-2:] != ["features", "list"]:
                return real_probe(argv, timeout, limit, cwd=cwd, env=env)
            self.assertEqual(argv[0:2], ["/usr/bin/sandbox-exec", "-p"])
            self.assertIn("(deny file-write*) (deny network*)", argv[2])
            self.assertEqual((timeout, limit), (2.0, 64 * 1024))
            self.assertEqual((env["HOME"], env["CODEX_HOME"], env["LC_ALL"]), (cwd, cwd, "C"))
            self.assertNotEqual(cwd, str(self.codex))
            self.assertFalse(list(Path(cwd).iterdir()))
            if argv[3] == str(override):
                raise bridge._UnverifiedProbeCleanup("fixture survivor")
            return feature_data

        with mock.patch.object(bridge, "_bounded_probe_stdout", side_effect=probe):
            for env, selected, version, source, expected_count in (
                ({}, desktop, "0.180.0-alpha.4.1", "desktop_bundle", 8),
                ({"CODEX_BIN": str(override), "CODEX_BRIDGE_BIN": str(path)}, override, "0.171.0", "env", 12),
                ({"CODEX_BIN": str(path)}, path, "0.166.0", "env", 8),
            ):
                with self.subTest(source=source, version=version):
                    calls.clear()
                    result, checks = self.doctor(**env)
                    self.assertEqual((result["selected_cli_source"], result["selected_cli_version"]), (source, version))
                    self.assertEqual(checks["codex_version"]["detail"], version)
                    features = [argv for argv in calls if argv[-2:] == ["features", "list"]]
                    self.assertEqual([argv[3] for argv in features], [str(selected)])
                    self.assertEqual(len(calls), expected_count + 1)
                    self.assertIn([str(selected), "app-server", "--help"], calls)
                    self.assertIn([str(selected), "queue", "--help"], calls)
                    self.assertNotIn("process_cleanup", checks)
                    self.assertTrue(result["ready_for"]["dispatch"])
                    storage = checks["rollout_storage_features"]
                    self.assertEqual((storage["component"], storage["status"]), ("rollout", "warning"))
                    if selected == override:
                        self.assertEqual(storage["detail"], "Rollout storage feature settings could not be fully checked.")
                    else:
                        self.assertEqual(storage["detail"],
                                         "Rollout storage feature enabled in checked evidence: local_thread_store_compression.")
            (self.codex / "config.toml").write_text(
                "[features]\n" + "\n".join(flag + "=false" for flag in bridge.ROLLOUT_STORAGE_FLAGS),
            )
            _, checks = self.doctor(CODEX_BIN=str(override))
            self.assertEqual(checks["rollout_storage_features"]["detail"],
                             "Rollout storage feature settings could not be fully checked.")

    def test_codex_less_and_unparseable_version_preserve_selected_source_contract(self):
        result, checks = self.doctor()
        self.assertEqual((result["selected_cli_source"], result["selected_cli_version"]), (None, None))
        self.assertEqual((result["exit_code"], checks["codex_cli"]["status"]), (1, "error"))
        cli = _write_fixture_cli(self.bin / "codex", version="fixture")
        result, checks = self.doctor(CODEX_BIN=str(cli))
        self.assertEqual((result["selected_cli_source"], result["selected_cli_version"]), ("env", None))
        self.assertEqual(checks["codex_version"]["status"], "warning")

    def test_rollout_features_config_and_strict_python_310_fallback(self):
        migration, compression = bridge.ROLLOUT_STORAGE_FLAGS
        config = self.codex / "config.toml"
        both_disabled = f"{migration}\tunder development false\n{compression} stable false\n".encode()
        self.assertEqual(bridge._parse_rollout_features(both_disabled), {migration: False, compression: False})
        native = b"multi_agent_v2 stable false\nmulti_agent_v2_dynamic_tools stable true\n"
        self.assertEqual(bridge._parse_rollout_features(native), {"multi_agent_v2": False})
        self.assertEqual(bridge._parse_rollout_features(native + b"multi_agent_v2 stable true\n"), {})
        bad = f"{migration} invented-stage true\n{compression} stable true\n{compression} stable false\n".encode()
        self.assertEqual(bridge._parse_rollout_features(bad), {})
        for parser in (bridge.tomllib, None):
            with mock.patch.object(bridge, "tomllib", parser):
                for contents, expected in (
                    (f"[features]\n{migration}=false\n{compression}=false", "ok"),
                    (f'features."{migration}"=false\nfeatures.{compression}=false', "ok"),
                    (f'features = {{ "{migration}" = false, {compression} = false }}', "ok"),
                    (f"[profiles.fixture.features]\n{migration}=true\n{compression}=true", "unknown"),
                    (f"notes = '''\n[features]\n{compression}=true\n'''", "unknown"),
                    (f"features = {{ {migration} = false, {compression} = true }}", "enabled"),
                    (f'features = {{ {migration} = false, {compression} = "true" }}', "unknown"),
                    (f"[features]\n{compression}=true\n{compression}=false", "unknown"),
                    (f"features.{compression}=true\n[features]\n{migration}=false", "unknown"),
                    (f"[features.{compression}]\n[features]\n{compression}=true", "unknown"),
                    (f"[[features]]\n{compression}=true", "unknown"),
                ):
                    with self.subTest(fallback=parser is None, contents=contents):
                        config.write_text(contents)
                        _, checks = self.doctor()
                        storage = checks["rollout_storage_features"]
                        self.assertEqual(storage["status"], "ok" if expected == "ok" else "warning")
                        if expected == "enabled":
                            self.assertIn(f"evidence: {compression}.", storage["detail"])
                        if expected == "unknown":
                            self.assertEqual(storage["detail"], "Rollout storage feature settings could not be fully checked.")
        config.write_text(f"[features]\n{compression}=false\n{migration}=false")
        linked = config.with_suffix(".backup")
        os.link(config, linked)
        self.assertIsNone(bridge._root_codex_config(self.codex))
        config.unlink()
        config.symlink_to(linked)
        self.assertIsNone(bridge._root_codex_config(self.codex))
        config.unlink()
        with config.open("wb") as stream:
            stream.truncate(1024 * 1024 + 1)
        self.assertIsNone(bridge._root_codex_config(self.codex))

    def test_compressed_sampling_bounds_and_safe_paths(self):
        today = dt.date(2040, 1, 3)
        recent = self.codex / "sessions" / "2040" / "01" / "01"
        recent.mkdir(parents=True)
        archive = self.codex / "archived_sessions"
        archive.mkdir()
        compressed = recent / "rollout-fixture.jsonl.zst"
        twin = compressed.with_suffix("")
        outside = self.base / "outside"
        outside.touch()

        def check(status, detail):
            item = self.doctor()[1]["compressed_rollout_artifacts"]
            self.assertEqual(item["status"], status)
            self.assertIn(detail, item["detail"])

        with mock.patch.object(bridge, "_watch_dates", return_value=(today + dt.timedelta(days=1), today)):
            check("ok", "No compressed rollouts")
            for index in range(128):
                (archive / f"rollout-{index}.jsonl.zst").touch()
            with mock.patch.object(bridge, "_readable_rollout_file", wraps=bridge._readable_rollout_file) as opened:
                check("ok", "archived_sessions/")
                self.assertEqual(opened.call_count, 1)
            compressed.touch()
            check("warning", "compressed_only")
            for magic in ("28b52ffd2000010000", "502a4d1800000000"):
                twin.write_bytes(bytes.fromhex(magic))
                check("warning", "compressed_only")
            twin.write_text("{}\n")
            check("ok", "plain_with_compressed_twin")
            for path in (twin, compressed):
                detail = "compressed_only" if path == twin else "incomplete"
                path.unlink()
                path.symlink_to(outside)
                check("warning", detail)
                path.unlink()
                os.mkfifo(path)
                check("warning", detail)
                path.unlink()
                path.touch()
            for index in range(126):
                (recent / str(index)).touch()
            check("warning", "incomplete")
            with mock.patch.object(bridge.time, "monotonic", side_effect=(0.0, 0.26)):
                self.assertTrue(bridge._compressed_rollout_sample(self.codex).incomplete)

    def test_doctor_cold_compression_uses_one_snapshot_and_activity_age(self):
        self.seed_state()
        history = self.codex / HISTORY_DB
        history.write_bytes(b"SQLite format 3\x00")
        now = 1900000000
        cutoff = now - 7 * 86400
        flags = dict.fromkeys(bridge.ROLLOUT_STORAGE_FLAGS, False)
        folder = self.codex / "sessions" / "2000" / "01" / "01"
        folder.mkdir(parents=True)
        paths = [folder / f"rollout-{i}.jsonl" for i in range(32)]
        frame = bytes.fromhex("28b52ffd2000010000")

        def check(paged, compressed):
            with (mock.patch.object(bridge, "_probe_rollout_features", return_value=flags),
                  mock.patch.object(bridge.time, "time", return_value=now),
                  mock.patch.object(bridge, "open_ro_sqlite_snapshot", wraps=bridge.open_ro_sqlite_snapshot) as opened):
                checks = self.doctor()[1]
                self.assertEqual(sum(c.args[0] == self.codex / STATE_DB for c in opened.call_args_list), 1)
                self.assertEqual(checks["compressed_rollout_artifacts"]["status"], compressed)
                self.assertEqual(checks["paginated_thread_history"]["status"], paged)
                return checks["paginated_thread_history"]["detail"]

        with contextlib.closing(sqlite3.connect(self.codex / STATE_DB)) as db:
            db.executemany("INSERT INTO threads(id, rollout_path, archived, updated_at) VALUES (?, ?, 0, ?)",
                           [(str(i), str(path), cutoff) for i, path in enumerate(paths)])
            db.commit()
            for i, path in enumerate(paths):
                if i < 19:
                    path.touch()
                else:
                    path.with_suffix(".jsonl.zst").write_bytes(frame)
            detail = check("ok", "ok")
            self.assertIn("19/32", detail)
            self.assertIn("13 cold-compressed", detail)
            last = paths[-1].with_suffix(".jsonl.zst")
            last.unlink()
            check("warning", "ok")
            last.write_bytes(b"bad")
            check("warning", "ok")
            last.write_bytes(frame)
            db.execute("UPDATE threads SET updated_at=? WHERE id='31'", (cutoff + 1,))
            db.commit()
            check("warning", "warning")
            history.unlink()
            check("ok", "warning")
            history.write_bytes(b"SQLite format 3\x00")
            db.execute("UPDATE threads SET updated_at=NULL WHERE id='31'")
            db.commit()
            os.utime(last, (now, now))
            check("warning", "warning")
            os.utime(last, (cutoff, cutoff))
            check("ok", "ok")
            for path in paths[:19]:
                path.unlink()
                path.with_suffix(".jsonl.zst").write_bytes(frame)
            check("warning", "ok")

    def test_doctor_compression_exact_seven_day_mtime_boundary(self):
        today = dt.date(2040, 1, 8)
        folder = self.codex / "sessions" / "2040" / "01" / "01"
        folder.mkdir(parents=True)
        path = folder / "rollout-boundary.jsonl.zst"
        path.write_bytes(bytes.fromhex("28b52ffd2000010000"))
        cutoff = 1900000000 - 604800
        with (mock.patch.object(bridge, "_watch_dates", return_value=(today,)),
              mock.patch.object(bridge.time, "time", return_value=1900000000)):
            for stamp, status in ((cutoff, "ok"), (cutoff + 1, "warning")):
                os.utime(path, (stamp, stamp))
                self.assertEqual(self.doctor()[1]["compressed_rollout_artifacts"]["status"], status)

    def test_paginated_plaintext_sample_reuses_state_snapshot_and_fails_closed(self):
        home = self.codex
        (home / HISTORY_DB).write_bytes(b"SQLite format 3\x00")
        flags = dict.fromkeys(bridge.ROLLOUT_STORAGE_FLAGS, False)
        plain = home / "rollout-test.jsonl"
        plain.touch()

        def check(expected="warning", defaults=flags, **env):
            with (mock.patch.object(bridge, "_probe_rollout_features", return_value=defaults),
                  mock.patch.object(bridge, "open_ro_sqlite_snapshot", wraps=bridge.open_ro_sqlite_snapshot) as opened):
                item = self.doctor(**env)[1]["paginated_thread_history"]
                self.assertEqual(sum(call.args[0] == home / STATE_DB for call in opened.call_args_list), 1)
                self.assertEqual(item["status"], expected)
                if expected == "ok":
                    self.assertIn("paginated_with_plaintext", item["detail"])
                    self.assertIn("32", item["detail"])
                else:
                    self.assertTrue(item["hint"])

        check()  # no state database
        self.seed_state()
        check()  # no active rows
        with contextlib.closing(sqlite3.connect(home / STATE_DB)) as db:
            db.executemany("INSERT INTO threads(id, rollout_path, archived, updated_at) VALUES (?, ?, ?, ?)",
                           [(str(n), str(plain), 0, n) for n in range(1, 33)] +
                           [("old", None, 0, 0), ("archived", None, 1, 40)])
            db.commit()
            for magic in ("28b52ffd2000010000", "5f2a4d1800000000"):
                plain.write_bytes(bytes.fromhex(magic))
                check()
            plain.write_text("{}\n")
            check("ok")
            check(CODEX_SQLITE_HOME=str(self.base))
            check(defaults={**flags, "background_paginated_rollout_migration": True})
            config = home / "config.toml"
            config.write_text("[features]\n" + "\n".join(flag + "=false" for flag in flags))
            check(defaults={})
            config.write_text("[features]\nbackground_paginated_rollout_migration=true")
            check()
            config.write_text("[features broken")
            check()
            config.unlink()
            with mock.patch.object(bridge, "_paginated_artifact_sample", return_value=(True, True)):
                check()
            outside = self.base / "elsewhere.jsonl"
            outside.touch()
            link = home / "linked.jsonl"
            link.symlink_to(plain)
            folder = home / "linked"
            folder.symlink_to(home)
            fifo = home / "fifo.jsonl"
            os.mkfifo(fifo)
            compressed = home / "rollout-test.jsonl.zst"
            compressed.touch()
            for invalid in (None, outside, home / "missing.jsonl", compressed, link, folder / plain.name,
                            home / ".." / outside.name, fifo):
                with self.subTest(invalid=invalid):
                    db.execute("UPDATE threads SET rollout_path = ? WHERE id = '1'",
                               (str(invalid) if invalid else None,))
                    db.commit()
                    check()
            db.execute("DROP TABLE threads")
            db.execute("CREATE TABLE threads (rollout_path TEXT, archived INTEGER, updated_at INTEGER)")
            db.execute("INSERT INTO threads VALUES (?, 0, 1)", (str(plain),))
            db.commit()
            check()

    def test_paginated_artifact_headers_and_alternate_sqlite_home(self):
        history = self.codex / HISTORY_DB
        wal = history.with_name(history.name + "-wal")
        shm = history.with_name(history.name + "-shm")
        _, checks = self.doctor()
        self.assertEqual(checks["paginated_thread_history"]["status"], "ok")
        for location in ("env", "config", "shm", "invalid-header", "symlink"):
            with self.subTest(location=location):
                extra = {}
                if location == "env":
                    extra["CODEX_SQLITE_HOME"] = str(self.base)
                elif location == "config":
                    (self.codex / "config.toml").write_text(f"sqlite_home = {json.dumps(str(self.base))}")
                elif location == "shm":
                    shm.touch()
                elif location == "symlink":
                    history.symlink_to(shm)
                else:
                    history.write_bytes(b"not a database")
                _, checks = self.doctor(**extra)
                self.assertEqual(checks["paginated_thread_history"]["detail"],
                                 "Paginated history database artifact checks were incomplete.")
                history.unlink(missing_ok=True)
        for path, magic in ((wal, b"\x37\x7f\x06\x82"), (wal, b"\x37\x7f\x06\x83"), (history, b"SQLite format 3\x00")):
            path.write_bytes(magic)
            _, checks = self.doctor(CODEX_SQLITE_HOME=str(self.base))
            self.assertEqual(checks["paginated_thread_history"]["detail"],
                             "Paginated history database artifacts were found at the checked Codex home paths.")
            path.unlink()

    def test_rollout_artifact_warnings_preserve_readiness_and_success(self):
        _write_fixture_cli(self.apps[0] / BUNDLED_CLI)
        self.seed_state()
        self.seed_queue()
        baseline, _ = self.doctor()
        (self.codex / "config.toml").write_text("[features]\nbackground_paginated_rollout_migration = true\n")
        (self.codex / HISTORY_DB).write_bytes(b"SQLite format 3\x00")
        archive = self.codex / "archived_sessions"
        archive.mkdir()
        (archive / "rollout-fixture.jsonl.zst").touch()
        diagnosed, checks = self.doctor()
        self.assertEqual((baseline["exit_code"], diagnosed["exit_code"]), (0, 0))
        self.assertEqual(diagnosed["ready_for"], baseline["ready_for"])
        self.assertEqual(checks["compressed_rollout_artifacts"]["status"], "ok")
        self.assertIn("archived_sessions/", checks["compressed_rollout_artifacts"]["detail"])
        for name in ("rollout_storage_features", "paginated_thread_history"):
            self.assertEqual((checks[name]["status"], checks[name]["component"]), ("warning", "rollout"))

    def test_doctor_keeps_json_on_corrupt_database_and_unsafe_runtime_root(self):
        _write_fixture_cli(self.apps[0] / BUNDLED_CLI)
        (self.codex / STATE_DB).write_bytes(b"corrupt synthetic database")
        unsafe = self.base / "repository"
        unsafe.mkdir()
        (unsafe / ".git").mkdir()
        destination = unsafe / "state"
        result, checks = self.doctor(runtime=destination)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(checks["state_db"]["status"], "error")
        self.assertIn("corrupt", checks["state_db"]["detail"].lower())
        self.assertEqual(checks["runtime_root"]["status"], "error")
        self.assertFalse(destination.exists())
        self.assertFalse(self.runtime.exists())


    def test_doctor_json_survives_an_unusable_codex_home(self):
        _write_fixture_cli(self.apps[0] / BUNDLED_CLI)
        unusable = self.base / "loop"
        unusable.symlink_to(unusable)
        result, checks = self.doctor(codex_home=unusable)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(checks["state_db"]["status"], "error")
        self.assertEqual(checks["queue_db"]["status"], "error")
        self.assertFalse(self.runtime.exists())


if __name__ == "__main__":
    unittest.main()

"""Load the native skill sources under their installed Python package name."""

import atexit
from contextlib import redirect_stderr, redirect_stdout
from functools import lru_cache
import importlib
from importlib.machinery import SourcelessFileLoader
import importlib.util
import io
import os
import py_compile
import stat
import sys
import tempfile
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = ROOT / "skills" / "codex-desktop-bridge"
PACKAGE_NAME = "codex_desktop_bridge"
BRIDGE = PACKAGE_DIR / "bridge.py"


@lru_cache(maxsize=1)
def supplied_bytecode():
    value = os.environ.get("CODEX_BRIDGE_TEST_PYC")
    if not value:
        return None
    try:
        path = Path(value)
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with path.open("rb") as stream:
            header = stream.read(16)
        if header == importlib.util.MAGIC_NUMBER + b"\x03\0\0\0" + importlib.util.source_hash(BRIDGE.read_bytes()):
            SourcelessFileLoader("bridge", str(path)).get_code("bridge")
            return path.resolve()
    except (OSError, ImportError, EOFError, ValueError):
        pass
    return None


@lru_cache(maxsize=1)
def cached_cli():
    scratch = tempfile.TemporaryDirectory(prefix="bridge-test-cli-")
    atexit.register(scratch.cleanup)
    layout = Path(scratch.name)
    bytecode = supplied_bytecode()
    if bytecode is None:
        bytecode = layout / "bridge.pyc"
        py_compile.compile(str(BRIDGE), cfile=str(bytecode), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
        bytecode.chmod(0o400)
    prelude = (
        "import sys\n"
        "from importlib import machinery, util\n"
        f'loader = machinery.SourcelessFileLoader("bridge", {str(bytecode)!r})\n'
        f'spec = util.spec_from_file_location("bridge", {str(BRIDGE)!r}, loader=loader)\n'
        "bridge = util.module_from_spec(spec)\n"
        'sys.modules["bridge"] = bridge\n'
        "loader.exec_module(bridge)\n"
        f"sys.argv[0] = {str(BRIDGE)!r}\n"
    )
    shim = layout / "skills" / PACKAGE_DIR.name / "bridge.py"
    shim.parent.mkdir(parents=True)
    shim.write_text(prelude + "raise SystemExit(bridge.main())\n", encoding="utf-8")
    return shim, prelude


def invoke_bridge(args, *, cwd, env, capture_exit=False):
    """Run a synchronous fixture command with subprocess-shaped process state."""
    out, err = io.StringIO(), io.StringIO()
    previous = Path.cwd()
    with (mock.patch.dict(os.environ, env, clear=True),
          mock.patch.object(sys, "argv", [str(BRIDGE), *args]),
          redirect_stdout(out), redirect_stderr(err)):
        try:
            os.chdir(cwd)
            rc = bridge.main(args)
        except SystemExit as exc:
            if not capture_exit:
                raise
            rc = exc.code
        finally:
            os.chdir(previous)
    return rc, out.getvalue(), err.getvalue()


def _load_bridge():
    package_init = PACKAGE_DIR / "__init__.py"
    package = sys.modules.get(PACKAGE_NAME)
    if package is None:
        spec = importlib.util.spec_from_file_location(
            PACKAGE_NAME, package_init, submodule_search_locations=[str(PACKAGE_DIR)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load the skill package at {package_init}")
        package = importlib.util.module_from_spec(spec)
        sys.modules[PACKAGE_NAME] = package
        spec.loader.exec_module(package)
    if Path(package.__file__).resolve() != package_init:
        raise ImportError(f"The tests must load the skill source at {package_init}")
    name = f"{PACKAGE_NAME}.bridge"
    bytecode = supplied_bytecode()
    if bytecode is None:
        return importlib.import_module(name)
    loader = SourcelessFileLoader(name, str(bytecode))
    spec = importlib.util.spec_from_file_location(name, BRIDGE, loader=loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    package.bridge = module
    return module


# Test entry points and subprocesses must never inherit live Antigravity badging.
# Dedicated HTTP fixtures opt back in with their own loopback address and credentials.
os.environ["CODEX_BRIDGE_SIDEBAR_BADGE"] = "0"
os.environ["CODEX_BRIDGE_NO_REFRESH_MCP"] = "1"
bridge = _load_bridge()

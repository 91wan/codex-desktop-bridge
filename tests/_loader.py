"""Load the native skill sources under their installed Python package name."""

import importlib
import importlib.util
import os
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = ROOT / "skills" / "codex-desktop-bridge"
PACKAGE_NAME = "codex_desktop_bridge"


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
    return importlib.import_module(f"{PACKAGE_NAME}.bridge")


# Test entry points and subprocesses must never inherit live Antigravity badging.
# Dedicated HTTP fixtures opt back in with their own loopback address and credentials.
os.environ["CODEX_BRIDGE_SIDEBAR_BADGE"] = "0"
bridge = _load_bridge()

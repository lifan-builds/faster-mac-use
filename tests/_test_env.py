# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.
"""Install test-only paths before importing FMU, including for child CLI processes."""

import atexit
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

LIVE_MACOS = os.environ.get("FMU_RUN_LIVE_MACOS_FIXTURES") == "1"


def extended(test):
    """Direct unittest runs already include all non-desktop integration tests."""
    if "pytest" in sys.modules:
        import pytest
        return pytest.mark.extended(test)
    return test


def swift_fixture(test):
    if "pytest" in sys.modules:
        import pytest
        return pytest.mark.swift_fixture(test)
    return unittest.skipUnless(LIVE_MACOS, "Set FMU_RUN_LIVE_MACOS_FIXTURES=1 for Swift fixtures")(test)


def live_macos(test):
    """Honor the same opt-in in unittest, including python3 tests/test_fmu.py."""
    if "pytest" in sys.modules:
        import pytest
        test = pytest.mark.live_macos(test)
    return unittest.skipUnless(LIVE_MACOS, "Set FMU_RUN_LIVE_MACOS_FIXTURES=1 for macOS fixtures")(test)


# Keep AF_UNIX paths below macOS's 104-byte limit. Path.home() also covers
# extension setup, solver config and other tools with their own home defaults.
_scratch = tempfile.TemporaryDirectory(prefix="fmu-test-", dir="/tmp")
home = Path(_scratch.name)
ax_sock = home / "ax.sock"
cache = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(cache / "ms-playwright"))
# FMU resolves the headless shell relative to HOME before trying installed Chrome.
if sys.platform == "darwin":
    browsers = home / "Library/Caches/ms-playwright"
    browsers.parent.mkdir(parents=True)
    browsers.symlink_to(os.environ["PLAYWRIGHT_BROWSERS_PATH"], target_is_directory=True)

for name in ("FMU_ATTACH_USER_CHROME", "FMU_CDP_URL", "FMU_CHROME_CDP_URL", "FMU_TRACE", "FMU_MACROS_DIR", "FMU_SITES_DIR",
             "FMU_DOWNLOAD_DIR", "FMU_CACHE_DIR", "ORCA_AGENT_SESSION_ID", "ORCA_TERMINAL_HANDLE",
             "ORCA_USER_DATA_PATH", "ORCA_DISPATCH_ID", "ORCA_ITEM_NUMBER", "ORCA_ITEM_ID"):
    os.environ.pop(name, None)
os.environ.update(
    HOME=str(home),
    FMU_HOME=str(home / ".fmu"),
    FMU_AX_SOCK=str(ax_sock),
    FMU_RUNTIME_SOCK=str(home / "runtime.sock"),
    FMU_STOP_FILE=str(home / "stop.json"),
    FMU_PREVIEW_WATCHING_FILE=str(home / "watching"),
    FMU_LOG_DIR=str(home / "logs"),
    FMU_TAB_LEDGER=str(home / "agent-tabs.json"),
    FMU_CLOSED_TABS_LOG=str(home / "closed_tabs.jsonl"),
    FMU_PREFS=str(home / "prefs.json"),
    FMU_BRIDGE_PORT="0",
    FMU_MENUBAR="0",
    FMU_NO_CACHE_SYNC="1",
    FMU_NO_UPDATE_CHECK="1",
    FMU_CODESIGN_IDENTITY="-",
    FMU_PARENT_PID=str(os.getpid()),
)


@atexit.register
def _cleanup() -> None:
    if ax_sock.exists():
        from fmu.mac_engine import _pkill_daemon_pattern

        subprocess.run(["pkill", "-f", _pkill_daemon_pattern(str(ax_sock))], check=False)
    _scratch.cleanup()

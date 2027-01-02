# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.
from _test_env import LIVE_MACOS


def pytest_collection_modifyitems(config, items):
    if LIVE_MACOS:
        return
    live = [item for item in items if item.get_closest_marker("live_macos")]
    if live:
        items[:] = [item for item in items if not item.get_closest_marker("live_macos")]
        config.hook.pytest_deselected(items=live)

# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.
from _test_env import LIVE_MACOS


def pytest_addoption(parser):
    parser.addoption("--swift-fixtures", action="store_true", help="Include synthetic macOS Swift probes")
    parser.addoption("--extended", action="store_true", help="Include headless and process integration tests")


def pytest_collection_modifyitems(config, items):
    extended = config.getoption("--extended")
    swift = LIVE_MACOS or config.getoption("--swift-fixtures")
    selected, excluded = [], []
    for item in items:
        if item.get_closest_marker("live_macos"):
            enabled = LIVE_MACOS
        elif item.get_closest_marker("swift_fixture"):
            enabled = swift
        else:
            enabled = extended or not item.get_closest_marker("extended")
        (selected if enabled else excluded).append(item)
    items[:] = selected
    config.hook.pytest_deselected(items=excluded)

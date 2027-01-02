# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from unittest.mock import Mock

import pytest

from fmu import navigation
from fmu.cua_runtime import FasterMacUseRuntime
from fmu.navigation import Cooldown, NavigationPacer


def test_host_wait_rechecks_concurrent_starts_without_blocking_others(monkeypatch):
    now = Mock(return_value=0)
    monkeypatch.setattr(navigation, "time", Mock(monotonic=now))
    sleeping, release = threading.Event(), threading.Event()
    waits = []

    def advance(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            sleeping.set()
            assert release.wait(3)
        now.return_value += seconds
        return True

    monkeypatch.setattr(navigation, "interruptible_sleep", advance)
    p = NavigationPacer()
    url = "https://www.hilton.com/"
    assert p.before(url)
    with ThreadPoolExecutor(2) as pool:
        waiter = pool.submit(p.before, url)
        assert sleeping.wait(3)
        assert p.before("https://other.hilton.com/")
        assert not p.before("https://nothilton.com/")
        assert p.before("https://WWW.HILTON.com.:443/two")
        release.set()
        assert waiter.result()
    assert waits == [2.5, 2.5]
    assert now.return_value == 5


def test_retry_after_and_host_override(monkeypatch):
    monkeypatch.setenv("FMU_NAV_INTERVALS", '{"att.com":0, "example.org":1.5}')
    now = Mock(return_value=1)
    monkeypatch.setattr(navigation, "time", Mock(monotonic=now, time=lambda: 100))
    p = NavigationPacer()
    assert not p.before("https://att.com")
    url = "https://example.org/"
    assert p.before(url)
    p.response(url, 403, {"cf-ray": "cdn", "Retry-After": "50"}, "<html>login</html>")
    p.response(url, 401, {"cf-mitigated": "challenge"})
    with pytest.raises(Cooldown) as err:
        p.chrome_response({"url": url, "navigationResponse": {"status": 403, "headers": {
            "CF-Mitigated": "challenge", "Retry-After": formatdate(175, usegmt=True)}}})
    assert err.value.details == {"code": "WAF_COOLDOWN", "status": 403, "retryAfterSec": 75}
    now.return_value += 50
    with pytest.raises(Cooldown, match="25"):
        p.before(url)
    assert p.before("https://sub.example.org/")
    now.return_value += 25
    assert p.before(url)
    with pytest.raises(Cooldown, match="RATE_LIMITED"):
        p.response(url, 429, {"Retry-After": "3"})


@pytest.mark.extended
def test_headless_document_only_and_no_replay():
    hits = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            hits.append(self.path)
            self.send_response(403)
            self.send_header("Retry-After", "90")
            self.end_headers()
            self.wfile.write(b"Access denied Reference #123.abc" if self.path == "/blocked" else b"Forbidden")

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        rt = FasterMacUseRuntime()
        try:
            tab = rt.cua.createBrowserTab("headless", origin + "/auth")
            tab.flush()
            with pytest.raises(Cooldown, match="WAF_COOLDOWN"):
                tab.goto(origin + "/blocked").flush()
            with pytest.raises(Cooldown, match="WAF_COOLDOWN"):
                tab.goto(origin + "/again").flush()
            assert hits.count("/blocked") == 1 and "/again" not in hits
        finally:
            rt.shutdown()
            server.shutdown()

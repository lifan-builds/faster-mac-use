# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.
"""Pace top-level navigation starts. Never hold a lock during a wait or replay a blocked request."""

from email.utils import parsedate_to_datetime
import json
import math
import os
import threading
import time
from urllib.parse import urlsplit

from .mac_engine import USER_STOPPED_ERROR, interruptible_sleep
from .site_classify import detect_waf_vendor


class Cooldown(RuntimeError):
    def __init__(self, status, seconds):
        code = "WAF_COOLDOWN" if status == 403 else "RATE_LIMITED"
        self.details = dict(code=code, status=status, retryAfterSec=math.ceil(seconds))
        super().__init__(json.dumps(self.details))


def _retry_after(value):
    if value:
        try:
            seconds = float(value)
        except ValueError:
            try:
                seconds = parsedate_to_datetime(value).timestamp() - time.time()
            except (ValueError, TypeError, OverflowError):
                return None
        if math.isfinite(seconds) and seconds >= 0:
            return seconds
    return None


def _host(url):
    parts = urlsplit(url)
    return (parts.hostname or "").rstrip(".") if parts.scheme in ("http", "https") else ""


class NavigationPacer:
    def __init__(self):
        self.rules = dict.fromkeys(("hilton.com", "dell.com", "att.com"), 2.5)
        overrides = json.loads(os.getenv("FMU_NAV_INTERVALS", "{}"))
        if not isinstance(overrides, dict):
            raise ValueError("FMU_NAV_INTERVALS must map hosts to seconds")
        for host, seconds in overrides.items():
            if not host or type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds < 0:
                raise ValueError("Invalid navigation interval")
            self.rules[host.lower().rstrip(".")] = seconds
        self.lock = threading.Lock()
        self.next_start = {}
        self.blocked = {}

    def before(self, url):
        host = _host(url)
        if not host:
            return False
        domain = host
        while domain and domain not in self.rules:
            domain = domain.partition(".")[2]
        interval = self.rules.get(domain, 0)
        while True:
            with self.lock:
                now = time.monotonic()
                if host in self.blocked:
                    until, status = self.blocked[host]
                    if until > now:
                        raise Cooldown(status, until - now)
                    del self.blocked[host]
                if not interval:
                    return False
                delay = self.next_start.get(host, now) - now
                if delay <= 0:
                    self.next_start[host] = now + interval
                    return True
            if not interruptible_sleep(delay):
                raise RuntimeError(USER_STOPPED_ERROR)

    def response(self, url, status, headers, body="", *, challenge=False):
        if status not in (403, 429):
            return
        headers = {k.lower(): v for k, v in headers.items()}
        # CDN presence (e.g. CF-Ray or Akamai transform) alone is not a challenge.
        signals = {k: v for k, v in headers.items() if k in ("cf-mitigated", "x-amzn-waf-action", "x-datadome")}
        if status == 403 and not challenge and not detect_waf_vendor(status, signals, body):
            return
        seconds = _retry_after(headers.get("retry-after"))
        if seconds is None:
            seconds = 60
        host = _host(url)
        with self.lock:
            now = time.monotonic()
            until, status = self.blocked[host] = max(self.blocked.get(host, (0, status)), (now + seconds, status))
        raise Cooldown(status, until - now)

    def chrome_response(self, result):
        if isinstance(result, dict) and result.get("navigationResponse"):
            info = result["navigationResponse"]
            self.response(result["url"], info["status"], info["headers"], challenge=info.get("challenge"))

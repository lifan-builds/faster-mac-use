# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.
"""Offline browser fast paths. No live bridge, desktop or external requests."""

import json
from pathlib import Path
import subprocess
import time
from unittest.mock import Mock

import pytest

from fmu import headlessify, site_results
from fmu.browser_cdp import _cap_eval, _format_eval_output_with_flag
from fmu.browser_engine import BrowserEngine
from fmu.browser_runtime_js import IN_PAGE_RUNTIME_JS
from fmu.browser_session import BrowserTabSession
from fmu.cua_runtime import TabHandle
from fmu.request import normalize_step_dict
from fmu.site_url_match import match_zero_tab_read


URL = "https://shop.test/items/45"
READ = {"trigger": {"url": "https://shop.test/items/{id}"},
        "side_effect": "read", "tier": "http", "args": {"id": {"required": True}},
        "request": {"method": "GET", "url": "https://api.shop.test/items/{{id}}"}}


@pytest.fixture
def lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("FMU_SITES_DIR", str(tmp_path))
    adapter = {"domain": "api.shop.test", "site": "shop", "actions": {
        "delete": {**READ, "side_effect": "write"}, "item": READ,
    }}
    (tmp_path / "shop.json").write_text(json.dumps(adapter))
    fetch = Mock(return_value={"status": 200, "json": {"price": 11}})
    monkeypatch.setattr(headlessify, "execute_http_tier1", fetch)
    monkeypatch.setattr(headlessify, "_enforce_rate_limit", Mock())
    engine = BrowserEngine()
    monkeypatch.setattr(engine, "_can_run_direct_mv3", Mock(return_value=True))
    browser = Mock(return_value="browser")
    monkeypatch.setattr(engine, "_execute_batch_with_retry", browser)
    yield engine, fetch, browser
    engine.shutdown()


@pytest.mark.parametrize("options", [{"ephemeral": True}, {"steps": [{"op": "text"}]}])
def test_read_matches_trigger_before_tab_creation(lookup, options):
    engine, fetch, browser = lookup
    res = json.loads(engine.execute_batch({"url": URL, **options}))
    assert res["tabsOpened"] == 0 and res["action"] == "item" and res["data"] == {"price": 11}
    assert fetch.call_args.args[0] == "https://api.shop.test/items/45"
    browser.assert_not_called()


@pytest.mark.parametrize("change", [
    {"site2cli": False}, {"url": URL + "/other"}, {"url": URL.replace("shop.", "other.")},
    {"url": URL.replace("test/", "test:8080/")}, {"chromeTabId": 1}, {"session": "pinned"},
    {"steps": [{"op": "text", "selector": "#price"}]}, {"steps": [{"click": "buy"}]},
    {"steps": [{"eval": "++n"}]}, {"expect": {"text": "Ready"}},
])
def test_explicit_browser_work_and_misses_fall_through_unchanged(lookup, change):
    engine, fetch, browser = lookup
    req = {"url": URL, "ephemeral": True, **change}
    assert engine.execute_batch(req) == "browser"
    browser.assert_called_once_with(req)
    fetch.assert_not_called()


def test_explicit_browser_snapshot_gets_an_optional_path_hint(lookup, monkeypatch):
    engine, fetch, _ = lookup
    url = "https://api.shop.test/items/45"
    sess = BrowserTabSession(engine, "t1", Mock(url=url), None, last_url=url, is_extension=True)
    sess.ensure_runtime = Mock()
    sess.enable_background_focus_emulation = Mock()
    monkeypatch.setattr(engine, "_eval_batch_handling_navigation", Mock(return_value={"lines": ["page"]}))

    def snapshot(**options):
        return engine._execute_batch_session(
            sess=sess, req=options, t0=time.perf_counter(), agent_id="default", tab_id="t1",
            mode="extension", require_ext=True, steps=[], mb_op="snap", done_payload={},
        )

    out = snapshot()
    assert 'zero_tab={"site": "shop", "action": "item", "args": {"id": "45"}}' in out
    assert out.endswith("page")
    assert "zero_tab" not in snapshot(site2cli=False)
    sess.last_url = "https://api.shop.test/unrelated"
    assert "zero_tab" not in snapshot()
    fetch.assert_not_called()


def test_failed_recipe_falls_back_once(lookup):
    engine, fetch, browser = lookup
    fetch.return_value = {"status": 404, "body": "missing"}
    req = {"url": URL, "site2cli": True}
    assert engine.execute_batch(req) == "browser"
    fetch.assert_called_once()
    browser.assert_called_once_with(req)


@pytest.mark.parametrize("change", [
    {"request": {**READ["request"], "method": "POST"}},
    {"tier": "page_fetch"}, {"side_effect": "write"},
    {"args": {"unbound": {"required": True}}},
])
def test_only_runnable_zero_tab_reads_are_suggested(change):
    adapter = {"site": "shop", "domain": "shop.test", "actions": {"item": {**READ, **change}}}
    assert match_zero_tab_read(URL, [adapter]) is None


def test_fixed_query_does_not_route_a_different_read():
    url = "https://shop.test/list"
    action = {"request": {"url": url, "query": {"kind": "popular", "page": "{page}"}}}
    adapter = {"site": "shop", "domain": "shop.test", "actions": {"list": action}}
    assert match_zero_tab_read(url + "?kind=recent", [adapter]) is None
    assert match_zero_tab_read(url + "?kind=popular&page=3", [adapter]).args == {"page": "3"}


def test_script_and_steps_compile_to_the_same_wait():
    tab = TabHandle(Mock(), "t1", defer_init=True)
    tab.wait(800).sleep(800, strict=True)
    assert tab._pending_steps == [
        normalize_step_dict({"wait": 800}), normalize_step_dict({"wait": 800, "strict": True})
    ]
    assert tab._pending_steps[1]["strict"] is True
    assert normalize_step_dict({"wait": {"selector": "#done"}})["op"] == "waitFor"


def test_page_wait_uses_events_and_cleans_up_on_quiet_or_deadline():
    # A virtual clock exercises the shipped executeBatch, including shorthand
    # parsing and the original timeout, without wall-clock thresholds.
    harness = """
const assert = require("node:assert/strict");
let now = 0, resource;
const timers = new Map(), listeners = new Map();
globalThis.window = globalThis;
globalThis.addEventListener = (key, fn) => listeners.set(key, fn);
globalThis.removeEventListener = key => listeners.delete(key);
globalThis.location = new URL("https://example.test/");
globalThis.performance = {now: () => now};
globalThis.MutationObserver = class { observe() {} };
globalThis.PerformanceObserver = class {
  constructor(cb) { resource = cb; }
  observe(opts) { assert.deepEqual(opts.entryTypes, ["resource"]); }
  disconnect() { resource = null; }
};
globalThis.document = {readyState: "complete", body: {}, documentElement: {},
  querySelectorAll: () => [], querySelector: () => null, getElementById: () => null};
globalThis.setTimeout = (fn, ms) => { const id = () => fn(); timers.set(id, now + ms); return id; };
globalThis.clearTimeout = fn => timers.delete(fn);
"""
    cases = """
async function run(step, events = []) {
  now = 0;
  const pending = window.__fmu.executeBatch({steps: [step], skipSnapshot: true});
  for (const [at, fire] of events) {
    assert.ok(Math.min(...timers.values()) >= at);
    now = at;
    fire();
  }
  const [fn, at] = [...timers].sort((a, b) => a[1] - b[1])[0];
  now = at;
  timers.delete(fn);
  fn();
  const out = await pending;
  assert.deepEqual(out.errors, []);
  assert.equal(timers.size, 0);
  assert.equal(__fmuStore.waiters.size, 0);
  assert.ok(!resource && !listeners.has("load"));
  return now;
}
(async () => {
  assert.equal(await run({wait: 900}), 150);
  assert.equal(await run({wait: 900, strict: true}), 900);
  assert.equal(await run({sleep: 0}), 0);
  assert.equal(await run({delay: 50}), 50);
  const activity = [[100, () => listeners.get("input")()], [220, () => resource()]];
  assert.equal(await run({op: "wait", ms: 900}, activity), 370);
  assert.equal(await run({wait: 300}, activity), 300);
  document.readyState = "loading";
  assert.equal(await run({wait: 800}), 800);
  console.log("ok");
})();
"""
    proc = subprocess.run(["node"], input=harness + IN_PAGE_RUNTIME_JS + cases,
                          capture_output=True, text=True, timeout=5)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr


@pytest.mark.extended
def test_batch_and_fused_script_idle_and_overflow(tmp_path, monkeypatch):
    from fmu.cua_runtime import FasterMacUseRuntime

    monkeypatch.setenv("FMU_HOME", str(tmp_path))
    rt = FasterMacUseRuntime()
    try:
        tab = rt.cua.createBrowserTab("headless", "data:text/html,<main>test</main>")
        sleep = Mock(return_value=True)
        monkeypatch.setattr("fmu.browser_engine.interruptible_sleep", sleep)
        # The same in-page runtime handles the host boundary and fused reads.
        dispatch = Mock(wraps=rt.browser._eval_batch_handling_navigation)
        monkeypatch.setattr(rt.browser, "_eval_batch_handling_navigation", dispatch)
        out = rt.execute({"mode": "headless", "session": tab.tab_id, "steps": [
            {"wait": 500}, {"op": "text"}, {"eval": "({x:'A'.repeat(1200)})", "maxChars": 512}
        ]})
        assert dispatch.call_args_list[0].args[1]["steps"] == [{"op": "wait", "ms": 500}]
        preview = json.loads(next(line[2:] for line in out.splitlines() if line.startswith("> {")))
        assert preview["keys"] == ["x"]
        assert site_results.load_result(preview["resultId"])["data"] == {"x": "A" * 1200}
        assert tab.wait(500).evalValue("42") == 42
        assert dispatch.call_args.args[1]["steps"][0] == {"op": "wait", "ms": 500}
        sleep.assert_not_called()
        tab.wait(500, strict=True).diff()
        sleep.assert_called_once_with(0.5)
    finally:
        rt.shutdown()


def test_small_values_and_explicit_budget(monkeypatch):
    monkeypatch.setenv("FMU_MAX_EVAL_CHARS", "5")
    assert _cap_eval("12345") == ("12345", "12345", False)
    assert _cap_eval([1]) == ([1], "[1]", False)
    assert _cap_eval(None) == (None, "", False)
    assert _cap_eval("123456", 0) == ("123456", "123456", False)
    assert _format_eval_output_with_flag("123456", 6) == ("123456", False)


def test_typed_overflow_and_cli_retrieval(tmp_path, monkeypatch):
    monkeypatch.setenv("FMU_HOME", str(tmp_path))
    rows = [{"title": "中文", "body": "z" * 50000}, {"title": "last"}]
    preview, text, truncated = _cap_eval(rows)
    assert truncated and json.loads(text) == preview and len(text) < 512
    assert preview["type"] == "array" and preview["length"] == 2
    assert preview["keys"] == ["title", "body"] and preview["shape"] == [2, 2]
    assert "中文" in preview["head"] and "last" in preview["tail"]
    cli = Path(__file__).resolve().parents[1] / "bin/fmu"
    proc = subprocess.run([str(cli), "site", "result", preview["resultId"], "--fields", "title"],
                          capture_output=True, text=True, timeout=5, check=True)
    assert json.loads(proc.stdout) == [{"title": "中文"}, {"title": "last"}]


def test_rendered_object_and_plain_string_overflow(tmp_path, monkeypatch):
    monkeypatch.setenv("FMU_HOME", str(tmp_path))
    val = {"k" * 5000: "data", **{str(i): i for i in range(4000)}}
    text, truncated = _format_eval_output_with_flag(json.dumps(val))
    preview = json.loads(text)
    assert truncated and len(text) < 512
    assert preview["type"] == "object" and preview["length"] == len(val)
    assert len(preview["keys"]) == 5
    assert site_results.load_result(preview["resultId"])["data"] == val
    raw = "{plain" + "x" * 1000 + "end"
    text, truncated = _format_eval_output_with_flag(raw, 512)
    preview = json.loads(text)
    assert truncated and preview["type"] == "string"
    assert preview["head"].startswith("{plain") and preview["tail"].endswith("end")
    assert site_results.load_result(preview["resultId"])["data"] == raw


def test_unavailable_cache_still_returns_bounded_preview(monkeypatch):
    monkeypatch.setattr(site_results, "store_result", Mock(side_effect=OSError("disk full")))
    preview, text, truncated = _cap_eval("x" * 50000)
    assert truncated and "cacheError" in preview and "resultId" not in preview and len(text) < 512

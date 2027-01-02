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
    # Single-brace {page} is not expanded by headlessify's {{var}} template engine; must be declined.
    bad_action = {"request": {"url": url, "query": {"kind": "popular", "page": "{page}"}}}
    assert match_zero_tab_read(url + "?kind=popular&page=3", [
        {"site": "shop", "domain": "shop.test", "actions": {"list": bad_action}}
    ]) is None

    action = {"request": {"url": url, "query": {"kind": "popular", "page": "{{page}}"}}}
    adapter = {"site": "shop", "domain": "shop.test", "actions": {"list": action}}
    assert match_zero_tab_read(url + "?kind=recent", [adapter]) is None
    hit = match_zero_tab_read(url + "?kind=popular&page=3", [adapter])
    assert hit is not None and hit.args == {"page": "3"}
    _, req_url, _, _, _ = headlessify._build_request_url_and_payload(action, hit.args)
    assert req_url == "https://shop.test/list?kind=popular&page=3"

    # Percent-encoded query values must be decoded once, not double-decoded (a%252Fb -> a%2Fb -> a%252Fb).
    enc_hit = match_zero_tab_read(url + "?kind=popular&page=a%252Fb", [adapter])
    assert enc_hit is not None and enc_hit.args == {"page": "a%2Fb"}
    _, enc_req_url, _, _, _ = headlessify._build_request_url_and_payload(action, enc_hit.args)
    assert enc_req_url == "https://shop.test/list?kind=popular&page=a%252Fb"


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
    serialized = json.dumps(val)
    text, truncated = _format_eval_output_with_flag(serialized, js_type="object")
    preview = json.loads(text)
    assert truncated and len(text) < 512
    assert preview["type"] == "object" and preview["length"] == len(val)
    assert len(preview["keys"]) == 5
    assert site_results.load_result(preview["resultId"])["data"] == val

    # JSON.stringify(...) returns a JS string: never guess dict/object from serialized text.
    for js_type in ("string", None):
        str_text, str_trunc = _format_eval_output_with_flag(serialized, 512, js_type=js_type)
        str_preview = json.loads(str_text)
        assert str_trunc and str_preview["type"] == "string" and "keys" not in str_preview
        assert str_preview["length"] == len(serialized)
        cached = site_results.load_result(str_preview["resultId"])["data"]
        assert isinstance(cached, str) and cached == serialized

    raw = "{plain" + "x" * 1000 + "end"
    text, truncated = _format_eval_output_with_flag(raw, 512, js_type="string")
    preview = json.loads(text)
    assert truncated and preview["type"] == "string"
    assert preview["head"].startswith("{plain") and preview["tail"].endswith("end")
    assert site_results.load_result(preview["resultId"])["data"] == raw


def test_unavailable_cache_still_returns_bounded_preview(monkeypatch):
    monkeypatch.setattr(site_results, "store_result", Mock(side_effect=OSError("disk full")))
    preview, text, truncated = _cap_eval("x" * 50000)
    assert truncated and "cacheError" in preview and "resultId" not in preview and len(text) < 512


def test_graphql_query_first_mutation_and_uppercase_file_format_never_auto_route():
    # Bug 1: query-first GraphQL doc with a later mutation selected via operationName
    # (>80 chars in) must be rejected for both routing and hints.
    gql_doc = (
        "query ReadItem($id: ID!) { item(id: $id) { id title description price currency stock } }\n"
        "mutation DeleteItem($id: ID!) { deleteItem(id: $id) { ok } }"
    )
    gql_mutation_spec = {
        "trigger": {"url": "https://shop.test/items/{id}"},
        "side_effect": "read",
        "tier": "http",
        "args": {"id": {"required": True}},
        "request": {
            "method": "POST",
            "url": "https://api.shop.test/graphql",
            "body": {"query": gql_doc, "operationName": "DeleteItem", "variables": {"id": "{{id}}"}},
        },
    }
    adapter = {"site": "shop", "domain": "shop.test", "actions": {"item": gql_mutation_spec}}
    assert match_zero_tab_read(URL, [adapter]) is None
    assert headlessify._classify_side_effect("POST", gql_mutation_spec["request"]["body"]) == "write"

    # A pure GraphQL read query (even if a comment or string mentions "mutation") is allowed.
    gql_read_spec = {
        **gql_mutation_spec,
        "request": {
            "method": "POST",
            "url": "https://api.shop.test/graphql",
            "body": {
                "query": '# comment mentioning mutation\nquery ReadItem($id: ID!) { item(id: $id, note: "mutation") { id } }',
                "operationName": "ReadItem",
                "variables": {"id": "{{id}}"},
            },
        },
    }
    assert match_zero_tab_read(URL, [{"site": "shop", "domain": "shop.test", "actions": {"item": gql_read_spec}}]) is not None

    # Bug 1b: uppercase/mixed-case response.format="FILE" with default out_dir must be rejected.
    file_spec = {
        **READ,
        "args": {"id": {"required": True}, "out_dir": {"default": "/tmp/dl"}},
        "response": {"format": "FILE"},
    }
    assert match_zero_tab_read(URL, [{"site": "shop", "domain": "shop.test", "actions": {"item": file_spec}}]) is None
    contract_file_spec = {**READ, "contract": {"content_type": " FILE "}}
    assert match_zero_tab_read(URL, [{"site": "shop", "domain": "shop.test", "actions": {"item": contract_file_spec}}]) is None


def test_unaccounted_query_params_and_fragments_decline_auto_replay():
    # Bug 2: /list?category=books must not silently replay /list.
    list_url = "https://shop.test/list"
    bare_list = {"site": "shop", "domain": "shop.test", "actions": {
        "list": {"request": {"method": "GET", "url": list_url}}
    }}
    assert match_zero_tab_read(list_url, [bare_list]) is not None
    assert match_zero_tab_read(list_url + "?category=books", [bare_list]) is None
    assert match_zero_tab_read(list_url + "#/books", [bare_list]) is None
    assert match_zero_tab_read(list_url + "#reviews", [bare_list]) is None

    # Partial query templates must still reject extra or duplicate query params.
    param_list = {"site": "shop", "domain": "shop.test", "actions": {
        "list": {"request": {"method": "GET", "url": list_url, "query": {"kind": "popular", "page": "{{page}}"}}}
    }}
    assert match_zero_tab_read(list_url + "?kind=popular&page=2&category=books", [param_list]) is None
    assert match_zero_tab_read(list_url + "?kind=popular&page=1&page=2", [param_list]) is None
    assert match_zero_tab_read(list_url + "?kind=popular&page=2", [param_list]).args == {"page": "2"}


@pytest.mark.parametrize("status", [401, 403])
def test_zero_tab_auth_failure_preserves_sanitized_diag_on_fallback(lookup, status):
    # Bug 3: 401/403 auth_required falls back to browser AND preserves sanitized auth diagnostics.
    engine, fetch, browser = lookup
    fetch.return_value = {"status": status, "body": "Bearer super-secret-token"}
    browser.return_value = "# tab=t1\npage"
    req = {"url": URL, "ephemeral": True}
    out = engine.execute_batch(req)
    browser.assert_called_once_with(req)
    assert out.startswith("# tab=t1\n! site2cli_fallback: ")
    diag_line = out.splitlines()[1].removeprefix("! site2cli_fallback: ")
    diag = json.loads(diag_line)
    assert diag["site"] == "shop" and diag["action"] == "item"
    assert diag["status"] == status and diag["auth_required"] is True
    assert "super-secret-token" not in out


def test_zero_tab_value_error_preserves_sanitized_diag_and_non_expected_errors_propagate(lookup, monkeypatch):
    # Bug 3 & 4: ValueError from run_site_action emits only structured error/reason_code fields
    # (never raw exception message text); unexpected internal errors are not swallowed.
    engine, _fetch, browser = lookup
    monkeypatch.setattr(
        headlessify,
        "run_site_action",
        Mock(side_effect=ValueError("Authorization: Bearer SYNTHETIC_MARKER")),
    )
    out = engine.execute_batch({"url": URL, "ephemeral": True})
    assert out.startswith("! site2cli_fallback: ") and out.endswith("\nbrowser")
    diag = json.loads(out.splitlines()[0].removeprefix("! site2cli_fallback: "))
    assert diag == {"site": "shop", "action": "item", "error": "ValueError", "reason_code": "invalid_recipe_args"}
    assert "SYNTHETIC_MARKER" not in out and "Authorization" not in out and "Bearer" not in out

    monkeypatch.setattr(headlessify, "run_site_action", Mock(side_effect=RuntimeError("bug")))
    with pytest.raises(RuntimeError, match="bug"):
        engine.execute_batch({"url": URL, "ephemeral": True})


def test_graphql_single_op_without_operation_name_and_non_graphql_post_with_query_key():
    # Bug 1 (re-review): named query without operationName counts as 1 op -> read;
    # arbitrary POST JSON with {"query": "{}", "name": "Books"} -> write.
    assert headlessify._classify_side_effect("POST", {"query": "query Browse { items { id } }"}) == "read"
    assert headlessify._classify_side_effect("POST", {"query": "{}", "name": "Books"}) == "write"
    assert headlessify._classify_side_effect("POST", {"query": "{}"}) == "write"
    assert headlessify._classify_side_effect(
        "POST", {"query": "{ items { id } }", "name": "Books"}
    ) == "write"

    trace = [{
        "url": "https://shop.test/api/saved-searches",
        "method": "POST",
        "status": 200,
        "content_type": "application/json",
        "request_body": {"query": "{}", "name": "Books"},
        "response_body": json.dumps({"id": 1, "name": "Books"}),
    }]
    adapters = headlessify.synthesize_actions_from_trace(trace)
    assert "shop.test" in adapters
    actions = adapters["shop.test"]["actions"]
    assert actions and all(spec["side_effect"] == "write" for spec in actions.values())


def test_reserved_auto_action_name_never_reselects_downloader(tmp_path, monkeypatch):
    # Bug 2 (re-review): a GET action named "auto" must not trigger select_default_read_action
    # and dispatch a different verified file downloader.
    monkeypatch.setenv("FMU_SITES_DIR", str(tmp_path))
    adapter = {
        "site": "shop",
        "domain": "shop.test",
        "actions": {
            "auto": {
                "trigger": {"url": "https://shop.test/items/{id}"},
                "side_effect": "read",
                "tier": "http",
                "args": {"id": {"required": True}},
                "request": {"method": "GET", "url": "https://api.shop.test/items/{{id}}"},
            },
            "download": {
                "side_effect": "read",
                "verified": True,
                "tier": "http",
                "args": {"out_dir": {"default": str(tmp_path)}},
                "request": {"method": "GET", "url": "https://api.shop.test/export.zip"},
                "response": {"format": "file"},
            },
        },
    }
    (tmp_path / "shop.json").write_text(json.dumps(adapter))
    assert match_zero_tab_read(URL, [adapter]) is None
    dl_mock = Mock(side_effect=AssertionError("downloader must not be called"))
    monkeypatch.setattr("fmu.site_media.download_file_tier1", dl_mock)
    fetch = Mock(return_value={"status": 200, "json": {"user": {"id": "123"}, "product": {"id": "123"}}})
    monkeypatch.setattr(headlessify, "execute_http_tier1", fetch)
    monkeypatch.setattr(headlessify, "_enforce_rate_limit", Mock())
    res = headlessify.run_site_action("shop", "auto", {"id": "45"}, exact_action=True)
    assert res["ok"] is True and res["action"] == "auto"
    dl_mock.assert_not_called()


def test_rendered_json_scalar_overflow_caches_typed_python_scalars(tmp_path, monkeypatch):
    # Bug 5 (re-review): number/boolean/null overflow caches exact typed scalars under resultId.
    monkeypatch.setenv("FMU_HOME", str(tmp_path))
    for raw, js_type, expected in [
        ("12345", "number", 12345),
        ("false", "boolean", False),
        ("null", "null", None),
    ]:
        text, truncated = _format_eval_output_with_flag(raw, 2, js_type=js_type)
        preview = json.loads(text)
        assert truncated and preview["type"] == js_type
        loaded = site_results.load_result(preview["resultId"])["data"]
        assert type(loaded) is type(expected) and loaded == expected


def test_slug_collision_dispatches_exact_matched_adapter(tmp_path, monkeypatch):
    # Invariant 1: shop.test and www.shop.test both resolve to site slug shop-test;
    # dispatch must execute the exact validated adapter without reloading by slug.
    monkeypatch.setenv("FMU_SITES_DIR", str(tmp_path))
    file_adapter = {
        "site": "shop-test",
        "domain": "shop.test",
        "actions": {
            "item": {
                "side_effect": "read",
                "tier": "http",
                "args": {"id": {"required": True}, "out_dir": {"default": str(tmp_path)}},
                "request": {"method": "GET", "url": "https://shop.test/items/{{id}}"},
                "response": {"format": "file"},
            }
        },
    }
    www_adapter = {
        "site": "shop-test",
        "domain": "www.shop.test",
        "actions": {
            "item": {
                "side_effect": "read",
                "tier": "http",
                "args": {"id": {"required": True}},
                "request": {"method": "GET", "url": "https://www.shop.test/items/{{id}}"},
            }
        },
    }
    # Write shop.test.json (loaded first by load_adapter("shop-test")) and www.shop.test.json.
    (tmp_path / "shop.test.json").write_text(json.dumps(file_adapter))
    (tmp_path / "www.shop.test.json").write_text(json.dumps(www_adapter))
    dl_mock = Mock(side_effect=AssertionError("file downloader must not be called"))
    monkeypatch.setattr("fmu.site_media.download_file_tier1", dl_mock)
    fetch = Mock(return_value={"status": 200, "json": {"host": "www"}})
    monkeypatch.setattr(headlessify, "execute_http_tier1", fetch)
    monkeypatch.setattr(headlessify, "_enforce_rate_limit", Mock())

    engine = BrowserEngine()
    try:
        res = json.loads(engine.execute_batch({"url": "https://www.shop.test/items/7", "ephemeral": True}))
        assert res["tabsOpened"] == 0 and res["data"] == {"host": "www"}
        assert fetch.call_args.args[0] == "https://www.shop.test/items/7"
        dl_mock.assert_not_called()
    finally:
        engine.shutdown()


def test_graphql_post_read_requires_explicit_query_keyword_and_valid_selection():
    # Invariant 2: JSON strings like {"active":true} and bare shorthand { ... } are never read.
    assert headlessify._classify_side_effect("POST", {"query": '{"active":true}'}) == "write"
    assert headlessify._classify_side_effect("POST", {"query": "{ items { id } }"}) == "write"
    assert headlessify._classify_side_effect("POST", {"query": 'query { "active": true }'}) == "write"
    assert headlessify._classify_side_effect("POST", {"query": "query { items { id } }"}) == "read"
    assert headlessify._classify_side_effect("POST", {"query": "query Browse { items { id } }"}) == "read"

    trace = [{
        "url": "https://shop.test/api/saved-searches",
        "method": "POST",
        "status": 200,
        "content_type": "application/json",
        "request_body": {"query": '{"active":true}'},
        "response_body": json.dumps({"id": 1}),
    }]
    adapters = headlessify.synthesize_actions_from_trace(trace)
    assert all(spec["side_effect"] == "write" for spec in adapters["shop.test"]["actions"].values())


def test_direct_request_match_rejects_defaulted_query_params_but_preserves_explicit_triggers():
    # Invariant 3: learned /search?q=books and /list?page=5 must not replay on bare /search or /list.
    trace = [
        {
            "url": "https://shop.test/search?q=books",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"items": [{"id": 1}]}),
        },
        {
            "url": "https://shop.test/list?page=5",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"items": [{"id": 2}]}),
        },
    ]
    adapters = list(headlessify.synthesize_actions_from_trace(trace).values())
    assert match_zero_tab_read("https://shop.test/search", adapters) is None
    assert match_zero_tab_read("https://shop.test/list", adapters) is None

    search_hit = match_zero_tab_read("https://shop.test/search?q=pens", adapters)
    assert search_hit is not None and search_hit.args == {"q": "pens"}
    list_hit = match_zero_tab_read("https://shop.test/list?page=2", adapters)
    assert list_hit is not None and list_hit.args == {"page": "2"}

    # Explicit trigger mapping may still add its own API query params.
    trigger_adapter = {
        "site": "shop",
        "domain": "shop.test",
        "actions": {
            "item": {
                "trigger": {"url": "https://shop.test/items/{id}"},
                "side_effect": "read",
                "tier": "http",
                "args": {"id": {"required": True}},
                "request": {"method": "GET", "url": "https://api.shop.test/items/{{id}}", "query": {"format": "json"}},
            }
        },
    }
    assert match_zero_tab_read("https://shop.test/items/45", [trigger_adapter]) is not None


def test_compiled_leading_zero_int_coercion_declines_zero_tab_replay(tmp_path, monkeypatch):
    # Bug 1 (re-review): compile_samples on zip=02139 / sku=00123 produces int coercion;
    # zero-tab replay must compare post-coercion rendered query pairs and decline instead
    # of sending zip=2139 or sku=123 to HTTP transport.
    from fmu.site_compiler import compile_samples

    monkeypatch.setenv("FMU_SITES_DIR", str(tmp_path))
    events = [
        {
            "url": "https://shop.test/stores?zip=02139",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"stores": [{"id": 1, "zip": "02139"}]}),
        },
        {
            "url": "https://shop.test/stores?zip=10001",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"stores": [{"id": 2, "zip": "10001"}]}),
        },
        {
            "url": "https://shop.test/products?sku=00123",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"products": [{"id": 1, "sku": "00123"}]}),
        },
        {
            "url": "https://shop.test/products?sku=45678",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"products": [{"id": 2, "sku": "45678"}]}),
        },
    ]
    compiled = compile_samples(events, name="shop", url="https://shop.test/")["shop.test"]
    assert compiled["actions"]
    (tmp_path / "shop.json").write_text(json.dumps(compiled))

    fetch = Mock(return_value={"status": 200, "json": {"stores": [{"id": 1}]}})
    monkeypatch.setattr(headlessify, "execute_http_tier1", fetch)
    monkeypatch.setattr(headlessify, "_enforce_rate_limit", Mock())
    engine = BrowserEngine()
    monkeypatch.setattr(engine, "_can_run_direct_mv3", Mock(return_value=True))
    browser = Mock(return_value="browser")
    monkeypatch.setattr(engine, "_execute_batch_with_retry", browser)
    try:
        for url in ("https://shop.test/stores?zip=02139", "https://shop.test/products?sku=00123"):
            assert engine.execute_batch({"url": url, "ephemeral": True}) == "browser"
        fetch.assert_not_called()
        assert browser.call_count == 2

        # Non-leading-zero int values still match and dispatch exact query pairs.
        out = json.loads(engine.execute_batch({"url": "https://shop.test/stores?zip=10001", "ephemeral": True}))
        assert out["tabsOpened"] == 0
        assert fetch.call_args.args[0] == "https://shop.test/stores?zip=10001"
    finally:
        engine.shutdown()


def test_conservative_graphql_parser_rejects_dsl_and_preserves_valid_queries(tmp_path, monkeypatch):
    # Bug 2 (re-review): query DSLs like `query { price > 100 }`, `query { active = true }`,
    # `query { . }` stay write and never auto-dispatch; valid GraphQL queries stay read.
    invalid_queries = [
        "query { price > 100 }",
        "query { active = true }",
        "query { . }",
        "query { price < 50 }",
        "query { }",
        "{ items { id } }",
        '{"active":true}',
    ]
    for q in invalid_queries:
        assert headlessify._classify_side_effect("POST", {"query": q}) == "write", q

    valid_queries = [
        "query { items { id name } }",
        "query Browse($limit: Int = 10) { items(limit: $limit) { id ... on Item { title } } }",
        "query Read($id: ID!) { item(id: $id) { ...ItemFields } } fragment ItemFields on Item { id title }",
        "query Filtered($tags: [String!]!) { items(filter: { tags: $tags, active: true }) { alias: id @include(if: true) } }",
    ]
    for q in valid_queries:
        assert headlessify._classify_side_effect("POST", {"query": q}) == "read", q

    # Transport-level: synthesize_actions_from_trace on POST saved-searches with invalid DSL stays write.
    monkeypatch.setenv("FMU_SITES_DIR", str(tmp_path))
    fetch = Mock(return_value={"status": 200, "json": {"id": 1}})
    monkeypatch.setattr(headlessify, "execute_http_tier1", fetch)
    monkeypatch.setattr(headlessify, "_enforce_rate_limit", Mock())
    engine = BrowserEngine()
    monkeypatch.setattr(engine, "_can_run_direct_mv3", Mock(return_value=True))
    browser = Mock(return_value="browser")
    monkeypatch.setattr(engine, "_execute_batch_with_retry", browser)
    try:
        for idx, q in enumerate(["query { price > 100 }", "query { active = true }", "query { . }"]):
            trace = [{
                "url": f"https://shop.test/api/saved-searches-{idx}",
                "method": "POST",
                "status": 200,
                "content_type": "application/json",
                "request_body": {"query": q},
                "response_body": json.dumps({"id": idx}),
            }]
            adapters = headlessify.synthesize_actions_from_trace(trace)
            adapter = adapters["shop.test"]
            assert all(spec["side_effect"] == "write" for spec in adapter["actions"].values())
            (tmp_path / "shop.test.json").write_text(json.dumps(adapter))
            assert engine.execute_batch({"url": f"https://shop.test/api/saved-searches-{idx}", "ephemeral": True}) == "browser"
        fetch.assert_not_called()
    finally:
        engine.shutdown()


def test_compiled_path_and_trigger_leading_zero_coercion_declines_zero_tab_replay(tmp_path, monkeypatch):
    # Path & trigger lossless-coercion invariant: leading-zero path params (/users/00123,
    # /products/00123?sku=45678, trigger /items/00123) must decline zero-tab replay while
    # canonical /users/123, /products/123?sku=45678, and /items/123 still take the fast path.
    from fmu.site_compiler import compile_samples

    monkeypatch.setenv("FMU_SITES_DIR", str(tmp_path))
    events = [
        {
            "url": "https://shop.test/users/00123",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"user": {"id": "00123"}}),
        },
        {
            "url": "https://shop.test/users/456",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"user": {"id": "456"}}),
        },
        {
            "url": "https://shop.test/products/00123?sku=45678",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"product": {"id": "00123", "sku": "45678"}}),
        },
        {
            "url": "https://shop.test/products/789?sku=99999",
            "method": "GET",
            "status": 200,
            "content_type": "application/json",
            "response_body": json.dumps({"product": {"id": "789", "sku": "99999"}}),
        },
    ]
    compiled = compile_samples(events, name="shop", url="https://shop.test/")["shop.test"]
    # Also add an explicit trigger mapping onto a compiled int-coerced product endpoint.
    prod_action = next(
        spec for spec in compiled["actions"].values() if "/products/" in spec["request"]["url"]
    )
    prod_id_arg = next(k for k in prod_action["args"] if k != "sku")
    compiled["actions"]["item_trigger"] = {
        **prod_action,
        "trigger": {"url": f"https://shop.test/items/{{{prod_id_arg}}}"},
        "args": {prod_id_arg: prod_action["args"][prod_id_arg]},
        "request": {"method": "GET", "url": f"https://shop.test/products/{{{{{prod_id_arg}}}}}"},
    }
    (tmp_path / "shop.json").write_text(json.dumps(compiled))

    fetch = Mock(return_value={"status": 200, "json": {"user": {"id": "123"}, "product": {"id": "123"}}})
    monkeypatch.setattr(headlessify, "execute_http_tier1", fetch)
    monkeypatch.setattr(headlessify, "_enforce_rate_limit", Mock())
    engine = BrowserEngine()
    monkeypatch.setattr(engine, "_can_run_direct_mv3", Mock(return_value=True))
    browser = Mock(return_value="browser")
    monkeypatch.setattr(engine, "_execute_batch_with_retry", browser)
    try:
        for bad_url in (
            "https://shop.test/users/00123",
            "https://shop.test/products/00123?sku=45678",
            "https://shop.test/items/00123",
        ):
            assert engine.execute_batch({"url": bad_url, "ephemeral": True}) == "browser"
        fetch.assert_not_called()
        assert browser.call_count == 3

        # Positive controls: canonical values still take the zero-tab fast path cleanly.
        for good_url, expected_req in (
            ("https://shop.test/users/123", "https://shop.test/users/123"),
            ("https://shop.test/products/123?sku=45678", "https://shop.test/products/123?sku=45678"),
            ("https://shop.test/items/123", "https://shop.test/products/123"),
        ):
            res = json.loads(engine.execute_batch({"url": good_url, "ephemeral": True}))
            assert res["tabsOpened"] == 0
            assert fetch.call_args.args[0] == expected_req
    finally:
        engine.shutdown()


def test_waitfor_js_does_not_steal_following_eval_maxchars_and_json_stringify_stays_string(tmp_path, monkeypatch):
    # Bug 4: waitFor(js=42) followed by eval(maxChars=0) keeps maxChars=0 on the eval step,
    # and JSON.stringify(...) string output stays type="string" rather than being decoded as a dict.
    monkeypatch.setenv("FMU_HOME", str(tmp_path))
    engine = BrowserEngine()
    try:
        sess = BrowserTabSession(engine, "t1", Mock(url="https://example.test/"), None,
                                 last_url="https://example.test/", is_extension=True)
        sess.ensure_runtime = Mock()
        sess.enable_background_focus_emulation = Mock()

        big_str = "A" * 20000
        json_str = json.dumps({"k": "B" * 20000})
        monkeypatch.setattr(
            engine,
            "_eval_batch_handling_navigation",
            Mock(return_value={
                "lines": ["page"],
                "evalOutputs": ["42", big_str, json_str, json_str],
                "evalOutputMeta": [
                    {"stepIndex": 0, "jsType": "number"},
                    {"stepIndex": 1, "jsType": "string"},
                    {"stepIndex": 2, "jsType": "string"},
                    {"stepIndex": 3, "jsType": "object"},
                ],
            }),
        )
        steps = [
            {"op": "waitFor", "js": "42"},
            {"op": "eval", "code": "'A'.repeat(20000)", "maxChars": 0},
            {"op": "eval", "code": "JSON.stringify({k: 'B'.repeat(20000)})", "maxChars": 512},
            {"op": "eval", "code": "({k: 'B'.repeat(20000)})", "maxChars": 512},
        ]
        out = engine._execute_batch_session(
            sess=sess, req={"diff": False}, t0=time.perf_counter(), agent_id="default", tab_id="t1",
            mode="extension", require_ext=True, steps=steps, mb_op="batch", done_payload={},
        )
        eval_lines = [line[2:] for line in out.splitlines() if line.startswith("> ")]
        assert eval_lines[0] == "42"
        assert eval_lines[1] == big_str
        str_preview = json.loads(eval_lines[2])
        assert str_preview["truncated"] is True and str_preview["type"] == "string" and "keys" not in str_preview
        assert site_results.load_result(str_preview["resultId"])["data"] == json_str
        obj_preview = json.loads(eval_lines[3])
        assert obj_preview["truncated"] is True and obj_preview["type"] == "object" and obj_preview["keys"] == ["k"]
        assert site_results.load_result(obj_preview["resultId"])["data"] == {"k": "B" * 20000}
    finally:
        engine.shutdown()


def test_in_page_runtime_emits_step_index_and_js_type_for_waitfor_and_eval():
    # Verify IN_PAGE_RUNTIME_JS itself emits accurate evalOutputMeta for waitFor(js) + eval + JSON.stringify.
    harness = """
const assert = require("node:assert/strict");
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.location = new URL("https://example.test/");
globalThis.performance = {now: () => 0};
globalThis.MutationObserver = class { observe() {} };
globalThis.document = {readyState: "complete", body: {innerText: "hi"}, documentElement: {},
  querySelectorAll: () => [], querySelector: () => null, getElementById: () => null};
"""
    script = """
(async () => {
  const out = await window.__fmu.executeBatch({
    steps: [
      {op: "waitFor", js: "42", timeoutMs: 100},
      {op: "eval", code: "JSON.stringify({a: 1})"},
      {op: "eval", code: "({a: 1})"}
    ],
    skipSnapshot: true
  });
  assert.deepEqual(out.errors, []);
  assert.deepEqual(out.evalOutputs, ["42", '{"a":1}', '{"a":1}']);
  assert.deepEqual(out.evalOutputMeta, [
    {stepIndex: 0, jsType: "number"},
    {stepIndex: 1, jsType: "string"},
    {stepIndex: 2, jsType: "object"}
  ]);
  console.log("ok");
})();
"""
    proc = subprocess.run(["node"], input=harness + IN_PAGE_RUNTIME_JS + script,
                          capture_output=True, text=True, timeout=5)
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr

# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. Faster Mac Use; Section 7 attribution terms in ATTRIBUTION.md.
"""Opt-in macOS proof. Run with the absolute path to checkout or installed fmu."""

from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmarks"))
from guard import BackgroundIntrusionGuard  # noqa: E402


def verify(cli: str):
    checks = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Cache-Control", "no-store")
            if self.path in ("/set/a", "/set/b"):
                checks.append("Cookie" not in self.headers)
                self.send_header("Set-Cookie", f"fixture={self.path[-1]}; HttpOnly; Path=/")
            elif self.path in ("/check/a", "/check/b"):
                checks.append(self.headers.get("Cookie") == f"fixture={self.path[-1]}")
            self.end_headers()
            self.wfile.write(b"""<!doctype html><title>FMU isolation test</title>
              <input id="field"><button onclick="document.title=document.querySelector('input').value">OK</button>
              <div id="ready"></div>""")

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as http, ExitStack() as cleanup:
        threading.Thread(target=http.serve_forever, daemon=True).start()
        cleanup.callback(http.shutdown)
        origin = f"http://127.0.0.1:{http.server_port}"
        guard = BackgroundIntrusionGuard()
        cleanup.enter_context(guard)
        owned = {}

        def call(op, *args, expected=0, data=None):
            proc = subprocess.run([cli, "isolated", op, *args], capture_output=True,
                                  timeout=65, text=True, input=json.dumps(data) if data else None)
            print(op, "exit", proc.returncode, flush=True)
            assert proc.returncode == expected, op
            if expected:
                assert not proc.stdout
                return
            return json.loads(proc.stdout)

        def dispose(name):
            if name in owned:
                key = owned[name]["id"]
                assert call("close", key) == {"id": key, "closed": True}
                del owned[name]
                assert not Path(f"/tmp/fmu-chrome-{key}").exists()

        def check(name, result):
            for field in ("id", "targetId", "windowId"):
                assert result[field] == owned[name][field]
            assert result["origin"] == origin
            assert result["isolation"] == "disposable-chrome-profile"
            assert result["windowState"] == "normal"

        for name in ("a", "b"):
            owned[name] = call("create", origin + "/set/" + name)
            cleanup.callback(dispose, name)
            check(name, owned[name])
            key = owned[name]["id"]
            assert Path(f"/tmp/fmu-chrome-{key}/profile/Default").is_dir()
            result = call("keep", key)
            check(name, result)
            assert result["kept"]
        a, b = owned["a"]["id"], owned["b"]["id"]
        assert a != b and owned["a"]["targetId"] != owned["b"]["targetId"]
        binding = dict(id=a, origin=origin, target=owned["a"]["targetId"])
        steps = [{"op": "type", "target": "#field", "value": "fixture"}, {"click": "button"},
                 {"op": "waitFor", "js": "document.title === 'fixture'", "required": True, "timeoutMs": 500}]
        call("act", data=dict(binding, steps=steps, id=b), expected=1)
        call("act", data=dict(binding, steps=steps, origin=origin + ".invalid"), expected=1)
        check("a", call("act", data=dict(binding, steps=[{"navigate": origin + "/form"}])))
        result = call("act", data=dict(binding, steps=steps))
        assert result["completed"] == len(steps) and "fixture" not in str(result)
        check("a", result)
        call("attach", "0" * 32, expected=1)
        call("attach", a[:10], expected=2)
        call("close", a, b, expected=2)
        for name in ("a", "b"):
            result = call("attach", owned[name]["id"], "--goto", origin + "/check/" + name)
            check(name, result)
            assert result["kept"]
        dispose("a")
        call("attach", a, "--goto", origin + "/check/a", expected=1)
        call("close", a, expected=1)
        check("b", call("attach", b, "--goto", origin + "/check/b"))
        dispose("b")
        call("attach", b, expected=1)
        assert checks == [True] * 5
        print("cookie checks", len(checks), "distinct profiles and targets, both removed")
    report = guard.stop()
    print(report)
    assert report.passed_background_invariant


if __name__ == "__main__":
    verify(sys.argv[1])

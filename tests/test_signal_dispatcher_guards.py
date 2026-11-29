"""#149 zoth-signal-bridge dispatcher: sender gate + fleet HTTP guards + ephemeral proof.

Drives the module-level SignalBridgeHTTPHandler on ephemeral ports (never the
live :8768 unit) plus the inbound sender gate with a fake RPC client.
"""

import http.client
import json
import os
import py_compile
import threading
from http.server import ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DISPATCHER = REPO_ROOT / "bin" / "zoth_signal_dispatcher.py"
PROOF_PORT = 18099


def _load(env_extra=None):
    for k, v in (env_extra or {}).items():
        os.environ[k] = v
    loader = SourceFileLoader("zoth_signal_dispatcher_repo", str(DISPATCHER))
    spec = spec_from_loader(loader.name, loader)
    mod = module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _raw(port, method, target, origin=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    hdrs = {}
    if origin is not None:
        hdrs["Origin"] = origin
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        hdrs["Content-Type"] = "application/json"
        hdrs["Content-Length"] = str(len(data))
    conn.request(method, target, body=data, headers=hdrs)
    resp = conn.getresponse()
    payload = resp.read()
    headers = dict(resp.getheaders())
    conn.close()
    return resp.status, headers, payload


class _FakeRpc:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    def send_message(self, recipient, text):
        self.sent.append((recipient, text))
        return self.ok


def _serve(mod, port, rpc):
    mod.SignalBridgeHTTPHandler.rpc_client = rpc
    srv = ThreadingHTTPServer(("127.0.0.1", port), mod.SignalBridgeHTTPHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def test_script_compiles_and_no_wildcard_cors():
    py_compile.compile(str(DISPATCHER), doraise=True)
    src = DISPATCHER.read_text(encoding="utf-8")
    assert 'Allow-Origin", "*"' not in src
    handler = src.split("class SignalBridgeHTTPHandler")[1].split("def run_daemon")[0]
    assert "X-Content-Type-Options" in handler
    assert "frame-ancestors 'self'" in handler
    assert "X-Frame-Options" not in handler.replace(
        "No X-Frame-Options: would blank", "")
    assert "MAX_BODY_BYTES = 65536" in handler
    assert "Body too large" in handler


def test_sender_allowlist_gate_static_and_default():
    src = DISPATCHER.read_text(encoding="utf-8")
    assert "SIGNAL_ALLOWED_SENDERS" in src
    assert "sender not in SIGNAL_ALLOWED_SENDERS" in src
    mod = _load()
    assert mod.PHONE_NUMBER in mod.SIGNAL_ALLOWED_SENDERS


def test_shell_blocked_for_stranger_and_allowed_for_owner(tmp_path):
    mod = _load()
    probe = tmp_path / "pwn-probe"
    stranger = _FakeRpc()
    mod.handle_incoming_text(f"$ touch {probe}", stranger,
                             sender="+19998887777")
    assert not probe.exists(), "stranger shell must not execute"
    assert stranger.sent and "Unauthorized" in stranger.sent[-1][1]

    owner = _FakeRpc()
    mod.handle_incoming_text("$ echo allowlisted-ok", owner,
                             sender=mod.PHONE_NUMBER)
    assert owner.sent and "allowlisted-ok" in owner.sent[-1][1]

    nosender = _FakeRpc()
    mod.handle_incoming_text("$ echo no-sender", nosender, sender=None)
    assert nosender.sent and "Unauthorized" in nosender.sent[-1][1]


def test_ephemeral_http_proof_headers_cors_routes():
    mod = _load()
    srv = _serve(mod, PROOF_PORT, _FakeRpc(ok=True))
    try:
        status, headers, body = _raw(PROOF_PORT, "GET", "/health",
                                     origin="http://127.0.0.1:3000")
        assert status == 200
        payload = json.loads(body.decode())
        assert payload["status"] == "ok"
        assert payload["service"] == "zoth-signal-bridge"
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert "frame-ancestors 'self'" in headers.get("Content-Security-Policy", "")
        assert headers.get("Referrer-Policy") == "no-referrer"
        assert "X-Frame-Options" not in headers
        assert headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:3000"
        assert headers.get("Vary") == "Origin"

        s2, h2, _ = _raw(PROOF_PORT, "GET", "/health",
                         origin="https://evil.example")
        assert s2 == 200
        assert "Access-Control-Allow-Origin" not in h2

        s3, h3, _ = _raw(PROOF_PORT, "GET", "/health?x=1")
        assert s3 == 200, "query strings must not break exact routes"

        s4, h4, b4 = _raw(PROOF_PORT, "GET", "/no-such-route-xyz")
        assert s4 == 404
        assert h4.get("X-Content-Type-Options") == "nosniff"
        assert json.loads(b4.decode())["error"] == "Not found"
    finally:
        srv.shutdown()
        srv.server_close()


def test_ephemeral_http_send_matrix():
    mod = _load()
    rpc = _FakeRpc(ok=True)
    srv = _serve(mod, PROOF_PORT + 1, rpc)
    try:
        ok, _, good = _raw(PROOF_PORT + 1, "POST", "/api/signal/send",
                           body=json.dumps({"text": "hello bridge",
                                            "recipient": "+15550000000"}))
        assert ok == 200
        assert json.loads(good.decode())["status"] == "DELIVERED"
        assert rpc.sent and rpc.sent[-1][1] == "hello bridge"

        bad, _, _ = _raw(PROOF_PORT + 1, "POST", "/api/signal/send",
                         body="{not json")
        assert bad == 400

        empty, _, _ = _raw(PROOF_PORT + 1, "POST", "/api/signal/send",
                           body=json.dumps({"text": "   "}))
        assert empty == 400

        long, _, _ = _raw(PROOF_PORT + 1, "POST", "/api/signal/send",
                          body=json.dumps({"text": "x" * 3501}))
        assert long == 400

        big, _, _ = _raw(PROOF_PORT + 1, "POST", "/api/signal/send",
                         body="{" + '"t":"' + "y" * 70000 + '"}')
        assert big == 413
    finally:
        srv.shutdown()
        srv.server_close()

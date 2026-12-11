"""HTTP guards for the Sovereign Agent Bridge UI server (:8102 surface).

Drives BridgeUIServer on ephemeral ports (never the live unit) plus the CLI
fallback handler: Host allowlist, trusted-origin CORS echo, JSON body caps,
malformed-input 400s, and traversal-safe static serving.
"""
import http.client
import json
import os
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from sovereign_agent_bridge import ui_server as US
from sovereign_agent_bridge.cli import BridgeStudioHTTPHandler
from sovereign_agent_bridge.ui_server import BridgeUIServer


def _raw(port, method, target, host="127.0.0.1", origin=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    hdrs = {"Host": host}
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


class TestUiServerHelpers(unittest.TestCase):
    def test_trusted_hosts(self):
        self.assertTrue(US._is_trusted_host("127.0.0.1:8102"))
        self.assertTrue(US._is_trusted_host("localhost"))
        self.assertTrue(US._is_trusted_host("[::1]:8102"))
        self.assertFalse(US._is_trusted_host("evil.example"))
        self.assertFalse(US._is_trusted_host("8.8.8.8"))
        self.assertFalse(US._is_trusted_host(""))
        self.assertFalse(US._is_trusted_host(None))

    def test_local_origin(self):
        self.assertTrue(US._is_local_origin(None))
        self.assertTrue(US._is_local_origin("http://127.0.0.1:3000"))
        self.assertFalse(US._is_local_origin("https://evil.example"))
        self.assertFalse(US._is_local_origin("null"))

    def test_safe_rel(self):
        self.assertEqual(US._safe_rel("/index.html"), "index.html")
        self.assertEqual(US._safe_rel("/../../etc/passwd"), "")
        self.assertEqual(US._safe_rel("/%2e%2e/%2e%2e/etc/passwd"), "")
        self.assertEqual(US._safe_rel("/C:/Windows/win.ini"), "")

    def test_num_and_limit(self):
        self.assertEqual(US._num("5", int, 0, "x"), 5)
        self.assertEqual(US._num(None, int, 0, "x"), 0)
        with self.assertRaises(US._BadInput):
            US._num("abc", int, 0, "x")
        self.assertEqual(US._parse_limit({"limit": ["7"]}), 7)
        self.assertEqual(US._parse_limit({"limit": ["99999"]}), 200)
        with self.assertRaises(US._BadInput):
            US._parse_limit({"limit": ["abc"]})


class LiveGuardMixin:
    PORT = None
    HEALTH_PATH = "/health"
    server = None
    thread = None

    def req(self, *a, **k):
        return _raw(self.PORT, *a, **k)

    def test_evil_host_403(self):
        status, _, _ = self.req("GET", self.HEALTH_PATH, host="evil.example")
        self.assertEqual(status, 403)

    def test_evil_origin_post_403(self):
        status, _, _ = self.req("POST", "/api/send", origin="https://evil.example",
                                body=json.dumps({"content": "hi", "channel": "c", "recipient": "r"}))
        self.assertEqual(status, 403)

    def test_oversized_body_413(self):
        # Server refuses without reading the body, so the client may take a
        # RST mid-send: either a 413 or a transport refusal proves rejection.
        port = self.PORT
        try:
            status, _, _ = self.req("POST", "/api/send", body='{"content": "' + "x" * 1_100_000 + '"}')
        except (BrokenPipeError, ConnectionResetError, http.client.HTTPException, OSError):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            conn.request("GET", self.HEALTH_PATH, headers={"Host": "127.0.0.1"})
            self.assertEqual(conn.getresponse().status, 200)
            conn.close()
            return
        self.assertEqual(status, 413)

    def test_malformed_and_nondict_400(self):
        status, _, _ = self.req("POST", "/api/send", body="{nope")
        self.assertEqual(status, 400)
        status, _, _ = self.req("POST", "/api/send", body="[1,2]")
        self.assertEqual(status, 400)

    def test_traversal_no_leak(self):
        status, _, payload = self.req("GET", "/../../etc/passwd")
        self.assertEqual(status, 404)
        self.assertNotIn(b"root:", payload)
        status, _, payload = self.req("GET", "/%2e%2e/%2e%2e/etc/passwd")
        self.assertEqual(status, 404)
        self.assertNotIn(b"root:", payload)

    def test_banner_and_security_headers(self):
        status, headers, _ = self.req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Server", "").startswith("SovereignBridge"))
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "http://127.0.0.1")
        self.assertEqual(headers.get("Vary"), "Origin")
        self.assertIn("nosniff", headers.get("X-Content-Type-Options", ""))
        self.assertIn("frame-ancestors", headers.get("Content-Security-Policy", ""))

    def test_trusted_origin_echoed(self):
        _, headers, _ = self.req("GET", "/health", origin="http://localhost:3000")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "http://localhost:3000")


class TestUiServerLiveGuards(LiveGuardMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = BridgeUIServer(host="127.0.0.1", port=0)
        cls.server.start(blocking=False)
        cls.PORT = cls.server.port
        cls.thread = cls.server._thread

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_health_ok(self):
        status, _, payload = self.req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload.decode())["status"], "ok")

    def test_bad_limit_400(self):
        status, _, _ = self.req("GET", "/api/events/history?limit=abc")
        self.assertEqual(status, 400)

    def test_bad_ttl_400(self):
        status, _, _ = self.req("POST", "/api/claims/acquire",
                                body=json.dumps({"project_id": "p", "agent_id": "a", "ttl_seconds": "lots"}))
        self.assertEqual(status, 400)

    def test_claim_lifecycle(self):
        status, _, payload = self.req("POST", "/api/claims/acquire",
                                      body=json.dumps({"project_id": "g1", "agent_id": "a1"}))
        self.assertEqual(status, 200)
        status, _, _ = self.req("POST", "/api/claims/release",
                                 body=json.dumps({"project_id": "g1", "agent_id": "a1"}))
        self.assertEqual(status, 200)

    def test_send_flow(self):
        status, _, payload = self.req("POST", "/api/send",
                                      body=json.dumps({"content": "hello", "channel": "c", "recipient": "r"}))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload.decode())["status"], "ok")


class TestCliFallbackLiveGuards(LiveGuardMixin, unittest.TestCase):
    HEALTH_PATH = "/api/health"

    @classmethod
    def setUpClass(cls):
        import tempfile as _tf
        tmp = Path(_tf.gettempdir()) / "sab_fallback_public"
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / "ok.txt").write_text("fallback-ok")
        factory = lambda *a, **k: BridgeStudioHTTPHandler(*a, public_dir=tmp, **k)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), factory)
        cls.PORT = cls.httpd.server_port
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_static_ok_and_traversal_blocked(self):
        status, _, payload = self.req("GET", "/ok.txt")
        self.assertEqual(status, 200)
        self.assertEqual(payload, b"fallback-ok")
        status, _, payload = self.req("GET", "/../../etc/passwd")
        self.assertEqual(status, 404)
        self.assertNotIn(b"root:", payload)

    def test_banner_and_security_headers(self):
        status, headers, _ = self.req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Server", "").startswith("SovereignBridge"))
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "http://127.0.0.1")
        self.assertEqual(headers.get("Vary"), "Origin")
        self.assertIn("nosniff", headers.get("X-Content-Type-Options", ""))

    def test_trusted_origin_echoed(self):
        _, headers, _ = self.req("GET", "/api/health", origin="http://localhost:3000")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "http://localhost:3000")

    def test_malformed_and_nondict_400(self):
        status, _, _ = self.req("POST", "/api/claim", body="{nope")
        self.assertEqual(status, 400)
        status, _, _ = self.req("POST", "/api/claim", body="[1,2]")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()

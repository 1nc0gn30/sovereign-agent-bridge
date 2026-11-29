"""Guards for the SimpleX dispatcher HTTP bridge (:8767) and sender authz.

Drives the module-level SimpleXHTTPHandler on an ephemeral port (never the
live unit) plus pure-function tests for Host/Origin/allowlist helpers and the
async _dispatch_command gate (stubbed bridge, no network side effects).
"""
import asyncio
import http.client
import importlib.util
import json
import os
import threading
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

BIN_PATH = os.path.join(os.path.dirname(__file__), "..", "bin", "zoth_simplex_dispatcher.py")


def load_dispatcher():
    spec = importlib.util.spec_from_file_location("zoth_simplex_dispatcher", BIN_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


D = load_dispatcher()
GUARD_PORT = 18231


class StubBridge(SimpleNamespace):
    def __init__(self):
        super().__init__(ws=None, connected_contacts=set(), message_history=[])
        self.sent = []

    def send_msg_sync(self, recipient, text):
        self.sent.append((recipient, text))


def _raw(method, target, host="127.0.0.1", origin=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", GUARD_PORT, timeout=5.0)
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


def _healthy() -> bool:
    """Prove the stub server survived (used after transport-level refusals)."""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", GUARD_PORT, timeout=5.0)
        conn.request("GET", "/health", headers={"Host": "127.0.0.1"})
        ok = conn.getresponse().status == 200
        conn.close()
        return ok
    except OSError:
        return False


class TestSimplexHelpers(unittest.TestCase):
    def test_trusted_hosts(self):
        self.assertTrue(D._is_trusted_simplex_host("127.0.0.1:8767"))
        self.assertTrue(D._is_trusted_simplex_host("localhost"))
        self.assertTrue(D._is_trusted_simplex_host("[::1]:8767"))
        self.assertFalse(D._is_trusted_simplex_host("evil.example"))
        self.assertFalse(D._is_trusted_simplex_host("8.8.8.8"))
        self.assertFalse(D._is_trusted_simplex_host(""))
        self.assertFalse(D._is_trusted_simplex_host(None))

    def test_local_origin(self):
        self.assertTrue(D._is_local_simplex_origin(None))
        self.assertTrue(D._is_local_simplex_origin("http://127.0.0.1:3000"))
        self.assertFalse(D._is_local_simplex_origin("https://evil.example"))
        self.assertFalse(D._is_local_simplex_origin("null"))

    def test_allowlist_fail_closed(self):
        with mock.patch.dict(os.environ, {"SIMPLEX_ALLOWED_CONTACTS": "neal"}, clear=False):
            self.assertTrue(D.is_authorized_simplex_sender("neal"))
            self.assertTrue(D.is_authorized_simplex_sender("@Neal"))
            self.assertFalse(D.is_authorized_simplex_sender("stranger"))
            self.assertFalse(D.is_authorized_simplex_sender(""))
            self.assertFalse(D.is_authorized_simplex_sender(None))
        with mock.patch.dict(os.environ, {}, clear=True):
            # os.environ cleared -> allowlist empty -> deny everyone (secure default)
            self.assertFalse(D.is_authorized_simplex_sender("neal"))


class TestSimplexLiveGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = StubBridge()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", GUARD_PORT), D.SimpleXHTTPHandler)
        cls.httpd.bridge_ref = cls.stub
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_evil_host_403(self):
        status, _, _ = _raw("GET", "/health", host="evil.example")
        self.assertEqual(status, 403)

    def test_evil_origin_post_403(self):
        status, _, _ = _raw("POST", "/api/simplex/send", origin="https://evil.example",
                            body=json.dumps({"text": "hi"}))
        self.assertEqual(status, 403)

    def test_local_origin_post_ok(self):
        status, _, payload = _raw("POST", "/api/send", origin="http://127.0.0.1:3000",
                                  body=json.dumps({"text": "ping", "recipient": "neal"}))
        self.assertEqual(status, 200)
        data = json.loads(payload.decode())
        self.assertEqual(data["status"], "DELIVERED")
        self.assertEqual(self.stub.sent[-1], ("neal", "ping"))

    def test_oversized_body_413(self):
        # Server refuses without reading the body, so the client may take a
        # RST mid-send: either a 413 or a transport refusal proves rejection.
        try:
            status, _, _ = _raw("POST", "/api/send", body='{"text": "' + "x" * 300_000 + '"}')
        except (BrokenPipeError, ConnectionResetError, http.client.HTTPException, OSError):
            self.assertTrue(_healthy(), "server must survive oversized-body refusal")
            return
        self.assertEqual(status, 413)

    def test_malformed_and_nondict_400(self):
        status, _, _ = _raw("POST", "/api/send", body="{nope")
        self.assertEqual(status, 400)
        status, _, _ = _raw("POST", "/api/send", body="[1,2]")
        self.assertEqual(status, 400)

    def test_empty_text_400(self):
        status, _, _ = _raw("POST", "/api/send", body=json.dumps({"text": "  "}))
        self.assertEqual(status, 400)

    def test_banner_and_security_headers(self):
        status, headers, _ = _raw("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("Server", "").startswith("SimplexBridge"))
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "http://127.0.0.1")
        self.assertEqual(headers.get("Vary"), "Origin")
        self.assertIn("nosniff", headers.get("X-Content-Type-Options", ""))
        self.assertIn("frame-ancestors", headers.get("Content-Security-Policy", ""))

    def test_trusted_origin_echoed(self):
        _, headers, _ = _raw("GET", "/health", origin="http://localhost:3000")
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "http://localhost:3000")

    def test_unknown_path_404(self):
        status, _, _ = _raw("GET", "/nope")
        self.assertEqual(status, 404)

    def test_403s_carry_fleet_headers(self):
        _, headers, _ = _raw("GET", "/health", host="evil.example")
        self.assertIn("nosniff", headers.get("X-Content-Type-Options", ""))
        self.assertIn("frame-ancestors", headers.get("Content-Security-Policy", ""))
        _, headers, _ = _raw("POST", "/api/simplex/send", origin="https://evil.example",
                             body=json.dumps({"text": "hi"}))
        self.assertIn("nosniff", headers.get("X-Content-Type-Options", ""))

    def test_overlong_text_400(self):
        status, _, _ = _raw("POST", "/api/send",
                            body=json.dumps({"text": "x" * 3501}))
        self.assertEqual(status, 400)

    def test_send_failure_generic_500(self):
        real_send = self.stub.send_msg_sync

        def boom(recipient, text):
            raise RuntimeError("simplex socket exploded")

        self.stub.send_msg_sync = boom
        try:
            status, _, payload = _raw("POST", "/api/send",
                                      body=json.dumps({"text": "ping"}))
        finally:
            self.stub.send_msg_sync = real_send
        self.assertEqual(status, 500)
        data = json.loads(payload.decode())
        self.assertEqual(data, {"error": "Send failed"})

    def test_no_exception_text_in_handler_payloads(self):
        src = open(BIN_PATH, encoding="utf-8").read()
        handler = src.split("class SimpleXHTTPHandler")[1].split(
            "# ---", 1)[0]
        self.assertNotIn("str(e)", handler)


class TestDispatchGate(unittest.TestCase):
    def _bridge(self):
        b = D.SimpleXBridge.__new__(D.SimpleXBridge)
        b.ws = None
        b.sent = []

        async def fake_send(recipient, text):
            b.sent.append((recipient, text))

        b.send_msg = fake_send
        return b

    def test_stranger_shell_refused(self):
        with mock.patch.dict(os.environ, {"SIMPLEX_ALLOWED_CONTACTS": "neal"}, clear=False):
            b = self._bridge()
            asyncio.run(b._dispatch_command("stranger", "$ whoami"))
        self.assertEqual(len(b.sent), 1)
        self.assertIn("Unauthorized", b.sent[0][1])

    def test_owner_telemetry_allowed(self):
        with mock.patch.dict(os.environ, {"SIMPLEX_ALLOWED_CONTACTS": "neal"}, clear=False):
            b = self._bridge()
            asyncio.run(b._dispatch_command("@Neal", "/sys"))
        self.assertEqual(len(b.sent), 1)
        self.assertIn("Telemetry", b.sent[0][1])

    def test_empty_allowlist_refuses_everyone(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            b = self._bridge()
            asyncio.run(b._dispatch_command("neal", "/sys"))
        self.assertEqual(len(b.sent), 1)
        self.assertIn("Unauthorized", b.sent[0][1])


if __name__ == "__main__":
    unittest.main()

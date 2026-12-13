"""Opt-in transports: the Go sidecar (AGY_BRIDGE_TRANSPORT=go) and Go's h2 header order.

The sidecar tests drive a stub executable that speaks the framed protocol from
sidecar/README.md, so they run without a Go toolchain. The loopback test runs
the real sidecar/agy-sidecar and is skipped until `bash sidecar/build.sh` has run.
"""
import json
import os
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import agy_bridge as bridge  # noqa: E402

REAL_SIDECAR = os.path.join(REPO, "sidecar", "agy-sidecar")

STUB = r'''#!/usr/bin/env python3
import json, os, struct, sys
def read():
    h = sys.stdin.buffer.read(4)
    if len(h) < 4:
        sys.exit(0)
    n = struct.unpack(">I", h)[0]
    return sys.stdin.buffer.read(n)
def write(b):
    sys.stdout.buffer.write(struct.pack(">I", len(b)) + b)
    sys.stdout.buffer.flush()
while True:
    req = json.loads(read())
    with open(os.environ["STUB_SPEC"], "w") as f:
        json.dump(req, f)
    write(json.dumps({"id": 1, "type": "head", "status": 200, "proto": "HTTP/2.0",
                      "headers": [["content-type", "text/event-stream"]]}).encode())
    for chunk in (b"data: one\n\n", b"data: two\n\n", b"data: three\n\n"):
        write(chunk)
    write(b"")
'''


class SidecarCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.spec = os.path.join(self.tmp, "spec.json")
        self.stub = os.path.join(self.tmp, "stub")
        with open(self.stub, "w") as f:
            f.write(STUB)
        os.chmod(self.stub, 0o755)
        bridge._SIDECAR_WARNED = False
        bridge._SIDECAR_PROC = None

    def tearDown(self):
        proc, bridge._SIDECAR_PROC = bridge._SIDECAR_PROC, None
        if proc is not None and proc.poll() is None:
            proc.kill()
        if bridge._SIDECAR_LOCK.locked():
            bridge._SIDECAR_LOCK.release()
        bridge._SIDECAR_WARNED = False
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestSidecarPath(SidecarCase):
    def test_env_path_wins(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": self.stub}):
            self.assertEqual(bridge._sidecar_path(), self.stub)

    def test_env_path_missing_is_not_swapped_for_a_local_binary(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": "/nonexistent/agy-sidecar"}):
            self.assertIsNone(bridge._sidecar_path())

    def test_repo_binary_before_path_lookup(self):
        local = os.path.join(REPO, "sidecar", "agy-sidecar")
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": ""}), \
             mock.patch.object(bridge.os.path, "isfile", side_effect=lambda p: p == local), \
             mock.patch.object(bridge.shutil, "which") as which:
            self.assertEqual(bridge._sidecar_path(), local)
            which.assert_not_called()

    def test_path_lookup_last(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": ""}), \
             mock.patch.object(bridge.os.path, "isfile", return_value=False), \
             mock.patch.object(bridge.shutil, "which", return_value="/usr/bin/agy-sidecar") as which:
            self.assertEqual(bridge._sidecar_path(), "/usr/bin/agy-sidecar")
            which.assert_called_once_with("agy-sidecar")


class TestGoStream(SidecarCase):
    def _stream(self, headers=None):
        return bridge._cloud_stream(
            "/v1internal:streamGenerateContent?alt=sse", b'{"probe":1}',
            headers if headers is not None else {"Content-Type": "application/json"},
            timeout=5)

    def test_handshake_and_multi_chunk_stream(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": self.stub, "STUB_SPEC": self.spec}), \
             mock.patch.object(bridge, "_HTTP_MODE", "go"):
            resp = self._stream({"Content-Type": "application/json", "Accept": "text/event-stream"})
            self.assertEqual(resp.status, 200)
            chunks = []
            while True:
                chunk = resp.read1(65536)
                if not chunk:
                    break
                chunks.append(chunk)
            resp.close()
        self.assertEqual(b"".join(chunks), b"data: one\n\ndata: two\n\ndata: three\n\n")
        self.assertEqual(len(chunks), 3)
        with open(self.spec) as f:
            sent = json.load(f)
        self.assertEqual(sent["url"], f"https://{bridge.HOST}/v1internal:streamGenerateContent?alt=sse")
        self.assertEqual(sent["method"], "POST")
        self.assertEqual(sent["headers"], [["Content-Type", "application/json"],
                                           ["Accept", "text/event-stream"]])
        self.assertEqual(json.loads(__import__("base64").b64decode(sent["body_b64"])), {"probe": 1})
        self.assertEqual(sent["timeout_ms"], 5000)

    def test_missing_binary_falls_back_once_and_never_raises(self):
        class Resp:
            status = 200
            reason = "OK"
            headers = {}

        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": "/nonexistent/agy-sidecar"}), \
             mock.patch.object(bridge, "_HTTP_MODE", "go"), \
             mock.patch.object(bridge, "_http2_available", return_value=False), \
             mock.patch.object(bridge, "_cloud_request", return_value=(object(), Resp())), \
             mock.patch.object(bridge, "logerr") as logerr:
            self.assertEqual(self._stream().status, 200)
            self.assertEqual(self._stream().status, 200)
            self.assertEqual(logerr.call_count, 1)
            self.assertIn("fallback", logerr.call_args[0][0])

    def test_health_transport_reports_1_1_when_go_has_no_binary(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": "/nonexistent/agy-sidecar"}), \
             mock.patch.object(bridge, "_HTTP_MODE", "go"), \
             mock.patch.object(bridge, "_http2_available", return_value=False):
            self.assertEqual(bridge._effective_http_mode(), "1.1")

    def test_health_transport_reports_go_when_binary_present(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": self.stub}), \
             mock.patch.object(bridge, "_HTTP_MODE", "go"):
            self.assertEqual(bridge._effective_http_mode(), "go")


class TestH2GoOrder(unittest.TestCase):
    def _fake_patch(self, install):
        return types.SimpleNamespace(install=install)

    def test_enabled_by_default_and_explicit_opt_out(self):
        self.assertTrue(bridge._h2_go_order_from_env({}))
        for value in ("1", "true", "yes", "on", "anything"):
            self.assertTrue(bridge._h2_go_order_from_env({"AGY_BRIDGE_H2_GO_ORDER": value}))
        for value in ("0", "false", "no", "off", " OFF "):
            self.assertFalse(bridge._h2_go_order_from_env({"AGY_BRIDGE_H2_GO_ORDER": value}))

    def test_effective_only_on_h2(self):
        with mock.patch.object(bridge, "_H2_GO_ORDER", True):
            for mode, expected in (("h2", True), ("auto", False), ("go", False), ("1.1", False)):
                with mock.patch.object(bridge, "_HTTP_MODE", mode), \
                     mock.patch.object(bridge, "_http2_available", return_value=True), \
                     mock.patch.object(bridge, "_sidecar_path", return_value="/bin/true"):
                    self.assertIs(bridge._h2_go_order_effective(), expected, mode)

    def test_install_runs_once_on_h2(self):
        install = mock.Mock()
        fake_httpcore = types.SimpleNamespace(__version__="1.0.9")
        with mock.patch.object(bridge, "_H2_GO_ORDER", True), \
             mock.patch.object(bridge, "_HTTP_MODE", "h2"), \
             mock.patch.object(bridge, "_H2_ORDER_STATE", None), \
             mock.patch.object(bridge, "_load_go_order_patch", return_value=self._fake_patch(install)), \
             mock.patch.dict(sys.modules, {"httpcore": fake_httpcore}), \
             mock.patch.object(bridge, "logerr") as logerr:
            self.assertEqual(bridge._ensure_h2_go_order(), "go-order")
            self.assertEqual(bridge._ensure_h2_go_order(), "go-order")
        self.assertEqual(install.call_count, 1)
        self.assertIn("httpcore 1.0.9", logerr.call_args[0][0])

    def test_no_patch_when_disabled(self):
        install = mock.Mock()
        with mock.patch.object(bridge, "_H2_GO_ORDER", False), \
             mock.patch.object(bridge, "_HTTP_MODE", "h2"), \
             mock.patch.object(bridge, "_H2_ORDER_STATE", None), \
             mock.patch.object(bridge, "_load_go_order_patch", return_value=self._fake_patch(install)):
            self.assertEqual(bridge._ensure_h2_go_order(), "stock")
        install.assert_not_called()

    def test_no_patch_when_transport_cannot_use_it(self):
        for mode in ("go", "1.1"):
            install = mock.Mock()
            with mock.patch.object(bridge, "_H2_GO_ORDER", True), \
                 mock.patch.object(bridge, "_HTTP_MODE", mode), \
                 mock.patch.object(bridge, "_H2_ORDER_STATE", None), \
                 mock.patch.object(bridge, "_sidecar_path", return_value="/bin/true"), \
                 mock.patch.object(bridge, "_load_go_order_patch", return_value=self._fake_patch(install)):
                self.assertEqual(bridge._ensure_h2_go_order(), "stock", mode)
            install.assert_not_called()

    def test_guard_rejection_does_not_raise(self):
        install = mock.Mock(side_effect=RuntimeError("httpcore 9.9 changed"))
        with mock.patch.object(bridge, "_H2_GO_ORDER", True), \
             mock.patch.object(bridge, "_HTTP_MODE", "h2"), \
             mock.patch.object(bridge, "_H2_ORDER_STATE", None), \
             mock.patch.object(bridge, "_load_go_order_patch", return_value=self._fake_patch(install)), \
             mock.patch.object(bridge, "logerr") as logerr:
            self.assertEqual(bridge._ensure_h2_go_order(), "rejected")
            self.assertEqual(logerr.call_count, 1)


SSE_BODY = b'data: {"n":1}\n\ndata: {"n":2}\n\ndata: {"n":3}\n\n'


def _cert(dirname):
    """Self-signed cert for 127.0.0.1 that Go will accept via SSL_CERT_FILE."""
    cert, key = os.path.join(dirname, "c.pem"), os.path.join(dirname, "k.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
         "-out", cert, "-days", "2", "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1",
         "-addext", "basicConstraints=critical,CA:TRUE"],
        check=True, capture_output=True)
    return cert, key


@unittest.skipUnless(os.path.isfile(REAL_SIDECAR) and os.access(REAL_SIDECAR, os.X_OK),
                     "sidecar/agy-sidecar not built (bash sidecar/build.sh)")
class TestLoopbackSSE(SidecarCase):
    def test_go_mode_streams_sse_from_loopback(self):
        cert, key = _cert(self.tmp)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for line in SSE_BODY.split(b"\n\n")[:-1]:
                    self.wfile.write(line + b"\n\n")
                    self.wfile.flush()
                self.close_connection = True

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_SIDECAR": REAL_SIDECAR,
                                              "SSL_CERT_FILE": cert}), \
                 mock.patch.object(bridge, "HOST", f"127.0.0.1:{port}"), \
                 mock.patch.object(bridge, "_HTTP_MODE", "go"):
                resp = bridge._cloud_stream("/v1internal:streamGenerateContent?alt=sse",
                                            b'{"probe":1}', {"Content-Type": "application/json"}, 10)
                chunks = []
                while True:
                    chunk = resp.read1(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                resp.close()
            self.assertEqual(b"".join(chunks), SSE_BODY)
            self.assertGreaterEqual(len(chunks), 3)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()

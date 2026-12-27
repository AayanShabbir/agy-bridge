"""Offline tests for agy_bridge. No network, no real credentials."""
import base64
import copy
from collections import OrderedDict
import gzip
import http.client
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import agy_bridge as bridge  # noqa: E402
import agy_tool_schema as tool_schema  # noqa: E402


class ConfigPathTests(unittest.TestCase):
    def test_env_var_sets_config_dir(self):
        self.assertEqual(bridge._config_dir({"AGY_BRIDGE_HOME": "/tmp/agy-x"}), "/tmp/agy-x")

    def test_default_config_dir_is_under_dot_config(self):
        expected = os.path.join(os.path.expanduser("~"), ".config", "agy-bridge")
        self.assertEqual(bridge._config_dir({}), expected)

    def test_empty_env_value_falls_back_to_default(self):
        expected = os.path.join(os.path.expanduser("~"), ".config", "agy-bridge")
        self.assertEqual(bridge._config_dir({"AGY_BRIDGE_HOME": ""}), expected)

    def test_state_files_follow_config_dir_on_fresh_import(self):
        # Import in a clean interpreter so module-level paths reflect the env var.
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGY_BRIDGE_HOME=tmp)
            code = ("import agy_bridge as b; "
                    "print(b.CONFIG_DIR); print(b.OAUTH_FILE); print(b.TOKEN_CACHE); print(b.SIG_DB)")
            out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            lines = out.stdout.strip().split("\n")
            self.assertEqual(lines[0], tmp)
            self.assertEqual(lines[1], os.path.join(tmp, "oauth_client.json"))
            self.assertEqual(lines[2], os.path.join(tmp, "token_cache.json"))
            # SIG_DB is set from CONFIG_DIR; the sqlite file is created lazily, not at import.
            self.assertEqual(lines[3], os.path.join(tmp, "signatures.db"))
            self.assertFalse(os.path.exists(os.path.join(tmp, "signatures.db")))

    def test_token_file_env_override(self):
        env = dict(os.environ, AGY_BRIDGE_TOKEN_FILE="/tmp/agy-token-x")
        code = "import agy_bridge as b; print(b.TOKEN_FILE)"
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "/tmp/agy-token-x")


class OAuthClientTests(unittest.TestCase):
    def setUp(self):
        self._saved = (bridge.OAUTH_FILE, bridge.TOKEN_CACHE, dict(bridge._tok))
        self.tmp = tempfile.mkdtemp()
        bridge.OAUTH_FILE = os.path.join(self.tmp, "oauth_client.json")
        bridge.TOKEN_CACHE = os.path.join(self.tmp, "token_cache.json")
        bridge._tok.update({"access_token": None, "expires": 0})

    def tearDown(self):
        bridge.OAUTH_FILE, bridge.TOKEN_CACHE = self._saved[0], self._saved[1]
        bridge._tok.clear()
        bridge._tok.update(self._saved[2])

    def test_missing_client_file_raises_clear_error(self):
        with self.assertRaises(RuntimeError) as cm:
            bridge.load_oauth_client()
        self.assertIn("OAuth client file not found", str(cm.exception))
        self.assertIn(bridge.OAUTH_FILE, str(cm.exception))

    def test_client_without_required_keys_is_rejected(self):
        with open(bridge.OAUTH_FILE, "w") as f:
            json.dump({"client_id": "only-id"}, f)
        with self.assertRaises(RuntimeError) as cm:
            bridge.load_oauth_client()
        self.assertIn("client_secret", str(cm.exception))

    def test_no_network_call_without_credentials(self):
        # With no client file, token acquisition must fail before any HTTP request.
        with mock.patch.object(bridge.urllib.request, "urlopen") as urlopen:
            with self.assertRaises(RuntimeError):
                bridge.get_access_token()
            urlopen.assert_not_called()

    def test_module_exposes_public_api(self):
        # Import-without-files safety is covered by ConfigPathTests (fresh interpreter).
        self.assertTrue(callable(bridge.build_request))
        self.assertTrue(callable(bridge.map_messages))


class KeychainTokenTests(unittest.TestCase):
    """Keychain token source: decode is pure; `security` is never invoked."""

    def setUp(self):
        self._saved = bridge.TOKEN_FILE
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        bridge.TOKEN_FILE = self._saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _token_file(self, refresh_token):
        path = os.path.join(self.tmp, "token.json")
        with open(path, "w") as f:
            json.dump({"token": {"refresh_token": refresh_token}}, f)
        return path

    def test_decode_go_keyring_payload_from_file(self):
        payload = {"auth_method": "oauth", "unified": True,
                   "token": {"access_token": "at-stub", "refresh_token": "rt-stub",
                             "expiry": "2027-01-01T00:00:00Z"}}
        path = os.path.join(self.tmp, "item.b64")
        with open(path, "w") as f:
            f.write("go-keyring-base64:" + base64.b64encode(json.dumps(payload).encode()).decode())
        with open(path) as f:
            raw = f.read()
        self.assertEqual(bridge._refresh_token_from_keyring(raw), "rt-stub")
        self.assertTrue(bridge._keyring_token(raw)["unified"])

    def test_decode_plain_json_payload(self):
        self.assertEqual(bridge._refresh_token_from_keyring(json.dumps({"refresh_token": "rt-plain"})), "rt-plain")

    def test_keychain_source_reads_item_and_skips_file_fallback(self):
        bridge.TOKEN_FILE = self._token_file("rt-file")
        item = "go-keyring-base64:" + base64.b64encode(
            json.dumps({"token": {"refresh_token": "rt-keychain"}}).encode()).decode()
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_TOKEN_SOURCE": "keychain"}, clear=True), \
             mock.patch.object(bridge.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=item)) as run:
            self.assertEqual(bridge.load_refresh_token(), "rt-keychain")
        run.assert_called_once()
        self.assertEqual(run.call_args[0][0][:3], ["security", "find-generic-password", "-s"])

    def test_keychain_source_absent_item_raises_clear_error(self):
        bridge.TOKEN_FILE = self._token_file("rt-file")  # must not be consulted
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_TOKEN_SOURCE": "keychain"}, clear=True), \
             mock.patch.object(bridge.subprocess, "run",
                               return_value=mock.Mock(returncode=44, stdout="", stderr="item not found")):
            with self.assertRaises(RuntimeError) as cm:
                bridge.load_refresh_token()
        self.assertIn("Keychain", str(cm.exception))
        self.assertIn("antigravity-unified", str(cm.exception))

    def test_token_file_wins_over_keychain(self):
        path = self._token_file("rt-file")
        bridge.TOKEN_FILE = path
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_TOKEN_SOURCE": "keychain",
                                          "AGY_BRIDGE_TOKEN_FILE": path}, clear=True), \
             mock.patch.object(bridge.subprocess, "run") as run:
            self.assertEqual(bridge.load_refresh_token(), "rt-file")
        run.assert_not_called()

    def test_token_source_kind(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bridge.token_source(), "file")
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_TOKEN_SOURCE": "keychain"}, clear=True):
            self.assertEqual(bridge.token_source(), "keychain")
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_TOKEN_SOURCE": "keychain",
                                          "AGY_BRIDGE_TOKEN_FILE": "/tmp/x"}, clear=True):
            self.assertEqual(bridge.token_source(), "file")


class RequestMappingTests(unittest.TestCase):
    MESSAGES = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "get_weather", "arguments": "{\"city\": \"Paris\"}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "name": "get_weather", "content": "{\"temp\": 21}"},
    ]
    TOOLS = [{"type": "function", "function": {
        "name": "get_weather", "description": "weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                       "required": ["city"]}}}]

    def build(self, model="gemini-3.8-flash-high", messages=None, tools=None, params=None):
        return bridge.build_request(model, messages or self.MESSAGES, tools if tools is not None else self.TOOLS,
                                    None, False, "req-1", params=params or {})

    def test_envelope_fields(self):
        req = self.build()
        self.assertEqual(req["project"], "aicode-consumers")
        self.assertEqual(req["model"], "gemini-3.8-flash-high")
        self.assertEqual(req["requestType"], "agent")
        self.assertEqual(req["requestId"], "req-1")

    def test_system_message_becomes_system_instruction(self):
        text = self.build()["request"]["systemInstruction"]["parts"][0]["text"]
        self.assertTrue(text.startswith("<identity>\nYou are Antigravity"), text)
        self.assertTrue(text.endswith("\n\nBe brief."), text[-40:])

    def test_conversation_roles_and_parts(self):
        contents = self.build()["request"]["contents"]
        self.assertEqual([c["role"] for c in contents], ["user", "model", "user"])
        text = contents[0]["parts"][0]["text"]
        self.assertTrue(text.startswith("<USER_REQUEST>\nhi\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"), text)
        self.assertRegex(text, r"The current local time is: \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}\.\n</ADDITIONAL_METADATA>$")
        self.assertEqual(contents[1]["parts"], [{"functionCall": {"name": "get_weather", "args": {"city": "Paris"}}}])
        fr = contents[2]["parts"][0]["functionResponse"]
        self.assertEqual(fr["name"], "get_weather")
        self.assertEqual(fr["response"], {"temp": 21})

    def test_tool_declaration_keeps_supported_schema_keys(self):
        decl = self.build()["request"]["tools"][0]["functionDeclarations"][0]
        self.assertEqual(decl["name"], "get_weather")
        self.assertEqual(decl["parameters"]["required"], ["city"])
        self.assertEqual(decl["parameters"]["properties"]["city"], {"type": "string"})

    def test_high_suffix_maps_to_high_thinking_level(self):
        gc = self.build()["request"]["generationConfig"]
        self.assertEqual(gc["thinkingConfig"], {"includeThoughts": True, "thinkingLevel": "HIGH"})

    def test_session_id_is_deterministic_when_absent(self):
        a = self.build()["request"]["sessionId"]
        b = self.build()["request"]["sessionId"]
        self.assertRegex(a, r"^-?\d+$")
        self.assertEqual(a, b)

    def test_claude_alias_maps_model_and_sets_tool_ids(self):
        req = self.build(model="claude-sonnet-5-5")
        self.assertEqual(req["model"], "claude-sonnet-5-5-medium")
        self.assertEqual(req["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "MEDIUM")
        contents = req["request"]["contents"]
        call = contents[1]["parts"][0]["functionCall"]
        resp = contents[2]["parts"][0]["functionResponse"]
        self.assertEqual(call["id"], "call_1")
        self.assertEqual(resp["id"], "call_1")

    def test_orphan_tool_result_is_observed_as_text(self):
        msgs = [{"role": "user", "content": "go"},
                {"role": "tool", "tool_call_id": "missing", "name": "lookup", "content": "{\"ok\": true}"}]
        contents = self.build(messages=msgs, tools=None)["request"]["contents"]
        self.assertEqual(contents[1]["role"], "user")
        self.assertIn("[Observed output of lookup]", contents[1]["parts"][0]["text"])

    def test_stop_and_temperature_params_forwarded(self):
        gc = self.build(params={"temperature": 0.2, "stop": ["END"]})["request"]["generationConfig"]
        self.assertEqual(gc["temperature"], 0.2)
        self.assertEqual(gc["stopSequences"], ["END"])

    def test_max_tokens_is_not_forwarded(self):
        # The client's budget is dropped; the app's own 262144 cap is what goes up.
        gc = self.build(params={"max_tokens": 10})["request"]["generationConfig"]
        self.assertEqual(gc["maxOutputTokens"], 262144)


class SanitizeTests(unittest.TestCase):
    def test_dollar_ref_key_is_renamed(self):
        out = bridge._sanitize_function_response({"$ref": "#/definitions/Foo"})
        self.assertEqual(out, {"ref": "#/definitions.Foo"})

    def test_nested_values_are_sanitized(self):
        out = bridge._sanitize_function_response({"a": [{"$ref": "#/definitions/Bar"}]})
        self.assertEqual(out, {"a": [{"ref": "#/definitions.Bar"}]})


class SignatureStoreTests(unittest.TestCase):
    def setUp(self):
        self._saved = (bridge.SIG_DB, dict(bridge.SIG_CACHE))
        self.tmp = tempfile.mkdtemp()
        bridge.SIG_DB = os.path.join(self.tmp, "signatures.db")
        bridge.SIG_CACHE.clear()

    def tearDown(self):
        bridge._sig_close()
        bridge.SIG_DB = self._saved[0]
        bridge.SIG_CACHE.clear()
        bridge.SIG_CACHE.update(self._saved[1])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_round_trip_survives_cache_clear(self):
        bridge.sig_put("call_abc", "SIG-VALUE")
        bridge.SIG_CACHE.clear()  # simulate a restart: only the sqlite store remains
        self.assertEqual(bridge.sig_get("call_abc"), "SIG-VALUE")

    def test_unknown_and_empty_inputs(self):
        self.assertEqual(bridge.sig_get("nope"), "")
        bridge.sig_put("", "x")
        bridge.sig_put("call_empty", "")
        self.assertEqual(bridge.sig_get(""), "")
        self.assertEqual(bridge.sig_get("call_empty"), "")


class SSEParsingTests(unittest.TestCase):
    BODY = (
        b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"Hel"},{"text":"lo","thought":true}]}}]}}\n\n'
        b'data: {"response":{"candidates":[{"content":{"parts":[{"functionCall":{"name":"f","args":{"a":1}},'
        b'"thoughtSignature":"SIG"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5}}}\n\n'
    )

    def test_stream_splits_into_two_frames(self):
        frames = list(bridge.parse_sse_stream(io.BytesIO(self.BODY)))
        self.assertEqual(len(frames), 2)

    def test_text_and_thought_frame(self):
        frame = next(bridge.parse_sse_stream(io.BytesIO(self.BODY)))
        texts, thoughts, tools, finish, _ = bridge.extract_from_frame(frame)
        self.assertEqual(texts, ["Hel"])
        self.assertEqual(thoughts, ["lo"])
        self.assertEqual(tools, [])
        self.assertIsNone(finish)

    def test_function_call_frame(self):
        frames = list(bridge.parse_sse_stream(io.BytesIO(self.BODY)))
        texts, _, tools, finish, usage = bridge.extract_from_frame(frames[1])
        self.assertEqual(texts, [])
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "f")
        self.assertEqual(tools[0]["args"], {"a": 1})
        self.assertEqual(tools[0]["_thoughtSignature"], "SIG")
        self.assertEqual(finish, "STOP")
        self.assertEqual(usage, {"promptTokenCount": 5})

    def test_malformed_frame_is_skipped(self):
        bad = b'data: {not json}\n\ndata: {"response":{"candidates":[]}}\n\n'
        self.assertEqual(len(list(bridge.parse_sse_stream(io.BytesIO(bad)))), 1)


class HealthEndpointTests(unittest.TestCase):
    """Real HTTP round trip against the handler, with no credentials present."""

    def setUp(self):
        self._saved = (bridge.OAUTH_FILE, bridge.TOKEN_CACHE, dict(bridge._tok))
        tmp = tempfile.mkdtemp()
        bridge.OAUTH_FILE = os.path.join(tmp, "missing_oauth.json")
        bridge.TOKEN_CACHE = os.path.join(tmp, "missing_cache.json")
        bridge._tok.update({"access_token": None, "expires": 0})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), bridge.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        bridge.OAUTH_FILE, bridge.TOKEN_CACHE = self._saved[0], self._saved[1]
        bridge._tok.clear()
        bridge._tok.update(self._saved[2])

    def test_health_reports_degraded_without_credentials(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
             urllib.request.urlopen(self.base + "/health", timeout=10) as r:
            body = json.load(r)
        self.assertEqual(r.status, 200)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["lane"], "agy-bridge")
        self.assertEqual(body["token_source"], "file")

    def test_models_endpoint_lists_models(self):
        with urllib.request.urlopen(self.base + "/v1/models", timeout=10) as r:
            body = json.load(r)
        ids = [m["id"] for m in body["data"]]
        self.assertTrue(ids)
        self.assertTrue(all(m.get("owned_by") == "agy-bridge" for m in body["data"]))
        self.assertIn("gemini-3.8-flash-high", ids)
        self.assertIn("gemini-4-hydrogen-high", ids)
        self.assertIn("gemini-4-neon-xhigh", ids)


class Phase1AndRound2Tests(unittest.TestCase):
    def setUp(self):
        self._saved = (bridge.SIG_DB, bridge.TOKEN_CACHE, bridge.OAUTH_FILE, dict(bridge._tok), dict(bridge.SIG_CACHE))
        self.tmp = tempfile.mkdtemp()
        bridge.SIG_DB = os.path.join(self.tmp, "signatures.db")
        bridge.TOKEN_CACHE = os.path.join(self.tmp, "token_cache.json")
        bridge.OAUTH_FILE = os.path.join(self.tmp, "oauth_client.json")
        bridge.SIG_CACHE.clear()
        with bridge._POOL_LOCK:
            while bridge._POOL:
                item = bridge._POOL.pop()
                bridge._pool_close(item[0] if isinstance(item, tuple) else item)

    def tearDown(self):
        bridge._sig_close()
        with bridge._POOL_LOCK:
            while bridge._POOL:
                item = bridge._POOL.pop()
                bridge._pool_close(item[0] if isinstance(item, tuple) else item)
        bridge.SIG_DB, bridge.TOKEN_CACHE, bridge.OAUTH_FILE = self._saved[0], self._saved[1], self._saved[2]
        bridge._tok.clear()
        bridge._tok.update(self._saved[3])
        bridge.SIG_CACHE.clear()
        bridge.SIG_CACHE.update(self._saved[4])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_gemini_tool_call_id_to_name_pairing_without_msg_name(self):
        msgs = [
            {"role": "user", "content": "check"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_pair_1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
                {"id": "call_pair_2", "type": "function", "function": {"name": "write_file", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "call_pair_1", "content": '{"ok": true}'},
            {"role": "tool", "tool_call_id": "call_pair_2", "content": "done"},
        ]
        contents, _, _ = bridge.map_messages(msgs, None, None, model="gemini-4-hydrogen-high")
        self.assertEqual(len(contents), 3)
        parts = contents[2]["parts"]
        self.assertEqual([p["functionResponse"]["name"] for p in parts], ["read_file", "write_file"])

    def test_xhigh_maps_to_high_thinking_level(self):
        msgs = [{"role": "user", "content": "hi"}]
        for m in ("gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-tiered-xhigh", "gemini-4-neon-xhigh"):
            req = bridge.build_request(m, msgs, None, None, True, "rid-x")
            self.assertEqual(req["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "HIGH", m)

    def test_gzip_request_compression_and_compact_json(self):
        captured = []

        class MockResp:
            def __init__(self, body=b'{"ok":true}'):
                self.status = 200
                self.reason = "OK"
                self.headers = {}
                self._buf = io.BytesIO(body)
                self.will_close = False
            def read(self, n=-1):
                return self._buf.read(n)
            def read1(self, n=65536):
                return self._buf.read(n)
            def isclosed(self):
                return self._buf.tell() >= len(self._buf.getvalue())
            def close(self):
                pass

        def fake_cloud_request(method, path, body_bytes, headers, timeout):
            captured.append((path, body_bytes, dict(headers)))
            return mock.MagicMock(), MockResp()

        with mock.patch.object(bridge, "_HTTP_MODE", "1.1"), \
             mock.patch.object(bridge, "_cloud_request", side_effect=fake_cloud_request), \
             mock.patch.object(bridge, "_pool_put"):
            bridge._cloud_post("/small", {"k": 1, "arr": [1, 2]})
            _, small_body, small_hdrs = captured[-1]
            self.assertEqual(small_body, b'{"k":1, "arr":[1, 2]}')
            self.assertNotIn("Content-Encoding", small_hdrs)

            big = {"blob": "a" * 2048}
            bridge._cloud_post("/big", big)
            _, big_body, big_hdrs = captured[-1]
            # The app never compresses its request bodies, so neither do we.
            self.assertNotIn("Content-Encoding", big_hdrs)
            self.assertNotIn("Accept-Encoding", big_hdrs)
            self.assertEqual(json.loads(big_body), big)

            raw = b"y" * 1500
            r = bridge._cloud_stream("/v1internal:streamGenerateContent?alt=sse", raw, headers={"Authorization": "Bearer t"})
            r.close()
            _, s_body, s_hdrs = captured[-1]
            self.assertNotIn("Content-Encoding", s_hdrs)
            self.assertNotIn("Accept-Encoding", s_hdrs)
            self.assertEqual(s_body, raw)


    def test_gzipped_upstream_json_is_unwrapped(self):
        # We ask for gzip to match the app, so JSON responses can arrive compressed.
        payload = {"models": {"gemini-4-neon-medium": {}}}
        blob = gzip.compress(json.dumps(payload).encode())
        self.assertEqual(bridge._maybe_gunzip(blob), json.dumps(payload).encode())
        self.assertEqual(bridge._maybe_gunzip(b'{"a":1}'), b'{"a":1}')

    @staticmethod
    def _header_values(hdrs, name):
        return [v for k, v in dict(hdrs or {}).items() if k.lower() == name]

    def test_stdlib_transport_sends_exactly_gzip_accept_encoding(self):
        conn = mock.MagicMock()
        conn.sock = None
        with mock.patch.object(bridge, "_pool_get", return_value=(conn, False)), \
             mock.patch.object(bridge, "_pool_put"):
            bridge._cloud_request("POST", "/p", b"{}",
                                  {"Authorization": "Bearer t", "accept-encoding": "gzip, deflate"},
                                  10)
        sent = conn.request.call_args.kwargs["headers"]
        self.assertEqual(sent["Accept-Encoding"], "gzip")
        self.assertEqual(self._header_values(sent, "accept-encoding"), ["gzip"])

    def test_h2_transport_sends_exactly_gzip_accept_encoding(self):
        client = mock.MagicMock()
        client.send.return_value.status_code = 200
        client.send.return_value.headers = {}
        client.send.return_value.iter_bytes.return_value = iter(())
        fake_httpx = mock.MagicMock()
        fake_httpx.Client.return_value = client
        with mock.patch.dict(sys.modules, {"httpx": fake_httpx}):
            bridge._h2_stream("/x", b"{}", {"Authorization": "Bearer t"}, 10).close()
        sent = client.build_request.call_args.kwargs["headers"]
        self.assertEqual(sent["Accept-Encoding"], "gzip")
        self.assertEqual(self._header_values(sent, "accept-encoding"), ["gzip"])

    def test_pool_idle_ttl_and_stale_socket_retry(self):
        for exc_cls in (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError,
                        ssl.SSLEOFError, TimeoutError, http.client.CannotSendRequest, http.client.BadStatusLine):
            self.assertIn(exc_cls, bridge._RETRYABLE_NET)

        stale = mock.MagicMock()
        stale.sock = mock.MagicMock()
        fresh = mock.MagicMock()
        fresh.sock = mock.MagicMock()
        now = time.monotonic()
        with bridge._POOL_LOCK:
            bridge._POOL.append((stale, now - 60.0))
            bridge._POOL.append((fresh, now - 5.0))
        got, reused = bridge._pool_get(10)
        self.assertIs(got, fresh)
        self.assertTrue(reused)

        with mock.patch.object(http.client, "HTTPSConnection", return_value=mock.MagicMock()) as m_https:
            got2, reused2 = bridge._pool_get(10)
            self.assertFalse(reused2)
            m_https.assert_called_once()
        stale.close.assert_called_once()

        # Stale pooled socket raising ssl.SSLEOFError retries once on fresh socket
        bad_pooled = mock.MagicMock()
        bad_pooled.sock = mock.MagicMock()
        bad_pooled.request.side_effect = ssl.SSLEOFError("eof")
        good_fresh = mock.MagicMock()
        good_fresh.sock = None
        good_resp = mock.MagicMock()
        good_fresh.getresponse.return_value = good_resp
        with bridge._POOL_LOCK:
            bridge._POOL.append((bad_pooled, time.monotonic()))
        with mock.patch.object(http.client, "HTTPSConnection", return_value=good_fresh):
            c, r = bridge._cloud_request("POST", "/p", b"{}", {}, 10)
        self.assertIs(c, good_fresh)
        self.assertIs(r, good_resp)
        bad_pooled.close.assert_called_once()

    def test_401_token_invalidation_and_retry(self):
        with open(bridge.TOKEN_CACHE, "w") as f:
            json.dump({"access_token": "stale", "expires": time.time() + 3600}, f)
        bridge._tok.update({"access_token": "stale", "expires": time.time() + 3600})

        seen = []
        toks = iter(["stale", "refreshed"])

        def fake_stream(path, body_bytes, headers=None, timeout=180):
            seen.append(headers["Authorization"])
            if len(seen) == 1:
                raise urllib.error.HTTPError("https://example.invalid", 401, "Unauthorized", {}, io.BytesIO(b"expired"))
            return "stream_ok"

        with mock.patch.object(bridge, "get_access_token", side_effect=lambda: next(toks)) as m_tok, \
             mock.patch.object(bridge, "_cloud_stream", side_effect=fake_stream):
            out = bridge.call_upstream(b"{}")
        self.assertEqual(out, "stream_ok")
        self.assertEqual(seen, ["Bearer stale", "Bearer refreshed"])
        self.assertEqual(m_tok.call_count, 2)
        self.assertIsNone(bridge._tok["access_token"])
        self.assertFalse(os.path.exists(bridge.TOKEN_CACHE))

    def test_linear_map_messages_and_stateless_tool_schema_conversion(self):
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "desc",
                    "parameters": {
                        "$schema": "http://json-schema.org/draft-07/schema#",
                        "additionalProperties": False,
                        "type": ["string", "null"],
                        "properties": {
                            "q": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                            "tags": {"type": "array", "items": {"type": "string", "$comment": "drop"}},
                        },
                        "required": ["q", "extra"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "union_tool",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "choice": {"oneOf": [{"type": "integer", "minimum": 1}, {"type": "string"}]},
                            "flag": {"type": ["boolean", "null"]},
                            "kind": {"const": "fast"},
                            "bad_enum": {"enum": [None, True, "a", 2]},
                        },
                        "required": ["choice", "missing"],
                    },
                },
            },
            {
                "name": "flat_empty_params",
                "parameters": None,
            },
            {
                "type": "function",
                "function": {"name": "default_params"},
            },
        ]
        tools_snapshot = copy.deepcopy(tools)
        msgs = [{"role": "user", "content": "hi"}]

        # Gemini family: deterministic output, order preserved, mutation isolated, input untouched.
        r1 = bridge.build_request("gemini-4-hydrogen-high", msgs, tools, None, True, "r1")
        r2 = bridge.build_request("gemini-4-hydrogen-high", msgs, tools, None, True, "r2")
        self.assertEqual(r1["request"]["tools"], r2["request"]["tools"])
        self.assertEqual(tools, tools_snapshot)

        decls = r1["request"]["tools"][0]["functionDeclarations"]
        self.assertEqual([d["name"] for d in decls], ["lookup", "union_tool", "flat_empty_params", "default_params"])
        self.assertEqual(decls[0]["parameters"]["type"], "string")
        self.assertTrue(decls[0]["parameters"]["nullable"])
        self.assertNotIn("$schema", decls[0]["parameters"])
        self.assertEqual(decls[0]["parameters"]["required"], ["q"])
        self.assertEqual(decls[0]["parameters"]["properties"]["q"], {"type": "string", "nullable": True})
        self.assertEqual(decls[1]["parameters"]["properties"]["kind"], {"enum": ["fast"]})
        self.assertEqual(decls[1]["parameters"]["properties"]["bad_enum"], {"enum": ["a", "2"]})
        self.assertEqual(decls[2]["parameters"], {"type": "object"})
        self.assertEqual(decls[3]["parameters"], {"type": "object", "properties": {}})

        # Mutate returned structures (top-level and nested lists/dicts); subsequent calls must stay clean.
        decls[0]["parameters"]["type"] = "MUTATED"
        decls[0]["parameters"]["required"].append("MUTATED")
        decls[0]["parameters"]["properties"]["q"]["type"] = "MUTATED"
        r3 = bridge.build_request("gemini-4-hydrogen-high", msgs, tools, None, True, "r3")
        self.assertEqual(r3["request"]["tools"], r2["request"]["tools"])
        self.assertEqual(tools, tools_snapshot)

        # Claude family: unions promoted to first concrete branch, None/{} params -> {}, input untouched.
        c1 = bridge.build_request("claude-sonnet-5-5-high", msgs, tools, None, True, "c1")
        c2 = bridge.build_request("claude-sonnet-5-5-high", msgs, tools, None, True, "c2")
        self.assertEqual(c1["request"]["tools"], c2["request"]["tools"])
        self.assertEqual(tools, tools_snapshot)
        cdecls = c1["request"]["tools"][0]["functionDeclarations"]
        self.assertEqual(cdecls[0]["parameters"]["type"], "string")
        self.assertNotIn("nullable", cdecls[0]["parameters"])
        self.assertEqual(cdecls[1]["parameters"]["properties"]["choice"], {"type": "integer", "minimum": 1})
        self.assertEqual(cdecls[1]["parameters"]["properties"]["flag"], {"type": "boolean"})
        self.assertEqual(cdecls[2]["parameters"], {})
        self.assertEqual(cdecls[3]["parameters"], {"type": "object", "properties": {}})

        # Empty/None tools and required list without properties (mutation isolation).
        self.assertIsNone(bridge._clean_cc_tools(None, False))
        self.assertIsNone(bridge._clean_cc_tools([], True))
        self.assertNotIn("tools", bridge.build_request("gemini-4-hydrogen-high", msgs, [], None, False, "r_empty")["request"])
        req_only = [{"type": "function", "function": {"name": "req_only", "parameters": {"type": "object", "required": ["a"]}}}]
        out_req = bridge._clean_cc_tools(req_only, False)
        assert out_req is not None
        out_req[0]["functionDeclarations"][0]["parameters"]["required"].append("b")
        self.assertEqual(req_only[0]["function"]["parameters"]["required"], ["a"])

        # Re-exported internal helpers match pure module directly.
        self.assertIs(bridge._clean_schema, tool_schema.clean_schema)
        self.assertIs(bridge._claude_safe_schema, tool_schema.claude_safe_schema)
        self.assertIs(bridge._clean_cc_tools, tool_schema.clean_cc_tools)
        self.assertFalse(hasattr(bridge, "_TOOL_SCHEMA_CACHE"))

        long_msgs = [{"role": "user", "content": "go"}]
        for i in range(500):
            long_msgs.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": f"id_{i}", "type": "function", "function": {"name": f"fn_{i % 8}", "arguments": "{}"}}]})
            long_msgs.append({"role": "tool", "tool_call_id": f"id_{i}", "content": "{}"})
        t0 = time.perf_counter()
        contents, _, _ = bridge.map_messages(long_msgs, None, None, model="gemini-4-hydrogen-high")
        self.assertLess(time.perf_counter() - t0, 0.25)
        self.assertEqual(len(contents), 1001)

    def test_batched_signature_persistence_wal_lru_and_prune(self):
        self.assertIsInstance(bridge.SIG_CACHE, OrderedDict)
        bridge.sig_put_batch([("b1", "sig1"), ("b2", "sig2"), ("b3", "")])
        con = bridge._sig_db()
        self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        self.assertEqual(con.execute("PRAGMA synchronous").fetchone()[0], 1)

        bridge.SIG_CACHE.clear()
        self.assertEqual(bridge.sig_get("b1"), "sig1")
        self.assertEqual(bridge.sig_get("b2"), "sig2")
        self.assertEqual(bridge.sig_get("b3"), "")

        for i in range(4105):
            bridge.sig_put(f"k_{i}", f"v_{i}")
        self.assertEqual(len(bridge.SIG_CACHE), 4096)
        self.assertNotIn("k_0", bridge.SIG_CACHE)
        self.assertEqual(bridge.sig_get("k_0"), "v_0")

        now = time.time()
        with bridge._SIG_DB_LOCK:
            con.execute("INSERT OR REPLACE INTO sigs (id, sig, ts) VALUES (?,?,?)", ("old", "s", now - 8 * 86400))
            con.execute("INSERT OR REPLACE INTO sigs (id, sig, ts) VALUES (?,?,?)", ("new", "s", now - 86400))
            con.commit()
        bridge.sig_prune(max_age_days=7)
        with bridge._SIG_DB_LOCK:
            self.assertIsNone(con.execute("SELECT sig FROM sigs WHERE id='old'").fetchone())
            self.assertIsNotNone(con.execute("SELECT sig FROM sigs WHERE id='new'").fetchone())

    def test_quiet_disconnect_unique_rid_and_error_stats(self):
        srv = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), bridge.Handler)
        try:
            err_buf = io.StringIO()
            with mock.patch.object(sys, "stderr", err_buf):
                try:
                    raise BrokenPipeError("gone")
                except BrokenPipeError:
                    srv.handle_error(None, ("127.0.0.1", 1))
                try:
                    raise ConnectionResetError("reset")
                except ConnectionResetError:
                    srv.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(err_buf.getvalue(), "")

            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            rids = []
            rids_lock = threading.Lock()

            def fake_upstream(payload, timeout=180, **kwargs):
                obj = json.loads(payload)
                with rids_lock:
                    rids.append(obj["requestId"])
                    n = len(rids)
                if n == 5:
                    raise urllib.error.HTTPError("https://example.invalid", 500, "Err", {}, io.BytesIO(b"fail"))
                return io.BytesIO(b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}}\n\n')

            with bridge._STATS_LOCK:
                err_start = bridge._STATS["errors"]

            def post_one():
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                raw = json.dumps({"model": "gemini-4-hydrogen-high", "stream": False,
                                  "messages": [{"role": "user", "content": "hi"}]}).encode()
                conn.request("POST", "/v1/chat/completions", body=raw,
                             headers={"Content-Type": "application/json", "Content-Length": str(len(raw))})
                r = conn.getresponse()
                _ = r.read()
                conn.close()

            with mock.patch.object(bridge, "call_upstream", side_effect=fake_upstream), \
                 mock.patch.object(bridge, "get_access_token", return_value="tok"):
                workers = [threading.Thread(target=post_one) for _ in range(4)]
                for w in workers:
                    w.start()
                for w in workers:
                    w.join(timeout=5)
                post_one()  # 5th triggers 500

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/health")
                health = json.loads(conn.getresponse().read())
                conn.close()

            self.assertEqual(len(rids), 5)
            self.assertEqual(len(set(rids)), 5)
            self.assertEqual(health["errors"], err_start + 1)
        finally:
            srv.shutdown()
            srv.server_close()


class ChatCompletionBehaviorTests(unittest.TestCase):
    """Real HTTP round-trip tests for finish_reason and usage reporting."""

    def setUp(self):
        self.server = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), bridge.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post_chat(self, payload, upstream_sse):
        raw = json.dumps(payload).encode()
        with mock.patch.object(bridge, "call_upstream", return_value=io.BytesIO(upstream_sse)):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=raw,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(raw))},
                )
                resp = conn.getresponse()
                body = resp.read()
                return resp.status, body
            finally:
                conn.close()

    @staticmethod
    def _parse_sse_chunks(raw_bytes):
        chunks = []
        done = False
        for frame in raw_bytes.decode("utf-8").split("\n\n"):
            frame = frame.strip()
            if not frame.startswith("data:"):
                continue
            data = frame[5:].strip()
            if data == "[DONE]":
                done = True
            else:
                chunks.append(json.loads(data))
        return chunks, done

    def test_nonstream_max_tokens_maps_to_length(self):
        sse = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"partial"}]},'
            b'"finishReason":"MAX_TOKENS"}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":4}}}\n\n'
        )
        status, raw = self._post_chat(
            {"model": "gemini-4-neon-high", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
            sse,
        )
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["choices"][0]["message"]["content"], "partial")
        self.assertEqual(body["choices"][0]["finish_reason"], "length")

    def test_stream_max_tokens_maps_to_length(self):
        sse = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"partial"}]},'
            b'"finishReason":"MAX_TOKENS"}]}}\n\n'
        )
        status, raw = self._post_chat(
            {"model": "gemini-4-neon-high", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            sse,
        )
        self.assertEqual(status, 200)
        chunks, done = self._parse_sse_chunks(raw)
        self.assertTrue(done)
        finish_reasons = [c["choices"][0]["finish_reason"] for c in chunks if c.get("choices") and c["choices"][0]["finish_reason"] is not None]
        self.assertEqual(finish_reasons, ["length"])

    def test_nonstream_zero_usage_counts_preserved(self):
        sse = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"ok answer here"}]},'
            b'"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":0,"totalTokenCount":0}}}\n\n'
        )
        status, raw = self._post_chat(
            {"model": "gemini-4-neon-high", "stream": False, "messages": [{"role": "user", "content": "x" * 100}]},
            sse,
        )
        self.assertEqual(status, 200)
        usage = json.loads(raw)["usage"]
        self.assertEqual(usage["prompt_tokens"], 0)
        self.assertEqual(usage["completion_tokens"], 0)
        self.assertEqual(usage["total_tokens"], 0)

    def test_stream_zero_prompt_tokens_preserved_when_usage_requested(self):
        sse = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"ok"}]},'
            b'"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":0,"candidatesTokenCount":3,"totalTokenCount":3}}}\n\n'
        )
        status, raw = self._post_chat(
            {
                "model": "gemini-4-neon-high",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "x" * 100}],
            },
            sse,
        )
        self.assertEqual(status, 200)
        chunks, done = self._parse_sse_chunks(raw)
        self.assertTrue(done)
        usage_chunks = [c for c in chunks if "usage" in c]
        self.assertEqual(len(usage_chunks), 1)
        usage = usage_chunks[0]["usage"]
        self.assertEqual(usage["prompt_tokens"], 0)
        self.assertEqual(usage["completion_tokens"], 3)
        self.assertEqual(usage["total_tokens"], 3)

    def test_nonstream_stop_fallback_usage_and_tool_calls_finish_reason(self):
        sse_stop = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"hello world"}]},'
            b'"finishReason":"STOP"}]}}\n\n'
        )
        status, raw = self._post_chat(
            {"model": "gemini-4-neon-high", "stream": False, "messages": [{"role": "user", "content": "a" * 40}]},
            sse_stop,
        )
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["choices"][0]["finish_reason"], "stop")
        self.assertEqual(body["usage"]["prompt_tokens"], 10)
        self.assertEqual(body["usage"]["completion_tokens"], 2)

        sse_tool = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"functionCall":{"name":"ping","args":{}}}]},'
            b'"finishReason":"STOP"}]}}\n\n'
        )
        status, raw = self._post_chat(
            {"model": "gemini-4-neon-high", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
            sse_tool,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["choices"][0]["finish_reason"], "tool_calls")

    def test_blank_and_absent_usage_fallback(self):
        sse_blank = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"hello world"}]},'
            b'"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":"","candidatesTokenCount":null,'
            b'"cachedContentTokenCount":"","thoughtsTokenCount":null,"totalTokenCount":""}}}\n\n'
        )
        status, raw = self._post_chat(
            {"model": "gemini-4-neon-high", "stream": False, "messages": [{"role": "user", "content": "a" * 40}]},
            sse_blank,
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(raw)["usage"],
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 0},
                "completion_tokens_details": {"reasoning_tokens": 0},
            },
        )

        sse_absent = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"hello world"}]},'
            b'"finishReason":"STOP"}]}}\n\n'
        )
        status, raw = self._post_chat(
            {
                "model": "gemini-4-neon-high",
                "stream": True,
                "stream_options": {"include_usage": True},
                "messages": [{"role": "user", "content": "a" * 40}],
            },
            sse_absent,
        )
        self.assertEqual(status, 200)
        chunks, done = self._parse_sse_chunks(raw)
        self.assertTrue(done)
        usage_chunks = [c for c in chunks if "usage" in c]
        self.assertEqual(len(usage_chunks), 1)
        self.assertEqual(
            usage_chunks[0]["usage"],
            {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
                "prompt_tokens_details": {"cached_tokens": 0},
                "completion_tokens_details": {"reasoning_tokens": 0},
            },
        )

    def test_tool_call_takes_precedence_over_max_tokens(self):
        sse_tool_max = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"functionCall":{"name":"ping","args":{}}}]},'
            b'"finishReason":"MAX_TOKENS"}]}}\n\n'
        )
        status, raw = self._post_chat(
            {"model": "gemini-4-neon-high", "stream": False, "messages": [{"role": "user", "content": "hi"}]},
            sse_tool_max,
        )
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(len(body["choices"][0]["message"]["tool_calls"]), 1)

        status, raw = self._post_chat(
            {"model": "gemini-4-neon-high", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            sse_tool_max,
        )
        self.assertEqual(status, 200)
        chunks, done = self._parse_sse_chunks(raw)
        self.assertTrue(done)
        finish_reasons = [
            c["choices"][0]["finish_reason"]
            for c in chunks
            if c.get("choices") and c["choices"][0]["finish_reason"] is not None
        ]
        self.assertEqual(finish_reasons, ["tool_calls"])
        tool_deltas = [
            c["choices"][0]["delta"]["tool_calls"]
            for c in chunks
            if c.get("choices") and "tool_calls" in c["choices"][0].get("delta", {})
        ]
        self.assertEqual(len(tool_deltas), 1)

    def _capture_upstream(self, extra_env):
        """POST one turn through the real handler and return its outbound headers/body."""
        seen = {}

        def fake_stream(path, body_bytes, headers=None, timeout=180):
            seen["headers"] = dict(headers or {})
            seen["body"] = json.loads(body_bytes)
            return io.BytesIO(
                b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"ok"}]},'
                b'"finishReason":"STOP"}]}}\n\n'
            )

        env = {"AGY_BRIDGE_PROJECT": "proj-x"}
        env.update(extra_env)
        raw = json.dumps({"model": "gemini-4-hydrogen-high", "stream": False,
                          "messages": [{"role": "user", "content": "hi"}]}).encode()
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(bridge, "get_access_token", return_value="tok"), \
             mock.patch.object(bridge, "_cloud_stream", side_effect=fake_stream):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request("POST", "/v1/chat/completions", body=raw,
                             headers={"Content-Type": "application/json",
                                      "Content-Length": str(len(raw))})
                conn.getresponse().read()
            finally:
                conn.close()
        return seen

    def test_consumer_turn_omits_prompt_id_header_and_body_field(self):
        seen = self._capture_upstream({"AGY_BRIDGE_BAIC": ""})
        self.assertNotIn("X-Aicode-Prompt-Id", seen["headers"])
        self.assertNotIn("userPromptId", seen["body"])

    def test_baic_turn_sends_matching_prompt_id_header_and_body_field(self):
        seen = self._capture_upstream({"AGY_BRIDGE_BAIC": "1"})
        pid = seen["body"]["userPromptId"]
        labels = seen["body"]["request"]["labels"]
        self.assertEqual(pid, bridge.identity.prompt_id(labels["trajectory_id"],
                                                        labels.get("last_execution_id", "")))
        # The request id lives in the body; the BAIC leg still adds its prompt-id header.
        self.assertIn("X-Aicode-Prompt-Id", seen["headers"])
        self.assertNotIn("Request_id", seen["headers"])
        # The trajectory id rides in the body only; the app never sends the header here.
        self.assertNotIn("X-Aicode-Trajectory-Id", seen["headers"])



class Phase2ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.server = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), bridge.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_developer_role_maps_to_system_instruction(self):
        msgs = [
            {"role": "system", "content": "Sys rule."},
            {"role": "developer", "content": "Dev rule."},
            {"role": "developer", "content": [{"type": "text", "text": "Dev part 2."}]},
            {"role": "user", "content": "hello"},
        ]
        req = bridge.build_request("gemini-4-neon-high", msgs, None, None, False, "req-dev")["request"]
        text = req["systemInstruction"]["parts"][0]["text"]
        self.assertTrue(text.startswith("<identity>\nYou are Antigravity"), text)
        self.assertTrue(text.endswith("\n\nSys rule.\n\nDev rule.\n\nDev part 2."), text[-60:])
        text = req["contents"][0]["parts"][0]["text"]
        self.assertTrue(text.startswith("<USER_REQUEST>\nhello\n</USER_REQUEST>\n"), text)
        self.assertIn("</ADDITIONAL_METADATA>", text)

    def test_consecutive_assistant_messages_coalesce_while_user_turns_stay_separate(self):
        msgs = [
            {"role": "user", "content": "first"},
            {"role": "user", "content": "second"},
            {"role": "assistant", "content": "Let me look that up."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_merge_1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"q":"x"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_merge_1", "content": '{"ok": true}'},
        ]
        contents, _, _ = bridge.map_messages(msgs, None, None, model="gemini-4-neon-high")
        self.assertEqual([c["role"] for c in contents], ["user", "user", "model", "user"])
        self.assertEqual(
            contents[2]["parts"],
            [
                {"text": "Let me look that up."},
                {"functionCall": {"name": "lookup", "args": {"q": "x"}}},
            ],
        )

    def test_tool_choice_none_omits_tools_from_request(self):
        msgs = [{"role": "user", "content": "hi"}]
        req_none = bridge.build_request(
            "gemini-4-neon-high", msgs, RequestMappingTests.TOOLS, "none", False, "req-none"
        )["request"]
        self.assertNotIn("tools", req_none)

        req_auto = bridge.build_request(
            "gemini-4-neon-high", msgs, RequestMappingTests.TOOLS, "auto", False, "req-auto"
        )["request"]
        self.assertIn("tools", req_auto)

    def test_tool_choice_required_and_named(self):
        msgs = [{"role": "user", "content": "hi"}]
        req = bridge.build_request(
            "gemini-4-neon-high", msgs, RequestMappingTests.TOOLS, "required", False, "req-required"
        )["request"]
        self.assertEqual(req["toolConfig"]["functionCallingConfig"]["mode"], "ANY")

        req = bridge.build_request(
            "gemini-4-neon-high", msgs, RequestMappingTests.TOOLS,
            {"type": "function", "function": {"name": "get_weather"}}, False, "req-named"
        )["request"]
        cfg = req["toolConfig"]["functionCallingConfig"]
        self.assertEqual(cfg["mode"], "ANY")
        self.assertEqual(cfg["allowedFunctionNames"], ["get_weather"])

    def test_session_id_is_stable_and_hashes_user(self):
        msgs = [{"role": "user", "content": "hi"}]

        def sid(user):
            return bridge.build_request(
                "gemini-4-neon-high", msgs, None, None, False, "req-sid", params={"user": user}
            )["request"]["sessionId"]

        a, b, c = sid("alice"), sid("alice"), sid("bob")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertRegex(a, r"^-?\d+$")
        self.assertNotIn("alice", a)

    def test_sse_keepalive_emitted_during_hidden_thinking_without_corrupting_chunks(self):
        class SlowThoughtStream:
            def __init__(self):
                self._steps = [
                    b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"hmm1","thought":true}]}}]}}\n\n',
                    b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"hmm2","thought":true}]}}]}}\n\n',
                    (
                        b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"final answer"}]},'
                        b'"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":3,"thoughtsTokenCount":19}}}\n\n'
                    ),
                    b"",
                ]
                self._idx = 0

            def read1(self, n=65536):
                if self._idx >= len(self._steps):
                    return b""
                if self._idx in (1, 2):
                    time.sleep(0.03)
                chunk = self._steps[self._idx]
                self._idx += 1
                return chunk

            def close(self):
                pass

        raw_payload = json.dumps({
            "model": "gemini-4-neon-high",
            "stream": True,
            "messages": [{"role": "user", "content": "think"}],
        }).encode()

        with mock.patch.object(bridge, "THINKING", False), \
             mock.patch.object(bridge, "SSE_KEEPALIVE_INTERVAL", 0.02), \
             mock.patch.object(bridge, "call_upstream", return_value=SlowThoughtStream()):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=raw_payload,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(raw_payload))},
                )
                resp = conn.getresponse()
                raw = resp.read()
            finally:
                conn.close()

        self.assertEqual(resp.status, 200)
        self.assertIn(b": keep-alive\n\n", raw)
        chunks, done = ChatCompletionBehaviorTests._parse_sse_chunks(raw)
        self.assertTrue(done)
        text = "".join(
            c["choices"][0]["delta"].get("content", "")
            for c in chunks
            if c.get("choices")
        )
        self.assertEqual(text, "final answer")

    def test_completion_log_includes_timestamp_ttft_and_thoughts(self):
        sse_stream = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"hello"}]},'
            b'"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":11,"candidatesTokenCount":4,"thoughtsTokenCount":27}}}\n\n'
        )
        raw_stream = json.dumps({
            "model": "gemini-4-neon-high",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode()

        out_buf = io.StringIO()
        with mock.patch.object(sys, "stdout", out_buf), \
             mock.patch.object(bridge, "call_upstream", return_value=io.BytesIO(sse_stream)):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=raw_stream,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(raw_stream))},
                )
                _ = conn.getresponse().read()
            finally:
                conn.close()

        lines = _wait_for_log(out_buf, " completion ", 1)
        self.assertEqual(len(lines), 1, out_buf.getvalue())
        self.assertRegex(
            lines[0],
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} completion model=gemini-4-neon-high stream=True "
            r"seconds=\d+\.\d+ ttft=\d+\.\d+s tools=0 chars=5 pt=11 cached=0 ct=4 thoughts=27$",
        )

        # Non-streaming completion omits ttft (-), keeps timestamp and thoughts=
        raw_nonstream = json.dumps({
            "model": "gemini-4-neon-high",
            "stream": False,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode()
        out_buf2 = io.StringIO()
        with mock.patch.object(sys, "stdout", out_buf2), \
             mock.patch.object(bridge, "call_upstream", return_value=io.BytesIO(sse_stream)):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=raw_nonstream,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(raw_nonstream))},
                )
                _ = conn.getresponse().read()
            finally:
                conn.close()

        lines2 = _wait_for_log(out_buf2, " completion ", 1)
        self.assertEqual(len(lines2), 1, out_buf2.getvalue())
        self.assertRegex(
            lines2[0],
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} completion model=gemini-4-neon-high stream=False "
            r"seconds=\d+\.\d+ ttft=- tools=0 chars=5 pt=11 cached=0 ct=4 thoughts=27$",
        )

        # Streaming tool call sets ttft as well
        sse_tool = (
            b'data: {"response":{"candidates":[{"content":{"parts":[{"functionCall":{"name":"ping","args":{}}}]},'
            b'"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":8,"candidatesTokenCount":2,"thoughtsTokenCount":3}}}\n\n'
        )
        out_buf3 = io.StringIO()
        with mock.patch.object(sys, "stdout", out_buf3), \
             mock.patch.object(bridge, "call_upstream", return_value=io.BytesIO(sse_tool)):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request(
                    "POST",
                    "/v1/chat/completions",
                    body=raw_stream,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(raw_stream))},
                )
                _ = conn.getresponse().read()
            finally:
                conn.close()

        lines3 = _wait_for_log(out_buf3, " completion ", 1)
        self.assertEqual(len(lines3), 1, out_buf3.getvalue())
        self.assertRegex(
            lines3[0],
            r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} completion model=gemini-4-neon-high stream=True "
            r"seconds=\d+\.\d+ ttft=\d+\.\d+s tools=1 chars=0 pt=8 cached=0 ct=2 thoughts=3$",
        )

    def test_client_disconnect_logs_timestamped_line(self):
        for exc_cls in (BrokenPipeError, ConnectionResetError):
            class DisconnectHandler(bridge.Handler):
                _exc = exc_cls

                def setup(self):
                    super().setup()
                    orig_write = self.wfile.write

                    def fail_on_sse_data(data):
                        if b"data:" in data:
                            raise self._exc("client closed")
                        return orig_write(data)

                    self.wfile.write = fail_on_sse_data

            srv = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), DisconnectHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            port = srv.server_address[1]
            try:
                raw_payload = json.dumps({
                    "model": "gemini-4-neon-high",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                }).encode()
                sse = b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"hi"}]},"finishReason":"STOP"}]}}\n\n'
                out_buf = io.StringIO()
                with mock.patch.object(sys, "stdout", out_buf), \
                     mock.patch.object(bridge, "call_upstream", return_value=io.BytesIO(sse)):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    try:
                        conn.request(
                            "POST",
                            "/v1/chat/completions",
                            body=raw_payload,
                            headers={"Content-Type": "application/json", "Content-Length": str(len(raw_payload))},
                        )
                        try:
                            conn.getresponse().read()
                        except Exception:
                            pass
                    finally:
                        conn.close()
            finally:
                srv.shutdown()
                srv.server_close()

            lines = _wait_for_log(out_buf, "client_disconnect", 1)
            self.assertEqual(len(lines), 1, out_buf.getvalue())
            self.assertRegex(
                lines[0],
                r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} client_disconnect model=gemini-4-neon-high stream=True seconds=\d+\.\d+$",
            )


class DirectIdentityTests(unittest.TestCase):
    """Wire identity, project discovery, token single-flight, and local auth."""

    def test_build_request_project_override(self):
        req = bridge.build_request(
            "gemini-4-neon-high",
            [{"role": "user", "content": "hi"}],
            None,
            None,
            False,
            "rid",
            project="proj-x",
        )
        self.assertEqual(req["project"], "proj-x")
        self.assertEqual(req["requestId"], "rid")

    def test_project_env_override(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_PROJECT": "owned-project"}):
            self.assertEqual(bridge.get_project(refresh=True), "owned-project")

    def test_load_code_assist_cached_once(self):
        saved = (bridge.PROJECT_CACHE, dict(bridge._PROJECT_CACHE))
        with tempfile.TemporaryDirectory() as tmp:
            bridge.PROJECT_CACHE = os.path.join(tmp, "project.json")
            bridge._PROJECT_CACHE.clear()
            try:
                with mock.patch.object(
                    bridge, "_cloud_post", return_value={"cloudaicompanionProject": "proj-x"}
                ) as post, mock.patch.object(bridge, "get_access_token", return_value="tok"):
                    self.assertEqual(bridge.get_project(refresh=True), "proj-x")
                    self.assertEqual(bridge.get_project(), "proj-x")
                    self.assertEqual(post.call_count, 1)
            finally:
                bridge.PROJECT_CACHE = saved[0]
                bridge._PROJECT_CACHE.clear()
                bridge._PROJECT_CACHE.update(saved[1])

    def test_load_code_assist_body_is_empty(self):
        saved = (bridge.PROJECT_CACHE, dict(bridge._PROJECT_CACHE))
        with tempfile.TemporaryDirectory() as tmp:
            bridge.PROJECT_CACHE = os.path.join(tmp, "project.json")
            bridge._PROJECT_CACHE.clear()
            try:
                with mock.patch.object(bridge, "_cloud_post", return_value={}) as post, \
                     mock.patch.object(bridge, "get_access_token", return_value="tok"):
                    bridge.get_project(refresh=True)
                self.assertEqual(post.call_args[0][1], {})
                self.assertNotIn("X-Goog-User-Project", post.call_args[1]["headers"])
            finally:
                bridge.PROJECT_CACHE = saved[0]
                bridge._PROJECT_CACHE.clear()
                bridge._PROJECT_CACHE.update(saved[1])

    def test_get_project_hot_path_does_not_fetch(self):
        saved = (bridge.PROJECT_CACHE, dict(bridge._PROJECT_CACHE))
        with tempfile.TemporaryDirectory() as tmp:
            bridge.PROJECT_CACHE = os.path.join(tmp, "project.json")
            bridge._PROJECT_CACHE.clear()
            try:
                with mock.patch.object(bridge, "_cloud_post") as post:
                    self.assertEqual(bridge.get_project(), bridge.PROJECT)
                    post.assert_not_called()
            finally:
                bridge.PROJECT_CACHE = saved[0]
                bridge._PROJECT_CACHE.clear()
                bridge._PROJECT_CACHE.update(saved[1])

    def test_invalidate_token_clears_project_cache(self):
        old_project_cache, old_token_cache = bridge.PROJECT_CACHE, bridge.TOKEN_CACHE
        with tempfile.TemporaryDirectory() as tmp:
            bridge.PROJECT_CACHE = os.path.join(tmp, "project.json")
            bridge.TOKEN_CACHE = os.path.join(tmp, "token.json")
            bridge.identity.save_project_cache(bridge.PROJECT_CACHE, "p")
            bridge._PROJECT_CACHE.update({"project": "p"})
            bridge._tok.update({"access_token": "a", "expires": time.time() + 100})
            bridge._invalidate_token("a")
            self.assertEqual(bridge._PROJECT_CACHE, {})
            self.assertFalse(os.path.exists(bridge.PROJECT_CACHE))
        bridge.PROJECT_CACHE, bridge.TOKEN_CACHE = old_project_cache, old_token_cache

    def test_image_url_rejects_private_targets(self):
        self.assertIsNone(bridge._image_url_to_part("http://127.0.0.1:9/x"))
        self.assertIsNone(bridge._image_url_to_part("http://169.254.169.254/latest/meta-data"))
        self.assertIsNone(bridge._image_url_to_part("http://[::1]/"))

    def test_parse_sse_stream_reports_upstream_reset(self):
        class ResettingStream:
            def __init__(self):
                self._sent = False

            def read1(self, n=65536):
                if not self._sent:
                    self._sent = True
                    return b'data: {"response":{}}\n\n'
                raise ConnectionResetError("boom")

        frames = list(bridge.parse_sse_stream(ResettingStream()))
        self.assertEqual(frames[0]["response"], {})
        self.assertIn("_agy_stream_error", frames[-1])

    def test_single_flight_refresh(self):
        saved = (bridge.OAUTH_FILE, bridge.TOKEN_CACHE, dict(bridge._tok))
        calls = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"access_token": "tok", "expires_in": 3600}).encode()

        def fake_urlopen(req, timeout=30):
            calls.append(1)
            time.sleep(0.1)
            return FakeResponse()

        with tempfile.TemporaryDirectory() as tmp:
            bridge.OAUTH_FILE = os.path.join(tmp, "oauth.json")
            bridge.TOKEN_CACHE = os.path.join(tmp, "token.json")
            bridge._tok.update({"access_token": None, "expires": 0})
            with open(bridge.OAUTH_FILE, "w") as f:
                json.dump({"client_id": "id", "client_secret": "secret"}, f)
            results = []
            try:
                with mock.patch.object(bridge, "load_refresh_token", return_value="rt"), \
                     mock.patch.object(bridge.urllib.request, "urlopen", side_effect=fake_urlopen):
                    threads = [
                        threading.Thread(target=lambda: results.append(bridge.get_access_token()))
                        for _ in range(2)
                    ]
                    for t in threads:
                        t.start()
                    for t in threads:
                        t.join(timeout=5)
            finally:
                bridge.OAUTH_FILE, bridge.TOKEN_CACHE = saved[0], saved[1]
                bridge._tok.clear()
                bridge._tok.update(saved[2])
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, ["tok", "tok"])

    def test_explicit_token_file_does_not_fall_back(self):
        saved = bridge.TOKEN_FILE
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "token.json")
            with open(path, "w") as f:
                json.dump({"access_token": "not-a-refresh-token"}, f)
            bridge.TOKEN_FILE = path
            try:
                with mock.patch.dict(os.environ, {"AGY_BRIDGE_TOKEN_FILE": path}, clear=False):
                    with self.assertRaises(RuntimeError):
                        bridge.load_refresh_token()
            finally:
                bridge.TOKEN_FILE = saved

    def test_explicit_token_file_reads_token(self):
        saved = bridge.TOKEN_FILE
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "token.json")
            with open(path, "w") as f:
                json.dump({"token": {"refresh_token": "rt"}}, f)
            bridge.TOKEN_FILE = path
            try:
                with mock.patch.dict(os.environ, {"AGY_BRIDGE_TOKEN_FILE": path}, clear=False):
                    self.assertEqual(bridge.load_refresh_token(), "rt")
            finally:
                bridge.TOKEN_FILE = saved

    def test_call_upstream_uses_identity_meta(self):
        seen = {}

        def fake_stream(path, body_bytes, headers=None, timeout=180):
            seen.update(headers or {})
            return "ok"

        with mock.patch.dict(os.environ, {"AGY_BRIDGE_QUOTA_HEADER": "1"}), \
             mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_cloud_stream", side_effect=fake_stream):
            self.assertEqual(
                bridge.call_upstream(b"{}", meta={"project": "p", "req_id": "r", "prompt_id": "pid", "trajectory": "s"}),
                "ok",
            )
        self.assertEqual(seen["X-Goog-User-Project"], "p")
        self.assertEqual(seen["X-Aicode-Prompt-Id"], "pid")
        for name in bridge.identity.NEVER_SENT:
            self.assertNotIn(name, seen)

    def _outbound_names(self, extra_env=None):
        """Header names actually handed to the transport for one stream call."""
        seen = {}

        conn = mock.MagicMock()
        conn.sock = None
        resp = conn.getresponse.return_value
        resp.status, resp.reason, resp.headers, resp.will_close = 200, "OK", {}, False
        resp.read.return_value = b"{}"
        resp.isclosed.return_value = True

        def fake_pool_get(timeout):
            return conn, False

        env = {"AGY_BRIDGE_PROJECT": "proj-x", "AGY_BRIDGE_QUOTA_HEADER": "1"}
        env.update(extra_env or {})
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(bridge, "_HTTP_MODE", "1.1"), \
             mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_pool_get", side_effect=fake_pool_get), \
             mock.patch.object(bridge, "_pool_put"):
            bridge.call_upstream(b"{}", meta={"project": "proj-x"}).close()
        return sorted(conn.request.call_args.kwargs["headers"])

    def test_default_request_carries_exactly_the_app_header_set(self):
        self.assertEqual(self._outbound_names(), [
            "Accept-Encoding", "Authorization", "Connection", "Content-Type",
            "User-Agent", "X-Aicode-Account-Track", "X-Goog-User-Project",
        ])

    def test_request_reason_and_extra_headers_are_the_only_additions(self):
        names = self._outbound_names({
            "AGY_BRIDGE_REQUEST_REASON": "user-next-step",
            "AGY_BRIDGE_EXTRA_HEADERS": json.dumps({"X-Aicode-Request-Id": "r"}),
        })
        self.assertEqual(names, [
            "Accept-Encoding", "Authorization", "Connection", "Content-Type",
            "User-Agent", "X-Aicode-Account-Track", "X-Aicode-Request-Id",
            "X-Goog-Request-Reason", "X-Goog-User-Project",
        ])

    def test_429_retries_with_retry_after(self):
        calls = []

        def fake_stream(path, body_bytes, headers=None, timeout=180):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    "https://example.invalid", 429, "Too Many Requests",
                    {"Retry-After": "0"}, io.BytesIO(b"slow down"),
                )
            return "ok"

        with mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_cloud_stream", side_effect=fake_stream), \
             mock.patch.object(bridge.time, "sleep") as sleep:
            self.assertEqual(bridge.call_upstream(b"{}"), "ok")
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once()

    def test_403_not_retried(self):
        calls = []

        def fake_stream(path, body_bytes, headers=None, timeout=180):
            calls.append(1)
            raise urllib.error.HTTPError(
                "https://example.invalid", 403, "Forbidden", {},
                io.BytesIO(b'{"error":{"reason":"TOS_VIOLATION"}}'),
            )

        with mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_cloud_stream", side_effect=fake_stream):
            with self.assertRaises(urllib.error.HTTPError):
                bridge.call_upstream(b"{}")
        self.assertEqual(len(calls), 1)

    def test_chat_requires_bearer_when_key_configured(self):
        srv = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), bridge.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        raw = json.dumps({
            "model": "gemini-4-neon-high",
            "stream": False,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode()
        sse = b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}}\n\n'
        old = os.environ.get("AGY_BRIDGE_API_KEY")
        os.environ["AGY_BRIDGE_API_KEY"] = "test-key"
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", "/v1/chat/completions", body=raw,
                         headers={"Content-Type": "application/json", "Content-Length": str(len(raw))})
            self.assertEqual(conn.getresponse().status, 401)
            conn.close()

            with mock.patch.object(bridge, "get_project", return_value="proj"), \
                 mock.patch.object(bridge, "get_access_token", return_value="tok"), \
                 mock.patch.object(bridge, "call_upstream", return_value=io.BytesIO(sse)):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("POST", "/v1/chat/completions", body=raw,
                             headers={"Content-Type": "application/json",
                                      "Content-Length": str(len(raw)),
                                      "Authorization": "Bearer test-key"})
                self.assertEqual(conn.getresponse().status, 200)
                conn.close()
        finally:
            if old is None:
                os.environ.pop("AGY_BRIDGE_API_KEY", None)
            else:
                os.environ["AGY_BRIDGE_API_KEY"] = old
            srv.shutdown()
            srv.server_close()

    def test_chat_rejects_non_object_json(self):
        srv = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), bridge.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        raw = b"[]"
        try:
            with mock.patch.object(bridge, "_api_key", return_value=""):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("POST", "/v1/chat/completions", body=raw,
                             headers={"Content-Type": "application/json",
                                      "Content-Length": str(len(raw))})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 400)
                self.assertIn("JSON object", json.loads(resp.read())["error"]["message"])
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_chat_fails_closed_when_key_unreadable(self):
        srv = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), bridge.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        raw = json.dumps({"messages": []}).encode()
        try:
            with mock.patch.object(bridge, "_api_key", return_value=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("POST", "/v1/chat/completions", body=raw,
                             headers={"Content-Type": "application/json",
                                      "Content-Length": str(len(raw))})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 500)
                self.assertIn("unreadable", json.loads(resp.read())["error"]["message"])
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_chat_rejects_oversized_body(self):
        srv = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), bridge.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            with mock.patch.object(bridge, "_api_key", return_value=""):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("POST", "/v1/chat/completions", body=b"",
                             headers={"Content-Length": str(bridge.MAX_BODY_BYTES + 1)})
                resp = conn.getresponse()
                self.assertEqual(resp.status, 413)
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_fetch_upstream_models_rejects_tiny_catalog(self):
        with mock.patch.object(bridge, "get_project", return_value="p"), \
             mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_cloud_post", return_value={"models": {"only-one": {}}}):
            with self.assertRaises(RuntimeError):
                bridge.fetch_upstream_models()


class WireParityTests(unittest.TestCase):
    MESSAGES = [{"role": "user", "content": "hi"}]

    def test_continuation_token_plumbed(self):
        req = bridge.build_request("gemini-4-hydrogen-high", self.MESSAGES, None, None, True,
                                   "req_vrtx_x", continuation_token="tok-abc")
        self.assertEqual(req["request"]["continuationToken"], "tok-abc")

    def test_continuation_token_absent_by_default(self):
        req = bridge.build_request("gemini-4-hydrogen-high", self.MESSAGES, None, None, True,
                                   "req_vrtx_y")
        self.assertNotIn("continuationToken", req["request"])

    def test_user_prompt_id_equals_header_prompt_id(self):
        conv = "sess-abc"
        pid = bridge.identity.prompt_id(conv, "exec-1")
        req = bridge.build_request("gemini-4-hydrogen-high", self.MESSAGES, None, None, True,
                                   "req_vrtx_z", user_prompt_id=pid, conversation_id=conv)
        self.assertEqual(req["userPromptId"], pid)
        self.assertEqual(bridge.identity.headers("t", "p", prompt_id_value=pid)["X-Aicode-Prompt-Id"], pid)

    def test_session_id_is_fnv_of_the_cascade_id(self):
        conv = "sess-trajectory-1"
        req = bridge.build_request("gemini-4-hydrogen-high", self.MESSAGES, None, None, True,
                                   "req_vrtx_s", conversation_id=conv)
        labels = req["request"]["labels"]
        self.assertEqual(req["request"]["sessionId"], bridge.identity.session_id(labels["cascade_id"]))
        self.assertRegex(req["request"]["sessionId"], r"^-?\d+$")
        self.assertNotEqual(labels["trajectory_id"], labels["cascade_id"])
        # Stable for the life of the conversation.
        again = bridge.build_request("gemini-4-hydrogen-high", self.MESSAGES, None, None, True,
                                     "req_vrtx_t", conversation_id=conv)
        self.assertEqual(again["request"]["sessionId"], req["request"]["sessionId"])

    def test_labels_and_top_level_keys_match_the_captured_request(self):
        # Key set taken verbatim from a live capture (docs/re/live-capture.md).
        req = bridge.build_request("gemini-4-neon-medium", self.MESSAGES, None, None, False,
                                   None, conversation_id="capture-1")
        self.assertEqual(sorted(req), ["model", "project", "request", "requestId", "requestType", "userAgent"])
        self.assertEqual(sorted(req["request"]["labels"]), sorted([
            "cascade_id", "root_cascade_id", "trajectory_id", "trajectory_source", "request_id",
            "last_step_index", "model_enum", "inbound_edges",
            "used_claude", "used_claude_conservative", "used_non_gemini_model",
        ]))
        self.assertEqual(req["request"]["labels"]["model_enum"], "MODEL_PLACEHOLDER_M533")
        self.assertEqual(req["request"]["generationConfig"]["maxOutputTokens"], 262144)
        self.assertEqual(req["request"]["generationConfig"]["thinkingConfig"],
                         {"includeThoughts": True, "thinkingLevel": "MEDIUM"})
        self.assertTrue(req["requestId"].startswith("agent/" + req["request"]["labels"]["cascade_id"] + "/"))

    def test_session_id_renders_high_bit_hash_as_negative(self):
        # Go's strconv.FormatInt prints the same bits as a signed int64.
        conv = next(s for s in (f"hi-bit-{i}" for i in range(1000))
                    if bridge.identity.fnv1a64(s) >> 63)
        h = bridge.identity.fnv1a64(conv)
        self.assertEqual(bridge.identity.session_id(conv), str(h - (1 << 64)))
        self.assertTrue(bridge.identity.session_id(conv).startswith("-"))

    def test_user_prompt_id_absent_when_not_supplied(self):
        req = bridge.build_request("gemini-4-hydrogen-high", self.MESSAGES, None, None, True,
                                   "req_vrtx_w")
        self.assertNotIn("userPromptId", req)

    def test_enabled_credit_types_absent_by_default(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_CREDIT_TYPES": ""}):
            req = bridge.build_request("gemini-4-hydrogen-high", self.MESSAGES, None, None, True,
                                       "req_vrtx_c0")
        self.assertNotIn("enabledCreditTypes", req)

    def test_enabled_credit_types_from_env(self):
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_CREDIT_TYPES": "GOOGLE_ONE_AI, ,GOOGLE_AI_PLUS"}):
            req = bridge.build_request("gemini-4-hydrogen-high", self.MESSAGES, None, None, True,
                                       "req_vrtx_c1")
        self.assertEqual(req["enabledCreditTypes"], ["GOOGLE_ONE_AI", "GOOGLE_AI_PLUS"])

    def test_cloud_stream_uses_h2_when_selected(self):
        sentinel = object()
        with mock.patch.object(bridge, "_HTTP_MODE", "h2"), \
             mock.patch.object(bridge, "_h2_stream", return_value=sentinel):
            self.assertIs(bridge._cloud_stream("/x", b"{}", {}), sentinel)

    def test_cloud_stream_auto_falls_back_when_h2_fails(self):
        class _Resp:
            status = 200
            reason = "OK"
            headers = {}
        with mock.patch.object(bridge, "_HTTP_MODE", "auto"), \
             mock.patch.object(bridge, "_sidecar_path", return_value=None), \
             mock.patch.object(bridge, "_h2_stream", side_effect=RuntimeError("no h2")), \
             mock.patch.object(bridge, "_cloud_request", return_value=(object(), _Resp())):
            self.assertEqual(bridge._cloud_stream("/x", b"{}", {}).status, 200)

    def test_auto_prefers_the_sidecar_when_it_is_built(self):
        # The sidecar's ClientHello is the closest match to the app's, so auto
        # takes it whenever the binary is present.
        with mock.patch.object(bridge, "_HTTP_MODE", "auto"), \
             mock.patch.object(bridge, "_sidecar_path", return_value="/x/agy-sidecar"), \
             mock.patch.object(bridge, "_http2_available", return_value=True):
            self.assertEqual(bridge._effective_http_mode(), "go")

    def test_auto_falls_back_to_1_1_without_the_sidecar(self):
        with mock.patch.object(bridge, "_HTTP_MODE", "auto"), \
             mock.patch.object(bridge, "_sidecar_path", return_value=None), \
             mock.patch.object(bridge, "_http2_available", return_value=True):
            self.assertEqual(bridge._effective_http_mode(), "1.1")

    def test_auto_uses_1_1_without_httpx(self):
        class _Resp:
            status = 200
            reason = "OK"
            headers = {}
        with mock.patch.object(bridge, "_HTTP_MODE", "auto"), \
             mock.patch.object(bridge, "_sidecar_path", return_value=None), \
             mock.patch.object(bridge, "_http2_available", return_value=False), \
             mock.patch.object(bridge, "_h2_stream", side_effect=AssertionError("h2 attempted")), \
             mock.patch.object(bridge, "_cloud_request", return_value=(object(), _Resp())):
            self.assertEqual(bridge._effective_http_mode(), "1.1")
            self.assertEqual(bridge._cloud_stream("/x", b"{}", {}).status, 200)

    def test_explicit_h2_still_reported(self):
        with mock.patch.object(bridge, "_HTTP_MODE", "h2"), \
             mock.patch.object(bridge, "_http2_available", return_value=False):
            self.assertEqual(bridge._effective_http_mode(), "h2")

    def test_frame_continuation_extracts_token(self):
        self.assertEqual(bridge._frame_continuation({"response": {"continuationToken": "t1"}}), "t1")
        self.assertEqual(bridge._frame_continuation({"continuationToken": "t2"}), "t2")
        self.assertIsNone(bridge._frame_continuation({"response": {}}))

    def test_with_continuation_sets_field(self):
        out = bridge._with_continuation(b'{"request":{"x":1}}', "tok")
        self.assertEqual(json.loads(out)["request"]["continuationToken"], "tok")

    def _fake_resp(self, chunks):
        class FakeResp:
            def __init__(self, items):
                self.items = list(items)
            def read1(self, n):
                if not self.items:
                    return b""
                item = self.items.pop(0)
                if isinstance(item, BaseException):
                    raise item
                return item
        return FakeResp(chunks)

    def _frame(self, text, tok=None, finish=None):
        obj = {"response": {"candidates": [{"content": {"parts": [{"text": text}]}}]}}
        if tok:
            obj["response"]["continuationToken"] = tok
        if finish:
            obj["response"]["candidates"][0]["finishReason"] = finish
        return b"data: " + json.dumps(obj).encode() + b"\n\n"

    def test_stream_resumes_after_break(self):
        first = self._fake_resp([self._frame("a", tok="tok1"), ConnectionResetError("boom")])
        second = self._fake_resp([self._frame("b", finish="STOP")])
        with mock.patch.object(bridge, "call_upstream", return_value=second) as m:
            frames = list(bridge.stream_frames_with_resume(first, b'{"request":{}}', {}))
        texts = [t for f in frames for t in bridge.extract_from_frame(f)[0]]
        self.assertEqual("".join(texts), "ab")
        self.assertFalse(any("_agy_stream_error" in f for f in frames))
        m.assert_called_once()
        self.assertEqual(json.loads(m.call_args[0][0])["request"]["continuationToken"], "tok1")

    def test_stream_gives_up_without_token(self):
        first = self._fake_resp([ConnectionResetError("boom")])
        with mock.patch.object(bridge, "call_upstream") as m:
            frames = list(bridge.stream_frames_with_resume(first, b'{"request":{}}', {}))
        self.assertTrue(any("_agy_stream_error" in f for f in frames))
        m.assert_not_called()


def _wait_for_log(buf, needle, want=1, timeout=2.0):
    """Wait for the handler thread to flush its log line into a patched stdout."""
    import time as _t
    end = _t.time() + timeout
    while True:
        lines = [ln for ln in buf.getvalue().splitlines() if needle in ln]
        if len(lines) >= want or _t.time() >= end:
            return lines
        _t.sleep(0.02)


class CatalogAllowlistTests(unittest.TestCase):
    def test_gemini_helium_is_in_the_catalog_allowlist(self):
        self.assertTrue(bridge.catalog_id_allowed("gemini-helium-high"),
                        "catalog_id_allowed('gemini-helium-high') is False")


class SpeedFixTests(unittest.TestCase):
    """Quota fast-fail, in-place 400 degrade, and the tiny RAM caches."""

    def test_429_individual_quota_fails_fast_without_sleeping(self):
        calls = []

        def fake_stream(path, body_bytes, headers=None, timeout=180):
            calls.append(1)
            raise urllib.error.HTTPError(
                "https://example.invalid", 429, "Too Many Requests", {},
                io.BytesIO(b'{"error":{"code":429,"status":"RESOURCE_EXHAUSTED",'
                           b'"details":[{"reason":"QUOTA_EXHAUSTED",'
                           b'"message":"Individual quota reached"}]}}'),
            )

        with mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_cloud_stream", side_effect=fake_stream), \
             mock.patch.object(bridge.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                bridge.call_upstream(b"{}")
        self.assertEqual(len(calls), 1)  # no second attempt against a spent quota
        sleep.assert_not_called()
        self.assertIn(b"Individual quota reached", caught.exception.read())

    def test_429_resource_exhausted_still_retries(self):
        calls = []

        def fake_stream(path, body_bytes, headers=None, timeout=180):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(
                    "https://example.invalid", 429, "Too Many Requests",
                    {"Retry-After": "0"},
                    io.BytesIO(b'{"error":{"status":"RESOURCE_EXHAUSTED",'
                               b'"message":"The model is overloaded, try again."}}'),
                )
            return "ok"

        with mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_cloud_stream", side_effect=fake_stream), \
             mock.patch.object(bridge.time, "sleep") as sleep:
            self.assertEqual(bridge.call_upstream(b"{}"), "ok")
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once()

    def test_400_thought_signature_degrades_in_place_without_rebuilding(self):
        payloads = []

        def fake_upstream(body_bytes, timeout=180, headers=None, meta=None):
            payloads.append(body_bytes)
            if len(payloads) == 1:
                raise urllib.error.HTTPError(
                    "https://example.invalid", 400, "Bad Request", {},
                    io.BytesIO(b'{"error":{"code":400,"status":"INVALID_ARGUMENT",'
                               b'"message":"missing thought_signature"}}'),
                )
            return io.BytesIO(
                b'data: {"response":{"candidates":[{"content":{"parts":[{"text":"ok"}]},'
                b'"finishReason":"STOP"}]}}\n\n')

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        raw = json.dumps({
            "model": "gemini-4-neon-high",
            "stream": False,
            "session_id": "sess-degrade",
            "messages": [
                {"role": "user", "content": "run ping"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_x", "type": "function",
                     "function": {"name": "ping", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "call_x", "content": "{}"},
            ],
        }).encode()
        srv = bridge.ThreadingHTTPServerAll(("127.0.0.1", 0), bridge.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        real_build = bridge.build_request
        try:
            with mock.patch.object(bridge, "_CONV_DB", os.path.join(tmp.name, "conv.db")), \
                 mock.patch.object(bridge, "_api_key", return_value=""), \
                 mock.patch.object(bridge, "call_upstream", side_effect=fake_upstream), \
                 mock.patch.object(bridge, "build_request", side_effect=real_build) as build:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                try:
                    conn.request("POST", "/v1/chat/completions", body=raw,
                                 headers={"Content-Type": "application/json",
                                          "Content-Length": str(len(raw))})
                    resp = conn.getresponse()
                    out = json.loads(resp.read())
                finally:
                    conn.close()
                self.assertEqual(
                    bridge._conv_db().execute("SELECT SUM(step) FROM conv").fetchone()[0], 1)
            self.assertEqual(resp.status, 200, out)
            self.assertEqual(out["choices"][0]["message"]["content"], "ok")
            self.assertEqual(len(payloads), 2)
            self.assertEqual(build.call_count, 1)  # degraded in place, not rebuilt
            self.assertIn("Ran tool ping", payloads[1].decode())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_api_key_is_read_once_until_the_file_changes(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "api_key")
        with open(path, "w") as f:
            f.write("k1\n")
        with mock.patch.object(bridge, "CONFIG_DIR", tmp.name), \
             mock.patch.dict(os.environ, {"AGY_BRIDGE_API_KEY": ""}, clear=False):
            self.assertEqual(bridge._api_key(), "k1")
            with mock.patch("builtins.open", side_effect=AssertionError("re-read key")) as opened:
                self.assertEqual(bridge._api_key(), "k1")   # served from RAM
            opened.assert_not_called()
            with open(path, "w") as f:
                f.write("k2\n")
            os.utime(path, (time.time() + 5, time.time() + 5))
            self.assertEqual(bridge._api_key(), "k2")       # mtime change re-reads

    def test_token_estimation_skips_messages_when_usage_reports_counts(self):
        class Untouchable(dict):
            def get(self, key, default=None):
                raise AssertionError("messages re-stringified despite usageMetadata")

        pt, ct = bridge._est_tokens(
            {"promptTokenCount": 7, "candidatesTokenCount": 2},
            [Untouchable(role="user", content="hi")], "abcdefgh")
        self.assertEqual((pt, ct), (7, 2))

    def test_token_estimation_falls_back_when_usage_omits_counts(self):
        pt, ct = bridge._est_tokens({}, [{"role": "user", "content": "abcdefgh"}], "abcdefgh")
        self.assertEqual((pt, ct), (2, 2))


if __name__ == "__main__":
    unittest.main()

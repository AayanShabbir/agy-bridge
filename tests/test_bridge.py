"""Offline tests for agy_direct_bridge. No network, no real credentials."""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import agy_direct_bridge as bridge  # noqa: E402


class ConfigPathTests(unittest.TestCase):
    def test_env_var_sets_config_dir(self):
        self.assertEqual(bridge._config_dir({"AGY_DIRECT_HOME": "/tmp/agy-x"}), "/tmp/agy-x")

    def test_default_config_dir_is_under_dot_config(self):
        expected = os.path.join(os.path.expanduser("~"), ".config", "agy-direct")
        self.assertEqual(bridge._config_dir({}), expected)

    def test_empty_env_value_falls_back_to_default(self):
        expected = os.path.join(os.path.expanduser("~"), ".config", "agy-direct")
        self.assertEqual(bridge._config_dir({"AGY_DIRECT_HOME": ""}), expected)

    def test_state_files_follow_config_dir_on_fresh_import(self):
        # Import in a clean interpreter so module-level paths reflect the env var.
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGY_DIRECT_HOME=tmp)
            code = ("import agy_direct_bridge as b; "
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
        env = dict(os.environ, AGY_DIRECT_TOKEN_FILE="/tmp/agy-token-x")
        code = "import agy_direct_bridge as b; print(b.TOKEN_FILE); print(b.TOKEN_CANDIDATES[0])"
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.split(), ["/tmp/agy-token-x", "/tmp/agy-token-x"])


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
        inner = self.build()["request"]
        self.assertEqual(inner["systemInstruction"]["parts"], [{"text": "Be brief."}])

    def test_conversation_roles_and_parts(self):
        contents = self.build()["request"]["contents"]
        self.assertEqual([c["role"] for c in contents], ["user", "model", "user"])
        self.assertEqual(contents[0]["parts"], [{"text": "hi"}])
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
        self.assertTrue(a.startswith("sess-"))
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
        gc = self.build(params={"max_tokens": 10})["request"]["generationConfig"]
        self.assertNotIn("maxOutputTokens", gc)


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
        bridge.SIG_DB = self._saved[0]
        bridge.SIG_CACHE.clear()
        bridge.SIG_CACHE.update(self._saved[1])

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
        with urllib.request.urlopen(self.base + "/health", timeout=10) as r:
            body = json.load(r)
        self.assertEqual(r.status, 200)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["lane"], "agy-direct")

    def test_models_endpoint_lists_models(self):
        with urllib.request.urlopen(self.base + "/v1/models", timeout=10) as r:
            body = json.load(r)
        ids = [m["id"] for m in body["data"]]
        self.assertTrue(ids)
        self.assertIn("gemini-3.8-flash-high", ids)


if __name__ == "__main__":
    unittest.main()

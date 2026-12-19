"""Offline tests for the wire-identity helpers. No network, no credentials."""
import contextlib
import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import identity  # noqa: E402


class IdentityTests(unittest.TestCase):
    def test_ua_env_override(self):
        self.assertEqual(identity.user_agent({"AGY_BRIDGE_UA": "custom/1"}), "custom/1")

    def test_default_ua_is_app_shaped(self):
        ua = identity.user_agent({})
        self.assertTrue(ua.startswith("antigravity/hub/2.42.0"), ua)
        self.assertIn("aidev_client", ua)
        self.assertIn("darwin", ua)

    def test_prompt_id_is_stable_and_distinct(self):
        self.assertEqual(identity.prompt_id("t1", "e1"), identity.prompt_id("t1", "e1"))
        self.assertNotEqual(identity.prompt_id("t1", "e1"), identity.prompt_id("t2", "e1"))

    def test_prompt_id_shape_and_execution_sensitivity(self):
        pid = identity.prompt_id("traj", "exec-1")
        self.assertRegex(pid, r"^[0-9a-f]{32}$")
        self.assertEqual(pid, hashlib.sha256(
            b"antigravity/baic/prompt_id/v1traj/exec-1").hexdigest()[:32])
        self.assertNotEqual(pid, identity.prompt_id("traj", "exec-2"))

    def test_default_header_set_is_exactly_the_app_set(self):
        # docs/re/ccpa-header-map.md §1/§3: five fixed names, the quota project,
        # and the request_id the app injects from the request's own id.
        h = identity.headers("tok", "proj", "conv-1/req-1", env={})
        self.assertEqual(sorted(h), sorted([
            "Authorization", "User-Agent", "Content-Type",
            "X-Aicode-Account-Track", "X-Goog-User-Project",
        ]))
        self.assertEqual(h["Authorization"], "Bearer tok")
        self.assertEqual(h["Content-Type"], "application/json")
        self.assertEqual(h["X-Aicode-Account-Track"], "consumer")
        self.assertEqual(h["X-Goog-User-Project"], "proj")
        # Live capture: the app carries its request id in the body, never on the wire.
        self.assertNotIn("Request_id", h)

    def test_no_request_id_header_in_any_spelling(self):
        for supplied in ("", None, "conv-1/req-1"):
            h = identity.headers("tok", "proj", supplied, env={})
            self.assertNotIn("Request_id", h)
            self.assertNotIn("request_id", h)

    def test_body_ids_are_not_emitted_as_headers(self):
        h = identity.headers("tok", "proj", "req-1", "pid-1", "sess-1", env={})
        for name in identity.NEVER_SENT:
            self.assertNotIn(name, h)
        self.assertEqual(h["X-Aicode-Prompt-Id"], "pid-1")

    def test_never_sent_headers_are_all_absent_by_default(self):
        h = identity.headers("tok", "proj", "req-1", None, "sess-1", env={})
        for name in ("Accept", "x-host-ide-version", "x-host-browser-enabled",
                     "X-Aicode-Trajectory-Id", "X-Aicode-Request-Id",
                     "X-Cloudaicompanion-Trace-Id"):
            self.assertNotIn(name, h)

    def test_app_version_only_shapes_the_ua(self):
        h = identity.headers("tok", "", env={"AGY_BRIDGE_APP_VERSION": "9.9.9"})
        self.assertIn("9.9.9", h["User-Agent"])
        self.assertNotIn("x-host-ide-version", h)

    def test_trace_id_shape_and_freshness(self):
        a, b = identity.trace_id(), identity.trace_id()
        self.assertRegex(a, r"^0x[0-9a-f]{16}$")
        self.assertNotEqual(a, b)

    def test_extra_headers_from_env_map(self):
        extra = {name: f"v-{i}" for i, name in enumerate(identity.EXTRA_HEADERS)}
        h = identity.headers("tok", "", env={"AGY_BRIDGE_EXTRA_HEADERS": json.dumps(extra)})
        for name, value in extra.items():
            self.assertEqual(h[name], value)

    def test_extra_headers_absent_by_default(self):
        h = identity.headers("tok", "", env={"AGY_BRIDGE_ACCOUNT_TRACK": ""})
        for name in identity.EXTRA_HEADERS:
            self.assertNotIn(name, h)

    def test_extra_headers_malformed_json_ignored_with_one_log_line(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            h = identity.headers("tok", "", env={"AGY_BRIDGE_ACCOUNT_TRACK": "",
                                                 "AGY_BRIDGE_EXTRA_HEADERS": "{not json"})
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1, err.getvalue())
        self.assertIn("AGY_BRIDGE_EXTRA_HEADERS", err.getvalue())
        for name in identity.EXTRA_HEADERS:
            self.assertNotIn(name, h)

    def test_extra_headers_non_object_ignored(self):
        with contextlib.redirect_stderr(io.StringIO()):
            h = identity.headers("tok", "", env={"AGY_BRIDGE_ACCOUNT_TRACK": "",
                                                 "AGY_BRIDGE_EXTRA_HEADERS": "[]"})
        self.assertNotIn("X-Aicode-Account-Track", h)

    def test_extra_headers_authorization_is_dropped(self):
        h = identity.headers("tok", "", env={
            "AGY_BRIDGE_EXTRA_HEADERS": json.dumps({"Authorization": "Bearer leaked",
                                                    "X-Aicode-Account-Track": "track-1"})})
        self.assertEqual(h["Authorization"], "Bearer tok")
        self.assertEqual(h["X-Aicode-Account-Track"], "track-1")

    def test_request_id_is_the_agents_five_part_shape(self):
        # Measured: agent/<cascade>/<epoch_ms>/<trajectory>/<step> (docs/re/live-capture.md).
        rid = identity.request_id("conv-1")
        prefix, cascade, ms, trajectory, step = rid.split("/")
        self.assertEqual(prefix, "agent")
        uuid_re = r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
        self.assertRegex(cascade, uuid_re)
        self.assertRegex(trajectory, uuid_re)
        self.assertRegex(ms, r"^\d{13}$")
        self.assertRegex(step, r"^\d+$")
        # Same conversation keeps its cascade and trajectory; only the step moves.
        self.assertEqual(identity.request_id("conv-1").split("/")[1], cascade)
        self.assertNotEqual(identity.request_id("conv-1"), rid)

    def test_account_track_default_and_override(self):
        self.assertEqual(identity.account_track({}), "consumer")
        self.assertEqual(identity.headers("tok", "", env={})["X-Aicode-Account-Track"], "consumer")
        self.assertEqual(identity.account_track({"AGY_BRIDGE_ACCOUNT_TRACK": "business"}), "business")
        self.assertNotIn("X-Aicode-Account-Track", identity.headers("tok", "", env={"AGY_BRIDGE_ACCOUNT_TRACK": ""}))

    def test_vertex_headers_off_by_default(self):
        h = identity.headers("tok", "", env={})
        self.assertNotIn("X-Vertex-AI-Labels", h)
        self.assertNotIn("X-Goog-Ext-525006001-bin", h)
        self.assertNotIn("X-Vertex-AI-LLM-Shared-Request-Type", h)

    def test_vertex_labels_header_exact_json(self):
        h = identity.headers("tok", "", env={"AGY_BRIDGE_VERTEX_HEADERS": "1"})
        raw = h["X-Vertex-AI-Labels"]
        self.assertNotIn("=", raw)
        self.assertNotIn("+", raw)
        self.assertNotIn("/", raw)
        decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
        self.assertEqual(decoded, '{"client":"antigravity","goog-originating-logical-product-id":'
                                  '"48c6cd67-05ce-4112-a170-ad8e0c7c136c","goog-originating-service-id":'
                                  '"a153-a454-6272"}')

    def test_ext_header_exact_bytes(self):
        h = identity.headers("tok", "", env={"AGY_BRIDGE_VERTEX_HEADERS": "1"})
        raw = base64.b64decode(h["X-Goog-Ext-525006001-bin"])
        stream = b"antigravity.antigravity.env_prod.tier_paid"
        self.assertEqual(raw, bytes([0x0A, len(stream)]) + stream)

    def test_env_nonprod_changes_stream_id(self):
        h = identity.headers("tok", "", env={"AGY_BRIDGE_VERTEX_HEADERS": "1",
                                             "AGY_BRIDGE_ENV": "nonprod"})
        raw = base64.b64decode(h["X-Goog-Ext-525006001-bin"])
        self.assertIn(b".env_nonprod.tier_paid", raw)

    def test_service_tier_header_only_for_flex_or_priority(self):
        for value, expected in (("flex", "flex"), (" Priority ", "priority"), ("standard", None),
                                ("unspecified", None), ("other", None), ("", None)):
            h = identity.headers("tok", "", env={"AGY_BRIDGE_SERVICE_TIER": value})
            self.assertEqual(h.get("X-Vertex-AI-LLM-Shared-Request-Type"), expected, value)

    def test_user_project_header_omitted_for_shared_project(self):
        self.assertNotIn("X-Goog-User-Project", identity.headers("tok", "aicode-consumers"))
        self.assertNotIn("X-Goog-User-Project", identity.headers("tok", ""))

    def test_user_project_header_on_by_default_and_suppressible(self):
        self.assertEqual(identity.headers("tok", "proj", env={})["X-Goog-User-Project"], "proj")
        for off in ("0", "false", "no", "off"):
            h = identity.headers("tok", "proj", env={"AGY_BRIDGE_QUOTA_HEADER": off})
            self.assertNotIn("X-Goog-User-Project", h, off)

    def test_request_reason_only_when_env_set(self):
        self.assertNotIn("X-Goog-Request-Reason", identity.headers("tok", "", env={}))
        h = identity.headers("tok", "", env={"AGY_BRIDGE_REQUEST_REASON": "user-next-step"})
        self.assertEqual(h["X-Goog-Request-Reason"], "user-next-step")

    def test_extra_headers_can_readd_any_never_sent_header(self):
        extra = {name: f"v-{i}" for i, name in enumerate(identity.NEVER_SENT)}
        h = identity.headers("tok", "", env={"AGY_BRIDGE_EXTRA_HEADERS": json.dumps(extra)})
        for name, value in extra.items():
            self.assertEqual(h[name], value)

    def test_headers_omit_unknown_values(self):
        h = identity.headers("tok", "", "", None, None)
        self.assertNotIn("X-Goog-User-Project", h)
        self.assertNotIn("X-Aicode-Request-Id", h)
        self.assertNotIn("X-Aicode-Prompt-Id", h)
        self.assertNotIn("X-Aicode-Trajectory-Id", h)
        self.assertNotIn("X-Goog-Request-Reason", h)

    def test_parse_project_variants(self):
        self.assertEqual(identity.parse_project({"cloudaicompanionProject": "p"}), "p")
        self.assertEqual(identity.parse_project({"project": {"id": "p2"}}), "p2")
        self.assertEqual(identity.parse_project({"project": "p3"}), "p3")
        self.assertEqual(identity.parse_project({}), "")

    def test_project_cache_roundtrip_and_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "project.json")
            identity.save_project_cache(path, "proj", "tier", ttl=60)
            cached = identity.load_project_cache(path)
            self.assertEqual(cached["project"], "proj")
            self.assertEqual(cached["tier"], "tier")
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_project_cache_token_key_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "project.json")
            identity.save_project_cache(path, "proj", "tier", ttl=60, token_key="a")
            self.assertIsNone(identity.load_project_cache(path, "b"))
            self.assertEqual(identity.load_project_cache(path, "a")["project"], "proj")

    def test_expired_project_cache_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "project.json")
            identity.save_project_cache(path, "proj", "", ttl=-1)
            self.assertIsNone(identity.load_project_cache(path))

    def test_labels_are_strings_on_the_wire(self):
        # proto map<string,string>: an int or bool here is a 400 from the API.
        lab = identity.labels("casc", "traj", 7, "gemini-4-neon-medium")
        self.assertTrue(all(isinstance(v, str) for v in lab.values()), lab)
        self.assertEqual(lab["last_step_index"], "7")
        self.assertEqual(lab["used_claude"], "false")
        self.assertEqual(lab["used_non_gemini_model"], "false")

def test_user_agent_matches_the_wire_capture_exactly():
    # 2.42.0 build token from language_server build metadata (changelist 1047352452).
    assert identity.user_agent({}) == (
        "antigravity/hub/2.42.0 (aidev_client; os_type=darwin; arch=arm64; cl=1047352452)")

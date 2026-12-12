"""Offline tests for the wire-identity helpers. No network, no credentials."""
import contextlib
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
        self.assertTrue(ua.startswith("antigravity/hub/2.40.0"), ua)
        self.assertIn("aidev_client", ua)
        self.assertIn("darwin", ua)

    def test_prompt_id_is_stable_and_distinct(self):
        self.assertEqual(identity.prompt_id("hello"), identity.prompt_id("hello"))
        self.assertNotEqual(identity.prompt_id("hello"), identity.prompt_id("bye"))

    def test_headers_carry_identity(self):
        h = identity.headers("tok", "proj", "req-1", "hello", "sess-1", env={})
        self.assertEqual(h["Authorization"], "Bearer tok")
        self.assertEqual(h["X-Aicode-Request-Id"], "req-1")
        self.assertEqual(h["X-Aicode-Prompt-Id"], identity.prompt_id("hello"))
        self.assertEqual(h["X-Aicode-Trajectory-Id"], "sess-1")
        self.assertNotIn("X-Goog-User-Project", h)
        self.assertIn("text/event-stream", h["Accept"])
        self.assertNotIn("X-Aicode-Account-Track", h)

    def test_headers_carry_derivable_app_headers(self):
        h = identity.headers("tok", "", env={})
        self.assertRegex(h["X-Cloudaicompanion-Trace-Id"], r"^0x[0-9a-f]{16}$")
        self.assertEqual(h["x-host-ide-version"], identity.DEFAULT_APP_VERSION)
        self.assertEqual(h["x-host-browser-enabled"], "true")

    def test_ide_version_header_follows_ua_version(self):
        h = identity.headers("tok", "", env={"AGY_BRIDGE_APP_VERSION": "9.9.9"})
        self.assertEqual(h["x-host-ide-version"], "9.9.9")
        self.assertIn("9.9.9", h["User-Agent"])

    def test_browser_enabled_can_be_overridden(self):
        self.assertEqual(identity.headers("tok", "", browser_enabled="false")["x-host-browser-enabled"], "false")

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
        h = identity.headers("tok", "", env={})
        for name in identity.EXTRA_HEADERS:
            self.assertNotIn(name, h)

    def test_extra_headers_malformed_json_ignored_with_one_log_line(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            h = identity.headers("tok", "", env={"AGY_BRIDGE_EXTRA_HEADERS": "{not json"})
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1, err.getvalue())
        self.assertIn("AGY_BRIDGE_EXTRA_HEADERS", err.getvalue())
        for name in identity.EXTRA_HEADERS:
            self.assertNotIn(name, h)

    def test_extra_headers_non_object_ignored(self):
        with contextlib.redirect_stderr(io.StringIO()):
            h = identity.headers("tok", "", env={"AGY_BRIDGE_EXTRA_HEADERS": "[]"})
        self.assertNotIn("X-Aicode-Account-Track", h)

    def test_extra_headers_authorization_is_dropped(self):
        h = identity.headers("tok", "", env={
            "AGY_BRIDGE_EXTRA_HEADERS": json.dumps({"Authorization": "Bearer leaked",
                                                    "X-Aicode-Account-Track": "track-1"})})
        self.assertEqual(h["Authorization"], "Bearer tok")
        self.assertEqual(h["X-Aicode-Account-Track"], "track-1")

    def test_request_id_app_shaped(self):
        rid = identity.request_id()
        self.assertTrue(rid.startswith("req_vrtx_"), rid)
        self.assertEqual(len(rid), len("req_vrtx_") + 24)

    def test_user_project_header_omitted_for_shared_project(self):
        self.assertNotIn("X-Goog-User-Project", identity.headers("tok", "aicode-consumers"))
        self.assertNotIn("X-Goog-User-Project", identity.headers("tok", ""))

    def test_user_project_header_opt_in(self):
        os.environ["AGY_BRIDGE_QUOTA_HEADER"] = "1"
        try:
            self.assertEqual(identity.headers("tok", "proj")["X-Goog-User-Project"], "proj")
        finally:
            os.environ.pop("AGY_BRIDGE_QUOTA_HEADER", None)

    def test_headers_omit_unknown_values(self):
        h = identity.headers("tok", "", "", None, None)
        self.assertNotIn("X-Goog-User-Project", h)
        self.assertNotIn("X-Aicode-Request-Id", h)
        self.assertNotIn("X-Aicode-Prompt-Id", h)
        self.assertNotIn("X-Aicode-Trajectory-Id", h)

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

"""Offline tests for the wire-identity helpers. No network, no credentials."""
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
        h = identity.headers("tok", "proj", "req-1", "hello", "sess-1")
        self.assertEqual(h["Authorization"], "Bearer tok")
        self.assertEqual(h["X-Aicode-Request-Id"], "req-1")
        self.assertEqual(h["X-Aicode-Prompt-Id"], identity.prompt_id("hello"))
        self.assertEqual(h["X-Aicode-Trajectory-Id"], "sess-1")
        self.assertNotIn("X-Goog-User-Project", h)
        self.assertIn("text/event-stream", h["Accept"])
        self.assertNotIn("X-Aicode-Account-Track", h)
        self.assertNotIn("X-Cloudaicompanion-Trace-Id", h)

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

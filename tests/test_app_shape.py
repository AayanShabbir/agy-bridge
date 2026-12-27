"""Offline checks for app-shaped turn math, catalog metadata and the companion."""
import hashlib
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import agy_bridge as bridge  # noqa: E402
import companion  # noqa: E402
import identity  # noqa: E402


def _uuid_of(text):
    raw = hashlib.sha256(text.encode("utf-8")).digest()[:16]
    blob = bytearray(raw)
    blob[6] = (blob[6] & 0x0F) | 0x40
    blob[8] = (blob[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(blob)))


class TurnMetricTests(unittest.TestCase):
    def test_counts_match_the_published_table(self):
        user = {"role": "user", "content": "go"}
        assistant = {"role": "assistant", "content": "ok", "tool_calls": [{}, {}]}
        tool = {"role": "tool", "content": "1"}
        self.assertEqual(identity.turn_metrics([user]), {"n": 0, "s": 1, "e": 0})
        self.assertEqual(identity.turn_metrics([user, assistant, tool]), {"n": 1, "s": 3, "e": 0})
        self.assertEqual(identity.turn_metrics(
            [user, assistant, tool, tool]), {"n": 1, "s": 4, "e": 0})
        follow = [user, assistant, tool, {"role": "assistant", "content": "done"}, user]
        self.assertEqual(identity.turn_metrics(follow), {"n": 2, "s": 5, "e": 1})

    def test_system_messages_and_image_only_user_turns(self):
        msgs = [
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,aa"}}]},
        ]
        self.assertEqual(identity.turn_metrics(msgs), {"n": 0, "s": 1, "e": 0})

    def test_execution_id_sets_uuid_v4_bits(self):
        self.assertEqual(identity.execution_id("casc", 0), _uuid_of("execution:casc:0"))
        self.assertNotEqual(identity.execution_id("casc", 0), identity.execution_id("casc", 1))

    def test_request_uses_message_counters_and_omits_the_first_execution_id(self):
        msgs = [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "a"},
            {"role": "tool", "content": "t"},
            {"role": "user", "content": "two"},
        ]
        req = bridge.build_request(
            "gemini-4-hydrogen-high", msgs, None, None, False, None,
            conversation_id="metrics-1", project="aicode-consumers",
            now=datetime(2026, 10, 14, 14, 47, 22, tzinfo=timezone(timedelta(hours=8))))
        labels = req["request"]["labels"]
        self.assertTrue(labels["request_id"].endswith("-1"))  # N = one assistant
        self.assertEqual(labels["last_step_index"], "3")
        self.assertEqual(req["requestId"].rsplit("/", 1)[1], "4")
        cascade = labels["cascade_id"]
        self.assertEqual(labels["last_execution_id"], identity.execution_id(cascade, 0))
        self.assertEqual(req["request"]["contents"][0]["parts"][0]["text"], "one")
        last = req["request"]["contents"][-1]["parts"][0]["text"]
        self.assertTrue(last.startswith(
            "<USER_REQUEST>\ntwo\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
            "The current local time is: 2026-10-14T14:47:22+08:00.\n</ADDITIONAL_METADATA>"))
        self.assertFalse(req["request"]["contents"][0]["parts"][0]["text"].startswith("<USER_REQUEST>"))

    def test_absent_messages_keep_the_store_step(self):
        req = bridge.build_request(
            "gemini-4-hydrogen-high", None, None, None, False, None,
            turn={"cascade": "c", "trajectory": "t", "step": 4,
                  "last_execution_id": "exec-old", "used_claude": False})
        self.assertEqual(req["request"]["labels"]["last_step_index"], "4")
        self.assertEqual(req["request"]["labels"]["last_execution_id"], "exec-old")
        self.assertTrue(req["requestId"].endswith("/4"))


class WrapTests(unittest.TestCase):
    def test_image_turn_is_not_wrapped(self):
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": "see"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,aaaa"}},
        ]}]
        req = bridge.build_request("gemini-4-hydrogen-high", msgs, None, None, False, "r",
                                   conversation_id="img-1", project="aicode-consumers")
        parts = req["request"]["contents"][0]["parts"]
        self.assertEqual(parts[0], {"text": "see"})
        self.assertIn("inlineData", parts[1])

    def test_already_wrapped_text_is_left_alone(self):
        text = "<USER_REQUEST>\nkeep\n</USER_REQUEST>\n"
        out = bridge.wrap_user_text(text)
        self.assertEqual(out, text)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.saved = (dict(bridge._CATALOG), list(bridge.MQUERY_MODEL_IDS), list(bridge.MODELS))

    def tearDown(self):
        with bridge._MODELS_LOCK:
            bridge._CATALOG.clear()
            bridge._CATALOG.update(self.saved[0])
            bridge.MQUERY_MODEL_IDS[:] = self.saved[1]
            bridge.MODELS = self.saved[2]

    def test_fetch_caches_enum_cap_provider_and_mquery(self):
        payload = {"models": {
            "gemini-4-neon-medium": {"model": "MODEL_PLACEHOLDER_M558", "maxOutputTokens": 65536,
                                     "modelProvider": "MODEL_PROVIDER_GOOGLE"},
            "claude-sonnet-5-5-medium": {"model": "MODEL_PLACEHOLDER_M400", "maxOutputTokens": 128000,
                                         "modelProvider": "MODEL_PROVIDER_ANTHROPIC"},
            "gpt-oss-120b-medium": {"model": "MODEL_PLACEHOLDER_M9", "maxOutputTokens": 32768,
                                    "modelProvider": "MODEL_PROVIDER_OPENAI"},
            "chat_hidden": {"model": "NO"},
            "image-gen": {"model": "NO"},
        }, "mqueryModelIds": ["gemini-3.5-flash-lite"]}
        with mock.patch.object(bridge, "get_project", return_value="p"), \
             mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_cloud_post", return_value=payload):
            bridge.fetch_upstream_models()
        self.assertEqual(bridge.MQUERY_MODEL_IDS, ["gemini-3.5-flash-lite"])
        self.assertEqual(bridge._catalog_meta("gemini-4-neon-medium")["model_enum"], "MODEL_PLACEHOLDER_M558")
        gem = bridge.build_request(
            "gemini-4-neon-medium", [{"role": "user", "content": "hi"}], None, None, False, "r",
            conversation_id="cat-g", project="aicode-consumers",
            now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(gem["request"]["generationConfig"]["maxOutputTokens"], 65536)
        self.assertEqual(gem["request"]["labels"]["model_enum"], "MODEL_PLACEHOLDER_M558")
        self.assertEqual(gem["request"]["labels"]["used_claude"], "false")
        self.assertEqual(gem["request"]["labels"]["used_non_gemini_model"], "false")
        claude = bridge.build_request(
            "claude-sonnet-5-5-medium", [{"role": "user", "content": "hi"}], None, None, False, "r",
            conversation_id="cat-c", project="aicode-consumers")
        self.assertEqual(claude["request"]["generationConfig"]["maxOutputTokens"], 128000)
        self.assertEqual(claude["request"]["labels"]["used_claude"], "true")
        self.assertEqual(claude["request"]["labels"]["used_non_gemini_model"], "true")
        gpt = bridge.build_request(
            "gpt-oss-120b-medium", [{"role": "user", "content": "hi"}], None, None, False, "r",
            conversation_id="cat-o", project="aicode-consumers")
        self.assertEqual(gpt["request"]["labels"]["used_claude"], "false")
        self.assertEqual(gpt["request"]["labels"]["used_non_gemini_model"], "true")
        self.assertEqual(gpt["request"]["generationConfig"]["maxOutputTokens"], 32768)

    def test_tiny_catalog_does_not_replace_the_cache(self):
        with bridge._MODELS_LOCK:
            bridge._CATALOG["keep"] = {"model_enum": "X", "max_output_tokens": 1, "model_provider": "P"}
        with mock.patch.object(bridge, "get_project", return_value="p"), \
             mock.patch.object(bridge, "get_access_token", return_value="t"), \
             mock.patch.object(bridge, "_cloud_post", return_value={"models": {"only": {}}}):
            with self.assertRaises(RuntimeError):
                bridge.fetch_upstream_models()
        self.assertEqual(bridge._CATALOG["keep"]["model_enum"], "X")


class CompanionTests(unittest.TestCase):
    def setUp(self):
        self.dead, self.running = companion._DEAD, companion._RUNNING
        companion._DEAD = False
        companion._RUNNING = False

    def tearDown(self):
        companion._DEAD = self.dead
        companion._RUNNING = self.running

    def test_schedule_order_and_intervals(self):
        calls = []

        def http(method, url, payload=None, timeout=30, project=None):
            calls.append((method, url, payload))
            if url.endswith(":loadCodeAssist") and "daily-cloudcode" in url:
                return 200, {"cloudaicompanionProject": "proj-9"}
            return 200, {}

        slept = []

        def sleep(seconds):
            slept.append(seconds)
            if sum(slept) > 300:
                raise companion.Stopped()

        companion.run(http=http, sleep=sleep)
        urls = [c[1] for c in calls]
        self.assertEqual(urls[:9], [
            "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
            "https://www.googleapis.com/oauth2/v2/userinfo",
            "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
            "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchUserInfo",
            "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAdminControls",
            "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
            "https://daily-cloudcode-pa.googleapis.com/v1internal:listExperiments",
            "https://daily-cloudcode-pa.googleapis.com/v1internal/cascadeNuxes?page_size=1000",
            "https://aicode.googleapis.com/v1alpha:fetchConfig",
        ])
        self.assertEqual(calls[0][2], {"metadata": {"ideType": "ANTIGRAVITY"}})
        self.assertEqual(calls[3][2], {"project": "proj-9"})
        self.assertEqual(calls[6][2], {"project": "proj-9", "metadata": {"updateChannel": "stable"}})
        rest = urls[9:]
        self.assertEqual(rest.count("https://daily-cloudcode-pa.googleapis.com/v1internal:listExperiments"), 5)
        self.assertEqual(rest.count("https://aicode.googleapis.com/v1alpha:fetchConfig"), 5)
        self.assertEqual(rest.count("https://daily-cloudcode-pa.googleapis.com/v1internal/cascadeNuxes?page_size=1000"), 2)
        self.assertEqual(rest.count("https://daily-cloudcode-pa.googleapis.com/v1internal:fetchUserInfo"), 1)
        self.assertEqual(slept, [60, 60, 60, 60, 60, 60])

    def test_tos_violation_stops_without_raising(self):
        calls = []

        def http(method, url, payload=None, timeout=30, project=None):
            calls.append(url)
            return 403, "TOS_VIOLATION"

        companion.run(http=http, sleep=lambda _s: (_ for _ in ()).throw(AssertionError("slept")))
        self.assertEqual(len(calls), 1)
        self.assertTrue(companion._DEAD)

    def test_disabled_env_makes_no_calls(self):
        def http(*_a, **_k):
            raise AssertionError("http")

        with mock.patch.dict(os.environ, {"AGY_BRIDGE_COMPANION": "0"}):
            companion.run(http=http, sleep=lambda _s: None)
            self.assertIsNone(companion.start())

    def test_acl_posts_trajectory_without_the_caller_waiting_on_a_result(self):
        seen = {}

        def http(method, url, payload=None, timeout=30, project=None):
            seen["url"] = url
            seen["payload"] = payload
            return 200, {}

        class Immediate:
            def __init__(self, target, name=None, daemon=None):
                self.target = target

            def start(self):
                self.target()

        companion._RUNNING = True
        with mock.patch.object(companion, "_http", http), \
             mock.patch.object(companion.threading, "Thread", Immediate):
            companion.write_trajectory_acl("traj-1")
        self.assertEqual(seen["url"], "https://daily-cloudcode-pa.googleapis.com/v1internal:writeTrajectoryAcls")
        self.assertEqual(seen["payload"], {"trajectoryId": "traj-1"})
        companion._RUNNING = False
        self.assertIsNone(companion.write_trajectory_acl("traj-2"))


if __name__ == "__main__":
    unittest.main()

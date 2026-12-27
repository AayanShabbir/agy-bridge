"""Offline protobuf checks for clearcut LogRequest bytes."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import clearcut  # noqa: E402
import identity  # noqa: E402


def _varint(buf, i):
    n = 0
    shift = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, i
        shift += 7


def walk(buf):
    """(field, wire, value) in write order. Length-delimited values stay bytes."""
    i = 0
    out = []
    while i < len(buf):
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            val, i = _varint(buf, i)
            out.append((field, wire, val))
        elif wire == 2:
            n, i = _varint(buf, i)
            out.append((field, wire, buf[i:i + n]))
            i += n
        else:
            raise AssertionError(f"wire {wire}")
    return out


def _strs(fields, skip=()):
    return {f: v.decode() for f, w, v in fields if w == 2 and f not in skip}


class LogRequestTests(unittest.TestCase):
    def setUp(self):
        clearcut.reset()

    def test_field_tags_and_values(self):
        raw = clearcut.encode_log_request(
            [{"type": "LS_BINARY_STARTUP", "extra": {"durationMs": 30}, "time_ms": 111}],
            222,
            tier="pro",
            region="US",
        )
        top = walk(raw)
        self.assertEqual([f for f, w, v in top], [1, 2, 3, 4])
        self.assertEqual(walk(top[0][2]), [(1, 0, 16)])
        self.assertEqual(top[1], (2, 0, 2747))
        self.assertEqual(top[3], (4, 0, 222))
        event = walk(top[2][2])
        self.assertEqual([f for f, w, v in event], [1, 6, 11])
        self.assertEqual(event[0], (1, 0, 111))
        self.assertEqual(event[2], (11, 0, 5))
        ext = walk(event[1][2])
        self.assertEqual([f for f, w, v in ext], [16, 17, 18, 19, 22, 24, 25, 27, 6])
        self.assertEqual(_strs(ext, skip={6}), {
            16: "antigravity",
            17: identity.app_version(),
            18: "darwin",
            19: "arm64",
            22: "pro",
            25: "US",
            27: "hub",
        })
        self.assertEqual([(f, v) for f, w, v in ext if w == 0], [(24, 1)])
        meta = walk([v for f, w, v in ext if f == 6][0])
        self.assertEqual(meta[0], (1, 2, b"LS_BINARY_STARTUP"))
        extras = {}
        for f, w, v in meta:
            if f == 2:
                kv = walk(v)
                key = kv[0][2].decode()
                val = kv[1][2].decode() if len(kv) > 1 and kv[1][0] == 2 else None
                extras[key] = val
        self.assertEqual(extras["durationMs"], "30")
        self.assertEqual(extras["subclientType"], "hub")
        self.assertEqual(extras["ideName"], "antigravity")
        self.assertEqual(extras["machineId"], "")
        self.assertEqual(extras["installation_id"], clearcut.device.load()["installation_id"])
        self.assertEqual(extras["antigravity_ide_installation_id"], extras["installation_id"])
        runtime = walk(meta[-1][2])
        self.assertEqual(_strs(runtime), {
            1: "electron",
            3: "desktop",
            4: "external",
            5: "darwin",
            7: "unknown",
        })

    def test_empty_tier_and_region_are_present(self):
        raw = clearcut.encode_log_request(
            [{"type": "conversation_new", "extra": {}, "time_ms": 1}], 2, tier="", region="")
        ext = walk(walk(walk(raw)[2][2])[1][2])
        strings = _strs(ext, skip={6})
        self.assertEqual(strings[22], "")
        self.assertEqual(strings[25], "")

    def test_startup_batch_and_paid_tier(self):
        clearcut.reset()
        clearcut.note_account({"currentTier": {"id": "free"}, "paidTier": {"id": "pro"}})
        clearcut.note_account({"regionCode": "CA"})
        clearcut.note_startup()
        names = [e["type"] for e in clearcut._QUEUE]
        self.assertEqual(names[:3], ["hub_store_load_succeeded"] * 3)
        self.assertEqual(names[3:], [
            "summary_store_reconcile", "LS_BINARY_STARTUP",
            "summaries_store_subscribe_called", "summaries_store_lock_slow_acquisition"])
        self.assertEqual(clearcut._QUEUE[0]["extra"]["file_type"], "app_state")
        self.assertEqual(clearcut._QUEUE[1]["extra"]["file_type"], "user_config")
        self.assertIn("installation_id", clearcut._QUEUE[2]["extra"])
        bodies = []

        def post(body, headers):
            bodies.append(body)
            return 200

        self.assertEqual(clearcut.flush(post, token="t"), "dropped")
        ext = walk(walk(walk(bodies[0])[2][2])[1][2])
        self.assertEqual(_strs(ext, skip={6})[22], "pro")
        self.assertEqual(_strs(ext, skip={6})[25], "CA")
        clearcut.reset()

    def test_batch_is_200(self):
        clearcut.reset()
        for i in range(201):
            clearcut.enqueue("conversation_new", time_ms=i + 1)
        bodies = []
        clearcut.flush(lambda body, headers: bodies.append(body) or 200, token="t")
        self.assertEqual(sum(1 for f, w, v in walk(bodies[0]) if f == 3), 200)
        self.assertEqual(clearcut.pending(), 1)
        clearcut.reset()

    def test_experiment_config_field_36(self):
        clearcut.reset()
        raw = clearcut.encode_log_request(
            [{"type": "conversation_new", "extra": {}, "time_ms": 1}], 2)
        ext = walk(walk(walk(raw)[2][2])[1][2])
        self.assertNotIn(36, [f for f, w, v in ext])
        clearcut.set_experiments([
            {"name": "flag_on", "boolValue": True},
            {"name": "flag_off", "boolValue": False},
            {"name": "n", "intValue": "12"},
        ])
        raw = clearcut.encode_log_request(
            [{"type": "conversation_new", "extra": {}, "time_ms": 1}], 2)
        ext = walk(walk(walk(raw)[2][2])[1][2])
        fields = [f for f, w, v in ext]
        self.assertEqual(fields.index(36) + 1, fields.index(6))
        variants = walk([v for f, w, v in ext if f == 36][0])
        self.assertEqual(len(variants), 3)
        first = walk(variants[0][2])
        self.assertIn((5, 2, b"flag_on"), first)
        self.assertIn((2, 2, b"true"), first)
        self.assertIn((7, 0, 2), first)
        second = walk(variants[1][2])
        self.assertIn((6, 0, 1), second)

    def test_new_conversation_and_send_events(self):
        clearcut.reset()
        clearcut.note_new_conversation(first=True)
        names = [e["type"] for e in clearcut._QUEUE]
        self.assertEqual(names, [
            "conversation_new", "AGENT_MANAGER_NEW_WORKSPACE_CONVERSATION",
            "PROJECT_RESOURCES_FINALIZED", "CASCADE_CONVERSATION_STARTED",
            "conversation_load_completed", "conversation_title_generation"])
        clearcut.reset()
        clearcut.note_new_conversation(first=False)
        names = [e["type"] for e in clearcut._QUEUE]
        self.assertNotIn("conversation_load_completed", names)
        clearcut.reset()
        clearcut.note_user_request(model_changed=True, model="gemini-4-neon-high")
        self.assertEqual([e["type"] for e in clearcut._QUEUE],
                         ["model_changed", "SEND_USER_CASCADE_MESSAGE_LATENCY",
                          "CASCADE_MESSAGE_SENT"])
        clearcut.reset()


if __name__ == "__main__":
    unittest.main()

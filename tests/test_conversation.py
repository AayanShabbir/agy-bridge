"""Conversation identity: one cascade per conversation, climbing step, app grammar."""
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agy_bridge as bridge  # noqa: E402

UUID36 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class ConversationStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(bridge, "_CONV_DB", os.path.join(self.tmp.name, "conv.db"))
        p.start()
        self.addCleanup(p.stop)

    def _turn(self, conv="conv-1", model="gemini-4-neon-medium"):
        return bridge.build_request(
            model, [{"role": "user", "content": "hi"}], None, None, True, None,
            params={}, project="aicode-consumers", conversation_id=conv)

    def test_second_turn_reuses_the_cascade_and_advances_the_step(self):
        r1, r2 = self._turn(), self._turn()
        l1, l2 = r1["request"]["labels"], r2["request"]["labels"]
        self.assertEqual(l1["cascade_id"], l2["cascade_id"])
        self.assertEqual(l1["root_cascade_id"], l2["root_cascade_id"])
        self.assertEqual(l1["last_step_index"], "1")
        self.assertEqual(l2["last_step_index"], "2")
        # sessionId is fnv1a64 of the cascade, so it must not move either.
        self.assertEqual(r1["request"]["sessionId"], r2["request"]["sessionId"])
        # requestId embeds the same cascade it labels.
        self.assertTrue(r2["requestId"].startswith("agent/" + l2["cascade_id"] + "/"))

    def test_inbound_edges_uses_the_apps_grammar(self):
        r1, r2 = self._turn(), self._turn()
        self.assertEqual(r1["request"]["labels"]["inbound_edges"], "")
        edge = r2["request"]["labels"]["inbound_edges"]
        casc = r2["request"]["labels"]["cascade_id"]
        self.assertEqual(edge, f"1={casc}@1|{casc}")
        self.assertNotIn("[", edge)  # never JSON

    def test_used_claude_survives_into_later_gemini_turns(self):
        self._turn(model="claude-sonnet-5-5")
        r2 = self._turn()  # gemini
        self.assertEqual(r2["request"]["labels"]["used_claude"], "true")
        self.assertEqual(r2["request"]["labels"]["used_claude_conservative"], "true")

    def test_separate_conversations_get_separate_cascades(self):
        a, b = self._turn(conv="a"), self._turn(conv="b")
        self.assertNotEqual(a["request"]["labels"]["cascade_id"],
                            b["request"]["labels"]["cascade_id"])
        self.assertEqual(a["request"]["labels"]["last_step_index"], "1")
        self.assertEqual(b["request"]["labels"]["last_step_index"], "1")

    def test_every_label_is_a_string_and_ids_are_well_formed(self):
        r = self._turn()
        lab = r["request"]["labels"]
        self.assertTrue(all(isinstance(v, str) for v in lab.values()), lab)
        self.assertTrue(UUID36.match(lab["cascade_id"]))
        self.assertTrue(UUID36.match(lab["trajectory_id"]))
        self.assertTrue(UUID36.match(lab["last_execution_id"]))

    def test_state_survives_a_new_process(self):
        r1 = self._turn()
        with mock.patch.object(bridge, "_CONV_LOCK", bridge.threading.Lock()):
            r2 = self._turn()  # same DB file, fresh lock == fresh process view
        self.assertEqual(r1["request"]["labels"]["cascade_id"],
                         r2["request"]["labels"]["cascade_id"])
        self.assertEqual(r2["request"]["labels"]["last_step_index"], "2")


if __name__ == "__main__":
    unittest.main()
